"""Tamper-evident SHA-256 hash-chained audit logging with automatic PII redaction."""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import compute_canonical_hash, redact_payload
from app.db.models import AuditEvent

GENESIS_HASH = "0" * 64


def record_audit_event(
    db: Session,
    *,
    run_id: str,
    actor: str,
    actor_role: str,
    event_type: str,
    payload: dict[str, Any],
) -> AuditEvent:
    """Append an immutable, hash-chained, PII-redacted audit record."""
    last = db.execute(
        select(AuditEvent)
        .where(AuditEvent.run_id == run_id)
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .limit(1)
    ).scalar_one_or_none()

    prev_hash = last.event_hash if last is not None else GENESIS_HASH
    redacted = redact_payload(payload)
    event_id = f"evt_{uuid.uuid4().hex[:14]}"
    event_hash = compute_canonical_hash(
        {
            "id": event_id,
            "run_id": run_id,
            "actor": actor,
            "actor_role": actor_role,
            "event_type": event_type,
            "redacted_payload": redacted,
            "prev_hash": prev_hash,
        }
    )

    event = AuditEvent(
        id=event_id,
        run_id=run_id,
        actor=actor,
        actor_role=actor_role,
        event_type=event_type,
        redacted_payload=redacted,
        prev_hash=prev_hash,
        event_hash=event_hash,
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


def verify_audit_chain(db: Session, run_id: str) -> dict[str, Any]:
    """Verify SHA-256 hash continuity across all audit events for a run."""
    events = db.execute(
        select(AuditEvent)
        .where(AuditEvent.run_id == run_id)
        .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
    ).scalars().all()

    expected_prev = GENESIS_HASH
    for idx, evt in enumerate(events):
        if evt.prev_hash != expected_prev:
            return {
                "valid": False,
                "event_count": len(events),
                "broken_at_index": idx,
                "broken_event_id": evt.id,
            }
        recomputed = compute_canonical_hash(
            {
                "id": evt.id,
                "run_id": evt.run_id,
                "actor": evt.actor,
                "actor_role": evt.actor_role,
                "event_type": evt.event_type,
                "redacted_payload": evt.redacted_payload,
                "prev_hash": evt.prev_hash,
            }
        )
        if evt.event_hash != recomputed:
            return {
                "valid": False,
                "event_count": len(events),
                "broken_at_index": idx,
                "broken_event_id": evt.id,
            }
        expected_prev = evt.event_hash

    return {"valid": True, "event_count": len(events), "head_hash": expected_prev}
