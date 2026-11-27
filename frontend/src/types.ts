export interface ChaosConfig {
  payment_timeout: boolean;
  payment_503_once: boolean;
  shipping_down: boolean;
  ticket_update_fail_once: boolean;
  simulate_worker_crash_after_reserve: boolean;
}

export interface PolicyCitation {
  chunk_id: string;
  document_id: string;
  doc_key: string;
  version: string;
  section_ref: string;
  title: string;
  score: number;
  excerpt: string;
  effective_from: string;
}

export interface RunDetail {
  id: string;
  ticket_id: string;
  thread_id: string;
  workflow_mode: string;
  status: string;
  current_node: string;
  complaint_category: string | null;
  customer_message: string;
  structured_state: {
    order_id?: string | null;
    complaint_category?: string;
    verified_facts?: Record<string, unknown>;
    policy_references?: PolicyCitation[];
    rule_validation?: {
      passed?: boolean;
      eligible?: boolean;
      requires_approval?: boolean;
      refundable_balance_minor?: number;
      requested_amount_minor?: number;
      reasons?: string[];
      violations?: string[];
    };
    proposal?: {
      action: string;
      order_id?: string;
      amount_minor: number;
      currency: string;
      reason: string;
      evidence_refs: string[];
      policy_refs: string[];
      customer_message: string;
    };
    execution_status?: string;
    external_result_reference?: string;
    final_response?: string;
    trace_steps?: Array<{ node: string; summary: string; timestamp: string }>;
  };
  estimated_cost_usd: number;
  model_calls: number;
  tool_calls: number;
  retry_count: number;
  active_duration_ms: number;
  error_details: string | null;
  started_at: string;
  completed_at: string | null;
  proposals: Array<{
    id: string;
    order_id: string | null;
    action_type: string;
    amount_minor: number;
    currency: string;
    reason: string;
    payload_hash: string;
    evidence_refs: string[];
    policy_refs: string[];
    status: string;
  }>;
  messages: Array<{
    id: string;
    sender_role: string;
    content: string;
    created_at: string;
  }>;
  refund_operations: Array<{
    id: string;
    order_id: string;
    amount_minor: number;
    currency: string;
    idempotency_key: string;
    provider_reference: string | null;
    status: string;
    attempt_count: number;
    last_error: string | null;
  }>;
}

export interface ApprovalSummary {
  id: string;
  proposal_id: string;
  run_id: string;
  ticket_id: string;
  customer_id: string;
  customer_name: string;
  order_id: string | null;
  action_type: string;
  amount_minor: number;
  currency: string;
  reason: string;
  payload_hash: string;
  evidence_refs: string[];
  policy_refs: string[];
  decision: string;
  reviewer_id: string | null;
  comment: string;
  expires_at: string;
  decided_at: string | null;
  created_at: string;
  is_expired: boolean;
}

export interface AuditEventItem {
  id: string;
  run_id: string;
  actor: string;
  actor_role: string;
  event_type: string;
  redacted_payload: Record<string, unknown>;
  prev_hash: string;
  event_hash: string;
  created_at: string;
}
