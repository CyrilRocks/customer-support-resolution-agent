"""FastAPI endpoints with strict RBAC, ownership enforcement, async runs, and reconciliation."""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import (
    AuthenticatedActor,
    create_access_token,
    get_current_actor,
    require_reviewer,
)
from app.db.models import (
    ActionProposal,
    Approval,
    AuditEvent,
    Customer,
    Order,
    PolicyDocument,
    RefundOperation,
    RunMessage,
    Ticket,
    WorkflowRun,
)
from app.db.session import SessionLocal, get_db, init_db
from app.schemas.domain import (
    ApprovalDecisionRequest,
    ApprovalSummaryResponse,
    AuditEventResponse,
    ChaosConfig,
    FollowUpMessageRequest,
    RunDetailResponse,
    StartRunRequest,
    TicketCreateRequest,
    TicketResponse,
    TokenIssueRequest,
    TokenIssueResponse,
)
from app.services.audit import verify_audit_chain
from app.services.clients import list_provider_ledger
from app.services.execution import record_approval_decision
from app.workflows.graph import (
    recover_stalled_runs,
    resume_approval_workflow,
    resume_clarification_workflow,
    start_workflow_run,
)

router = APIRouter()

RUNS_STARTED = Counter("resolveguard_runs_started_total", "Total support workflow runs started")
APPROVAL_DECISIONS = Counter(
    "resolveguard_approval_decisions_total", "Reviewer approval decisions", ["decision"]
)


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _serialize_run(db: Session, run: WorkflowRun) -> RunDetailResponse:
    proposals = db.execute(
        select(ActionProposal)
        .where(ActionProposal.run_id == run.id)
        .order_by(ActionProposal.created_at.asc())
    ).scalars().all()
    messages = db.execute(
        select(RunMessage)
        .where(RunMessage.run_id == run.id)
        .order_by(RunMessage.created_at.asc())
    ).scalars().all()
    prop_ids = [p.id for p in proposals]
    refunds = (
        db.execute(
            select(RefundOperation).where(RefundOperation.proposal_id.in_(prop_ids))
        ).scalars().all()
        if prop_ids
        else []
    )
    return RunDetailResponse(
        id=run.id,
        ticket_id=run.ticket_id,
        thread_id=run.thread_id,
        workflow_mode=run.workflow_mode,
        status=run.status,
        current_node=run.current_node,
        complaint_category=run.complaint_category,
        customer_message=run.customer_message,
        structured_state=run.structured_state or {},
        estimated_cost_usd=run.estimated_cost_usd,
        model_calls=run.model_calls,
        tool_calls=run.tool_calls,
        retry_count=run.retry_count,
        active_duration_ms=run.active_duration_ms,
        error_details=run.error_details,
        started_at=run.started_at,
        completed_at=run.completed_at,
        proposals=[
            {
                "id": p.id,
                "order_id": p.order_id,
                "action_type": p.action_type,
                "amount_minor": p.amount_minor,
                "currency": p.currency,
                "reason": p.reason,
                "payload_hash": p.payload_hash,
                "evidence_refs": p.evidence_refs,
                "policy_refs": p.policy_refs,
                "status": p.status,
            }
            for p in proposals
        ],
        messages=[
            {
                "id": m.id,
                "sender_role": m.sender_role,
                "content": m.content,
                "created_at": m.created_at.isoformat(),
            }
            for m in messages
        ],
        refund_operations=[
            {
                "id": r.id,
                "order_id": r.order_id,
                "amount_minor": r.amount_minor,
                "currency": r.currency,
                "idempotency_key": r.idempotency_key,
                "provider_reference": r.provider_reference,
                "status": r.status,
                "attempt_count": r.attempt_count,
                "last_error": r.last_error,
            }
            for r in refunds
        ],
    )


def _verify_ticket_access(actor: AuthenticatedActor, ticket: Ticket) -> None:
    if actor.role in {"reviewer", "admin"}:
        return
    if not actor.customer_id or ticket.customer_id != actor.customer_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this support ticket.",
        )


@router.get("/health")
def health(db: Session = Depends(get_db)) -> dict[str, Any]:
    db.execute(select(Customer).limit(1)).first()
    return {"status": "ok", "service": "resolveguard-api", "timestamp": datetime.now(timezone.utc).isoformat()}


