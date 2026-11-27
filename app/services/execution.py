"""Durable proposal creation, approval validation, idempotent refund execution, and reconciliation."""

import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.security import AuthenticatedActor, compute_canonical_hash
from app.config import get_settings
from app.db.models import (
    ActionProposal,
    Approval,
    Order,
    OrderItem,
    RefundOperation,
    ReplacementOperation,
    ReturnRecord,
    Ticket,
)
from app.schemas.domain import ChaosConfig, ResolutionProposalSchema
from app.services.audit import record_audit_event
from app.services.clients import (
    PaymentClientError,
    call_provider_refund,
    call_shipping_replacement,
    query_provider_refund_by_key,
)
from app.services.rules import (
    COMMITTED_REFUND_STATUSES,
    evaluate_damaged_or_warranty_claim,
    evaluate_refund_eligibility,
)

# Serializes balance reservation on SQLite where SELECT ... FOR UPDATE is a no-op
_RESERVATION_LOCK = threading.Lock()


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def create_proposal_and_approval(
    db: Session,
    *,
    run_id: str,
    proposal: ResolutionProposalSchema,
    actor: str = "resolution_agent",
) -> tuple[ActionProposal, Approval | None]:
    """Persist an immutable ActionProposal with SHA-256 payload_hash and pending Approval if needed."""
    settings = get_settings()
    payload = {
        "action": proposal.action,
        "order_id": proposal.order_id,
        "order_item_id": proposal.order_item_id,
        "amount_minor": proposal.amount_minor,
        "currency": proposal.currency,
        "reason": proposal.reason,
        "evidence_refs": sorted(proposal.evidence_refs),
        "policy_refs": sorted(proposal.policy_refs),
    }
    payload_hash = compute_canonical_hash(payload)

    needs_approval = proposal.action in {
        "request_refund_approval",
        "request_replacement_approval",
    }
    prop_status = "pending_approval" if needs_approval else "completed"

    prop = ActionProposal(
        id=f"prop_{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        order_id=proposal.order_id,
        action_type=proposal.action,
        amount_minor=proposal.amount_minor,
        currency=proposal.currency,
        reason=proposal.reason,
        payload=payload,
        payload_hash=payload_hash,
        evidence_refs=proposal.evidence_refs,
        policy_refs=proposal.policy_refs,
        status=prop_status,
    )
    db.add(prop)

    approval: Approval | None = None
    if needs_approval:
        approval = Approval(
            id=f"apr_{uuid.uuid4().hex[:12]}",
            proposal_id=prop.id,
            decision="pending",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=settings.approval_ttl_minutes),
        )
        db.add(approval)

    db.commit()
    db.refresh(prop)
    if approval is not None:
        db.refresh(approval)

    record_audit_event(
        db,
        run_id=run_id,
        actor=actor,
        actor_role="agent",
        event_type="proposal_created",
        payload={
            "proposal_id": prop.id,
            "action_type": prop.action_type,
            "amount_minor": prop.amount_minor,
            "payload_hash": prop.payload_hash,
            "approval_id": approval.id if approval else None,
        },
    )
    return prop, approval


