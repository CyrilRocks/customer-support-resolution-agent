"""Structured LangGraph workflow state definition."""

from typing import Any, TypedDict


class SupportWorkflowState(TypedDict, total=False):
    run_id: str
    ticket_id: str
    authenticated_customer_id: str
    order_id: str | None
    complaint_category: str
    customer_message: str
    workflow_mode: str

    classification: dict[str, Any]
    verified_facts: dict[str, Any]
    policy_references: list[dict[str, Any]]
    policy_meta: dict[str, Any]
    missing_information: list[str]
    rule_validation: dict[str, Any]
    proposal_data: dict[str, Any]

    proposed_action_id: str | None
    approval_id: str | None
    approval_decision: str | None

    execution_status: str
    external_result_reference: str | None
    retry_counts: dict[str, int]
    error_details: str | None
    final_response: str

    chaos: dict[str, Any]
    trace_steps: list[dict[str, Any]]
    step_count: int
    model_calls: int
    tool_calls: int
    estimated_cost_usd: float
