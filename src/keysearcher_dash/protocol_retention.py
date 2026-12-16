"""Retention and aggregation policy for worker protocol bookkeeping.

Durable mutation outcomes must outlive delayed client retries, while heartbeat
outcomes cover only short liveness retries. Retaining either forever would make
a public mutation endpoint an unbounded storage sink. Security events have a
longer forensic lifetime and repeated conflicts in one scope are coalesced so
event recording cannot itself amplify an abuse attempt.
"""

import datetime as dt
import uuid
from dataclasses import dataclass

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import Session

from keysearcher_dash.models import IdempotencyRecord, SecurityEvent


@dataclass(frozen=True)
class PrunedProtocolRecords:
    """Deleted row counts returned by one retention transaction."""

    idempotency_records: int
    security_events: int


def record_security_event(
    session: Session,
    *,
    node_id: uuid.UUID | None,
    event_type: str,
    scope: str,
    detail: str,
    now: dt.datetime,
    coalesce_seconds: int,
) -> bool:
    """Record at most one matching node/scope event per coalescing interval."""

    interval_start = now - dt.timedelta(seconds=coalesce_seconds)
    recent_event = session.scalar(
        select(SecurityEvent.id).where(
            SecurityEvent.node_id == node_id,
            SecurityEvent.event_type == event_type,
            SecurityEvent.scope == scope,
            SecurityEvent.created_at >= interval_start,
        )
    )
    if recent_event is not None:
        return False
    session.add(
        SecurityEvent(
            node_id=node_id,
            event_type=event_type,
            scope=scope,
            detail=detail,
            created_at=now,
        )
    )
    return True


def prune_protocol_records(
    session: Session,
    *,
    now: dt.datetime,
    idempotency_retention_days: int,
    heartbeat_idempotency_retention_hours: int,
    security_event_retention_days: int,
) -> PrunedProtocolRecords:
    """Delete protocol bookkeeping older than the configured retry/audit windows.

    Heartbeats are harmless liveness updates and are retried over a short
    interval, so their stored responses have a shorter lifetime than allocation,
    completion and candidate-report outcomes that protect durable mutations.
    """

    idempotency_cutoff = now - dt.timedelta(days=idempotency_retention_days)
    heartbeat_cutoff = now - dt.timedelta(hours=heartbeat_idempotency_retention_hours)
    security_cutoff = now - dt.timedelta(days=security_event_retention_days)
    idempotency_result = session.execute(
        delete(IdempotencyRecord).where(
            or_(
                IdempotencyRecord.created_at < idempotency_cutoff,
                and_(
                    IdempotencyRecord.scope.startswith("heartbeat:"),
                    IdempotencyRecord.created_at < heartbeat_cutoff,
                ),
            )
        )
    )
    security_result = session.execute(
        delete(SecurityEvent).where(SecurityEvent.created_at < security_cutoff)
    )
    return PrunedProtocolRecords(
        idempotency_records=idempotency_result.rowcount,
        security_events=security_result.rowcount,
    )
