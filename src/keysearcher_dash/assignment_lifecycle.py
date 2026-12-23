"""Transactional assignment heartbeat, candidate and completion operations.

The worker HTTP adapter owns authentication, syntax validation, idempotency and
commit or rollback. This module owns assignment row lookup, lock ordering and
domain state transitions. Functions mutate the supplied SQLAlchemy session but
never commit it, and they consume typed values rather than Flask request data.

Completion takes the campaign lock before the assignment lock, matching the
allocator's order and preventing completion/expiry deadlocks.
"""

import datetime as dt
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.orm import Session, joinedload

from keysearcher_dash.integrity import evaluate_completion
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CandidateReport,
    CompletionResult,
    Executor,
    Node,
    WorkUnit,
)
from keysearcher_dash.reference import reference_verifier
from keysearcher_dash.work_sizing import rate_from_completion


class AssignmentNotActiveError(RuntimeError):
    """A heartbeat targeted an expired or terminal assignment."""


class AssignmentTerminalError(RuntimeError):
    """Candidate evidence targeted a terminal assignment."""


class InvalidHeartbeatError(ValueError):
    """Heartbeat progress lies outside the assigned group range."""


class InvalidCompletionError(ValueError):
    """Completion evidence contradicts its work unit or candidates."""


class CompletionEvidenceConflictError(RuntimeError):
    """Completion evidence differs from an immutable stored result."""


@dataclass(frozen=True)
class CandidateRecording:
    """The classified candidate report and whether it was newly created."""

    report: CandidateReport
    created: bool


@dataclass(frozen=True)
class CompletionSubmission:
    """Validated wire primitives describing one full assignment result."""

    outcome: str
    candidates_tested: int
    elapsed_ms: int


@dataclass(frozen=True)
class CompletionRecording:
    """Stable completion response fields and immutable-evidence creation state."""

    accepted: bool
    assignment_state: str
    validation_state: str
    created: bool


AuditRandomProvider = Callable[[], float]


