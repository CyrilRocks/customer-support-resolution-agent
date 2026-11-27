"""Mock Shipping & Replacement Dispatch API with fault simulation."""

import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field

app = FastAPI(title="Mock Shipping & Carrier API", version="1.0.0")


class ReplacementDispatchRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=4)
    order_id: str
    product_id: str
    quantity: int = Field(default=1, ge=1)
    shipping_address_summary: str = ""


class _ShippingStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._replacements: dict[str, dict[str, Any]] = {}
        self.force_down: bool = False

    def reset(self) -> None:
        with self._lock:
            self._replacements.clear()
            self.force_down = False

    def dispatch_replacement(self, req: ReplacementDispatchRequest) -> tuple[dict[str, Any], bool]:
        with self._lock:
            if self.force_down:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={"error_code": "CARRIER_API_DOWN", "retryable": True},
                )
            existing = self._replacements.get(req.idempotency_key)
            if existing is not None:
                return existing, True
            rec = {
                "shipment_reference": f"repl_ship_{uuid.uuid4().hex[:10]}",
                "tracking_number": f"1ZREPL{uuid.uuid4().hex[:10].upper()}",
                "carrier": "UPS",
                "idempotency_key": req.idempotency_key,
                "order_id": req.order_id,
                "product_id": req.product_id,
                "quantity": req.quantity,
                "status": "label_created",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            self._replacements[req.idempotency_key] = rec
            return rec, False

    def list_replacements(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._replacements.values())


shipping_store = _ShippingStore()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "mock-shipping-api"}


@app.post("/v1/replacements")
def create_replacement(req: ReplacementDispatchRequest) -> dict[str, Any]:
    rec, replayed = shipping_store.dispatch_replacement(req)
    return {**rec, "replayed": replayed}


@app.get("/v1/replacements")
def get_replacements() -> dict[str, Any]:
    items = shipping_store.list_replacements()
    return {"count": len(items), "replacements": items}


@app.post("/v1/reset")
def reset_shipping() -> dict[str, str]:
    shipping_store.reset()
    return {"status": "reset"}
