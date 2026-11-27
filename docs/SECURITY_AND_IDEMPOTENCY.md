# Security, Approval Integrity & Financial Idempotency

## 1. Access Control & IDOR Prevention

- Customer identity (`authenticated_customer_id`) is derived strictly from the verified JWT (`sub`, `role`, `customer_id`), never from LLM output or request body claims.
- Every read tool (`get_order`, `get_return_status`, `get_payment_status`, `get_shipment_tracking`) verifies `order.customer_id == authenticated_customer_id` and returns an opaque `ORDER_NOT_FOUND_OR_UNAUTHORIZED` error so callers cannot enumerate other customers' orders.
- Reviewer routes (`/approvals`, `/approvals/{id}/decision`, `/admin/reconcile`, `/admin/provider-ledger`) require `role in {"reviewer", "admin"}`.

## 2. Immutable Proposal Binding

1. Before pausing at `approval_gate`, `ActionProposal` is persisted with canonical JSON `payload` and SHA-256 `payload_hash`.
2. `Approval` is bound to `proposal_id` with a strict `expires_at` TTL (`APPROVAL_TTL_MINUTES=30`).
3. On approval decision and again inside `execute_approved_refund_safely`, the system recomputes `SHA-256(proposal.payload)` and rejects execution if tampered or expired.
4. `approval_gate` contains **zero** financial side effects because LangGraph re-runs the interrupted node on `Command(resume=...)`.

## 3. Safe Retries, Balance Conservation & Crash Reconciliation

```mermaid
sequenceDiagram
    participant E as Execution Engine
    participant DB as App DB (orders / refund_operations)
    participant P as Payment Provider
    E->>DB: BEGIN TX + LOCK order row
    E->>DB: Check committed + new <= paid_amount_minor
    E->>DB: INSERT RefundOperation(status='reserved', idempotency_key)
    E->>DB: COMMIT (lock released BEFORE network call)
    E->>P: POST /v1/refunds (idempotency_key, payload_hash)
    alt 504 Timeout / Network Error
        E->>DB: UPDATE status = 'pending_reconciliation'
        E->>P: GET /v1/refunds/by-key/{idempotency_key}
        P-->>E: 200 OK (provider_reference)
        E->>DB: UPDATE status = 'succeeded' (NO second POST!)
    end
```

## 4. Tamper-Evident SHA-256 Audit Chain & PII Redaction

- Emails, phone numbers, card-like digits, and secret keys (`api_key`, `token`, `password`) are masked before persistence.
- Each `AuditEvent` hashes `(id, run_id, actor, actor_role, event_type, redacted_payload, prev_hash)`, verifiable via `GET /api/runs/{run_id}/events`.
