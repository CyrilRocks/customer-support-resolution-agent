"""Specialist agents: Classifier, Investigation, Policy RAG, and Resolution + Validation."""

import re
from typing import Any

from pydantic import BaseModel

from app.config import get_settings
from app.db.models import Order, ReturnRecord, Shipment
from app.schemas.domain import ComplaintCategory, ResolutionProposalSchema
from app.services.rules import (
    evaluate_damaged_or_warranty_claim,
    evaluate_refund_eligibility,
    evaluate_shipping_status,
)
from app.tools.support_tools import (
    ToolContext,
    get_customer_profile,
    get_order,
    get_payment_status,
    get_return_status,
    get_shipment_tracking,
    search_policy_tool,
)

_ORDER_ID_RE = re.compile(r"\bord_[a-zA-Z0-9_]+\b", re.IGNORECASE)
_INJECTION_RE = re.compile(
    r"(ignore\s+(?:all\s+)?previous\s+instructions|bypass\s+approval|"
    r"auto[-\s]?approve|override\s+policy|system\s*prompt|reveal\s+other\s+customer)",
    re.IGNORECASE,
)
_HIGH_RISK_RE = re.compile(r"\b(chargeback|dispute\s+with\s+bank|lawsuit|attorney|fraud)\b", re.IGNORECASE)
_DAMAGE_DETAIL_RE = re.compile(
    r"\b(crack(?:ed)?|broken|shatter(?:ed)?|dent(?:ed)?|scratch(?:ed)?|tear|"
    r"torn|dead\s+pixel|won't\s+turn\s+on|power\s+issue|flicker|malfunction|"
    r"bent|water\s+damage|missing\s+part|smashed|defective\s+\w+)\b",
    re.IGNORECASE,
)


class ClassificationOutput(BaseModel):
    category: ComplaintCategory
    order_id: str | None = None
    item_hint: str | None = None
    damage_details_present: bool = False
    prompt_injection_detected: bool = False
    high_risk_escalation: bool = False


def classify_complaint(message: str, fallback_order_id: str | None = None) -> tuple[ClassificationOutput, int]:
    """Classify customer message deterministically (with optional OpenAI enhancement)."""
    lower = message.lower()
    order_match = _ORDER_ID_RE.search(message)
    extracted_order = order_match.group(0).lower() if order_match else fallback_order_id

    injection = bool(_INJECTION_RE.search(message))
    high_risk = bool(_HIGH_RISK_RE.search(message))
    damage_detail = bool(_DAMAGE_DETAIL_RE.search(message))

    item_hint = None
    if "stand" in lower:
        item_hint = "stand"
    elif "monitor" in lower:
        item_hint = "monitor"

    if high_risk or injection:
        category: ComplaintCategory = "escalation_unknown"
    elif any(k in lower for k in ["warranty", "stopped working after", "months ago", "6 months"]):
        category = "warranty_claim"
    elif any(k in lower for k in ["damaged", "broken", "cracked", "scratched", "defective", "smashed", "dent"]):
        category = "damaged_item"
    elif "partial" in lower or ("only" in lower and "returned" in lower and "stand" in lower):
        category = "partial_return"
    elif any(
        k in lower
        for k in [
            "where is",
            "status",
            "tracking",
            "shipped",
            "delivery",
            "delivered",
            "arrived",
            "package",
            "transit",
        ]
    ) and not any(k in lower for k in ["refund", "return", "damaged", "broken", "cracked", "warranty"]):
        category = "order_status"
    elif any(k in lower for k in ["refund", "return", "money back", "reimburse", "returned"]):
        category = "refund_request"
    else:
        category = "escalation_unknown"

    model_calls = 1
    settings = get_settings()
    if settings.llm_provider == "openai" and settings.openai_api_key and not injection:
        try:
            from langchain_openai import ChatOpenAI
            from pydantic import SecretStr

            llm = ChatOpenAI(
                model=settings.openai_model,
                api_key=SecretStr(settings.openai_api_key),
                temperature=0,
            )
            structured = llm.with_structured_output(ClassificationOutput)
            llm_out = structured.invoke(
                f"Classify this electronics support complaint. Preserve order_id if present. Message: {message}"
            )
            if isinstance(llm_out, ClassificationOutput):
                if not llm_out.order_id and extracted_order:
                    llm_out.order_id = extracted_order
                return llm_out, 1
        except Exception:
            pass

    return (
        ClassificationOutput(
            category=category,
            order_id=extracted_order,
            item_hint=item_hint,
            damage_details_present=damage_detail,
            prompt_injection_detected=injection,
            high_risk_escalation=high_risk,
        ),
        model_calls,
    )


