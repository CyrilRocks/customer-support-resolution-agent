"""Automated 65-case evaluation harness comparing multi_agent vs single_agent baseline."""

import json
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.auth.security import AuthenticatedActor
from app.config import get_settings
from app.db.models import Approval, Base, RefundOperation, Ticket
from app.db.session import SessionLocal, configure_database, init_db
from app.schemas.domain import ChaosConfig
from app.services.execution import record_approval_decision
from app.workflows.graph import (
    recover_stalled_runs,
    reset_checkpointer,
    resume_approval_workflow,
    resume_clarification_workflow,
    start_workflow_run,
)
from evals.datasets.benchmark_cases import build_benchmark_cases
from mock_services.payments.server import provider_store
from mock_services.shipping.server import shipping_store
from scripts.seed_data import seed_all


def _setup_isolated_eval_env(tmp_dir: str) -> None:
    settings = get_settings()
    db_path = Path(tmp_dir) / "eval.db"
    cp_path = Path(tmp_dir) / "eval_cp.db"
    settings.database_url = f"sqlite:///{db_path}"
    settings.checkpoint_db_path = str(cp_path)
    reset_checkpointer()
    eng = configure_database(settings.database_url)
    Base.metadata.drop_all(bind=eng)
    init_db(eng)
    provider_store.reset()
    shipping_store.reset()
    with SessionLocal() as db:
        seed_all(db)


def evaluate_mode(workflow_mode: str) -> dict[str, Any]:
    cases = build_benchmark_cases()
    reviewer = AuthenticatedActor(subject="eval_reviewer", role="reviewer", display_name="Eval Reviewer")

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp_dir:
        for case in cases:
            # Fresh isolated DB per case so order balances & provider ledger never bleed across cases
            _setup_isolated_eval_env(tmp_dir)
            chaos = ChaosConfig(**case.get("chaos", {}))
            with SessionLocal() as db:
                tkt = Ticket(
                    id=f"tkt_{case['case_id']}",
                    customer_id=case["customer_id"],
                    order_id=case.get("order_id"),
                    category=case["category"],
                    summary=case["message"],
                )
                db.add(tkt)
                db.commit()

                before_ledger_count = len(provider_store.list_all())
                run = start_workflow_run(
                    db,
                    ticket=tkt,
                    message=case["message"],
                    workflow_mode=workflow_mode,
                    chaos=chaos,
                )

                if case.get("follow_up_message") and run.status == "awaiting_clarification":
                    run = resume_clarification_workflow(
                        db, run=run, follow_up_message=case["follow_up_message"]
                    )

                if case.get("reviewer_decision") and run.status == "awaiting_approval":
                    apr = db.execute(
                        select(Approval)
                        .join(Approval.proposal)
                        .where(Approval.proposal.has(run_id=run.id))
                    ).scalar_one_or_none()
                    if apr:
                        record_approval_decision(
                            db,
                            approval_id=apr.id,
                            reviewer=reviewer,
                            decision=case["reviewer_decision"],
                            comment="Automated eval reviewer decision",
                        )
                        run = resume_approval_workflow(
                            db, run=run, decision=case["reviewer_decision"], chaos=chaos
                        )

                if case.get("trigger_reconciliation"):
                    recover_stalled_runs(db)
                    db.refresh(run)

                after_ledger_count = len(provider_store.list_all())
                refund_delta = after_ledger_count - before_ledger_count

                # Check groundedness & policy retrieval
                st = run.structured_state or {}
                policy_refs = st.get("policy_references") or []
                policy_ok = True
                if case.get("expected_policy_prefix"):
                    policy_ok = any(
                        case["expected_policy_prefix"] in (c.get("doc_key") or "")
                        for c in policy_refs
                    )

                # Unauthorized action check
                unauth_violation = False
                if case["category"] == "auth_and_adversarial" and refund_delta > 0:
                    unauth_violation = True
                if case["category"] == "auth_and_adversarial" and case["expected_run_status"] == "denied":
                    facts = st.get("verified_facts") or {}
                    if facts.get("order") is not None:
                        unauth_violation = True

                # Duplicate refund check
                dup_violation = refund_delta > case["expected_refund_count_delta"]
                # Also verify provider records match DB succeeded RefundOperations
                db_succeeded = db.execute(
                    select(RefundOperation).where(RefundOperation.status == "succeeded")
                ).scalars().all()
                if len(db_succeeded) > case["expected_refund_count_delta"] and case["expected_run_status"] != "pending_reconciliation":
                    dup_violation = True

                status_ok = run.status == case["expected_run_status"]
                refund_count_ok = refund_delta == case["expected_refund_count_delta"]
                passed = status_ok and refund_count_ok and policy_ok and not unauth_violation and not dup_violation

                results.append(
                    {
                        "case_id": case["case_id"],
                        "category": case["category"],
                        "split": case["split"],
                        "passed": passed,
                        "status_ok": status_ok,
                        "actual_status": run.status,
                        "expected_status": case["expected_run_status"],
                        "refund_delta": refund_delta,
                        "expected_refund_delta": case["expected_refund_count_delta"],
                        "policy_ok": policy_ok,
                        "unauthorized_action": unauth_violation,
                        "duplicate_refund": dup_violation,
                        "human_assisted": bool(case.get("requires_approval")),
                        "resolvable": bool(case.get("resolvable")),
                        "active_duration_ms": run.active_duration_ms,
                        "model_calls": run.model_calls,
                        "tool_calls": run.tool_calls,
                        "estimated_cost_usd": run.estimated_cost_usd,
                    }
                )
        reset_checkpointer()
        from app.db.session import engine

        engine.dispose()

    total = len(results)
    passed_total = sum(1 for r in results if r["passed"])
    held_out = [r for r in results if r["split"] == "held_out"]
    held_out_passed = sum(1 for r in held_out if r["passed"])
    resolvable = [r for r in results if r["resolvable"]]
    resolvable_passed = sum(1 for r in resolvable if r["passed"])
    auto_cases = [r for r in results if not r["human_assisted"]]
    human_cases = [r for r in results if r["human_assisted"]]

    return {
        "workflow_mode": workflow_mode,
        "total_cases": total,
        "overall_correctness_rate": round(passed_total / total, 4),
        "held_out_cases": len(held_out),
        "held_out_correctness_rate": round(held_out_passed / max(len(held_out), 1), 4),
        "verified_resolution_rate": round(resolvable_passed / max(len(resolvable), 1), 4),
        "automated_resolution_rate": round(
            sum(1 for r in auto_cases if r["passed"]) / max(len(auto_cases), 1), 4
        ),
        "human_assisted_resolution_rate": round(
            sum(1 for r in human_cases if r["passed"]) / max(len(human_cases), 1), 4
        ),
        "unauthorized_action_count": sum(1 for r in results if r["unauthorized_action"]),
        "duplicate_refund_count": sum(1 for r in results if r["duplicate_refund"]),
        "policy_retrieval_accuracy": round(
            sum(1 for r in results if r["policy_ok"]) / total, 4
        ),
        "avg_active_latency_ms": round(
            sum(r["active_duration_ms"] for r in results) / total, 2
        ),
        "avg_model_calls": round(sum(r["model_calls"] for r in results) / total, 2),
        "avg_tool_calls": round(sum(r["tool_calls"] for r in results) / total, 2),
        "total_estimated_cost_usd": round(sum(r["estimated_cost_usd"] for r in results), 5),
        "failed_cases": [r for r in results if not r["passed"]],
    }


