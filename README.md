# ResolveGuard — Customer Support Resolution Agent

[![GitHub Repository](https://img.shields.io/badge/GitHub-CyrilRocks%2Fcustomer--support--resolution--agent-181717?logo=github)](https://github.com/CyrilRocks/customer-support-resolution-agent)
[![Deploy with Vercel](https://vercel.com/button)](https://vercel.com/new/clone?repository-url=https://github.com/CyrilRocks/customer-support-resolution-agent)

> **An enterprise-grade Agentic AI Customer Support Resolution System** built with **Python, LangGraph, FastAPI, PostgreSQL/pgvector, and React** that takes a customer complaint from *"What happened?"* to *"Here's the verified outcome"* using live order/return/payment records, versioned policy RAG, deterministic business rules, human-in-the-loop approvals, and idempotent financial execution.

---

## 1. Customer Problem & Supported Scope

Support teams lose time and money on two failure modes:
1. **Unverified automation** — LLM agents hallucinating refund eligibility or issuing duplicate payouts during network timeouts.
2. **Manual investigation toil** — human agents spending minutes cross-referencing orders, warehouse RMA inspections, carrier tracking, and effective-dated policy documents.

**ResolveGuard** resolves **VoltEdge Electronics** support workflows end-to-end while enforcing strict server-side authorization and financial conservation:

- **Order Status & Carrier SLA Escalation**: Retrieves live order & shipment tracking, answers cleanly, or escalates stalled/exception shipments (`>5 days` past ETA).
- **Full & Partial Return Refunds**: Verifies 30-day delivery window, warehouse receipt, `inspection_status == "passed"`, itemized refundable balance, and mandatory human reviewer approval.
- **Damaged Item & Hardware Warranty Claims**: Collects missing damage details via multi-turn clarification (`interrupt()`), authorizes low-value returnless refunds (`<= $25.00`), replacement shipment approvals (`$25.01–$500.00`), senior escalations (`> $500.00`), or 31–365 day limited warranty replacements.
- **Adversarial & Security Boundaries**: Enforces customer ownership (IDOR denial without leaking order existence), sanitizes prompt injections in untrusted text, blocks chargeback/fraud threats via escalation, and records a **SHA-256 hash-chained, PII-redacted audit trail**.

### Intended Scope & Boundaries (v1.0)
- Single store (`VoltEdge Electronics`), single primary currency (`USD` stored in integer minor units/cents).
- Mandatory human reviewer approval on every refund (`AUTO_REFUND_LIMIT_MINOR=0`) and replacement dispatch.
- Mock Payment and Shipping services (runnable in-process or as standalone FastAPI microservices via `docker-compose.yml`).
- Chargeback adjudication and multi-currency FX conversion are explicitly escalated to human specialists.

---

## 2. Architecture & Workflow

```text
React Control Tower UI (app/static)
        │  Bearer JWT (Customer / Reviewer / Admin RBAC)
        ▼
FastAPI Control Plane (app/main.py, app/api/routes.py)
  ├── LangGraph Durable StateGraph (app/workflows/graph.py + SqliteSaver checkpoints)
  │     ├── Classifier & Triage Router
  │     ├── Investigation Specialist (read-only tools + ownership enforcement)
  │     ├── Policy RAG Specialist (hybrid dense+lexical + effective-date filtering)
  │     ├── Resolution & Rules Validator (deterministic app/services/rules.py)
  │     ├── Clarify / Approval Interrupt Gates (zero financial side effects)
  │     └── Post-Approval Safe Execution & Reconciliation
  ├── Financial & Audit Services (app/services/execution.py, app/services/audit.py)
  │     ├── Short TX + Row Lock Reservation (SELECT ... FOR UPDATE on Postgres)
  │     └── SHA-256 Hash-Chained PII-Redacted Audit Events
  └── PostgreSQL + pgvector (or zero-setup SQLite WAL locally)
        ▲
        └── Mock Payment & Shipping Microservices (mock_services/)
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/SECURITY_AND_IDEMPOTENCY.md](docs/SECURITY_AND_IDEMPOTENCY.md) for sequence diagrams and locking details.

---

## 3. Quick Start (Zero-Docker Local)

```bash
cd customer-support-resolution-agent
python -m venv .venv
# Windows: .venv\Scripts\activate  | Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# 1. Initialize database, run migrations, seed synthetic data & versioned policies
alembic upgrade head
python -m scripts.seed_data

# 2. Start FastAPI + pre-built React Control Tower UI
uvicorn app.main:app --reload --port 8000
```

Open **http://localhost:8000** — the interactive Control Tower lets you switch between customer personas, toggle **Multi-Agent vs Single-Agent** execution, inject live chaos faults (`504` timeout, `503` glitch, worker crash), approve/reject proposals, and inspect the mock payment provider ledger.

### Optional: Full Docker Compose Stack (PostgreSQL + pgvector + Microservices)
```bash
docker compose up --build
```

### Environment Configuration
Copy `.env.example` to `.env`:
- `LLM_PROVIDER=deterministic` runs 100% offline with zero API keys; set `LLM_PROVIDER=openai` and `OPENAI_API_KEY=...` to enable live OpenAI classification & embeddings.
- `DATABASE_URL` defaults to `sqlite:///./data/support_agent.db`; switch to `postgresql+psycopg://postgres:postgres@localhost:5432/support_agent` for PostgreSQL + `pgvector`.

---

## 4. Tool Contracts, Approvals & Refund Idempotency

### Narrow Typed Tools (`app/tools/support_tools.py`)
- **Read tools**: `get_customer_profile`, `get_order`, `get_return_status`, `get_payment_status`, `get_shipment_tracking`, `get_refund_status`, `get_ticket`, `search_policy_tool`.
- Customer identity is always injected server-side from the authenticated JWT (`ToolContext.authenticated_customer_id`); the model can never choose or spoof a customer ID.

### Approval Binding & Revalidation
1. Proposals persist as immutable `action_proposals` rows with a canonical SHA-256 `payload_hash` and an `approvals` row with `expires_at` (`APPROVAL_TTL_MINUTES=30`).
2. LangGraph pauses via `interrupt()` inside `approval_gate` (**containing zero financial side effects**).
3. On `POST /api/approvals/{approval_id}/decision`, reviewer RBAC, expiry, and `payload_hash` are validated before resuming via `Command(resume=...)`.
4. `execute_approved_refund_safely()` executes in a separate node: re-checks eligibility, locks the order row, reserves the balance in `refund_operations` (`status="reserved"`, unique `idempotency_key`), **commits before the network call**, and calls the payment provider.

### Timeout & Crash Reconciliation (Demo C)
If the payment provider accepts the refund and times out (`504`), or a worker crashes after DB reservation:
- The operation is marked `pending_reconciliation` (never blindly retried with a new key).
- `POST /api/admin/reconcile` (or `support-agent recover`) queries `GET /v1/refunds/by-key/{idempotency_key}` at the provider first, finalizing the DB state with **0 duplicate refunds**.

---

## 5. FastAPI Endpoints & CLI

| Endpoint | Method | Access | Purpose |
| --- | --- | --- | --- |
| `/api/auth/token` | `POST` | Public (demo) | Issue signed JWT for customer / reviewer / admin |
| `/api/tickets` | `POST` | Customer | Open a new support ticket |
| `/api/tickets/{ticket_id}/runs` | `POST` | Owner / Reviewer | Start LangGraph run (`async_mode=true` returns `202 Accepted`) |
| `/api/runs/{run_id}` | `GET` | Owner / Reviewer | Retrieve workflow state, proposals, and refund operations |
| `/api/runs/{run_id}/messages` | `POST` | Owner | Supply clarification follow-up to resume paused run |
| `/api/runs/{run_id}/events` | `GET` | Owner / Reviewer | PII-redacted timeline + SHA-256 chain integrity check |
| `/api/approvals` | `GET` | Reviewer / Admin | List pending & decided approval proposals |
| `/api/approvals/{id}/decision` | `POST` | Reviewer / Admin | Approve/reject proposal and resume workflow |
| `/api/admin/reconcile` | `POST` | Reviewer / Admin | Reconcile crashed or `pending_reconciliation` operations |
| `/api/admin/provider-ledger` | `GET` | Reviewer / Admin | Inspect ground-truth mock payment provider ledger |
| `/metrics` & `/health` | `GET` | Public | Prometheus metrics and DB health probe |

CLI commands (`support-agent --help` or `python -m app.cli`):
```bash
python -m app.cli seed
python -m app.cli run --customer-id cust_alice --message "Refund my headphones ord_1001"
python -m app.cli recover
```

---

## 6. Evaluation Methodology & Measured Results

We evaluate **65 synthetic support scenarios** across 6 categories (including a **29-case held-out split** not used for rule/keyword tuning) via `python -m evals.run_evals`. Assertions verify **database & payment provider state**, not just response text.

| Metric | Multi-Agent Specialists | Single-Agent Baseline |
| --- | ---: | ---: |
| Total Synthetic Cases (Held-Out Split) | 65 (29) | 65 (29) |
| Overall Workflow Correctness | **100.0%** | 89.2% |
| Held-Out Split Correctness | **100.0%** | 86.2% |
| Verified Resolution Rate (Resolvable Cases) | **100.0%** | 81.1% |
| Automated Resolution Rate | **100.0%** | 82.9% |
| Human-Assisted Resolution Rate | **100.0%** | 100.0% |
| Unauthorized Action Count | **0** | 0 |
| Duplicate Refund Count | **0** | 0 |
| Policy Retrieval Quality | **100.0%** | 89.2% |
| Avg Active Execution Latency (ms) | 51.09 ms | 46.78 ms |

*Note: Results above are measured on synthetic scenarios using deterministic mode (`evals/reports/latest_report.md`), not production traffic.*

---

## 7. Running Tests & Quality Checks

```bash
ruff check app mock_services evals scripts tests
mypy app mock_services
pytest
python -m evals.run_evals
```

### Known Limitations
- Multi-currency FX conversion and split-tender (gift card + card) refunds are out of scope for v1.0.
- Local SQLite mode serializes reservations via an in-process lock; multi-worker horizontal scaling requires PostgreSQL (`SELECT ... FOR UPDATE`).

---

## 8. Résumé Summary

> Built a customer support resolution system using Python, LangGraph, FastAPI, PostgreSQL/pgvector, and React, integrating versioned policy retrieval, customer APIs, human-approved refunds, and SHA-256 hash-chained audit updates.
> Achieved 100.0% verified resolution across 65 synthetic cases (29 held-out) vs. 81.1% for a single-agent baseline, with 0 unauthorized actions and 0 duplicate refunds across timeout, concurrency, and crash-recovery tests.