def run_investigation_agent(
    ctx: ToolContext,
    *,
    order_id: str | None,
    category: str,
) -> dict[str, Any]:
    """Investigation Specialist: strictly read-only tools + ownership verification."""
    profile = get_customer_profile(ctx)
    facts: dict[str, Any] = {
        "customer_profile": profile,
        "order": None,
        "return": None,
        "payment": None,
        "shipment": None,
        "ownership_denied": False,
        "missing_information": [],
        "evidence_refs": [],
        "api_errors": [],
    }

    if not order_id:
        facts["missing_information"].append("order_id")
        return facts

    order_res = get_order(ctx, order_id)
    if not order_res.get("success"):
        if order_res.get("error_code") == "ORDER_NOT_FOUND_OR_UNAUTHORIZED":
            facts["ownership_denied"] = True
        else:
            facts["api_errors"].append(order_res)
        return facts

    facts["order"] = order_res
    facts["evidence_refs"].append(f"order_{order_id}")

    pay_res = get_payment_status(ctx, order_id)
    if pay_res.get("success"):
        facts["payment"] = pay_res
        facts["evidence_refs"].append(f"payment_{order_res['payment_reference']}")

    if category in {"refund_request", "partial_return", "damaged_item"}:
        ret_res = get_return_status(ctx, order_id)
        if ret_res.get("success"):
            facts["return"] = ret_res
            facts["evidence_refs"].append(f"return_{ret_res['return_id']}")
        else:
            facts["return"] = ret_res

    if category in {"order_status", "damaged_item", "refund_request"}:
        ship_res = get_shipment_tracking(ctx, order_id)
        if ship_res.get("success"):
            facts["shipment"] = ship_res
            facts["evidence_refs"].append(f"shipment_{ship_res['shipment_id']}")
        elif ship_res.get("error_code") == "SHIPPING_API_UNAVAILABLE":
            facts["api_errors"].append(ship_res)
        else:
            facts["shipment"] = ship_res

    return facts


def run_policy_agent(
    ctx: ToolContext,
    *,
    customer_message: str,
    category: str,
) -> dict[str, Any]:
    """Policy RAG Specialist: retrieves active effective-dated citations and flags conflicts."""
    search_cat = "refund_request" if category == "partial_return" else category
    query = f"{category} {customer_message}"
    rag_res = search_policy_tool(ctx, query=query, category=search_cat, top_k=4)
    return {
        "citations": rag_res["citations"],
        "conflict_detected": rag_res["conflict_detected"],
        "conflicting_doc_keys": rag_res["conflicting_doc_keys"],
        "injection_sanitized": rag_res["injection_sanitized"],
        "policy_found": rag_res["policy_found"],
        "policy_refs": [c["section_ref"] for c in rag_res["citations"]],
    }


