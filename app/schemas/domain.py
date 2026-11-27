"""Pydantic v2 domain and API schemas."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

ComplaintCategory = Literal[
    "order_status",
    "refund_request",
    "damaged_item",
    "partial_return",
    "warranty_claim",
    "escalation_unknown",
]

ProposedActionType = Literal[
    "answer_only",
    "ask_clarification",
    "request_refund_approval",
    "request_replacement_approval",
    "escalate_human",
    "deny_with_policy",
]


class ChaosConfig(BaseModel):
    """Optional fault-injection switches for live failure & recovery demos."""

    payment_timeout: bool = False
    payment_503_once: bool = False
    shipping_down: bool = False
    ticket_update_fail_once: bool = False
    simulate_worker_crash_after_reserve: bool = False


class TokenIssueRequest(BaseModel):
    subject: str
    role: Literal["customer", "reviewer", "admin"] = "customer"
    customer_id: str | None = None
    display_name: str = ""


class TokenIssueResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    actor: dict[str, Any]


class TicketCreateRequest(BaseModel):
    order_id: str | None = None
    category: str = "general"
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    summary: str = Field(..., min_length=4, max_length=2000)


class TicketResponse(BaseModel):
    id: str
    customer_id: str
    order_id: str | None
    category: str
    priority: str
    status: str
    summary: str
    resolution_notes: str
    created_at: datetime
    updated_at: datetime


class StartRunRequest(BaseModel):
    message: str = Field(..., min_length=2, max_length=4000)
    workflow_mode: Literal["multi_agent", "single_agent"] | None = None
    async_mode: bool = False
    chaos: ChaosConfig = Field(default_factory=ChaosConfig)


class FollowUpMessageRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    comment: str = ""
    chaos: ChaosConfig = Field(default_factory=ChaosConfig)


class PolicyCitation(BaseModel):
    chunk_id: str
    document_id: str
    doc_key: str
    version: str
    section_ref: str
    title: str
    score: float
    excerpt: str
    effective_from: str


class ResolutionProposalSchema(BaseModel):
    action: ProposedActionType
    order_id: str | None = None
    order_item_id: str | None = None
    amount_minor: int = Field(default=0, ge=0)
    currency: str = "USD"
    reason: str
    evidence_refs: list[str] = Field(default_factory=list)
    policy_refs: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    clarification_question: str | None = None
    customer_message: str


class RuleValidationResult(BaseModel):
    passed: bool
    eligible: bool
    requires_approval: bool
    refundable_balance_minor: int = 0
    requested_amount_minor: int = 0
    reasons: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class RunDetailResponse(BaseModel):
    id: str
    ticket_id: str
    thread_id: str
    workflow_mode: str
    status: str
    current_node: str
    complaint_category: str | None
    customer_message: str
    structured_state: dict[str, Any]
    estimated_cost_usd: float
    model_calls: int
    tool_calls: int
    retry_count: int
    active_duration_ms: int
    error_details: str | None
    started_at: datetime
    completed_at: datetime | None
    proposals: list[dict[str, Any]] = Field(default_factory=list)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    refund_operations: list[dict[str, Any]] = Field(default_factory=list)


class ApprovalSummaryResponse(BaseModel):
    id: str
    proposal_id: str
    run_id: str
    ticket_id: str
    customer_id: str
    customer_name: str
    order_id: str | None
    action_type: str
    amount_minor: int
    currency: str
    reason: str
    payload_hash: str
    evidence_refs: list[str]
    policy_refs: list[str]
    decision: str
    reviewer_id: str | None
    comment: str
    expires_at: datetime
    decided_at: datetime | None
    created_at: datetime
    is_expired: bool


class AuditEventResponse(BaseModel):
    id: str
    run_id: str
    actor: str
    actor_role: str
    event_type: str
    redacted_payload: dict[str, Any]
    prev_hash: str
    event_hash: str
    created_at: datetime
