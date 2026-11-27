"""Resilient clients for Payment and Shipping services (in-process direct/ASGI or HTTP)."""

from typing import Any

import httpx
from fastapi import HTTPException

from app.config import get_settings
from mock_services.payments.server import ProviderRefundRequest, provider_store
from mock_services.shipping.server import ReplacementDispatchRequest, shipping_store


class PaymentClientError(Exception):
    """Structured error raised by payment gateway calls."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        uncertain: bool = False,
        retryable: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.uncertain = uncertain
        self.retryable = retryable
        self.status_code = status_code


def _map_http_status(status_code: int, text: str) -> PaymentClientError:
    if status_code == 504:
        return PaymentClientError(
            "Payment gateway 504 timeout after request submission; reconciliation required.",
            error_code="GATEWAY_TIMEOUT_AFTER_ACCEPT",
            uncertain=True,
            retryable=False,
            status_code=504,
        )
    if status_code == 503:
        return PaymentClientError(
            "Payment service temporarily unavailable (503).",
            error_code="PROVIDER_TEMPORARY_UNAVAILABLE",
            uncertain=False,
            retryable=True,
            status_code=503,
        )
    if status_code == 409:
        return PaymentClientError(
            "Idempotency key conflict: payload mismatch.",
            error_code="IDEMPOTENCY_PAYLOAD_MISMATCH",
            uncertain=False,
            retryable=False,
            status_code=409,
        )
    return PaymentClientError(
        f"Payment service rejected request ({status_code}): {text}",
        error_code="PROVIDER_REJECTED",
        uncertain=False,
        retryable=False,
        status_code=status_code,
    )


def call_provider_refund(
    *,
    idempotency_key: str,
    order_id: str,
    payment_reference: str,
    amount_minor: int,
    currency: str,
    payload_hash: str,
    simulate_timeout: bool = False,
    simulate_503: bool = False,
) -> dict[str, Any]:
    """Call mock payment provider with stable idempotency key."""
    settings = get_settings()
    payload = {
        "idempotency_key": idempotency_key,
        "order_id": order_id,
        "payment_reference": payment_reference,
        "amount_minor": amount_minor,
        "currency": currency,
        "payload_hash": payload_hash,
        "simulate_timeout": simulate_timeout,
        "simulate_503": simulate_503,
    }
    if settings.payment_service_mode == "inprocess":
        try:
            req_model = ProviderRefundRequest(
                idempotency_key=idempotency_key,
                order_id=order_id,
                payment_reference=payment_reference,
                amount_minor=amount_minor,
                currency=currency,
                payload_hash=payload_hash,
                simulate_timeout=simulate_timeout,
                simulate_503=simulate_503,
            )
            record, replayed = provider_store.process_refund(req_model)
            return {**record, "replayed": replayed}
        except HTTPException as exc:
            raise _map_http_status(exc.status_code, str(exc.detail)) from exc

    try:
        with httpx.Client(
            base_url=settings.payment_service_url,
            timeout=settings.payment_timeout_seconds,
        ) as client:
            resp = client.post("/v1/refunds", json=payload)
    except httpx.TimeoutException as exc:
        raise PaymentClientError(
            "Payment gateway timed out; outcome uncertain.",
            error_code="PAYMENT_GATEWAY_TIMEOUT",
            uncertain=True,
            retryable=False,
        ) from exc
    except httpx.RequestError as exc:
        raise PaymentClientError(
            f"Payment network transport error: {exc}",
            error_code="PAYMENT_TRANSPORT_ERROR",
            uncertain=True,
            retryable=True,
        ) from exc

    if resp.status_code >= 400:
        raise _map_http_status(resp.status_code, resp.text)
    return resp.json()


def query_provider_refund_by_key(idempotency_key: str) -> dict[str, Any] | None:
    """Lookup an existing refund operation at the provider by idempotency key."""
    settings = get_settings()
    if settings.payment_service_mode == "inprocess":
        return provider_store.get_by_key(idempotency_key)

    with httpx.Client(
        base_url=settings.payment_service_url,
        timeout=settings.payment_timeout_seconds,
    ) as client:
        resp = client.get(f"/v1/refunds/by-key/{idempotency_key}")
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


def list_provider_ledger() -> dict[str, Any]:
    settings = get_settings()
    if settings.payment_service_mode == "inprocess":
        items = provider_store.list_all()
        return {"count": len(items), "refunds": items}

    with httpx.Client(
        base_url=settings.payment_service_url,
        timeout=settings.payment_timeout_seconds,
    ) as client:
        resp = client.get("/v1/ledger")
    resp.raise_for_status()
    return resp.json()


def call_shipping_replacement(
    *,
    idempotency_key: str,
    order_id: str,
    product_id: str,
    quantity: int,
    shipping_address_summary: str,
) -> dict[str, Any]:
    settings = get_settings()
    payload = {
        "idempotency_key": idempotency_key,
        "order_id": order_id,
        "product_id": product_id,
        "quantity": quantity,
        "shipping_address_summary": shipping_address_summary,
    }
    if settings.shipping_service_mode == "inprocess":
        repl_model = ReplacementDispatchRequest(
            idempotency_key=idempotency_key,
            order_id=order_id,
            product_id=product_id,
            quantity=quantity,
            shipping_address_summary=shipping_address_summary,
        )
        rec, replayed = shipping_store.dispatch_replacement(repl_model)
        return {**rec, "replayed": replayed}

    with httpx.Client(
        base_url=settings.shipping_service_url,
        timeout=settings.payment_timeout_seconds,
    ) as client:
        resp = client.post("/v1/replacements", json=payload)
    if resp.status_code >= 400:
        raise RuntimeError(f"Shipping API error {resp.status_code}: {resp.text}")
    return resp.json()
