"""Transactional executor configuration and diagnostic lifecycle operations.

The worker HTTP adapter owns authentication, request syntax, idempotency and
commit or rollback. Functions in this module receive an explicit SQLAlchemy
session and clock value, mutate that transaction without committing, and return
small domain outcomes that the adapter can serialize. Executor rows are locked
here when configuration identity may change; callers that pass an existing
executor must already hold its row lock.
"""

import datetime as dt
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from keysearcher_dash.diagnostics import DIAGNOSTIC_VECTORS, DiagnosticVector
from keysearcher_dash.models import Campaign, DiagnosticResult, Executor


class ExecutorIdentityConflictError(RuntimeError):
    """An executor UUID is already owned by another node."""


class DiagnosticFailedError(RuntimeError):
    """A failed result blocks the current executor configuration."""


class DiagnosticEvidenceConflictError(RuntimeError):
    """Submitted evidence conflicts with immutable diagnostic state."""


@dataclass(frozen=True)
class ExecutorConfiguration:
    """The complete compute identity that defines one executor generation."""

    backend_kind: str
    worker_version: str
    backend_version: str
    configuration_fingerprint: str


@dataclass(frozen=True)
class ExecutorRegistration:
    """The registered executor and whether this transaction created it.

    Every accepted, non-idempotent registration starts a new executor session.
    The generation is intentionally server-owned: clients keep durable executor
    identities, while the server decides whether assignment timing spans a
    process or backend-recovery boundary.
    """

    executor: Executor
    created: bool


@dataclass(frozen=True)
class DiagnosticGate:
    """A pending known-answer vector and optional active campaign context."""

    vector: DiagnosticVector
    active_campaign_id: uuid.UUID | None


@dataclass(frozen=True)
class DiagnosticSubmission:
    """Validated diagnostic evidence for one executor generation."""

    configuration_generation: int
    outcome: str
    candidate: bytes | None


@dataclass(frozen=True)
class DiagnosticRecording:
    """The stable result of recording or replaying diagnostic evidence."""

    passed: bool
    created: bool


DiagnosticChoice = Callable[[list[DiagnosticVector]], DiagnosticVector]


def register_executor_configuration(
    session: Session,
    node_id: uuid.UUID,
    executor_id: uuid.UUID,
    configuration: ExecutorConfiguration,
    now: dt.datetime,
    *,
    hardware_model: str | None = None,
) -> ExecutorRegistration:
    """Create or update one executor while holding its configuration row lock.

    A change to any compute-identity field advances the generation and clears
    the benchmark. This forces the new configuration through benchmark and
    diagnostic qualification before it can receive campaign work.
    """

    executor = session.get(Executor, executor_id, with_for_update=True)
    if executor is None:
        executor = Executor(
            id=executor_id,
            node_id=node_id,
            backend_kind=configuration.backend_kind,
            worker_version=configuration.worker_version,
            backend_version=configuration.backend_version,
            configuration_fingerprint=configuration.configuration_fingerprint,
            hardware_model=hardware_model,
            configuration_generation=0,
            session_generation=1,
            trusted=False,
        )
        session.add(executor)
        return ExecutorRegistration(executor=executor, created=True)

    if executor.node_id != node_id:
        raise ExecutorIdentityConflictError("executor identity belongs to another node")

    executor.session_generation += 1
    configuration_changed = (
        executor.backend_kind != configuration.backend_kind
        or executor.worker_version != configuration.worker_version
        or executor.backend_version != configuration.backend_version
        or executor.configuration_fingerprint != configuration.configuration_fingerprint
    )
    executor.backend_kind = configuration.backend_kind
    executor.worker_version = configuration.worker_version
    executor.backend_version = configuration.backend_version
    executor.configuration_fingerprint = configuration.configuration_fingerprint
    # Presentation metadata is deliberately not part of compute identity. A
    # corrected product label must not invalidate benchmark or diagnostic work.
    executor.hardware_model = hardware_model
    if configuration_changed:
        executor.configuration_generation += 1
        executor.measured_rate = None
    executor.last_seen_at = now
    return ExecutorRegistration(executor=executor, created=False)


def record_benchmark(executor: Executor, rate: int, now: dt.datetime) -> None:
    """Apply a validated benchmark to a locked executor row."""

    executor.measured_rate = rate
    executor.last_seen_at = now


def choose_pending_diagnostic(
    session: Session,
    executor: Executor,
    choose_vector: DiagnosticChoice,
) -> DiagnosticGate | None:
    """Return the next active diagnostic, or allow ordinary work.

    Any failed result for the current generation blocks work. Superseded vector
    results remain valid evidence but do not satisfy the active-vector gate.
    """

    diagnostic_results = session.scalars(
        select(DiagnosticResult).where(
            DiagnosticResult.executor_id == executor.id,
            DiagnosticResult.configuration_generation
            == executor.configuration_generation,
        )
    ).all()
    failed = next((result for result in diagnostic_results if not result.passed), None)
    if failed is not None:
        raise DiagnosticFailedError(
            f"diagnostic {failed.vector_id} failed for this executor configuration"
        )

    completed_vectors = {result.vector_id for result in diagnostic_results}
    pending_vectors = [
        vector
        for vector in DIAGNOSTIC_VECTORS
        if vector.vector_id not in completed_vectors
    ]
    if not pending_vectors:
        return None

    active_campaign_id = session.scalar(
        select(Campaign.id).where(Campaign.state == "active")
    )
    return DiagnosticGate(
        vector=choose_vector(pending_vectors),
        active_campaign_id=active_campaign_id,
    )


def record_diagnostic_result(
    session: Session,
    executor: Executor,
    vector: DiagnosticVector,
    submission: DiagnosticSubmission,
    now: dt.datetime,
) -> DiagnosticRecording:
    """Record immutable evidence for a locked executor configuration.

    The caller owns the transaction. Repeating byte-equivalent evidence returns
    the stored result; stale generations and differing evidence raise a domain
    conflict without changing the session.
    """

    if submission.configuration_generation != executor.configuration_generation:
        raise DiagnosticEvidenceConflictError(
            "executor configuration changed while the diagnostic was running"
        )

    existing = session.scalar(
        select(DiagnosticResult).where(
            DiagnosticResult.executor_id == executor.id,
            DiagnosticResult.configuration_generation
            == submission.configuration_generation,
            DiagnosticResult.vector_id == vector.vector_id,
        )
    )
    if existing is not None:
        if (
            existing.reported_outcome != submission.outcome
            or existing.reported_candidate != submission.candidate
        ):
            raise DiagnosticEvidenceConflictError(
                "diagnostic already has different immutable evidence"
            )
        return DiagnosticRecording(passed=existing.passed, created=False)

    if vector.expected_candidate is None:
        passed = submission.outcome == "not_found"
    else:
        passed = (
            submission.outcome == "candidate_reported"
            and submission.candidate == vector.expected_candidate
        )
    session.add(
        DiagnosticResult(
            executor=executor,
            configuration_generation=submission.configuration_generation,
            backend_version=executor.backend_version,
            configuration_fingerprint=executor.configuration_fingerprint,
            vector_id=vector.vector_id,
            reported_outcome=submission.outcome,
            reported_candidate=submission.candidate,
            passed=passed,
            completed_at=now,
        )
    )
    executor.last_seen_at = now
    return DiagnosticRecording(passed=passed, created=True)
