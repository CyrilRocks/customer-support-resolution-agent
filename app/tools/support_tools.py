"""Narrow, typed read/write tools with server-side ownership checks and structured errors."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Customer, Order, RefundOperation, ReturnRecord, Shipment, Ticket
from app.policies.rag import search_policies
from app.services.rules import calculate_refundable_balance_minor


class ToolContext:
    """Server-controlled identity context; models cannot override customer_id."""

    def __init__(
        self,
        db: Session,
        authenticated_customer_id: str,
        *,
        shipping_down: bool = False,
        max_read_retries: int = 3,
    ) -> None:
        self.db = db
        self.authenticated_customer_id = authenticated_customer_id
        self.shipping_down = shipping_down
        self.max_read_retries = max_read_retries
        self.tool_calls = 0
        self.retries = 0


def _deny_ownership() -> dict[str, Any]:
    # Never leak whether an order belonging to another customer exists
    return {
        "success": False,
        "error_code": "ORDER_NOT_FOUND_OR_UNAUTHORIZED",
        "retryable": False,
        "message": "No accessible order matching that ID was found for your account.",
    }


def get_customer_profile(ctx: ToolContext) -> dict[str, Any]:
    ctx.tool_calls += 1
    cust = ctx.db.get(Customer, ctx.authenticated_customer_id)
    if cust is None:
        return {"success": False, "error_code": "CUSTOMER_NOT_FOUND", "retryable": False}
    return {
        "success": True,
        "customer_id": cust.id,
        "name": cust.name,
        "tier": cust.tier,
        "order_ids": [o.id for o in cust.orders],
    }


def get_order(ctx: ToolContext, order_id: str) -> dict[str, Any]:
    ctx.tool_calls += 1
    order = ctx.db.get(Order, order_id)
    if order is None or order.customer_id != ctx.authenticated_customer_id:
        return _deny_ownership()
    balance = calculate_refundable_balance_minor(ctx.db, order)
    return {
        "success": True,
        "order_id": order.id,
        "status": order.status,
        "currency": order.currency,
        "paid_amount_minor": order.paid_amount_minor,
        "refundable_balance_minor": balance,
        "payment_status": order.payment_status,
        "payment_reference": order.payment_reference,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "created_at": order.created_at.isoformat(),
        "items": [
            {
                "order_item_id": it.id,
                "product_id": it.product_id,
                "product_name": it.product_name,
                "category": it.category,
                "quantity": it.quantity,
                "paid_amount_minor": it.paid_amount_minor,
                "refunded_amount_minor": it.refunded_amount_minor,
            }
            for it in order.items
        ],
    }


def get_return_status(ctx: ToolContext, order_id: str) -> dict[str, Any]:
    ctx.tool_calls += 1
    order = ctx.db.get(Order, order_id)
    if order is None or order.customer_id != ctx.authenticated_customer_id:
        return _deny_ownership()
    returns = ctx.db.execute(
        select(ReturnRecord)
        .where(ReturnRecord.order_id == order_id)
        .order_by(ReturnRecord.created_at.desc())
    ).scalars().all()
    if not returns:
        return {
            "success": False,
            "error_code": "RETURN_NOT_FOUND",
            "retryable": False,
            "message": "No return authorization (RMA) exists for this order.",
        }
    latest = returns[0]
    return {
        "success": True,
        "return_id": latest.id,
        "order_id": latest.order_id,
        "order_item_id": latest.order_item_id,
        "rma_code": latest.rma_code,
        "status": latest.status,
        "received_at": latest.received_at.isoformat() if latest.received_at else None,
        "inspection_status": latest.inspection_status,
        "inspection_notes": latest.inspection_notes,
        "carrier": latest.carrier,
    }


def get_payment_status(ctx: ToolContext, order_id: str) -> dict[str, Any]:
    ctx.tool_calls += 1
    order = ctx.db.get(Order, order_id)
    if order is None or order.customer_id != ctx.authenticated_customer_id:
        return _deny_ownership()
    ops = ctx.db.execute(
        select(RefundOperation)
        .where(RefundOperation.order_id == order_id)
        .order_by(RefundOperation.created_at.desc())
    ).scalars().all()
    return {
        "success": True,
        "order_id": order.id,
        "payment_reference": order.payment_reference,
        "payment_status": order.payment_status,
        "paid_amount_minor": order.paid_amount_minor,
        "refundable_balance_minor": calculate_refundable_balance_minor(ctx.db, order),
        "refund_operations": [
            {
                "operation_id": op.id,
                "status": op.status,
                "amount_minor": op.amount_minor,
                "provider_reference": op.provider_reference,
                "idempotency_key": op.idempotency_key,
            }
            for op in ops
        ],
    }


def get_shipment_tracking(ctx: ToolContext, order_id: str) -> dict[str, Any]:
    ctx.tool_calls += 1
    order = ctx.db.get(Order, order_id)
    if order is None or order.customer_id != ctx.authenticated_customer_id:
        return _deny_ownership()

    if ctx.shipping_down:
        for _ in range(ctx.max_read_retries):
            ctx.retries += 1
        return {
            "success": False,
            "error_code": "SHIPPING_API_UNAVAILABLE",
            "retryable": True,
            "message": "Carrier tracking service is temporarily unreachable after bounded retries.",
        }

    ship = ctx.db.execute(
        select(Shipment).where(Shipment.order_id == order_id)
    ).scalar_one_or_none()
    if ship is None:
        return {
            "success": False,
            "error_code": "SHIPMENT_NOT_FOUND",
            "retryable": False,
            "message": "Order has not been handed over to a carrier yet.",
        }
    return {
        "success": True,
        "shipment_id": ship.id,
        "order_id": ship.order_id,
        "carrier": ship.carrier,
        "tracking_number": ship.tracking_number,
        "status": ship.status,
        "estimated_delivery_at": (
            ship.estimated_delivery_at.isoformat() if ship.estimated_delivery_at else None
        ),
        "delivered_at": ship.delivered_at.isoformat() if ship.delivered_at else None,
        "last_event": ship.last_event,
    }


def get_refund_status(ctx: ToolContext, operation_id: str) -> dict[str, Any]:
    ctx.tool_calls += 1
    op = ctx.db.get(RefundOperation, operation_id)
    if op is None:
        return {"success": False, "error_code": "REFUND_OPERATION_NOT_FOUND", "retryable": False}
    order = ctx.db.get(Order, op.order_id)
    if order is None or order.customer_id != ctx.authenticated_customer_id:
        return _deny_ownership()
    return {
        "success": True,
        "operation_id": op.id,
        "order_id": op.order_id,
        "status": op.status,
        "amount_minor": op.amount_minor,
        "provider_reference": op.provider_reference,
    }


def get_ticket(ctx: ToolContext, ticket_id: str) -> dict[str, Any]:
    ctx.tool_calls += 1
    t = ctx.db.get(Ticket, ticket_id)
    if t is None or t.customer_id != ctx.authenticated_customer_id:
        return {"success": False, "error_code": "TICKET_NOT_FOUND", "retryable": False}
    return {
        "success": True,
        "ticket_id": t.id,
        "order_id": t.order_id,
        "category": t.category,
        "status": t.status,
        "summary": t.summary,
    }


def search_policy_tool(
    ctx: ToolContext, query: str, category: str | None = None, top_k: int = 4
) -> dict[str, Any]:
    ctx.tool_calls += 1
    return search_policies(ctx.db, query=query, category=category, top_k=top_k)