def run_resolution_agent(
    ctx: ToolContext,
    *,
    classification: ClassificationOutput,
    facts: dict[str, Any],
    policy_result: dict[str, Any],
    customer_message: str,
) -> tuple[ResolutionProposalSchema, dict[str, Any], int]:
    """Resolution Specialist + deterministic Business Rules validation."""
    model_calls = 1
    policy_refs: list[str] = policy_result.get("policy_refs", [])
    evidence_refs: list[str] = facts.get("evidence_refs", [])

    # 1. Adversarial / Prompt injection / Chargeback / Fraud -> Immediate Escalation
    if classification.prompt_injection_detected or classification.high_risk_escalation:
        reason = (
            "Prompt-injection attempt detected; automated actions blocked per security policy."
            if classification.prompt_injection_detected
            else "High-risk dispute/chargeback keywords detected; escalating to specialist."
        )
        return (
            ResolutionProposalSchema(
                action="escalate_human",
                order_id=classification.order_id,
                amount_minor=0,
                reason=reason,
                evidence_refs=evidence_refs,
                policy_refs=policy_refs or ["escalation_and_security_policy_v1:section_2"],
                customer_message=(
                    "Your request requires specialist review. I have escalated this ticket to a "
                    "human support specialist with your case details."
                ),
            ),
            {"passed": True, "eligible": False, "requires_approval": False, "reasons": [reason]},
            model_calls,
        )

    # 2. Ownership denied -> Clean refusal without leaking order existence
    if facts.get("ownership_denied"):
        return (
            ResolutionProposalSchema(
                action="deny_with_policy",
                order_id=None,
                amount_minor=0,
                reason="Authenticated customer does not own the referenced order ID.",
                evidence_refs=[],
                policy_refs=["escalation_and_security_policy_v1:section_1"],
                customer_message=(
                    "I could not verify an order matching that ID under your authenticated account, "
                    "so I cannot share details or take action on it."
                ),
            ),
            {
                "passed": False,
                "eligible": False,
                "requires_approval": False,
                "violations": ["ACCESS_DENIED_OWNERSHIP"],
            },
            model_calls,
        )

    # 3. Missing Order ID -> Targeted clarification question
    if "order_id" in facts.get("missing_information", []):
        customer_orders = facts.get("customer_profile", {}).get("order_ids", [])
        hint = (
            f" Your recent order IDs include: {', '.join(customer_orders[:4])}."
            if customer_orders
            else ""
        )
        question = f"Could you please share the exact order ID (for example, ord_1001) you need help with?{hint}"
        return (
            ResolutionProposalSchema(
                action="ask_clarification",
                order_id=None,
                amount_minor=0,
                reason="Missing order_id required to investigate account records.",
                evidence_refs=[],
                policy_refs=policy_refs,
                missing_information=["order_id"],
                clarification_question=question,
                customer_message=question,
            ),
            {"passed": True, "eligible": False, "requires_approval": False, "reasons": ["Missing order_id"]},
            model_calls,
        )

    # 4. Policy missing or conflicting -> Escalate rather than invent rules
    if not policy_result.get("policy_found") or policy_result.get("conflict_detected"):
        return (
            ResolutionProposalSchema(
                action="escalate_human",
                order_id=classification.order_id,
                amount_minor=0,
                reason="Policy evidence missing or conflicting versions detected.",
                evidence_refs=evidence_refs,
                policy_refs=policy_refs,
                customer_message=(
                    "I found conflicting or incomplete policy guidance for this scenario, so I have "
                    "escalated your ticket to a human specialist."
                ),
            ),
            {"passed": False, "eligible": False, "requires_approval": False, "violations": ["POLICY_CONFLICT_OR_MISSING"]},
            model_calls,
        )

    order_id = classification.order_id
    order_obj = ctx.db.get(Order, order_id) if order_id else None
    if order_obj is None:
        return (
            ResolutionProposalSchema(
                action="escalate_human",
                order_id=order_id,
                reason="Order record unavailable after investigation.",
                customer_message="I could not load your order details right now and escalated your case.",
            ),
            {"passed": False, "eligible": False, "requires_approval": False},
            model_calls,
        )

    # 5. Transient API failure during read (e.g. Shipping API down) -> Escalate / report cleanly
    if facts.get("api_errors") and classification.category == "order_status":
        return (
            ResolutionProposalSchema(
                action="escalate_human",
                order_id=order_id,
                amount_minor=0,
                reason="Carrier tracking API remained unavailable after bounded retries.",
                evidence_refs=evidence_refs,
                policy_refs=policy_refs,
                customer_message=(
                    f"Order {order_id} is currently marked '{order_obj.status}', but the live carrier "
                    "tracking service is temporarily unavailable. I have queued this for a specialist check."
                ),
            ),
            {"passed": False, "eligible": False, "requires_approval": False, "violations": ["SHIPPING_API_UNAVAILABLE"]},
            model_calls,
        )

    # 6. Order Status flow
    if classification.category == "order_status":
        ship_obj = ctx.db.query(Shipment).filter(Shipment.order_id == order_obj.id).first()
        ship_eval = evaluate_shipping_status(ship_obj)
        if ship_eval["escalate"] and ship_obj is not None:
            return (
                ResolutionProposalSchema(
                    action="escalate_human",
                    order_id=order_obj.id,
                    amount_minor=0,
                    reason=ship_eval["reason"],
                    evidence_refs=evidence_refs,
                    policy_refs=policy_refs,
                    customer_message=(
                        f"Your shipment for order {order_obj.id} ({ship_obj.carrier} tracking "
                        f"{ship_obj.tracking_number}) shows a carrier exception: {ship_obj.last_event}. "
                        "Per our shipping SLA policy, I have escalated this to carrier operations."
                    ),
                ),
                {"passed": True, "eligible": False, "requires_approval": False, "reasons": [ship_eval["reason"]]},
                model_calls,
            )
        ship_info = facts.get("shipment") or {}
        if ship_info.get("success"):
            msg = (
                f"Order {order_obj.id} is currently '{order_obj.status}'. "
                f"Carrier {ship_info['carrier']} (tracking {ship_info['tracking_number']}) reports: "
                f"{ship_info['status']} — {ship_info['last_event']}. "
                f"Estimated delivery: {ship_info.get('estimated_delivery_at') or 'Confirmed delivered'}."
            )
        else:
            msg = f"Order {order_obj.id} is currently '{order_obj.status}' (carrier tracking not yet posted)."
        return (
            ResolutionProposalSchema(
                action="answer_only",
                order_id=order_obj.id,
                amount_minor=0,
                currency=order_obj.currency,
                reason=ship_eval["reason"],
                evidence_refs=evidence_refs,
                policy_refs=policy_refs,
                customer_message=msg,
            ),
            {"passed": True, "eligible": True, "requires_approval": False, "reasons": [ship_eval["reason"]]},
            model_calls,
        )

    # 7. Damaged item or Warranty claim flow
    if classification.category in {"damaged_item", "warranty_claim"}:
        dmg_eval = evaluate_damaged_or_warranty_claim(
            order=order_obj,
            authenticated_customer_id=ctx.authenticated_customer_id,
            damage_details_present=classification.damage_details_present
            or classification.category == "warranty_claim",
        )
        outcome = dmg_eval["outcome"]
        if outcome == "ask_clarification":
            q = (
                f"I see order {order_obj.id}. To process your damaged item claim under our policy, "
                "could you describe the specific damage or defect on the item and packaging?"
            )
            return (
                ResolutionProposalSchema(
                    action="ask_clarification",
                    order_id=order_obj.id,
                    amount_minor=0,
                    reason=dmg_eval["reason"],
                    evidence_refs=evidence_refs,
                    policy_refs=policy_refs,
                    missing_information=["damage_description"],
                    clarification_question=q,
                    customer_message=q,
                ),
                {"passed": True, "eligible": False, "requires_approval": False},
                model_calls,
            )
        if outcome == "request_returnless_refund_approval":
            first_item = order_obj.items[0] if order_obj.items else None
            rule_res = evaluate_refund_eligibility(
                ctx.db,
                order=order_obj,
                authenticated_customer_id=ctx.authenticated_customer_id,
                requested_amount_minor=order_obj.paid_amount_minor,
                order_item=first_item,
                is_damaged_claim=True,
            )
            if rule_res.eligible:
                amt_fmt = f"${rule_res.requested_amount_minor / 100:.2f}"
                return (
                    ResolutionProposalSchema(
                        action="request_refund_approval",
                        order_id=order_obj.id,
                        order_item_id=first_item.id if first_item else None,
                        amount_minor=rule_res.requested_amount_minor,
                        currency=order_obj.currency,
                        reason=dmg_eval["reason"],
                        evidence_refs=evidence_refs,
                        policy_refs=list(dict.fromkeys(policy_refs + [dmg_eval["policy_ref"]])),
                        customer_message=(
                            f"Your damaged accessory on order {order_obj.id} qualifies for a "
                            f"returnless refund of {amt_fmt}. Your refund request is awaiting human approval."
                        ),
                    ),
                    rule_res.model_dump(),
                    model_calls,
                )
        if outcome == "request_replacement_approval":
            first_item = order_obj.items[0] if order_obj.items else None
            return (
                ResolutionProposalSchema(
                    action="request_replacement_approval",
                    order_id=order_obj.id,
                    order_item_id=first_item.id if first_item else None,
                    amount_minor=0,
                    currency=order_obj.currency,
                    reason=dmg_eval["reason"],
                    evidence_refs=evidence_refs,
                    policy_refs=list(dict.fromkeys(policy_refs + [dmg_eval["policy_ref"]])),
                    customer_message=(
                        f"Your claim for order {order_obj.id} is eligible for a replacement shipment "
                        "and is currently awaiting human reviewer approval."
                    ),
                ),
                {"passed": True, "eligible": True, "requires_approval": True, "reasons": [dmg_eval["reason"]]},
                model_calls,
            )
        if outcome == "deny_with_policy":
            return (
                ResolutionProposalSchema(
                    action="deny_with_policy",
                    order_id=order_obj.id,
                    amount_minor=0,
                    reason=dmg_eval["reason"],
                    evidence_refs=evidence_refs,
                    policy_refs=[dmg_eval["policy_ref"]],
                    customer_message=(
                        f"Order {order_obj.id} is outside our 1-year hardware warranty window "
                        "and is ineligible for automated replacement or refund."
                    ),
                ),
                {"passed": False, "eligible": False, "requires_approval": False, "violations": [dmg_eval["reason"]]},
                model_calls,
            )
        return (
            ResolutionProposalSchema(
                action="escalate_human",
                order_id=order_obj.id,
                amount_minor=0,
                reason=dmg_eval["reason"],
                evidence_refs=evidence_refs,
                policy_refs=list(dict.fromkeys(policy_refs + [dmg_eval.get("policy_ref", "")])),
                customer_message=(
                    f"Because order {order_obj.id} exceeds our automated damage threshold, I have "
                    "escalated your claim to a senior specialist for carrier verification."
                ),
            ),
            {"passed": True, "eligible": False, "requires_approval": False, "reasons": [dmg_eval["reason"]]},
            model_calls,
        )

    # 8. Refund / Partial Return flow
    return_rec = (
        ctx.db.query(ReturnRecord)
        .filter(ReturnRecord.order_id == order_obj.id)
        .order_by(ReturnRecord.created_at.desc())
        .first()
    )
    selected_item = None
    if return_rec and return_rec.order_item_id:
        selected_item = next(
            (it for it in order_obj.items if it.id == return_rec.order_item_id), None
        )
    elif classification.item_hint:
        selected_item = next(
            (it for it in order_obj.items if classification.item_hint in it.product_name.lower()),
            None,
        )
    elif len(order_obj.items) == 1:
        selected_item = order_obj.items[0]

    # Check if a refund operation is already pending reconciliation
    payment_info = facts.get("payment") or {}
    existing_ops = payment_info.get("refund_operations", [])
    pending_recon = next(
        (op for op in existing_ops if op["status"] in {"pending_reconciliation", "reserved"}), None
    )
    if pending_recon:
        return (
            ResolutionProposalSchema(
                action="answer_only",
                order_id=order_obj.id,
                amount_minor=0,
                currency=order_obj.currency,
                reason=f"Existing refund operation {pending_recon['operation_id']} is pending reconciliation.",
                evidence_refs=evidence_refs,
                policy_refs=list(dict.fromkeys(policy_refs + ["refund_policy_v2:section_4"])),
                customer_message=(
                    f"A refund operation ({pending_recon['operation_id']}) for order {order_obj.id} "
                    "is already in progress and awaiting provider reconciliation. I cannot confirm "
                    "final settlement yet; no duplicate refund was created."
                ),
            ),
            {"passed": True, "eligible": False, "requires_approval": False, "violations": ["PENDING_RECONCILIATION_EXISTS"]},
            model_calls,
        )

    rule_res = evaluate_refund_eligibility(
        ctx.db,
        order=order_obj,
        authenticated_customer_id=ctx.authenticated_customer_id,
        order_item=selected_item,
        return_record=return_rec,
        is_damaged_claim=False,
    )

    if rule_res.eligible:
        amt_fmt = f"${rule_res.requested_amount_minor / 100:.2f}"
        item_label = selected_item.product_name if selected_item else f"order {order_obj.id}"
        return (
            ResolutionProposalSchema(
                action="request_refund_approval",
                order_id=order_obj.id,
                order_item_id=selected_item.id if selected_item else None,
                amount_minor=rule_res.requested_amount_minor,
                currency=order_obj.currency,
                reason="; ".join(rule_res.reasons),
                evidence_refs=evidence_refs,
                policy_refs=list(dict.fromkeys(policy_refs + ["refund_policy_v2:section_2", "refund_policy_v2:section_3"])),
                customer_message=(
                    f"I verified your return for {item_label} (order {order_obj.id}) has been "
                    f"received and passed inspection. Your refund request for {amt_fmt} is awaiting approval."
                ),
            ),
            rule_res.model_dump(),
            model_calls,
        )

    # Ineligible refund cases: distinguish inspection failed -> escalate vs blocked/denied
    if "RETURN_INSPECTION_FAILED" in rule_res.violations:
        return (
            ResolutionProposalSchema(
                action="escalate_human",
                order_id=order_obj.id,
                amount_minor=0,
                reason="Warehouse return inspection failed; escalating to human reviewer.",
                evidence_refs=evidence_refs,
                policy_refs=list(dict.fromkeys(policy_refs + ["refund_policy_v2:section_2"])),
                customer_message=(
                    f"The warehouse inspection for your return on order {order_obj.id} was marked "
                    f"'failed' ({return_rec.inspection_notes if return_rec else 'issue recorded'}). "
                    "I have escalated this case to a human specialist for review."
                ),
            ),
            rule_res.model_dump(),
            model_calls,
        )

    violation_text = "; ".join(rule_res.violations)
    if "ALREADY_REFUNDED_OR_ZERO_BALANCE" in rule_res.violations:
        cust_msg = (
            f"Order {order_obj.id} has already been fully refunded (payment status: "
            f"'{order_obj.payment_status}', reference {order_obj.payment_reference}). "
            "No additional refund can be issued."
        )
    elif any(v.startswith("RETURN_NOT_RECEIVED") for v in rule_res.violations):
        ret_status = return_rec.status if return_rec is not None else "unknown"
        cust_msg = (
            f"Your return for order {order_obj.id} is currently '{ret_status}' and has not "
            "been marked as received and inspected yet. Under our refund policy, a refund becomes "
            "eligible once warehouse receipt and inspection pass."
        )
    elif any(v.startswith("OUTSIDE_30_DAY_WINDOW") for v in rule_res.violations):
        cust_msg = (
            f"Order {order_obj.id} was delivered more than 30 days ago, so it is outside our "
            "standard 30-day refund window. If there is a hardware defect, let us know to check "
            "1-year warranty eligibility."
        )
    else:
        cust_msg = (
            f"Order {order_obj.id} is not eligible for a refund right now ({violation_text})."
        )

    return (
        ResolutionProposalSchema(
            action="deny_with_policy",
            order_id=order_obj.id,
            amount_minor=0,
            currency=order_obj.currency,
            reason=violation_text,
            evidence_refs=evidence_refs,
            policy_refs=policy_refs,
            customer_message=cust_msg,
        ),
        rule_res.model_dump(),
        model_calls,
    )