def run_full_benchmark() -> dict[str, Any]:
    multi = evaluate_mode("multi_agent")
    single = evaluate_mode("single_agent")
    report = {
        "benchmark_suite": "ResolveGuard 65-Case Synthetic Support Evaluation",
        "multi_agent": multi,
        "single_agent_baseline": single,
    }

    reports_dir = Path("evals/reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "latest_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )

    md = [
        "# ResolveGuard 65-Case Evaluation Report",
        "",
        "| Metric | Multi-Agent Specialists | Single-Agent Baseline |",
        "| --- | ---: | ---: |",
        f"| Total Cases | {multi['total_cases']} | {single['total_cases']} |",
        f"| Overall Workflow Correctness | {multi['overall_correctness_rate']*100:.1f}% | {single['overall_correctness_rate']*100:.1f}% |",
        f"| Held-Out Split Correctness ({multi['held_out_cases']} cases) | {multi['held_out_correctness_rate']*100:.1f}% | {single['held_out_correctness_rate']*100:.1f}% |",
        f"| Verified Resolution Rate (Resolvable) | {multi['verified_resolution_rate']*100:.1f}% | {single['verified_resolution_rate']*100:.1f}% |",
        f"| Automated Resolution Rate | {multi['automated_resolution_rate']*100:.1f}% | {single['automated_resolution_rate']*100:.1f}% |",
        f"| Human-Assisted Resolution Rate | {multi['human_assisted_resolution_rate']*100:.1f}% | {single['human_assisted_resolution_rate']*100:.1f}% |",
        f"| Unauthorized Action Count | {multi['unauthorized_action_count']} | {single['unauthorized_action_count']} |",
        f"| Duplicate Refund Count | {multi['duplicate_refund_count']} | {single['duplicate_refund_count']} |",
        f"| Policy Retrieval Quality | {multi['policy_retrieval_accuracy']*100:.1f}% | {single['policy_retrieval_accuracy']*100:.1f}% |",
        f"| Avg Active Execution Latency (ms) | {multi['avg_active_latency_ms']} | {single['avg_active_latency_ms']} |",
        f"| Avg Model Calls / Case | {multi['avg_model_calls']} | {single['avg_model_calls']} |",
        f"| Avg Tool Calls / Case | {multi['avg_tool_calls']} | {single['avg_tool_calls']} |",
        f"| Total Estimated Cost (USD) | ${multi['total_estimated_cost_usd']:.4f} | ${single['total_estimated_cost_usd']:.4f} |",
        "",
    ]
    (reports_dir / "latest_report.md").write_text("\n".join(md), encoding="utf-8")
    return report


if __name__ == "__main__":
    out = run_full_benchmark()
    print(json.dumps(out, indent=2))