@router.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.post("/auth/token", response_model=TokenIssueResponse)
def issue_demo_token(req: TokenIssueRequest, db: Session = Depends(get_db)) -> TokenIssueResponse:
    """Issue a signed JWT for local demo personas, reviewers, or automated tests."""
    customer_id = req.customer_id
    display_name = req.display_name
    if req.role == "customer":
        if not customer_id:
            raise HTTPException(status_code=400, detail="customer_id is required for customer role.")
        cust = db.get(Customer, customer_id)
        if cust is None:
            raise HTTPException(status_code=404, detail=f"Customer {customer_id} not found.")
        display_name = display_name or cust.name

    token = create_access_token(
        subject=req.subject,
        role=req.role,
        customer_id=customer_id,
        display_name=display_name or req.subject,
    )
    return TokenIssueResponse(
        access_token=token,
        actor={
            "subject": req.subject,
            "role": req.role,
            "customer_id": customer_id,
            "display_name": display_name or req.subject,
        },
    )


@router.get("/customers")
def list_customers(
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    if actor.role in {"reviewer", "admin"}:
        custs = db.execute(select(Customer)).scalars().all()
    else:
        custs = db.execute(select(Customer).where(Customer.id == actor.customer_id)).scalars().all()
    return [
        {"id": c.id, "name": c.name, "email": c.email, "tier": c.tier}
        for c in custs
    ]


@router.get("/orders")
def list_orders(
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    stmt = select(Order).order_by(Order.id.asc())
    if actor.role == "customer":
        stmt = stmt.where(Order.customer_id == actor.customer_id)
    orders = db.execute(stmt).scalars().all()
    return [
        {
            "id": o.id,
            "customer_id": o.customer_id,
            "status": o.status,
            "currency": o.currency,
            "paid_amount_minor": o.paid_amount_minor,
            "payment_status": o.payment_status,
            "delivered_at": o.delivered_at.isoformat() if o.delivered_at else None,
            "items": [
                {
                    "id": it.id,
                    "product_name": it.product_name,
                    "paid_amount_minor": it.paid_amount_minor,
                    "refunded_amount_minor": it.refunded_amount_minor,
                }
                for it in o.items
            ],
        }
        for o in orders
    ]


@router.get("/tickets", response_model=list[TicketResponse])
def list_tickets(
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> list[TicketResponse]:
    stmt = select(Ticket).order_by(Ticket.created_at.desc())
    if actor.role == "customer":
        stmt = stmt.where(Ticket.customer_id == actor.customer_id)
    tickets = db.execute(stmt).scalars().all()
    return [
        TicketResponse(
            id=t.id,
            customer_id=t.customer_id,
            order_id=t.order_id,
            category=t.category,
            priority=t.priority,
            status=t.status,
            summary=t.summary,
            resolution_notes=t.resolution_notes,
            created_at=t.created_at,
            updated_at=t.updated_at,
        )
        for t in tickets
    ]


@router.post("/tickets", response_model=TicketResponse, status_code=status.HTTP_201_CREATED)
def create_ticket(
    req: TicketCreateRequest,
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> TicketResponse:
    if not actor.customer_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Customer identity required to open a customer support ticket.",
        )
    # Note: we do NOT validate ownership of req.order_id on ticket creation cleanly if customer typed wrong order;
    # ownership is strictly enforced inside investigation/tools without leaking existence.
    ticket = Ticket(
        id=f"tkt_{uuid.uuid4().hex[:12]}",
        customer_id=actor.customer_id,
        order_id=req.order_id,
        category=req.category,
        priority=req.priority,
        status="open",
        summary=req.summary,
    )
    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    return TicketResponse(
        id=ticket.id,
        customer_id=ticket.customer_id,
        order_id=ticket.order_id,
        category=ticket.category,
        priority=ticket.priority,
        status=ticket.status,
        summary=ticket.summary,
        resolution_notes=ticket.resolution_notes,
        created_at=ticket.created_at,
        updated_at=ticket.updated_at,
    )


def _background_execute_run(
    ticket_id: str,
    run_id: str,
    message: str,
    workflow_mode: str | None,
    chaos_dict: dict[str, Any],
) -> None:
    """Background worker execution path when async_mode=True."""
    with SessionLocal() as db:
        ticket = db.get(Ticket, ticket_id)
        existing_run = db.get(WorkflowRun, run_id)
        if ticket is None or existing_run is None:
            return
        start_workflow_run(
            db,
            ticket=ticket,
            message=message,
            workflow_mode=workflow_mode,
            chaos=ChaosConfig(**chaos_dict),
            existing_run=existing_run,
        )


@router.post("/tickets/{ticket_id}/runs")
def start_ticket_run(
    ticket_id: str,
    req: StartRunRequest,
    response: Response,
    background_tasks: BackgroundTasks,
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ticket = db.get(Ticket, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found.")
    _verify_ticket_access(actor, ticket)

    RUNS_STARTED.inc()
    if req.async_mode:
        # Persist queued run and execute in BackgroundTasks (202 Accepted)
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        queued = WorkflowRun(
            id=run_id,
            ticket_id=ticket.id,
            thread_id=f"thr_{uuid.uuid4().hex[:14]}",
            workflow_mode=req.workflow_mode or "multi_agent",
            status="queued",
            current_node="queued",
            customer_message=req.message,
        )
        db.add(queued)
        db.commit()
        background_tasks.add_task(
            _background_execute_run,
            ticket.id,
            run_id,
            req.message,
            req.workflow_mode,
            req.chaos.model_dump(),
        )
        response.status_code = status.HTTP_202_ACCEPTED
        return {"run_id": run_id, "ticket_id": ticket.id, "status": "queued"}

    run = start_workflow_run(
        db,
        ticket=ticket,
        message=req.message,
        workflow_mode=req.workflow_mode,
        chaos=req.chaos,
    )
    return _serialize_run(db, run).model_dump()


@router.get("/runs")
def list_runs(
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    stmt = (
        select(WorkflowRun, Ticket)
        .join(Ticket, WorkflowRun.ticket_id == Ticket.id)
        .order_by(WorkflowRun.started_at.desc())
        .limit(50)
    )
    if actor.role == "customer":
        stmt = stmt.where(Ticket.customer_id == actor.customer_id)
    rows = db.execute(stmt).all()
    return [
        {
            "id": r.id,
            "ticket_id": r.ticket_id,
            "customer_id": t.customer_id,
            "status": r.status,
            "workflow_mode": r.workflow_mode,
            "complaint_category": r.complaint_category,
            "customer_message": r.customer_message,
            "started_at": r.started_at.isoformat(),
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        }
        for r, t in rows
    ]


@router.get("/runs/{run_id}", response_model=RunDetailResponse)
def get_run(
    run_id: str,
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> RunDetailResponse:
    run = db.get(WorkflowRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
    ticket = db.get(Ticket, run.ticket_id)
    if ticket is not None:
        _verify_ticket_access(actor, ticket)
    return _serialize_run(db, run)


@router.get("/runs/{run_id}/events")
def get_run_events(
    run_id: str,
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    run = db.get(WorkflowRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
    ticket = db.get(Ticket, run.ticket_id)
    if ticket is not None:
        _verify_ticket_access(actor, ticket)

    events = db.execute(
        select(AuditEvent)
        .where(AuditEvent.run_id == run_id)
        .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
    ).scalars().all()
    chain = verify_audit_chain(db, run_id)
    return {
        "run_id": run_id,
        "chain_integrity": chain,
        "events": [
            AuditEventResponse(
                id=e.id,
                run_id=e.run_id,
                actor=e.actor,
                actor_role=e.actor_role,
                event_type=e.event_type,
                redacted_payload=e.redacted_payload,
                prev_hash=e.prev_hash,
                event_hash=e.event_hash,
                created_at=e.created_at,
            ).model_dump()
            for e in events
        ],
    }


@router.post("/runs/{run_id}/messages", response_model=RunDetailResponse)
def supply_follow_up_message(
    run_id: str,
    req: FollowUpMessageRequest,
    actor: AuthenticatedActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> RunDetailResponse:
    run = db.get(WorkflowRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
    ticket = db.get(Ticket, run.ticket_id)
    if ticket is not None:
        _verify_ticket_access(actor, ticket)
    if run.status != "awaiting_clarification":
        raise HTTPException(
            status_code=400,
            detail=f"Run is in status '{run.status}' and is not awaiting clarification.",
        )
    updated = resume_clarification_workflow(db, run=run, follow_up_message=req.message)
    return _serialize_run(db, updated)


@router.get("/approvals", response_model=list[ApprovalSummaryResponse])
def list_approvals(
    actor: AuthenticatedActor = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> list[ApprovalSummaryResponse]:
    rows = db.execute(
        select(Approval, ActionProposal, WorkflowRun, Ticket, Customer)
        .join(ActionProposal, Approval.proposal_id == ActionProposal.id)
        .join(WorkflowRun, ActionProposal.run_id == WorkflowRun.id)
        .join(Ticket, WorkflowRun.ticket_id == Ticket.id)
        .join(Customer, Ticket.customer_id == Customer.id)
        .order_by(Approval.created_at.desc())
    ).all()
    now = datetime.now(timezone.utc)
    return [
        ApprovalSummaryResponse(
            id=apr.id,
            proposal_id=prop.id,
            run_id=run.id,
            ticket_id=tkt.id,
            customer_id=cust.id,
            customer_name=cust.name,
            order_id=prop.order_id,
            action_type=prop.action_type,
            amount_minor=prop.amount_minor,
            currency=prop.currency,
            reason=prop.reason,
            payload_hash=prop.payload_hash,
            evidence_refs=prop.evidence_refs,
            policy_refs=prop.policy_refs,
            decision=apr.decision,
            reviewer_id=apr.reviewer_id,
            comment=apr.comment,
            expires_at=apr.expires_at,
            decided_at=apr.decided_at,
            created_at=apr.created_at,
            is_expired=_as_utc(apr.expires_at) < now and apr.decision == "pending",
        )
        for apr, prop, run, tkt, cust in rows
    ]


@router.post("/approvals/{approval_id}/decision", response_model=RunDetailResponse)
def decide_approval(
    approval_id: str,
    req: ApprovalDecisionRequest,
    actor: AuthenticatedActor = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> RunDetailResponse:
    try:
        approval = record_approval_decision(
            db,
            approval_id=approval_id,
            reviewer=actor,
            decision=req.decision,
            comment=req.comment,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    APPROVAL_DECISIONS.labels(decision=req.decision).inc()
    proposal = db.get(ActionProposal, approval.proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found.")
    run = db.get(WorkflowRun, proposal.run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Workflow run not found.")

    resumed = resume_approval_workflow(db, run=run, decision=req.decision, chaos=req.chaos)
    return _serialize_run(db, resumed)


@router.get("/policies")
def list_policies(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    docs = db.execute(select(PolicyDocument).order_by(PolicyDocument.doc_key, PolicyDocument.version)).scalars().all()
    return [
        {
            "id": d.id,
            "doc_key": d.doc_key,
            "title": d.title,
            "version": d.version,
            "category": d.category,
            "is_active": d.is_active,
            "effective_from": d.effective_from.isoformat(),
            "effective_to": d.effective_to.isoformat() if d.effective_to else None,
            "chunks": [
                {"id": c.id, "section_ref": c.section_ref, "title": c.title, "content": c.content}
                for c in d.chunks
            ],
        }
        for d in docs
    ]


@router.post("/admin/reconcile")
def trigger_reconciliation(
    actor: AuthenticatedActor = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    results = recover_stalled_runs(db)
    return {"reconciled_count": len(results), "results": results}


@router.get("/admin/provider-ledger")
def get_provider_ledger(
    actor: AuthenticatedActor = Depends(require_reviewer),
) -> dict[str, Any]:
    return list_provider_ledger()


@router.get("/admin/eval-report")
def get_eval_report() -> dict[str, Any]:
    report_path = Path(__file__).resolve().parents[2] / "evals" / "reports" / "latest_report.json"
    if not report_path.exists():
        return {"available": False, "message": "Run python -m evals.run_evals to generate benchmark report."}
    return {"available": True, **json.loads(report_path.read_text(encoding="utf-8"))}


@router.post("/admin/reset-demo")
def reset_demo_state(
    actor: AuthenticatedActor = Depends(require_reviewer),
) -> dict[str, Any]:
    from app.db.models import Base
    from app.db.session import engine
    from mock_services.payments.server import provider_store
    from mock_services.shipping.server import shipping_store
    from scripts.seed_data import seed_all

    provider_store.reset()
    shipping_store.reset()
    Base.metadata.drop_all(bind=engine)
    init_db(engine)
    with SessionLocal() as db:
        counts = seed_all(db)
    return {"status": "reset", "seeded": counts}