def record_approval_decision(
    db: Session,
    *,
    approval_id: str,
    reviewer: AuthenticatedActor,
    decision: str,
    comment: str = "",
) -> Approval:
    """Validate reviewer RBAC, expiry, and immutability before recording decision."""
    if reviewer.role not in {"reviewer", "admin"}:
        raise PermissionError("Only authenticated reviewers or admins can decide approvals.")

    approval = db.get(Approval, approval_id)
    if approval is None:
        raise ValueError(f"Approval {approval_id} not found.")

    proposal = db.get(ActionProposal, approval.proposal_id)
    if proposal is None:
        raise ValueError("Bound proposal not found.")

    now = datetime.now(timezone.utc)
    if approval.decision != "pending":
        raise ValueError(f"Approval already decided ({approval.decision}).")

    if _as_utc(approval.expires_at) < now:
        approval.decision = "expired"
        proposal.status = "expired"
        db.commit()
        raise ValueError("Approval expired; generate a fresh proposal before retrying.")

    # Verify proposal payload integrity has not been tampered with
    expected_hash = compute_canonical_hash(proposal.payload)
    if expected_hash != proposal.payload_hash:
        approval.decision = "invalidated"
        proposal.status = "invalidated"
        db.commit()
        raise ValueError("Proposal payload hash mismatch; approval invalidated.")

    approval.decision = decision
    approval.reviewer_id = reviewer.subject
    approval.reviewer_role = reviewer.role
    approval.comment = comment
    approval.decided_at = now
    proposal.status = "approved" if decision == "approved" else "rejected"
    db.commit()
    db.refresh(approval)

    record_audit_event(
        db,
        run_id=proposal.run_id,
        actor=reviewer.subject,
        actor_role=reviewer.role,
        event_type=f"approval_{decision}",
        payload={
            "approval_id": approval.id,
            "proposal_id": proposal.id,
            "payload_hash": proposal.payload_hash,
            "comment": comment,
        },
    )
    return approval


