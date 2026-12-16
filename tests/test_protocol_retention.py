"""Storage-boundary tests for worker protocol bookkeeping."""

import datetime as dt
import uuid

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from keysearcher_dash.models import Base, IdempotencyRecord, SecurityEvent
from keysearcher_dash.protocol_retention import (
    prune_protocol_records,
    record_security_event,
)


def _idempotency_record(
    created_at: dt.datetime, scope: str = "benchmark:test"
) -> IdempotencyRecord:
    return IdempotencyRecord(
        scope=scope,
        idempotency_key=uuid.uuid4(),
        request_digest=bytes(32),
        response_status=200,
        response_json="{}",
        created_at=created_at,
    )


def test_conflicts_are_coalesced_by_node_and_scope() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = dt.datetime(2026, 12, 14, 12, tzinfo=dt.UTC)
    node_id = uuid.uuid4()

    with Session(engine) as session:
        assert record_security_event(
            session,
            node_id=node_id,
            event_type="idempotency_conflict",
            scope="benchmark:test",
            detail='{"idempotency_key":"first"}',
            now=now,
            coalesce_seconds=3600,
        )
        session.commit()
        assert not record_security_event(
            session,
            node_id=node_id,
            event_type="idempotency_conflict",
            scope="benchmark:test",
            detail='{"idempotency_key":"second"}',
            now=now + dt.timedelta(minutes=30),
            coalesce_seconds=3600,
        )
        assert record_security_event(
            session,
            node_id=node_id,
            event_type="idempotency_conflict",
            scope="completion:test",
            detail='{"idempotency_key":"third"}',
            now=now + dt.timedelta(minutes=30),
            coalesce_seconds=3600,
        )
        session.commit()
        assert session.scalar(select(func.count()).select_from(SecurityEvent)) == 2


def test_retention_prunes_only_rows_older_than_each_policy_window() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = dt.datetime(2026, 12, 14, 12, tzinfo=dt.UTC)

    with Session(engine) as session:
        session.add_all(
            [
                _idempotency_record(now - dt.timedelta(days=8)),
                _idempotency_record(now - dt.timedelta(days=6)),
                _idempotency_record(
                    now - dt.timedelta(hours=25), "heartbeat:node:assignment"
                ),
                _idempotency_record(
                    now - dt.timedelta(hours=23), "heartbeat:node:recent"
                ),
                SecurityEvent(
                    event_type="idempotency_conflict",
                    scope="old",
                    created_at=now - dt.timedelta(days=91),
                ),
                SecurityEvent(
                    event_type="idempotency_conflict",
                    scope="recent",
                    created_at=now - dt.timedelta(days=89),
                ),
            ]
        )
        session.commit()
        pruned = prune_protocol_records(
            session,
            now=now,
            idempotency_retention_days=7,
            heartbeat_idempotency_retention_hours=24,
            security_event_retention_days=90,
        )
        session.commit()

        assert pruned.idempotency_records == 2
        assert pruned.security_events == 1
        assert session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 2
        assert session.scalar(select(func.count()).select_from(SecurityEvent)) == 1
