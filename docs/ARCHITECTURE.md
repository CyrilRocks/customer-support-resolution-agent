# ResolveGuard Architecture & Engineering Design

## 1. System Overview

ResolveGuard separates **untrusted LLM/agent proposals** from **deterministic authorization, financial state transitions, and external execution**.

```mermaid
flowchart TD
    U[Customer / Reviewer UI] -->|Bearer JWT| API[FastAPI Control Plane]
    API --> AUTH[Auth & RBAC Middleware]
    AUTH --> LG[LangGraph Durable StateGraph]
    LG --> C[Classifier Agent]
    C --> I[Investigation Agent - Read Only]
    I --> P[Policy RAG Agent - Versioned]
    P --> R[Resolution & Rules Validator]
    R -->|Missing Info| CG[Clarify Interrupt Gate]
    CG -->|Resume Message| C
    R -->|Financial / Replacement| AG[Approval Interrupt Gate]
    AG -->|Reviewer Decision| REVAL[Revalidate Hash, Expiry, Balance]
    REVAL --> EXEC[Idempotent Execution Engine]
    EXEC -->|Commit Reservation Before Call| DB[(PostgreSQL / SQLite Ledger)]
    EXEC -->|Idempotency Key| PAY[Payment Provider API]
    EXEC -->|Timeout / Uncertain| REC[Reconciliation Engine]
    REC -->|GET by Idempotency Key| PAY
    EXEC --> FIN[Ticket & SHA-256 Audit Finalizer]
```

## 2. Why Multi-Agent Separation Matters

| Component | Allowed Tools | Forbidden Capabilities |
| --- | --- | --- |
| **Classifier** | Pure classification & entity extraction | Database writes, payment calls |
| **Investigation Agent** | `get_order`, `get_return_status`, `get_payment_status`, `get_shipment_tracking` | Refund execution, ticket mutation |
| **Policy RAG Agent** | `search_policy_tool` (effective-date & active filtered) | Database writes, customer data reads |
| **Resolution + Rules** | Deterministic Python `rules.py` eligibility checks | Direct payout execution |
| **Execution Engine** | `execute_approved_refund_safely` (post-approval only) | Bypassing `Approval` or `payload_hash` |

## 3. PostgreSQL + pgvector vs SQLite Local Mode

- **Production / Docker (`docker-compose.yml`)**: Runs `pgvector/pgvector:pg16` with `SELECT ... FOR UPDATE` row locking on `orders` during refundable balance reservation and Alembic migrations (`migrations/versions/0001_initial_schema.py`).
- **Zero-Docker Local / CI**: Uses SQLite WAL mode with thread-level serialization around reservations and `langgraph-checkpoint-sqlite` (`SqliteSaver`) for durable workflow checkpoints across restarts.
