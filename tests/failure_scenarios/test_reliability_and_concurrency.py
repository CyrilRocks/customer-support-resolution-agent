"""Failure, timeout, crash recovery, expiry, hash tamper, and concurrency race tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth.security import AuthenticatedActor
from app.db.models import ActionProposal, Approval, RefundOperation, Ticket
from app.db.session import SessionLocal
from app.schemas.domain import ResolutionProposalSchema
from app.services.execution import (
    create_proposal_and_approval,
    execute_approved_refund_safely,
    record_approval_decision,
)
from mock_services.payments.server import provider_store


def test_demo_c_timeout_then_reconcile_prevents_duplicate_refund(
    client: TestClient, alice_headers: dict[str, str], reviewer_headers: dict[str, str]
) -> None:
    t_id = client.post(
        "/api/tickets",
        headers=alice_headers,
        json={"order_id": "ord_1001", "summary": "Timeout test"},
    ).json()["id"]
    run = client.post(
        f"/api/tickets/{t_id}/runs",
        headers=alice_headers,
        json={"message": "Refund my headphones ord_1001"},
    ).json()
    apr_id = client.get("/api/approvals", headers=reviewer_headers).json()[0]["id"]

    # Approve with simulated payment gateway 504 timeout AFTER provider recorded refund
    dec = client.post(
        f"/api/approvals/{apr_id}/decision",
        headers=reviewer_headers,
        json={"decision": "approved", "chaos": {"payment_timeout": True}},
    ).json()
    assert dec["status"] == "pending_reconciliation"
    assert len(provider_store.list_all()) == 1

    # Reconcile via admin endpoint -> resolves from provider WITHOUT creating a 2nd refund!
    rec = client.post("/api/admin/reconcile", headers=reviewer_headers).json()
    assert rec["reconciled_count"] == 1
    assert rec["results"][0]["status"] == "succeeded"
    assert len(provider_store.list_all()) == 1

    final = client.get(f"/api/runs/{run['id']}", headers=alice_headers).json()
    assert final["status"] == "completed"


def test_worker_crash_after_reserve_recovery(
    client: TestClient, alice_headers: dict[str, str], reviewer_headers: dict[str, str]
) -> None:
    t_id = client.post(
        "/api/tickets",
        headers=alice_headers,
        json={"order_id": "ord_1001", "summary": "Crash test"},
    ).json()["id"]
    run = client.post(
        f"/api/tickets/{t_id}/runs",
        headers=alice_headers,
        json={"message": "Refund ord_1001 please"},
    ).json()
    apr_id = client.get("/api/approvals", headers=reviewer_headers).json()[0]["id"]

    crashed = client.post(
        f"/api/approvals/{apr_id}/decision",
        headers=reviewer_headers,
        json={"decision": "approved", "chaos": {"simulate_worker_crash_after_reserve": True}},
    ).json()
    assert crashed["status"] == "crashed_pending_recovery"
    assert len(provider_store.list_all()) == 0

    # Recovery finishes the reserved operation cleanly
    rec = client.post("/api/admin/reconcile", headers=reviewer_headers).json()
    assert rec["results"][0]["status"] == "succeeded"
    assert len(provider_store.list_all()) == 1
    assert client.get(f"/api/runs/{run['id']}", headers=alice_headers).json()["status"] == "completed"


def test_concurrent_refund_execution_race_issues_exactly_one_refund(isolated_env: Path) -> None:
    reviewer = AuthenticatedActor(subject="rev_1", role="reviewer")
    with SessionLocal() as db:
        tkt = Ticket(id="tkt_race", customer_id="cust_alice", order_id="ord_1001", summary="race")
        from app.db.models import WorkflowRun

        run = WorkflowRun(
            id="run_race", ticket_id="tkt_race", thread_id="thr_race", customer_message="refund"
        )
        db.add(tkt)
        db.add(run)
        db.commit()

        prop, apr = create_proposal_and_approval(
            db,
            run_id="run_race",
            proposal=ResolutionProposalSchema(
                action="request_refund_approval",
                order_id="ord_1001",
                order_item_id="item_1001_1",
                amount_minor=24900,
                reason="Test concurrency",
                evidence_refs=["return_ret_1001"],
                policy_refs=["refund_policy_v2:section_2"],
                customer_message="Awaiting approval",
            ),
        )
        assert apr is not None
        record_approval_decision(db, approval_id=apr.id, reviewer=reviewer, decision="approved")
        prop_id = prop.id

    def _worker() -> dict:
        with SessionLocal() as s:
            return execute_approved_refund_safely(
                s, proposal_id=prop_id, authenticated_customer_id="cust_alice"
            )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _worker(), range(4)))

    assert all(r["success"] is True for r in results)
    assert len(provider_store.list_all()) == 1
    with SessionLocal() as db:
        ops = db.query(RefundOperation).filter(RefundOperation.order_id == "ord_1001").all()
        assert len(ops) == 1


def test_expired_and_tampered_approval_rejected(isolated_env: Path) -> None:
    reviewer = AuthenticatedActor(subject="rev_1", role="reviewer")
    with SessionLocal() as db:
        tkt = Ticket(id="tkt_sec", customer_id="cust_alice", order_id="ord_1001", summary="sec")
        from app.db.models import WorkflowRun

        run = WorkflowRun(
            id="run_sec", ticket_id="tkt_sec", thread_id="thr_sec", customer_message="refund"
        )
        db.add(tkt)
        db.add(run)
        db.commit()

        prop, apr = create_proposal_and_approval(
            db,
            run_id="run_sec",
            proposal=ResolutionProposalSchema(
                action="request_refund_approval",
                order_id="ord_1001",
                amount_minor=24900,
                reason="Expiry test",
                customer_message="Awaiting",
            ),
        )
        assert apr is not None
        # Expire approval
        apr_obj = db.get(Approval, apr.id)
        assert apr_obj is not None
        apr_obj.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        db.commit()

        try:
            record_approval_decision(db, approval_id=apr.id, reviewer=reviewer, decision="approved")
            assert False, "Expected ValueError on expired approval"
        except ValueError as exc:
            assert "expired" in str(exc).lower()

        # Tamper proposal payload after creation
        prop2, apr2 = create_proposal_and_approval(
            db,
            run_id="run_sec",
            proposal=ResolutionProposalSchema(
                action="request_refund_approval",
                order_id="ord_1001",
                amount_minor=24900,
                reason="Tamper test",
                customer_message="Awaiting",
            ),
        )
        assert apr2 is not None
        p2_obj = db.get(ActionProposal, prop2.id)
        assert p2_obj is not None
        p2_obj.payload = {**p2_obj.payload, "amount_minor": 999999}
        db.commit()

        try:
            record_approval_decision(db, approval_id=apr2.id, reviewer=reviewer, decision="approved")
            assert False, "Expected ValueError on payload hash mismatch"
        except ValueError as exc:
            assert "hash" in str(exc).lower()
