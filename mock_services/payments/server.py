"""Mock Payment & Refund Provider API enforcing strict idempotency and fault simulation."""

import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field

app = FastAPI(title="Mock Payment Provider API", version="1.0.0")


class ProviderRefundRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=4)
    order_id: str
    payment_reference: str
    amount_minor: int = Field(..., gt=0)
    currency: str = "USD"
    payload_hash: str
    simulate_timeout: bool = False
    simulate_503: bool = False


class ProviderRefundRecord(BaseModel):
    provider_reference: str
    idempotency_key: str
    order_id: str
    payment_reference: str
    amount_minor: int
    currency: str
    payload_hash: str
    status: str
    created_at: str


class _ProviderStore:
    """Thread-safe in-memory payment provider ledger."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_key: dict[str, dict[str, Any]] = {}
        self._by_ref: dict[str, dict[str, Any]] = {}
        self._transient_503_seen: set[str] = set()

    def reset(self) -> None:
        with self._lock:
            self._by_key.clear()
            self._by_ref.clear()
            self._transient_503_seen.clear()

    def list_all(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._by_key.values())

    def get_by_key(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            return self._by_key.get(key)

    def get_by_ref(self, ref: str) -> dict[str, Any] | None:
        with self._lock:
            return self._by_ref.get(ref)

    def process_refund(self, req: ProviderRefundRequest) -> tuple[dict[str, Any], bool]:
        with self._lock:
            existing = self._by_key.get(req.idempotency_key)
            if existing is not None:
                if existing["payload_hash"] != req.payload_hash or existing["amount_minor"] != req.amount_minor:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "error_code": "IDEMPOTENCY_PAYLOAD_MISMATCH",
                            "message": "Idempotency key already used with a different payload.",
                        },
                    )
                return existing, True

            if req.simulate_503 and req.idempotency_key not in self._transient_503_seen:
                self._transient_503_seen.add(req.idempotency_key)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={
                        "error_code": "PROVIDER_TEMPORARY_UNAVAILABLE",
                        "retryable": True,
                        "message": "Simulated transient 503 before refund acceptance.",
                    },
                )

            ref = f"prov_ref_{uuid.uuid4().hex[:12]}"
            record = {
                "provider_reference": ref,
                "idempotency_key": req.idempotency_key,
                "order_id": req.order_id,
                "payment_reference": req.payment_reference,
                "amount_minor": req.amount_minor,
                "currency": req.currency,
                "payload_hash": req.payload_hash,
                "status": "succeeded",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            self._by_key[req.idempotency_key] = record
            self._by_ref[ref] = record

            if req.simulate_timeout:
                # Realistic partial failure: provider accepted & recorded the refund,
                # but gateway times out before delivering the response to the caller!
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail={
                        "error_code": "GATEWAY_TIMEOUT_AFTER_ACCEPT",
                        "retryable": False,
                        "message": "Gateway timed out after upstream processing.",
                    },
                )

            return record, False


provider_store = _ProviderStore()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "mock-payment-provider"}


@app.post("/v1/refunds")
def create_refund(req: ProviderRefundRequest) -> dict[str, Any]:
    record, replayed = provider_store.process_refund(req)
    return {**record, "replayed": replayed}


@app.get("/v1/refunds/by-key/{idempotency_key}")
def get_refund_by_key(idempotency_key: str) -> dict[str, Any]:
    record = provider_store.get_by_key(idempotency_key)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "REFUND_NOT_FOUND", "message": "No refund recorded for key."},
        )
    return record


@app.get("/v1/refunds/{provider_reference}")
def get_refund_by_ref(provider_reference: str) -> dict[str, Any]:
    record = provider_store.get_by_ref(provider_reference)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "REFUND_NOT_FOUND", "message": "Unknown provider reference."},
        )
    return record


@app.get("/v1/ledger")
def list_ledger() -> dict[str, Any]:
    items = provider_store.list_all()
    return {"count": len(items), "refunds": items}


@app.post("/v1/reset")
def reset_ledger() -> dict[str, str]:
    provider_store.reset()
    return {"status": "reset"}