def find_owned_assignment(
    session: Session,
    node_id: uuid.UUID,
    assignment_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Assignment | None:
    """Load an assignment and its policy context without disclosing ownership."""

    query = (
        select(Assignment)
        .options(
            joinedload(Assignment.executor),
            joinedload(Assignment.work_unit).joinedload(WorkUnit.campaign),
        )
        .where(Assignment.id == assignment_id)
    )
    if for_update:
        query = query.with_for_update(of=Assignment)
    assignment = session.scalar(query)
    if assignment is None or assignment.executor.node_id != node_id:
        return None
    return assignment


def lock_owned_assignment(
    session: Session,
    node_id: uuid.UUID,
    assignment_id: uuid.UUID,
) -> Assignment | None:
    """Lock an owned assignment after first locking its campaign.

    ``None`` deliberately covers both an unknown assignment and ownership
    mismatch. Rows disappearing between the initial lookup and either lock are
    database-integrity failures rather than disclosure-safe not-found results.

    Assignment mutations that can affect scheduling take these locks in the
    allocator's campaign-then-assignment order. This serializes expired-lease
    recovery with reassignment and avoids completion/expiry deadlocks.
    """

    assignment = find_owned_assignment(session, node_id, assignment_id)
    if assignment is None:
        return None
    campaign_id = session.scalar(
        select(Campaign.id)
        .where(Campaign.id == assignment.work_unit.campaign_id)
        .with_for_update()
    )
    if campaign_id is None:
        raise RuntimeError("assignment campaign disappeared while acquiring locks")
    locked_assignment = find_owned_assignment(
        session,
        node_id,
        assignment_id,
        for_update=True,
    )
    if locked_assignment is None:
        raise RuntimeError("assignment disappeared while acquiring locks")
    return locked_assignment


def _recover_expired_assignment(
    session: Session,
    assignment: Assignment,
    now: dt.datetime,
    minimum_lease_seconds: int,
) -> None:
    """Re-lease an expired attempt only while its work is still unclaimed.

    The caller holds the campaign and assignment locks. The campaign lock also
    serializes this check with allocation, so a competing lease cannot appear
    between the queries and the state transition. Reusing the original lease
    duration preserves the scheduler's prediction for long-running work.
    """

    campaign = assignment.work_unit.campaign
    if campaign.state != "active" or assignment.work_unit.validated_at is not None:
        raise AssignmentNotActiveError("assignment is not recoverable")

    competing_work_lease = session.scalar(
        select(Assignment.id)
        .where(
            Assignment.id != assignment.id,
            Assignment.work_unit_id == assignment.work_unit_id,
            Assignment.state == "leased",
        )
        .limit(1)
    )
    competing_executor_lease = session.scalar(
        select(Assignment.id)
        .where(
            Assignment.id != assignment.id,
            Assignment.executor_id == assignment.executor_id,
            Assignment.state == "leased",
        )
        .limit(1)
    )
    if competing_work_lease is not None or competing_executor_lease is not None:
        raise AssignmentNotActiveError("assignment has been superseded")

    original_lease_seconds = max(
        1,
        int((assignment.lease_expires_at - assignment.leased_at).total_seconds()),
    )
    lease_seconds = max(minimum_lease_seconds, original_lease_seconds)
    assignment.state = "leased"
    assignment.lease_expires_at = now + dt.timedelta(seconds=lease_seconds)


def record_heartbeat(
    session: Session,
    assignment: Assignment,
    groups_completed: int,
    now: dt.datetime,
    minimum_lease_seconds: int,
) -> None:
    """Record liveness, safely recovering an unclaimed expired assignment.

    ``groups_completed`` is range-checked even though progress remains advisory;
    authoritative coverage changes only after validated completion evidence.
    The caller must hold the campaign and assignment locks so recovery cannot
    race the allocator's reassignment path.
    """

    validate_heartbeat_progress(assignment, groups_completed)
    if assignment.state == "leased" and assignment.lease_expires_at <= now:
        assignment.state = "expired"
    if assignment.state == "expired":
        _recover_expired_assignment(
            session,
            assignment,
            now,
            minimum_lease_seconds,
        )
    elif assignment.state != "leased":
        raise AssignmentNotActiveError("assignment is not active")
    assignment.last_heartbeat_at = now
    assignment.executor.last_seen_at = now


def validate_heartbeat_progress(
    assignment: Assignment,
    groups_completed: int,
) -> None:
    """Validate advisory progress before the transport idempotency boundary."""

    group_count = assignment.work_unit.end_group - assignment.work_unit.first_group
    if not 0 <= groups_completed <= group_count:
        raise InvalidHeartbeatError("groups_completed is outside the assignment range")


def require_candidate_assignment(assignment: Assignment) -> None:
    """Reject new candidate evidence after the assignment becomes terminal."""

    if assignment.state in {"completed", "failed", "cancelled"}:
        raise AssignmentTerminalError("assignment is terminal")


def record_candidate(
    session: Session,
    assignment: Assignment,
    candidate: bytes,
) -> CandidateRecording:
    """Classify and retain one candidate for a locked non-terminal assignment."""

    require_candidate_assignment(assignment)
    existing = session.scalar(
        select(CandidateReport).where(
            CandidateReport.assignment_id == assignment.id,
            CandidateReport.candidate_key == candidate,
        )
    )
    if existing is not None:
        return CandidateRecording(report=existing, created=False)

    group = reference_verifier.fibre_group(candidate)
    work_unit = assignment.work_unit
    if not work_unit.first_group <= group < work_unit.end_group:
        verification_state = "outside_assignment"
    elif reference_verifier.verifies(candidate, work_unit.campaign.target):
        verification_state = "verified"
        work_unit.verification_priority = True
    else:
        verification_state = "invalid"
    report = CandidateReport(
        assignment_id=assignment.id,
        candidate_key=candidate,
        fibre_group=group,
        verification_state=verification_state,
    )
    session.add(report)
    session.flush()
    return CandidateRecording(report=report, created=True)


def validate_completion_submission(
    session: Session,
    assignment: Assignment,
    submission: CompletionSubmission,
) -> None:
    """Validate completion semantics against immutable work and candidate state."""

    candidate_count = assignment.work_unit.candidate_count
    if (
        submission.outcome != "execution_error"
        and submission.candidates_tested != candidate_count
    ):
        raise InvalidCompletionError(
            "candidates_tested must equal the work unit candidate count"
        )
    if (
        submission.outcome == "execution_error"
        and submission.candidates_tested > candidate_count
    ):
        raise InvalidCompletionError(
            "candidates_tested exceeds the work unit candidate count"
        )
    verified_candidate = session.scalar(
        select(CandidateReport.id).where(
            CandidateReport.assignment_id == assignment.id,
            CandidateReport.verification_state == "verified",
        )
    )
    if submission.outcome == "candidate_reported" and verified_candidate is None:
        raise InvalidCompletionError(
            "candidate_reported requires a verified candidate for this assignment"
        )
    if submission.outcome == "not_found" and verified_candidate is not None:
        raise InvalidCompletionError(
            "not_found conflicts with a verified candidate report"
        )


def record_completion(
    session: Session,
    assignment: Assignment,
    node: Node,
    submission: CompletionSubmission,
    now: dt.datetime,
    audit_random_provider: AuditRandomProvider,
) -> CompletionRecording:
    """Validate and retain immutable completion evidence without committing."""

    validate_completion_submission(session, assignment, submission)
    existing = session.scalar(
        select(CompletionResult).where(CompletionResult.assignment_id == assignment.id)
    )
    if existing is not None:
        if (
            existing.outcome != submission.outcome
            or existing.candidates_tested != submission.candidates_tested
            or existing.elapsed_ms != submission.elapsed_ms
        ):
            raise CompletionEvidenceConflictError(
                "assignment already has different immutable completion evidence"
            )
        return CompletionRecording(
            accepted=existing.accepted,
            assignment_state=assignment.state,
            validation_state=assignment.work_unit.validation_state,
            created=False,
        )

    result = CompletionResult(
        assignment=assignment,
        outcome=submission.outcome,
        candidates_tested=submission.candidates_tested,
        elapsed_ms=submission.elapsed_ms,
        accepted=False,
    )
    assignment.state = (
        "failed" if submission.outcome == "execution_error" else "completed"
    )
    assignment.completed_at = now
    assignment.executor.last_seen_at = now
    session.add(result)
    session.flush()
    if submission.outcome == "execution_error":
        return CompletionRecording(
            accepted=False,
            assignment_state=assignment.state,
            validation_state=assignment.work_unit.validation_state,
            created=True,
        )

    # Completion counts remain authoritative even after recovery, but the
    # worker's elapsed_ms covers only its current process invocation. Update
    # throughput only when the same executor session owned the whole lease.
    # The generation predicate also closes the race with a concurrent
    # re-registration after the assignment row was loaded.
    if assignment.executor_session_generation == assignment.executor.session_generation:
        updated_rate = rate_from_completion(
            assignment.executor.measured_rate or 1,
            submission.candidates_tested,
            submission.elapsed_ms,
        )
        if updated_rate is not None:
            session.execute(
                update(Executor)
                .where(
                    Executor.id == assignment.executor_id,
                    Executor.session_generation
                    == assignment.executor_session_generation,
                )
                .values(measured_rate=updated_rate)
            )
    validation = evaluate_completion(
        session,
        result,
        now,
        audit_random_provider,
    )
    if validation.accepted and node.first_accepted_result_at is None:
        node.first_accepted_result_at = now
    return CompletionRecording(
        accepted=validation.accepted,
        assignment_state=assignment.state,
        validation_state=validation.work_unit_state,
        created=True,
    )
