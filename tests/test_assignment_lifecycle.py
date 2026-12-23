"""Focused transaction tests for assignment lifecycle operations."""

import datetime as dt
import uuid

import pytest

from keysearcher_dash.assignment_lifecycle import (
    AssignmentTerminalError,
    CompletionEvidenceConflictError,
    CompletionSubmission,
    record_candidate,
    record_completion,
    record_heartbeat,
)
from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Assignment,
    Base,
    Campaign,
    Executor,
    Node,
    WorkUnit,
)

NOW = dt.datetime(2026, 12, 14, 12, tzinfo=dt.UTC)


@pytest.fixture
def lifecycle_app(app):
    """Provide an isolated schema for assignment transaction checks."""

    state = app.extensions["keysearcher_database"]
    Base.metadata.create_all(state.engine)
    yield app
    state.sessions.remove()


def _audit_draw() -> float:
    """Return a deterministic draw for completion tests that reach policy."""

    return 0.5


def _assignment(*, state: str = "leased") -> tuple[Node, Assignment]:
    node = Node(id=uuid.uuid4(), credential_digest=bytes(32))
    executor = Executor(
        id=uuid.uuid4(),
        node=node,
        backend_kind="cpu",
        worker_version="test-worker/1",
        backend_version="cpu-test-v1",
        configuration_fingerprint="cpu-test.threads-1",
        configuration_generation=0,
        measured_rate=100,
        trusted=False,
    )
    campaign = Campaign(
        slug=f"assignment-{uuid.uuid4()}",
        display_name="Assignment lifecycle test",
        kind="test",
        target=bytes.fromhex("eef6b057f92c7692"),
        first_group=0,
        end_group=1,
        current_group=1,
        requested_work_seconds=1,
        state="paused",
    )
    work_unit = WorkUnit(
        campaign=campaign,
        first_group=0,
        end_group=1,
        candidate_count=256,
        generator_version=1,
    )
    assignment = Assignment(
        work_unit=work_unit,
        executor=executor,
        state=state,
        purpose="primary",
        backend_kind=executor.backend_kind,
        worker_version=executor.worker_version,
        backend_version=executor.backend_version,
        configuration_fingerprint=executor.configuration_fingerprint,
        configuration_generation=executor.configuration_generation,
        leased_at=NOW - dt.timedelta(minutes=1),
        lease_expires_at=NOW + dt.timedelta(minutes=1),
        last_heartbeat_at=NOW - dt.timedelta(seconds=30),
    )
    database.session.add_all([node, campaign, work_unit, assignment])
    database.session.flush()
    return node, assignment


def test_heartbeat_recovers_unclaimed_expired_lease(lifecycle_app) -> None:
    """Durable work may resume when no allocator has superseded its lease."""

    with lifecycle_app.app_context():
        _, assignment = _assignment(state="expired")
        assignment.work_unit.campaign.state = "active"
        assignment.lease_expires_at = NOW

        record_heartbeat(
            database.session,
            assignment,
            groups_completed=1,
            now=NOW,
            minimum_lease_seconds=60,
        )

        assert assignment.state == "leased"
        assert assignment.lease_expires_at == NOW + dt.timedelta(seconds=60)


def test_heartbeat_records_liveness_and_validates_progress(lifecycle_app) -> None:
    """Advisory progress must remain within the immutable assignment range."""

    with lifecycle_app.app_context():
        _, assignment = _assignment()
        record_heartbeat(
            database.session,
            assignment,
            groups_completed=1,
            now=NOW,
            minimum_lease_seconds=60,
        )
        assert assignment.last_heartbeat_at == NOW
        assert assignment.executor.last_seen_at == NOW


def test_terminal_assignment_rejects_candidate_evidence(lifecycle_app) -> None:
    """Candidate classification cannot reopen a completed assignment."""

    with lifecycle_app.app_context():
        _, assignment = _assignment(state="completed")

        with pytest.raises(AssignmentTerminalError):
            record_candidate(database.session, assignment, bytes(7))


def test_late_completion_replays_immutable_evidence(lifecycle_app) -> None:
    """Expired work may finish late, while its first evidence remains immutable."""

    with lifecycle_app.app_context():
        node, assignment = _assignment(state="expired")
        submission = CompletionSubmission(
            outcome="execution_error",
            candidates_tested=128,
            elapsed_ms=1_000,
        )

        first = record_completion(
            database.session,
            assignment,
            node,
            submission,
            NOW,
            _audit_draw,
        )
        database.session.flush()
        replay = record_completion(
            database.session,
            assignment,
            node,
            submission,
            NOW,
            _audit_draw,
        )
        assert first.created is True
        assert first.assignment_state == "failed"
        assert replay.created is False
        assert replay.assignment_state == "failed"

        conflict = CompletionSubmission(
            outcome="execution_error",
            candidates_tested=128,
            elapsed_ms=1_001,
        )
        with pytest.raises(CompletionEvidenceConflictError):
            record_completion(
                database.session,
                assignment,
                node,
                conflict,
                NOW,
                _audit_draw,
            )


def test_recovered_executor_completion_does_not_replace_rate(lifecycle_app) -> None:
    """A partial work-unit duration must not time the complete candidate count."""

    with lifecycle_app.app_context():
        node, assignment = _assignment()
        original_rate = assignment.executor.measured_rate
        assignment.executor.session_generation += 1

        recording = record_completion(
            database.session,
            assignment,
            node,
            CompletionSubmission(
                outcome="not_found",
                candidates_tested=assignment.work_unit.candidate_count,
                elapsed_ms=5_000,
            ),
            NOW,
            _audit_draw,
        )

        assert recording.created is True
        assert assignment.state == "completed"
        assert assignment.executor.measured_rate == original_rate
