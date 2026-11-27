import type { ApprovalSummary, AuditEventItem, ChaosConfig, RunDetail } from "./types";

const BASE = "/api";

async function req<T>(path: string, token: string | null, options: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(options.headers as Record<string, string> | undefined)
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  const resp = await fetch(`${BASE}${path}`, { ...options, headers });
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(text || `HTTP ${resp.status}`);
  }
  return resp.json() as Promise<T>;
}

export async function issueToken(
  subject: string,
  role: "customer" | "reviewer" | "admin",
  customer_id?: string
): Promise<string> {
  const res = await req<{ access_token: string }>("/auth/token", null, {
    method: "POST",
    body: JSON.stringify({ subject, role, customer_id })
  });
  return res.access_token;
}

export async function createAndRunTicket(
  token: string,
  payload: {
    order_id?: string;
    message: string;
    workflow_mode: "multi_agent" | "single_agent";
    chaos: ChaosConfig;
  }
): Promise<RunDetail> {
  const ticket = await req<{ id: string }>("/tickets", token, {
    method: "POST",
    body: JSON.stringify({
      order_id: payload.order_id || null,
      category: "support",
      priority: "normal",
      summary: payload.message.slice(0, 240)
    })
  });
  return req<RunDetail>(`/tickets/${ticket.id}/runs`, token, {
    method: "POST",
    body: JSON.stringify({
      message: payload.message,
      workflow_mode: payload.workflow_mode,
      async_mode: false,
      chaos: payload.chaos
    })
  });
}

export async function fetchRun(token: string, runId: string): Promise<RunDetail> {
  return req<RunDetail>(`/runs/${runId}`, token);
}

export async function sendFollowUp(token: string, runId: string, message: string): Promise<RunDetail> {
  return req<RunDetail>(`/runs/${runId}/messages`, token, {
    method: "POST",
    body: JSON.stringify({ message })
  });
}

export async function fetchRunEvents(
  token: string,
  runId: string
): Promise<{ chain_integrity: { valid: boolean; event_count: number }; events: AuditEventItem[] }> {
  return req(`/runs/${runId}/events`, token);
}

export async function fetchApprovals(reviewerToken: string): Promise<ApprovalSummary[]> {
  return req<ApprovalSummary[]>("/approvals", reviewerToken);
}

export async function decideApproval(
  reviewerToken: string,
  approvalId: string,
  decision: "approved" | "rejected",
  comment: string,
  chaos: ChaosConfig
): Promise<RunDetail> {
  return req<RunDetail>(`/approvals/${approvalId}/decision`, reviewerToken, {
    method: "POST",
    body: JSON.stringify({ decision, comment, chaos })
  });
}

export async function triggerReconciliation(reviewerToken: string) {
  return req<{ reconciled_count: number; results: Array<Record<string, unknown>> }>(
    "/admin/reconcile",
    reviewerToken,
    { method: "POST" }
  );
}

export async function fetchProviderLedger(reviewerToken: string) {
  return req<{ count: number; refunds: Array<Record<string, unknown>> }>(
    "/admin/provider-ledger",
    reviewerToken
  );
}

export async function fetchOrders(token: string) {
  return req<Array<Record<string, unknown>>>("/orders", token);
}

export async function fetchPolicies() {
  return req<Array<Record<string, unknown>>>("/policies", null);
}

export async function fetchEvalReport() {
  return req<Record<string, unknown>>("/admin/eval-report", null);
}

export async function resetDemo(reviewerToken: string) {
  return req("/admin/reset-demo", reviewerToken, { method: "POST" });
}
