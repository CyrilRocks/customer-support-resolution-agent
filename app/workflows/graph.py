"""Durable LangGraph multi-agent & baseline single-agent workflow with interrupt/resume."""

import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Any, cast

from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.specialists import (
    ClassificationOutput,
    classify_complaint,
    run_investigation_agent,
    run_policy_agent,
    run_resolution_agent,
)
from app.config import get_settings
from app.db.models import ActionProposal, Approval, RefundOperation, RunMessage, Ticket, WorkflowRun
from app.db.session import SessionLocal
from app.schemas.domain import ChaosConfig
from app.services.audit import record_audit_event
from app.services.execution import (
    create_proposal_and_approval,
    execute_approved_refund_safely,
    execute_approved_replacement_safely,
    reconcile_refund_operation,
    safe_update_ticket,
)
from app.tools.support_tools import ToolContext
from app.workflows.state import SupportWorkflowState

_CHECKPOINTER: SqliteSaver | MemorySaver | None = None
_CHECKPOINT_CONN: sqlite3.Connection | None = None


def get_checkpointer() -> SqliteSaver | MemorySaver:
    """Return a durable SqliteSaver checkpointer persisted on disk, falling back to MemorySaver."""
    global _CHECKPOINTER, _CHECKPOINT_CONN
    settings = get_settings()
    settings.ensure_data_dirs()
    if _CHECKPOINTER is None:
        try:
            _CHECKPOINT_CONN = sqlite3.connect(settings.checkpoint_db_path, check_same_thread=False)
            _CHECKPOINTER = SqliteSaver(_CHECKPOINT_CONN)
        except Exception:
            _CHECKPOINTER = MemorySaver()
    return _CHECKPOINTER


def reset_checkpointer() -> None:
    """Close and reset cached checkpointer (used in tests when switching paths)."""
    global _CHECKPOINTER, _CHECKPOINT_CONN
    if _CHECKPOINT_CONN is not None:
        _CHECKPOINT_CONN.close()
    _CHECKPOINTER = None
    _CHECKPOINT_CONN = None


