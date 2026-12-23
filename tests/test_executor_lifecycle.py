"""Focused transaction tests for executor configuration and diagnostics."""

import datetime as dt
import uuid

import pytest

from keysearcher_dash.database import database
from keysearcher_dash.diagnostics import DIAGNOSTIC_BY_ID, DiagnosticVector
from keysearcher_dash.executor_lifecycle import (
    DiagnosticEvidenceConflictError,
    DiagnosticFailedError,
    DiagnosticSubmission,
    ExecutorConfiguration,
    ExecutorIdentityConflictError,
    choose_pending_diagnostic,
    record_diagnostic_result,
    register_executor_configuration,
)
from keysearcher_dash.models import Base, Node

NOW = dt.datetime(2026, 12, 14, 12, tzinfo=dt.UTC)


@pytest.fixture
def lifecycle_app(app):
    """Provide an isolated schema for service-level transaction checks."""

    state = app.extensions["keysearcher_database"]
    Base.metadata.create_all(state.engine)
    yield app
    state.sessions.remove()


def _node() -> Node:
    node = Node(id=uuid.uuid4(), credential_digest=bytes(32))
    database.session.add(node)
    database.session.flush()
    return node


def _configuration(fingerprint: str = "cpu-test.threads-1") -> ExecutorConfiguration:
    return ExecutorConfiguration(
        backend_kind="cpu",
        worker_version="test-worker/1",
        backend_version="cpu-test-v1",
        configuration_fingerprint=fingerprint,
    )


def _choose_first(values: list[DiagnosticVector]) -> DiagnosticVector:
    """Choose deterministically where a test does not exercise random policy."""

    return values[0]


def test_configuration_change_advances_generation_and_resets_benchmark(
    lifecycle_app,
) -> None:
    """Only a changed compute identity invalidates qualification state."""

    with lifecycle_app.app_context():
        node = _node()
        executor_id = uuid.uuid4()
        created = register_executor_configuration(
            database.session,
            node.id,
            executor_id,
            _configuration(),
            NOW,
        )
        database.session.flush()
        created.executor.measured_rate = 100
        assert created.executor.session_generation == 1

        unchanged = register_executor_configuration(
            database.session,
            node.id,
            executor_id,
            _configuration(),
            NOW,
        )
        assert unchanged.created is False
        assert unchanged.executor.configuration_generation == 0
        assert unchanged.executor.session_generation == 2
        assert unchanged.executor.measured_rate == 100

        changed = register_executor_configuration(
            database.session,
            node.id,
            executor_id,
            _configuration("cpu-test.threads-2"),
            NOW,
        )
        assert changed.executor.configuration_generation == 1
        assert changed.executor.session_generation == 3
        assert changed.executor.measured_rate is None


def test_hardware_model_change_preserves_executor_qualification(lifecycle_app) -> None:
    """Correcting public presentation metadata must not alter compute identity."""

    with lifecycle_app.app_context():
        node = _node()
        executor_id = uuid.uuid4()
        created = register_executor_configuration(
            database.session,
            node.id,
            executor_id,
            _configuration(),
            NOW,
            hardware_model="NVIDIA RTX 3060",
        )
        database.session.flush()
        created.executor.measured_rate = 12_000_000

        updated = register_executor_configuration(
            database.session,
            node.id,
            executor_id,
            _configuration(),
            NOW,
            hardware_model="NVIDIA GeForce RTX 3060",
        )

        assert updated.executor.hardware_model == "NVIDIA GeForce RTX 3060"
        assert updated.executor.configuration_generation == 0
        assert updated.executor.measured_rate == 12_000_000


def test_executor_identity_cannot_move_between_nodes(lifecycle_app) -> None:
    """Ownership conflicts are detected inside the locked transaction."""

    with lifecycle_app.app_context():
        owner = _node()
        other_node = _node()
        executor_id = uuid.uuid4()
        register_executor_configuration(
            database.session, owner.id, executor_id, _configuration(), NOW
        )
        database.session.flush()

        with pytest.raises(ExecutorIdentityConflictError):
            register_executor_configuration(
                database.session,
                other_node.id,
                executor_id,
                _configuration(),
                NOW,
            )


def test_diagnostic_evidence_is_generation_bound_and_immutable(lifecycle_app) -> None:
    """Equivalent replay succeeds; stale or different evidence is rejected."""

    with lifecycle_app.app_context():
        node = _node()
        registration = register_executor_configuration(
            database.session,
            node.id,
            uuid.uuid4(),
            _configuration(),
            NOW,
        )
        executor = registration.executor
        database.session.flush()
        vector = DIAGNOSTIC_BY_ID["known-positive-v2"]
        evidence = DiagnosticSubmission(
            configuration_generation=0,
            outcome="candidate_reported",
            candidate=vector.expected_candidate,
        )

        first = record_diagnostic_result(
            database.session, executor, vector, evidence, NOW
        )
        database.session.flush()
        replay = record_diagnostic_result(
            database.session, executor, vector, evidence, NOW
        )
        assert first.created is True
        assert replay.created is False
        assert replay.passed is True

        conflicting = DiagnosticSubmission(
            configuration_generation=0,
            outcome="not_found",
            candidate=None,
        )
        with pytest.raises(DiagnosticEvidenceConflictError):
            record_diagnostic_result(
                database.session, executor, vector, conflicting, NOW
            )

        executor.configuration_generation = 1
        with pytest.raises(DiagnosticEvidenceConflictError):
            record_diagnostic_result(database.session, executor, vector, evidence, NOW)


def test_failed_diagnostic_blocks_current_generation(lifecycle_app) -> None:
    """Qualification lookup reports stored failure before choosing new work."""

    with lifecycle_app.app_context():
        node = _node()
        executor = register_executor_configuration(
            database.session,
            node.id,
            uuid.uuid4(),
            _configuration(),
            NOW,
        ).executor
        database.session.flush()
        vector = DIAGNOSTIC_BY_ID["known-positive-v2"]
        record_diagnostic_result(
            database.session,
            executor,
            vector,
            DiagnosticSubmission(
                configuration_generation=0,
                outcome="not_found",
                candidate=None,
            ),
            NOW,
        )
        database.session.flush()

        with pytest.raises(DiagnosticFailedError):
            choose_pending_diagnostic(database.session, executor, _choose_first)
