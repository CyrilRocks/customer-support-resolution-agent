"""Deterministic business rules and financial eligibility engine (code-enforced, never LLM)."""

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Order, OrderItem, RefundOperation, ReturnRecord, Shipment
from app.schemas.domain import RuleValidationResult

COMMITTED_REFUND_STATUSES = {"reserved", "pending_reconciliation", "succeeded"}


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def calculate_refundable_balance_minor(db: Session, order: Order) -> int:
    """Compute remaining refundable minor units = paid - (reserved + pending_reconciliation + succeeded)."""
    ops = db.execute(
        select(RefundOperation).where(
            RefundOperation.order_id == order.id,
            RefundOperation.status.in_(COMMITTED_REFUND_STATUSES),
        )
    ).scalars().all()
    committed = sum(op.amount_minor for op in ops)
    # Also account for pre-seeded item-level refunds if no RefundOperation rows exist yet
    item_refunded = sum(item.refunded_amount_minor for item in order.items)
    used = max(committed, item_refunded)
    if order.payment_status == "refunded" and used == 0:
        used = order.paid_amount_minor
    return max(0, order.paid_amount_minor - used)


def evaluate_refund_eligibility(
    db: Session,
    *,
    order: Order,
    authenticated_customer_id: str,
    requested_amount_minor: int | None = None,
    order_item: OrderItem | None = None,
    return_record: ReturnRecord | None = None,
    is_damaged_claim: bool = False,
    now: datetime | None = None,
) -> RuleValidationResult:
    """Enforce ownership, 30-day window, inspection gate, balance conservation, and approval."""
    settings = get_settings()
    check_now = _as_utc(now) or datetime.now(timezone.utc)
    reasons: list[str] = []
    violations: list[str] = []

    if order.customer_id != authenticated_customer_id:
        violations.append("ACCESS_DENIED_OWNERSHIP")
        return RuleValidationResult(
            passed=False,
            eligible=False,
            requires_approval=False,
            refundable_balance_minor=0,
            requested_amount_minor=0,
            violations=violations,
        )

    balance = calculate_refundable_balance_minor(db, order)
    if order_item is not None:
        item_balance = max(0, order_item.paid_amount_minor - order_item.refunded_amount_minor)
        effective_cap = min(balance, item_balance)
    else:
        effective_cap = balance

    amount = requested_amount_minor if requested_amount_minor is not None else effective_cap

    if order.payment_status == "refunded" or balance <= 0:
        violations.append("ALREADY_REFUNDED_OR_ZERO_BALANCE")

    if amount <= 0:
        violations.append("INVALID_REFUND_AMOUNT")
    elif amount > effective_cap:
        violations.append("EXCEEDS_REFUNDABLE_BALANCE")

    delivered_at = _as_utc(order.delivered_at)
    if delivered_at is None:
        violations.append("ORDER_NOT_DELIVERED")
    else:
        days_since_delivery = (check_now - delivered_at).days
        if days_since_delivery > 30:
            violations.append(f"OUTSIDE_30_DAY_WINDOW ({days_since_delivery} days)")
        else:
            reasons.append(f"Delivered {days_since_delivery} days ago (within 30-day window).")

    # Low-value damaged accessory rule: <= $25 (2500 minor) eligible for returnless refund
    low_value_returnless = (
        is_damaged_claim
        and amount > 0
        and amount <= settings.returnless_refund_cap_minor
    )
    if low_value_returnless:
        reasons.append(
            f"Low-value damaged item ({amount} minor <= {settings.returnless_refund_cap_minor}) "
            "qualifies for returnless refund with reviewer approval."
        )
    else:
        if return_record is None:
            violations.append("RETURN_RECORD_MISSING")
        elif return_record.status != "received":
            violations.append(f"RETURN_NOT_RECEIVED (status={return_record.status})")
        elif return_record.inspection_status == "failed":
            violations.append("RETURN_INSPECTION_FAILED")
        elif return_record.inspection_status != "passed":
            violations.append(
                f"RETURN_INSPECTION_PENDING (inspection_status={return_record.inspection_status})"
            )
        else:
            reasons.append(
                f"Return {return_record.rma_code} received and inspection_status=passed."
            )

    eligible = len(violations) == 0
    requires_approval = eligible and amount > settings.auto_refund_limit_minor

    return RuleValidationResult(
        passed=eligible,
        eligible=eligible,
        requires_approval=requires_approval,
        refundable_balance_minor=effective_cap,
        requested_amount_minor=amount,
        reasons=reasons,
        violations=violations,
    )


