"""Authentication, RBAC, PII redaction, and tamper-evident SHA-256 audit helpers."""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app.config import get_settings

RoleType = Literal["customer", "reviewer", "admin"]

bearer_scheme = HTTPBearer(auto_error=False)

_EMAIL_RE = re.compile(r"([a-zA-Z0-9_.+-]+)@([a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)")
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,16}\b")
_PHONE_RE = re.compile(r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b")
_SECRET_KEYS = {"authorization", "token", "secret", "password", "api_key", "card_number"}


class AuthenticatedActor(BaseModel):
    """Server-verified identity extracted from JWT or dev header."""

    subject: str
    role: RoleType
    customer_id: str | None = None
    display_name: str = ""


def create_access_token(
    subject: str,
    role: RoleType,
    customer_id: str | None = None,
    display_name: str = "",
    expires_minutes: int = 480,
) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": subject,
        "role": role,
        "customer_id": customer_id,
        "name": display_name,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=expires_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> AuthenticatedActor:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm]
        )
        return AuthenticatedActor(
            subject=str(payload["sub"]),
            role=payload["role"],
            customer_id=payload.get("customer_id"),
            display_name=str(payload.get("name", "")),
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired bearer token: {exc}",
        ) from exc


def get_current_actor(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthenticatedActor:
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Provide a valid Bearer token.",
        )
    return decode_access_token(credentials.credentials)


def require_reviewer(
    actor: AuthenticatedActor = Depends(get_current_actor),
) -> AuthenticatedActor:
    if actor.role not in {"reviewer", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Reviewer or admin privileges required for this operation.",
        )
    return actor


def require_admin(
    actor: AuthenticatedActor = Depends(get_current_actor),
) -> AuthenticatedActor:
    if actor.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required for this operation.",
        )
    return actor


def compute_canonical_hash(data: Any) -> str:
    """Deterministic SHA-256 hash over canonical JSON for proposal binding & audit chaining."""
    serialized = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def redact_string(value: str) -> str:
    masked = _EMAIL_RE.sub(lambda m: f"{m.group(1)[:2]}***@{m.group(2)}", value)
    masked = _CARD_RE.sub("****-****-****-XXXX", masked)
    masked = _PHONE_RE.sub("***-***-XXXX", masked)
    return masked


def redact_payload(payload: Any) -> Any:
    """Recursively mask PII and secret fields before storing audit events."""
    if isinstance(payload, dict):
        cleaned: dict[str, Any] = {}
        for k, v in payload.items():
            if str(k).lower() in _SECRET_KEYS:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_payload(v)
        return cleaned
    if isinstance(payload, list):
        return [redact_payload(item) for item in payload]
    if isinstance(payload, str):
        return redact_string(payload)
    return payload