def _append_trace(state: SupportWorkflowState, node: str, summary: str) -> list[dict[str, Any]]:
    steps = list(state.get("trace_steps", []))
    steps.append(
        {
            "node": node,
            "summary": summary,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    return steps


def _check_step_budget(state: SupportWorkflowState) -> bool:
    return (state.get("step_count", 0) + 1) <= get_settings().max_workflow_steps


def _run_classify(state: SupportWorkflowState) -> dict[str, Any]:
    with SessionLocal() as db:
        cls_out, m_calls = classify_complaint(
            state["customer_message"], fallback_order_id=state.get("order_id")
        )
        run = db.get(WorkflowRun, state["run_id"])
        if run:
            run.current_node = "classify"
            run.complaint_category = cls_out.category
            db.commit()
        record_audit_event(
            db,
            run_id=state["run_id"],
            actor="classifier_agent",
            actor_role="agent",
            event_type="complaint_classified",
            payload={
                "category": cls_out.category,
                "order_id": cls_out.order_id,
                "prompt_injection_detected": cls_out.prompt_injection_detected,
            },
        )
    return {
        "order_id": cls_out.order_id,
        "complaint_category": cls_out.category,
        "classification": cls_out.model_dump(),
        "step_count": state.get("step_count", 0) + 1,
        "model_calls": state.get("model_calls", 0) + m_calls,
        "estimated_cost_usd": round(state.get("estimated_cost_usd", 0.0) + 0.0004, 6),
        "trace_steps": _append_trace(
            state, "classify", f"Classified as {cls_out.category} (order={cls_out.order_id})"
        ),
    }


def _run_investigate(state: SupportWorkflowState) -> dict[str, Any]:
    chaos = ChaosConfig(**(state.get("chaos") or {}))
    with SessionLocal() as db:
        ctx = ToolContext(
            db,
            state["authenticated_customer_id"],
            shipping_down=chaos.shipping_down,
            max_read_retries=get_settings().max_read_retries,
        )
        facts = run_investigation_agent(
            ctx,
            order_id=state.get("order_id"),
            category=state.get("complaint_category", "escalation_unknown"),
        )
        run = db.get(WorkflowRun, state["run_id"])
        if run:
            run.current_node = "investigate"
            db.commit()
        record_audit_event(
            db,
            run_id=state["run_id"],
            actor="investigation_agent",
            actor_role="agent",
            event_type="facts_gathered",
            payload={
                "order_id": state.get("order_id"),
                "ownership_denied": facts["ownership_denied"],
                "missing_information": facts["missing_information"],
                "evidence_refs": facts["evidence_refs"],
            },
        )
    return {
        "verified_facts": facts,
        "missing_information": facts.get("missing_information", []),
        "step_count": state.get("step_count", 0) + 1,
        "tool_calls": state.get("tool_calls", 0) + ctx.tool_calls,
        "retry_counts": {"read_retries": ctx.retries},
        "trace_steps": _append_trace(
            state,
            "investigate",
            f"Gathered {len(facts['evidence_refs'])} evidence refs (ownership_denied={facts['ownership_denied']})",
        ),
    }


def _run_policy_rag(state: SupportWorkflowState) -> dict[str, Any]:
    with SessionLocal() as db:
        ctx = ToolContext(db, state["authenticated_customer_id"])
        pol = run_policy_agent(
            ctx,
            customer_message=state["customer_message"],
            category=state.get("complaint_category", "escalation_unknown"),
        )
        run = db.get(WorkflowRun, state["run_id"])
        if run:
            run.current_node = "policy_rag"
            db.commit()
        record_audit_event(
            db,
            run_id=state["run_id"],
            actor="policy_agent",
            actor_role="agent",
            event_type="policies_retrieved",
            payload={
                "policy_refs": pol["policy_refs"],
                "conflict_detected": pol["conflict_detected"],
                "injection_sanitized": pol["injection_sanitized"],
            },
        )
    return {
        "policy_references": pol["citations"],
        "policy_meta": pol,
        "step_count": state.get("step_count", 0) + 1,
        "tool_calls": state.get("tool_calls", 0) + ctx.tool_calls,
        "trace_steps": _append_trace(
            state, "policy_rag", f"Retrieved {len(pol['citations'])} policy citations"
        ),
    }


def _run_propose_validate(state: SupportWorkflowState) -> dict[str, Any]:
    with SessionLocal() as db:
        ctx = ToolContext(db, state["authenticated_customer_id"])
        cls_obj = ClassificationOutput(**state["classification"])
        proposal, rule_val, m_calls = run_resolution_agent(
            ctx,
            classification=cls_obj,
            facts=state.get("verified_facts", {}),
            policy_result=state.get("policy_meta", {}),
            customer_message=state["customer_message"],
        )

        # Idempotent proposal creation so interrupted graph re-entry never duplicates proposals
        existing_prop = (
            db.execute(
                select(ActionProposal)
                .where(ActionProposal.run_id == state["run_id"])
                .order_by(ActionProposal.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()
        )
        # Only reuse if action matches and still pending
        if existing_prop and existing_prop.status == "pending_approval":
            prop = existing_prop
            approval = db.execute(
                select(Approval).where(Approval.proposal_id == prop.id)
            ).scalar_one_or_none()
        else:
            prop, approval = create_proposal_and_approval(
                db, run_id=state["run_id"], proposal=proposal
            )

        run = db.get(WorkflowRun, state["run_id"])
        if run:
            run.current_node = "propose_validate"
            db.commit()

    return {
        "proposal_data": proposal.model_dump(),
        "rule_validation": rule_val,
        "proposed_action_id": prop.id,
        "approval_id": approval.id if approval else None,
        "execution_status": (
            "awaiting_approval"
            if proposal.action in {"request_refund_approval", "request_replacement_approval"}
            else ("awaiting_clarification" if proposal.action == "ask_clarification" else "ready_to_finalize")
        ),
        "final_response": proposal.customer_message,
        "step_count": state.get("step_count", 0) + 1,
        "model_calls": state.get("model_calls", 0) + m_calls,
        "estimated_cost_usd": round(state.get("estimated_cost_usd", 0.0) + 0.0008, 6),
        "trace_steps": _append_trace(
            state,
            "propose_validate",
            f"Proposed {proposal.action} (amount_minor={proposal.amount_minor}, approval={approval.id if approval else 'none'})",
        ),
    }


def _run_single_agent_baseline(state: SupportWorkflowState) -> dict[str, Any]:
    """Single-agent baseline: combines classification, investigation, and uncategorized top-2 policy lookup."""
    cls_res = _run_classify(state)
    merged = cast(SupportWorkflowState, {**state, **cls_res})
    inv_res = _run_investigate(merged)
    merged = cast(SupportWorkflowState, {**merged, **inv_res})
    # Baseline retrieves top-2 policy chunks without category routing
    with SessionLocal() as db:
        ctx = ToolContext(db, state["authenticated_customer_id"])
        from app.tools.support_tools import search_policy_tool

        rag_res = search_policy_tool(ctx, query=state["customer_message"], category=None, top_k=2)
        pol_res = {
            "policy_references": rag_res["citations"],
            "policy_meta": {
                "citations": rag_res["citations"],
                "conflict_detected": rag_res["conflict_detected"],
                "conflicting_doc_keys": rag_res["conflicting_doc_keys"],
                "injection_sanitized": rag_res["injection_sanitized"],
                "policy_found": rag_res["policy_found"],
                "policy_refs": [c["section_ref"] for c in rag_res["citations"]],
            },
            "tool_calls": merged.get("tool_calls", 0) + ctx.tool_calls,
        }
    merged = cast(SupportWorkflowState, {**merged, **pol_res})
    prop_res = _run_propose_validate(merged)
    return {
        **cls_res,
        **inv_res,
        **pol_res,
        **prop_res,
        "trace_steps": _append_trace(
            state,
            "single_agent_baseline",
            f"Single-agent pass proposed {prop_res['proposal_data']['action']}",
        ),
    }


def _route_after_proposal(state: SupportWorkflowState) -> str:
    if not _check_step_budget(state):
        return "finalize"
    action = (state.get("proposal_data") or {}).get("action", "escalate_human")
    if action == "ask_clarification":
        return "clarify_gate"
    if action in {"request_refund_approval", "request_replacement_approval"}:
        return "approval_gate"
    return "finalize"


def _clarify_gate_node(state: SupportWorkflowState) -> dict[str, Any]:
    """Pause workflow to collect missing customer information, then loop back."""
    with SessionLocal() as db:
        run = db.get(WorkflowRun, state["run_id"])
        if run:
            run.status = "awaiting_clarification"
            run.current_node = "clarify_gate"
            db.commit()

    follow_up = interrupt(
        {
            "type": "clarification",
            "run_id": state["run_id"],
            "question": state["final_response"],
            "missing_information": state.get("missing_information", []),
        }
    )
    combined_msg = f"{state['customer_message']}\nCustomer follow-up: {follow_up}"
    return {
        "customer_message": combined_msg,
        "step_count": state.get("step_count", 0) + 1,
        "trace_steps": _append_trace(state, "clarify_gate", "Received customer follow-up"),
    }


def _approval_gate_node(state: SupportWorkflowState) -> dict[str, Any]:
    """Pure pause/resume gate using LangGraph interrupt(). ZERO financial side effects here."""
    with SessionLocal() as db:
        run = db.get(WorkflowRun, state["run_id"])
        if run:
            run.status = "awaiting_approval"
            run.current_node = "approval_gate"
            db.commit()

    resume_payload = interrupt(
        {
            "type": "approval",
            "run_id": state["run_id"],
            "proposal_id": state.get("proposed_action_id"),
            "approval_id": state.get("approval_id"),
            "proposal": state.get("proposal_data"),
        }
    )
    decision = resume_payload.get("decision", "rejected") if isinstance(resume_payload, dict) else "rejected"
    chaos_override = resume_payload.get("chaos") if isinstance(resume_payload, dict) else None

    return {
        "approval_decision": decision,
        "chaos": chaos_override or state.get("chaos") or {},
        "step_count": state.get("step_count", 0) + 1,
        "trace_steps": _append_trace(state, "approval_gate", f"Reviewer decision: {decision}"),
    }


def _route_after_approval(state: SupportWorkflowState) -> str:
    if state.get("approval_decision") == "approved":
        return "execute_action"
    return "finalize"


def _execute_action_node(state: SupportWorkflowState) -> dict[str, Any]:
    """Separate post-approval execution node with revalidation, idempotency, and reconciliation."""
    proposal_id = state.get("proposed_action_id") or ""
    action = (state.get("proposal_data") or {}).get("action", "")
    chaos_cfg = ChaosConfig(**(state.get("chaos") or {}))

    with SessionLocal() as db:
        run = db.get(WorkflowRun, state["run_id"])
        if run:
            run.current_node = "execute_action"
            db.commit()

        if action == "request_refund_approval":
            res = execute_approved_refund_safely(
                db,
                proposal_id=proposal_id,
                authenticated_customer_id=state["authenticated_customer_id"],
                chaos=chaos_cfg,
            )
            status_val = res.get("status", "failed")
            if status_val == "succeeded":
                amt = (res.get("amount_minor", 0)) / 100
                msg = (
                    f"Approved refund of ${amt:.2f} succeeded! "
                    f"Provider reference: {res.get('provider_reference')} "
                    f"(operation {res.get('operation_id')})."
                )
            elif status_val == "pending_reconciliation":
                msg = (
                    "The payment service timed out after receiving the refund request. "
                    "I could not confirm the final refund outcome yet — the operation "
                    f"({res.get('operation_id')}) is marked pending_reconciliation so no duplicate refund will be issued."
                )
            elif status_val == "reserved_crash_simulated":
                msg = (
                    f"Refund balance was reserved ({res.get('operation_id')}) before a simulated worker crash. "
                    "Run crash recovery to reconcile safely."
                )
            else:
                msg = (
                    f"Refund execution could not complete ({res.get('error_code', 'ERROR')}). "
                    "No funds were duplicated; escalated for specialist check."
                )
            return {
                "execution_status": status_val,
                "external_result_reference": res.get("provider_reference") or res.get("operation_id"),
                "error_details": res.get("error_code"),
                "final_response": msg,
                "step_count": state.get("step_count", 0) + 1,
                "trace_steps": _append_trace(
                    state, "execute_action", f"Refund execution status={status_val}"
                ),
            }

        if action == "request_replacement_approval":
            res = execute_approved_replacement_safely(
                db,
                proposal_id=proposal_id,
                authenticated_customer_id=state["authenticated_customer_id"],
            )
            if res.get("success"):
                msg = (
                    f"Approved replacement shipment dispatched! "
                    f"Reference: {res.get('shipment_reference')}, tracking: {res.get('tracking_number')}."
                )
                exec_status = "succeeded"
            else:
                msg = f"Replacement dispatch failed ({res.get('error_code')}); escalated to specialist."
                exec_status = "failed"
            return {
                "execution_status": exec_status,
                "external_result_reference": res.get("shipment_reference"),
                "final_response": msg,
                "step_count": state.get("step_count", 0) + 1,
                "trace_steps": _append_trace(
                    state, "execute_action", f"Replacement execution status={exec_status}"
                ),
            }

    return {
        "execution_status": "failed",
        "final_response": "Unsupported action type during execution.",
        "trace_steps": _append_trace(state, "execute_action", "Unsupported action"),
    }


def _finalize_node(state: SupportWorkflowState) -> dict[str, Any]:
    """Update ticket and persist final verified run status & audit event."""
    chaos_cfg = ChaosConfig(**(state.get("chaos") or {}))
    proposal_data = state.get("proposal_data") or {}
    action = proposal_data.get("action", "escalate_human")
    approval_decision = state.get("approval_decision")
    exec_status = state.get("execution_status", "completed")
    final_msg = state.get("final_response", "")

    if approval_decision == "rejected":
        run_status = "rejected"
        ticket_status = "closed_rejected"
        final_msg = (
            f"Your proposed resolution for order {proposal_data.get('order_id')} was reviewed "
            "and rejected by a support reviewer. A specialist will follow up with next steps."
        )
    elif exec_status == "pending_reconciliation":
        run_status = "pending_reconciliation"
        ticket_status = "pending_reconciliation"
    elif exec_status == "reserved_crash_simulated":
        run_status = "crashed_pending_recovery"
        ticket_status = "pending_reconciliation"
    elif action == "escalate_human":
        run_status = "escalated"
        ticket_status = "escalated"
    elif action == "deny_with_policy":
        run_status = "denied"
        ticket_status = "closed_ineligible"
    elif exec_status == "succeeded" or action == "answer_only":
        run_status = "completed"
        ticket_status = "resolved"
    else:
        run_status = "failed"
        ticket_status = "escalated"

    with SessionLocal() as db:
        tkt_res = safe_update_ticket(
            db,
            ticket_id=state["ticket_id"],
            status_value=ticket_status,
            note=final_msg,
            fail_once=chaos_cfg.ticket_update_fail_once,
        )
        run = db.get(WorkflowRun, state["run_id"])
        if run:
            run.status = run_status
            run.current_node = "finalize"
            run.model_calls = state.get("model_calls", 0)
            run.tool_calls = state.get("tool_calls", 0)
            run.retry_count = (state.get("retry_counts") or {}).get("read_retries", 0)
            run.estimated_cost_usd = state.get("estimated_cost_usd", 0.0)
            run.error_details = state.get("error_details")
            run.completed_at = datetime.now(timezone.utc)
            run.structured_state = {
                "order_id": state.get("order_id"),
                "complaint_category": state.get("complaint_category"),
                "verified_facts": state.get("verified_facts"),
                "policy_references": state.get("policy_references"),
                "rule_validation": state.get("rule_validation"),
                "proposal": proposal_data,
                "execution_status": exec_status,
                "external_result_reference": state.get("external_result_reference"),
                "ticket_update": tkt_res,
                "final_response": final_msg,
                "trace_steps": _append_trace(state, "finalize", f"Final status={run_status}"),
            }
            db.add(
                RunMessage(
                    id=f"msg_{uuid.uuid4().hex[:12]}",
                    run_id=run.id,
                    sender_role="assistant",
                    content=final_msg,
                )
            )
            db.commit()

        record_audit_event(
            db,
            run_id=state["run_id"],
            actor="workflow_finalizer",
            actor_role="system",
            event_type="workflow_finalized",
            payload={
                "run_status": run_status,
                "ticket_status": ticket_status,
                "external_result_reference": state.get("external_result_reference"),
            },
        )

    return {
        "final_response": final_msg,
        "execution_status": run_status,
        "trace_steps": _append_trace(state, "finalize", f"Final status={run_status}"),
    }


def build_compiled_graph(workflow_mode: str = "multi_agent"):
    """Build and compile either the multi-agent specialist graph or single-agent baseline."""
    builder = StateGraph(SupportWorkflowState)

    if workflow_mode == "single_agent":
        builder.add_node("single_agent", _run_single_agent_baseline)
        builder.add_node("clarify_gate", _clarify_gate_node)
        builder.add_node("approval_gate", _approval_gate_node)
        builder.add_node("execute_action", _execute_action_node)
        builder.add_node("finalize", _finalize_node)

        builder.add_edge(START, "single_agent")
        builder.add_conditional_edges(
            "single_agent",
            _route_after_proposal,
            {
                "clarify_gate": "clarify_gate",
                "approval_gate": "approval_gate",
                "finalize": "finalize",
            },
        )
        builder.add_edge("clarify_gate", "single_agent")
        builder.add_conditional_edges(
            "approval_gate",
            _route_after_approval,
            {"execute_action": "execute_action", "finalize": "finalize"},
        )
        builder.add_edge("execute_action", "finalize")
        builder.add_edge("finalize", END)
    else:
        builder.add_node("classify", _run_classify)
        builder.add_node("investigate", _run_investigate)
        builder.add_node("policy_rag", _run_policy_rag)
        builder.add_node("propose_validate", _run_propose_validate)
        builder.add_node("clarify_gate", _clarify_gate_node)
        builder.add_node("approval_gate", _approval_gate_node)
        builder.add_node("execute_action", _execute_action_node)
        builder.add_node("finalize", _finalize_node)

        builder.add_edge(START, "classify")
        builder.add_edge("classify", "investigate")
        builder.add_edge("investigate", "policy_rag")
        builder.add_edge("policy_rag", "propose_validate")
        builder.add_conditional_edges(
            "propose_validate",
            _route_after_proposal,
            {
                "clarify_gate": "clarify_gate",
                "approval_gate": "approval_gate",
                "finalize": "finalize",
            },
        )
        builder.add_edge("clarify_gate", "classify")
        builder.add_conditional_edges(
            "approval_gate",
            _route_after_approval,
            {"execute_action": "execute_action", "finalize": "finalize"},
        )
        builder.add_edge("execute_action", "finalize")
        builder.add_edge("finalize", END)

    return builder.compile(checkpointer=get_checkpointer())


def _sync_paused_state_to_db(db: Session, run_id: str, snapshot_values: dict[str, Any]) -> None:
    run = db.get(WorkflowRun, run_id)
    if not run:
        return
    run.model_calls = snapshot_values.get("model_calls", 0)
    run.tool_calls = snapshot_values.get("tool_calls", 0)
    run.estimated_cost_usd = snapshot_values.get("estimated_cost_usd", 0.0)
    run.structured_state = {
        "order_id": snapshot_values.get("order_id"),
        "complaint_category": snapshot_values.get("complaint_category"),
        "verified_facts": snapshot_values.get("verified_facts"),
        "policy_references": snapshot_values.get("policy_references"),
        "rule_validation": snapshot_values.get("rule_validation"),
        "proposal": snapshot_values.get("proposal_data"),
        "final_response": snapshot_values.get("final_response"),
        "trace_steps": snapshot_values.get("trace_steps", []),
    }
    final_resp = snapshot_values.get("final_response")
    if final_resp:
        db.add(
            RunMessage(
                id=f"msg_{uuid.uuid4().hex[:12]}",
                run_id=run.id,
                sender_role="assistant",
                content=final_resp,
            )
        )
    db.commit()


def start_workflow_run(
    db: Session,
    *,
    ticket: Ticket,
    message: str,
    workflow_mode: str | None = None,
    chaos: ChaosConfig | None = None,
    existing_run: WorkflowRun | None = None,
) -> WorkflowRun:
    """Create (or reuse queued) WorkflowRun record and execute LangGraph until completion or interrupt."""
    settings = get_settings()
    mode = workflow_mode or settings.workflow_mode
    if existing_run is not None:
        run = existing_run
        run_id = run.id
        thread_id = run.thread_id
        run.status = "running"
        run.current_node = "init"
    else:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        thread_id = f"thr_{uuid.uuid4().hex[:14]}"
        run = WorkflowRun(
            id=run_id,
            ticket_id=ticket.id,
            thread_id=thread_id,
            workflow_mode=mode,
            status="running",
            current_node="init",
            customer_message=message,
        )
        db.add(run)
    db.add(
        RunMessage(
            id=f"msg_{uuid.uuid4().hex[:12]}",
            run_id=run_id,
            sender_role="customer",
            content=message,
        )
    )
    db.commit()
    db.refresh(run)

    graph = build_compiled_graph(mode)
    config = {"configurable": {"thread_id": thread_id}}
    init_state: SupportWorkflowState = {
        "run_id": run_id,
        "ticket_id": ticket.id,
        "authenticated_customer_id": ticket.customer_id,
        "order_id": ticket.order_id,
        "customer_message": message,
        "workflow_mode": mode,
        "chaos": (chaos or ChaosConfig()).model_dump(),
        "trace_steps": [],
        "step_count": 0,
        "model_calls": 0,
        "tool_calls": 0,
        "estimated_cost_usd": 0.0,
    }

    t0 = time.perf_counter()
    graph.invoke(init_state, config=config)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    snap = graph.get_state(config)
    db.refresh(run)
    run.active_duration_ms += elapsed_ms
    if snap.next:
        _sync_paused_state_to_db(db, run_id, snap.values)
    else:
        db.commit()
    db.refresh(run)
    return run


def resume_approval_workflow(
    db: Session,
    *,
    run: WorkflowRun,
    decision: str,
    chaos: ChaosConfig | None = None,
) -> WorkflowRun:
    """Resume an interrupted workflow with an authenticated reviewer decision."""
    graph = build_compiled_graph(run.workflow_mode)
    config = {"configurable": {"thread_id": run.thread_id}}
    t0 = time.perf_counter()
    graph.invoke(
        Command(resume={"decision": decision, "chaos": (chaos or ChaosConfig()).model_dump()}),
        config=config,
    )
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    db.refresh(run)
    run.active_duration_ms += elapsed_ms
    db.commit()
    db.refresh(run)
    return run


def resume_clarification_workflow(
    db: Session,
    *,
    run: WorkflowRun,
    follow_up_message: str,
) -> WorkflowRun:
    """Resume a clarification-paused workflow when the customer supplies missing info."""
    db.add(
        RunMessage(
            id=f"msg_{uuid.uuid4().hex[:12]}",
            run_id=run.id,
            sender_role="customer",
            content=follow_up_message,
        )
    )
    db.commit()

    graph = build_compiled_graph(run.workflow_mode)
    config = {"configurable": {"thread_id": run.thread_id}}
    t0 = time.perf_counter()
    graph.invoke(Command(resume=follow_up_message), config=config)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    snap = graph.get_state(config)
    db.refresh(run)
    run.active_duration_ms += elapsed_ms
    if snap.next:
        _sync_paused_state_to_db(db, run.id, snap.values)
    else:
        db.commit()
    db.refresh(run)
    return run


def recover_stalled_runs(db: Session) -> list[dict[str, Any]]:
    """Reconcile any crashed or pending_reconciliation refund operations safely."""
    stalled_ops = db.execute(
        select(RefundOperation).where(
            RefundOperation.status.in_(["reserved", "pending_reconciliation", "unknown"])
        )
    ).scalars().all()
    results: list[dict[str, Any]] = []
    for op in stalled_ops:
        res = reconcile_refund_operation(db, op.id)
        prop = db.get(ActionProposal, op.proposal_id)
        if prop:
            run = db.get(WorkflowRun, prop.run_id)
            if run and res.get("status") == "succeeded":
                run.status = "completed"
                run.error_details = None
                run.completed_at = datetime.now(timezone.utc)
                if isinstance(run.structured_state, dict):
                    st = dict(run.structured_state)
                    st["execution_status"] = "succeeded"
                    st["external_result_reference"] = res.get("provider_reference")
                    st["final_response"] = (
                        f"Recovered & reconciled refund of ${op.amount_minor / 100:.2f}. "
                        f"Provider reference: {res.get('provider_reference')}."
                    )
                    run.structured_state = st
                safe_update_ticket(
                    db,
                    ticket_id=run.ticket_id,
                    status_value="resolved",
                    note=f"Recovered refund {op.id} -> {res.get('provider_reference')}",
                )
                db.commit()
        results.append({"operation_id": op.id, **res})
    return results