def execute_approved_refund_safely(
    db: Session,
    *,
    proposal_id: str,
    authenticated_customer_id: str,
    chaos: ChaosConfig | None = None,
) -> dict[str, Any]:
    """Execute an approved refund with DB balance lock, pre-call commit, idempotency, and reconciliation."""
    chaos_cfg = chaos or ChaosConfig()
    proposal = db.get(ActionProposal, proposal_id)
    if proposal is None:
        return {"success": False, "error_code": "PROPOSAL_NOT_FOUND", "status": "failed"}

    approval = db.execute(
        select(Approval).where(Approval.proposal_id == proposal_id)
    ).scalar_one_or_none()
    if approval is None or approval.decision != "approved":
        return {"success": False, "error_code": "APPROVAL_REQUIRED", "status": "failed"}

    if _as_utc(approval.expires_at) < datetime.now(timezone.utc):
        return {"success": False, "error_code": "APPROVAL_EXPIRED", "status": "failed"}

    if compute_canonical_hash(proposal.payload) != proposal.payload_hash:
        return {"success": False, "error_code": "PROPOSAL_HASH_MISMATCH", "status": "failed"}

    if not proposal.order_id:
        return {"success": False, "error_code": "ORDER_ID_MISSING", "status": "failed"}

    idempotency_key = f"refund_{proposal.id}"

    # Step 1: Check existing durable RefundOperation for idempotent replay or reconciliation
    existing_op = db.execute(
        select(RefundOperation).where(RefundOperation.idempotency_key == idempotency_key)
    ).scalar_one_or_none()
    if existing_op is not None:
        if existing_op.status == "succeeded":
            return {
                "success": True,
                "status": "succeeded",
                "replayed": True,
                "operation_id": existing_op.id,
                "provider_reference": existing_op.provider_reference,
                "amount_minor": existing_op.amount_minor,
            }
        if existing_op.status in {"pending_reconciliation", "reserved", "unknown"}:
            return reconcile_refund_operation(db, existing_op.id, chaos=chaos_cfg)

    # Step 2: Atomic short DB transaction with row lock to reserve refundable balance
    existing_inside_lock: RefundOperation | None = None
    order: Order | None = None
    with _RESERVATION_LOCK:
        existing_inside_lock = db.execute(
            select(RefundOperation).where(RefundOperation.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if existing_inside_lock is None:
            order_stmt = select(Order).where(Order.id == proposal.order_id)
            if db.bind and db.bind.dialect.name == "postgresql":
                order_stmt = order_stmt.with_for_update()
            order = db.execute(order_stmt).scalar_one_or_none()
            if order is None or order.customer_id != authenticated_customer_id:
                return {"success": False, "error_code": "OWNERSHIP_DENIED", "status": "failed"}

            order_item = (
                db.get(OrderItem, proposal.payload.get("order_item_id"))
                if proposal.payload.get("order_item_id")
                else None
            )
            return_rec = db.execute(
                select(ReturnRecord)
                .where(ReturnRecord.order_id == order.id)
                .order_by(ReturnRecord.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()

            is_damaged = "damaged_item" in "|".join(proposal.policy_refs)
            recheck = evaluate_refund_eligibility(
                db,
                order=order,
                authenticated_customer_id=authenticated_customer_id,
                requested_amount_minor=proposal.amount_minor,
                order_item=order_item,
                return_record=return_rec,
                is_damaged_claim=is_damaged,
            )
            if not recheck.eligible:
                return {
                    "success": False,
                    "error_code": "REVALIDATION_FAILED",
                    "violations": recheck.violations,
                    "status": "failed",
                }

            committed_ops = db.execute(
                select(RefundOperation).where(
                    RefundOperation.order_id == order.id,
                    RefundOperation.status.in_(COMMITTED_REFUND_STATUSES),
                )
            ).scalars().all()
            already_committed = sum(r.amount_minor for r in committed_ops)
            if already_committed + proposal.amount_minor > order.paid_amount_minor:
                return {
                    "success": False,
                    "error_code": "INSUFFICIENT_REFUNDABLE_BALANCE",
                    "status": "failed",
                }

            op = RefundOperation(
                id=f"rfnd_{uuid.uuid4().hex[:12]}",
                order_id=order.id,
                proposal_id=proposal.id,
                amount_minor=proposal.amount_minor,
                currency=proposal.currency,
                idempotency_key=idempotency_key,
                payload_hash=proposal.payload_hash,
                status="reserved",
                attempt_count=0,
            )
            db.add(op)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                concurrent_op = db.execute(
                    select(RefundOperation).where(RefundOperation.idempotency_key == idempotency_key)
                ).scalar_one()
                return reconcile_refund_operation(db, concurrent_op.id, chaos=chaos_cfg)
            db.refresh(op)

    if existing_inside_lock is not None:
        if existing_inside_lock.status == "succeeded":
            return {
                "success": True,
                "status": "succeeded",
                "replayed": True,
                "operation_id": existing_inside_lock.id,
                "provider_reference": existing_inside_lock.provider_reference,
                "amount_minor": existing_inside_lock.amount_minor,
            }
        return reconcile_refund_operation(db, existing_inside_lock.id, chaos=chaos_cfg)

    record_audit_event(
        db,
        run_id=proposal.run_id,
        actor="execution_service",
        actor_role="system",
        event_type="refund_reserved",
        payload={"operation_id": op.id, "idempotency_key": idempotency_key, "amount_minor": op.amount_minor},
    )

    if chaos_cfg.simulate_worker_crash_after_reserve:
        op.last_error = "Simulated worker crash immediately after DB balance reservation."
        db.commit()
        return {
            "success": False,
            "status": "reserved_crash_simulated",
            "operation_id": op.id,
            "error_code": "WORKER_CRASH_SIMULATED",
            "message": "Worker crashed after reserving balance; run crash recovery to reconcile.",
        }

    if order is None:
        return {"success": False, "error_code": "ORDER_NOT_FOUND", "status": "failed"}
    return _dispatch_provider_refund_attempt(db, op, order, proposal, chaos_cfg)


def _dispatch_provider_refund_attempt(
    db: Session,
    op: RefundOperation,
    order: Order,
    proposal: ActionProposal,
    chaos_cfg: ChaosConfig,
) -> dict[str, Any]:
    """Perform external payment call outside DB lock and handle transient/uncertain outcomes."""
    max_attempts = 2 if chaos_cfg.payment_503_once else 1
    for attempt in range(max_attempts):
        op.attempt_count += 1
        db.commit()
        try:
            res = call_provider_refund(
                idempotency_key=op.idempotency_key,
                order_id=order.id,
                payment_reference=order.payment_reference,
                amount_minor=op.amount_minor,
                currency=op.currency,
                payload_hash=op.payload_hash,
                simulate_timeout=chaos_cfg.payment_timeout,
                simulate_503=chaos_cfg.payment_503_once and attempt == 0,
            )
            return _mark_refund_succeeded(db, op, order, proposal, res["provider_reference"])
        except PaymentClientError as exc:
            op.last_error = str(exc)
            if exc.uncertain:
                op.status = "pending_reconciliation"
                db.commit()
                record_audit_event(
                    db,
                    run_id=proposal.run_id,
                    actor="execution_service",
                    actor_role="system",
                    event_type="refund_pending_reconciliation",
                    payload={"operation_id": op.id, "error_code": exc.error_code},
                )
                return {
                    "success": False,
                    "status": "pending_reconciliation",
                    "operation_id": op.id,
                    "error_code": exc.error_code,
                    "message": "Payment gateway timed out; reconciliation required before confirming.",
                }
            if exc.retryable and attempt + 1 < max_attempts:
                continue
            op.status = "failed"
            db.commit()
            return {
                "success": False,
                "status": "failed",
                "operation_id": op.id,
                "error_code": exc.error_code,
                "message": str(exc),
            }

    return {"success": False, "status": "failed", "operation_id": op.id}


def _mark_refund_succeeded(
    db: Session,
    op: RefundOperation,
    order: Order,
    proposal: ActionProposal,
    provider_reference: str,
) -> dict[str, Any]:
    op.status = "succeeded"
    op.provider_reference = provider_reference
    op.last_error = None
    proposal.status = "executed"

    # Update item-level or order-level financial state
    order_item_id = proposal.payload.get("order_item_id")
    if order_item_id:
        item = db.get(OrderItem, order_item_id)
        if item is not None:
            item.refunded_amount_minor = min(
                item.paid_amount_minor, item.refunded_amount_minor + op.amount_minor
            )

    total_succeeded = sum(
        r.amount_minor
        for r in db.execute(
            select(RefundOperation).where(
                RefundOperation.order_id == order.id, RefundOperation.status == "succeeded"
            )
        ).scalars()
    )
    if total_succeeded >= order.paid_amount_minor:
        order.payment_status = "refunded"
        order.status = "refunded"
    else:
        order.payment_status = "partially_refunded"

    db.commit()
    record_audit_event(
        db,
        run_id=proposal.run_id,
        actor="execution_service",
        actor_role="system",
        event_type="refund_succeeded",
        payload={
            "operation_id": op.id,
            "provider_reference": provider_reference,
            "amount_minor": op.amount_minor,
            "idempotency_key": op.idempotency_key,
        },
    )
    return {
        "success": True,
        "status": "succeeded",
        "replayed": False,
        "operation_id": op.id,
        "provider_reference": provider_reference,
        "amount_minor": op.amount_minor,
    }


def reconcile_refund_operation(
    db: Session, operation_id: str, chaos: ChaosConfig | None = None
) -> dict[str, Any]:
    """Query provider by idempotency key before deciding whether to finalize or safely retry."""
    op = db.get(RefundOperation, operation_id)
    if op is None:
        return {"success": False, "error_code": "OPERATION_NOT_FOUND", "status": "failed"}

    proposal = db.get(ActionProposal, op.proposal_id)
    order = db.get(Order, op.order_id)
    if proposal is None or order is None:
        return {"success": False, "error_code": "MISSING_CONTEXT", "status": "failed"}

    if op.status == "succeeded":
        return {
            "success": True,
            "status": "succeeded",
            "reconciled": True,
            "operation_id": op.id,
            "provider_reference": op.provider_reference,
            "amount_minor": op.amount_minor,
        }

    provider_record = query_provider_refund_by_key(op.idempotency_key)
    if provider_record is not None and provider_record.get("status") == "succeeded":
        res = _mark_refund_succeeded(
            db, op, order, proposal, provider_record["provider_reference"]
        )
        res["reconciled"] = True
        record_audit_event(
            db,
            run_id=proposal.run_id,
            actor="reconciliation_engine",
            actor_role="system",
            event_type="refund_reconciled_from_provider",
            payload={
                "operation_id": op.id,
                "provider_reference": provider_record["provider_reference"],
            },
        )
        return res

    # Provider never received/recorded the operation; safe to execute with exact same key
    clean_chaos = ChaosConfig(
        payment_timeout=bool(chaos.payment_timeout) if chaos else False,
        payment_503_once=False,
    )
    res = _dispatch_provider_refund_attempt(db, op, order, proposal, clean_chaos)
    res["reconciled"] = True
    return res


def execute_approved_replacement_safely(
    db: Session,
    *,
    proposal_id: str,
    authenticated_customer_id: str,
) -> dict[str, Any]:
    """Dispatch an approved replacement shipment idempotently."""
    proposal = db.get(ActionProposal, proposal_id)
    if proposal is None or not proposal.order_id:
        return {"success": False, "error_code": "PROPOSAL_NOT_FOUND", "status": "failed"}

    approval = db.execute(
        select(Approval).where(Approval.proposal_id == proposal_id)
    ).scalar_one_or_none()
    if approval is None or approval.decision != "approved":
        return {"success": False, "error_code": "APPROVAL_REQUIRED", "status": "failed"}

    order = db.get(Order, proposal.order_id)
    if order is None or order.customer_id != authenticated_customer_id:
        return {"success": False, "error_code": "OWNERSHIP_DENIED", "status": "failed"}

    idem_key = f"repl_{proposal.id}"
    existing = db.execute(
        select(ReplacementOperation).where(ReplacementOperation.idempotency_key == idem_key)
    ).scalar_one_or_none()
    if existing and existing.status == "dispatched":
        return {
            "success": True,
            "status": "dispatched",
            "shipment_reference": existing.shipment_reference,
            "replayed": True,
        }

    first_item = order.items[0] if order.items else None
    product_id = first_item.product_id if first_item else "prod_unknown"
    res = call_shipping_replacement(
        idempotency_key=idem_key,
        order_id=order.id,
        product_id=product_id,
        quantity=1,
        shipping_address_summary=order.shipping_address_summary,
    )

    op = existing or ReplacementOperation(
        id=f"rep_{uuid.uuid4().hex[:12]}",
        order_id=order.id,
        proposal_id=proposal.id,
        product_id=product_id,
        quantity=1,
        idempotency_key=idem_key,
    )
    op.shipment_reference = res["shipment_reference"]
    op.status = "dispatched"
    proposal.status = "executed"
    db.add(op)
    db.commit()

    record_audit_event(
        db,
        run_id=proposal.run_id,
        actor="execution_service",
        actor_role="system",
        event_type="replacement_dispatched",
        payload={
            "operation_id": op.id,
            "shipment_reference": res["shipment_reference"],
            "tracking_number": res["tracking_number"],
        },
    )
    return {
        "success": True,
        "status": "dispatched",
        "shipment_reference": res["shipment_reference"],
        "tracking_number": res["tracking_number"],
        "replayed": False,
    }


def safe_update_ticket(
    db: Session,
    *,
    ticket_id: str,
    status_value: str,
    note: str,
    fail_once: bool = False,
) -> dict[str, Any]:
    """Update ticket with bounded retry so transient ticket failures don't undo a refund."""
    ticket = db.get(Ticket, ticket_id)
    if ticket is None:
        return {"success": False, "error_code": "TICKET_NOT_FOUND"}

    attempts = 0
    for attempt in range(2):
        attempts += 1
        if fail_once and attempt == 0:
            continue
        ticket.status = status_value
        ticket.resolution_notes = note
        db.commit()
        return {"success": True, "ticket_id": ticket.id, "status": ticket.status, "attempts": attempts}
    return {"success": False, "error_code": "TICKET_UPDATE_FAILED", "attempts": attempts}


# Re-export for convenience
__all__ = [
    "create_proposal_and_approval",
    "evaluate_damaged_or_warranty_claim",
    "execute_approved_refund_safely",
    "execute_approved_replacement_safely",
    "reconcile_refund_operation",
    "record_approval_decision",
    "safe_update_ticket",
]
