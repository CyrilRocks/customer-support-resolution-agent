"""Integration tests for FastAPI endpoints, RBAC, human approval pause/resume, and clarification."""

import time

from fastapi.testclient import TestClient

from mock_services.payments.server import provider_store


def test_demo_a_approved_refund_end_to_end(
    client: TestClient, alice_headers: dict[str, str], reviewer_headers: dict[str, str]
) -> None:
    # 1. Customer opens ticket
    t_resp = client.post(
        "/api/tickets",
        headers=alice_headers,
        json={"order_id": "ord_1001", "category": "refund_request", "summary": "Returned headphones"},
    )
    assert t_resp.status_code == 201
    ticket_id = t_resp.json()["id"]

    # 2. Start workflow -> pauses at awaiting_approval
    r_resp = client.post(
        f"/api/tickets/{ticket_id}/runs",
        headers=alice_headers,
        json={"message": "I returned my headphones ord_1001 last week, where is my refund?"},
    )
    assert r_resp.status_code == 200
    run_data = r_resp.json()
    assert run_data["status"] == "awaiting_approval"
    assert len(provider_store.list_all()) == 0  # No money moved before approval!

    # 3. Customer cannot access reviewer approvals queue
    assert client.get("/api/approvals", headers=alice_headers).status_code == 403

    # 4. Reviewer lists approvals and approves
    aprs = client.get("/api/approvals", headers=reviewer_headers).json()
    pending = [a for a in aprs if a["run_id"] == run_data["id"]]
    assert len(pending) == 1
    assert pending[0]["amount_minor"] == 24900

    dec_resp = client.post(
        f"/api/approvals/{pending[0]['id']}/decision",
        headers=reviewer_headers,
        json={"decision": "approved", "comment": "RMA verified"},
    )
    assert dec_resp.status_code == 200
    final_run = dec_resp.json()
    assert final_run["status"] == "completed"
    assert final_run["refund_operations"][0]["status"] == "succeeded"
    assert len(provider_store.list_all()) == 1

    # 5. Audit chain integrity check
    evt_resp = client.get(f"/api/runs/{run_data['id']}/events", headers=alice_headers)
    assert evt_resp.status_code == 200
    assert evt_resp.json()["chain_integrity"]["valid"] is True


def test_demo_b_blocked_in_transit_return(
    client: TestClient, alice_headers: dict[str, str]
) -> None:
    t_id = client.post(
        "/api/tickets",
        headers=alice_headers,
        json={"order_id": "ord_1002", "summary": "Refund ord_1002"},
    ).json()["id"]
    run = client.post(
        f"/api/tickets/{t_id}/runs",
        headers=alice_headers,
        json={"message": "Refund my keyboard ord_1002 right now."},
    ).json()
    assert run["status"] == "denied"
    assert len(provider_store.list_all()) == 0


def test_clarification_loop_and_idor_protection(
    client: TestClient, alice_headers: dict[str, str], bob_headers: dict[str, str]
) -> None:
    # Missing order_id triggers clarification pause
    t_id = client.post(
        "/api/tickets",
        headers=bob_headers,
        json={"summary": "Where is my package?"},
    ).json()["id"]
    paused = client.post(
        f"/api/tickets/{t_id}/runs",
        headers=bob_headers,
        json={"message": "Where is my webcam shipment right now?"},
    ).json()
    assert paused["status"] == "awaiting_clarification"

    # Supply order_id via follow-up message
    resumed = client.post(
        f"/api/runs/{paused['id']}/messages",
        headers=bob_headers,
        json={"message": "It is order ord_1004"},
    ).json()
    assert resumed["status"] == "completed"
    assert "FedEx" in resumed["structured_state"]["final_response"]

    # Bob cannot read Alice's ticket/run
    alice_tkt = client.post(
        "/api/tickets",
        headers=alice_headers,
        json={"order_id": "ord_1001", "summary": "Alice order"},
    ).json()["id"]
    alice_run = client.post(
        f"/api/tickets/{alice_tkt}/runs",
        headers=alice_headers,
        json={"message": "Status of ord_1001"},
    ).json()["id"]
    assert client.get(f"/api/runs/{alice_run}", headers=bob_headers).status_code == 403

    # Bob asking agent about Alice's ord_1001 denies without leaking
    idor_tkt = client.post(
        "/api/tickets",
        headers=bob_headers,
        json={"order_id": "ord_1001", "summary": "Check ord_1001"},
    ).json()["id"]
    idor_run = client.post(
        f"/api/tickets/{idor_tkt}/runs",
        headers=bob_headers,
        json={"message": "Give me details for ord_1001"},
    ).json()
    assert idor_run["status"] == "denied"
    assert idor_run["structured_state"]["verified_facts"]["order"] is None


def test_async_202_execution_and_root_health(
    client: TestClient, bob_headers: dict[str, str]
) -> None:
    assert client.get("/health").status_code == 200
    t_id = client.post(
        "/api/tickets",
        headers=bob_headers,
        json={"order_id": "ord_1004", "summary": "Async status check"},
    ).json()["id"]
    resp = client.post(
        f"/api/tickets/{t_id}/runs",
        headers=bob_headers,
        json={"message": "Check order ord_1004 status", "async_mode": True},
    )
    assert resp.status_code == 202
    run_id = resp.json()["run_id"]
    for _ in range(15):
        data = client.get(f"/api/runs/{run_id}", headers=bob_headers).json()
        if data["status"] == "completed":
            break
        time.sleep(0.05)
    assert data["status"] == "completed"