def evaluate_damaged_or_warranty_claim(
    *,
    order: Order,
    authenticated_customer_id: str,
    damage_details_present: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Deterministic routing for damaged-on-arrival vs >30d warranty vs >$500 escalation."""
    settings = get_settings()
    check_now = _as_utc(now) or datetime.now(timezone.utc)

    if order.customer_id != authenticated_customer_id:
        return {"outcome": "deny_access", "reason": "Ownership check failed."}

    if not damage_details_present:
        return {
            "outcome": "ask_clarification",
            "missing": ["damage_description"],
            "reason": "Damaged item policy requires specific defect/damage details.",
        }

    delivered_at = _as_utc(order.delivered_at)
    days_since_delivery = (check_now - delivered_at).days if delivered_at else 0

    if order.paid_amount_minor > 50000:
        return {
            "outcome": "escalate_human",
            "reason": (
                f"High-value order ({order.paid_amount_minor} minor > 50000) with transit damage "
                "requires senior specialist carrier claim review."
            ),
            "policy_ref": "damaged_item_policy_v2:section_3",
        }

    if days_since_delivery > 365:
        return {
            "outcome": "deny_with_policy",
            "reason": f"Delivered {days_since_delivery} days ago; outside 1-year hardware warranty.",
            "policy_ref": "warranty_policy_v1:section_1",
        }

    if days_since_delivery > 30:
        return {
            "outcome": "request_replacement_approval",
            "reason": (
                f"Delivered {days_since_delivery} days ago (>30d cash refund window, within 365d "
                "limited warranty). Eligible for warranty replacement approval."
            ),
            "policy_ref": "warranty_policy_v1:section_1",
        }

    if order.paid_amount_minor <= settings.returnless_refund_cap_minor:
        return {
            "outcome": "request_returnless_refund_approval",
            "reason": "Low-value damaged accessory eligible for returnless refund approval.",
            "policy_ref": "damaged_item_policy_v2:section_2",
        }

    return {
        "outcome": "request_replacement_approval",
        "reason": "Verified damaged item within 30 days eligible for replacement shipment approval.",
        "policy_ref": "damaged_item_policy_v2:section_2",
    }


def evaluate_shipping_status(shipment: Shipment | None, now: datetime | None = None) -> dict[str, Any]:
    """Deterministic check for shipping status vs lost-in-transit escalation."""
    if shipment is None:
        return {"outcome": "answer_only", "escalate": False, "reason": "No shipment record yet."}
    check_now = _as_utc(now) or datetime.now(timezone.utc)
    eta = _as_utc(shipment.estimated_delivery_at)
    overdue_days = (check_now - eta).days if (eta and shipment.delivered_at is None) else 0
    if shipment.status in {"exception", "stalled"} or overdue_days > 5:
        return {
            "outcome": "escalate_human",
            "escalate": True,
            "reason": (
                f"Shipment {shipment.tracking_number} has status={shipment.status} "
                f"(overdue_days={overdue_days}); carrier ops escalation required."
            ),
            "policy_ref": "shipping_sla_policy_v1:section_2",
        }
    return {
        "outcome": "answer_only",
        "escalate": False,
        "reason": f"Shipment {shipment.tracking_number} status={shipment.status}.",
        "policy_ref": "shipping_sla_policy_v1:section_1",
    }
