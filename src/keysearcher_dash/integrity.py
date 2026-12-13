"""Authoritative completion validation, reputation and quarantine policy.

Worker completion rows are immutable evidence. This module alone turns evidence
into coverage decisions, records every transition as a ValidationEvent, and
updates reputation for the exact node/backend/version tuple that produced it.
Contributor disagreements remain unresolved until a trusted executor supplies
the authoritative outcome.
"""

import datetime as dt
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CompletionResult,
    Executor,
    ReputationProfile,
    ValidationEvent,
    WorkUnit,
)

QUALIFICATION_SUCCESSES = 3
ESTABLISHED_SUCCESSES = 10
BUILDING_AUDIT_RATE = 0.10
ESTABLISHED_AUDIT_RATE = 0.05


@dataclass(frozen=True)
class ValidationOutcome:
    """Externally visible result of applying policy to one completion."""

    accepted: bool
    work_unit_state: str
    event_type: str


def reputation_profile(session: Session, executor: Executor) -> ReputationProfile:
    """Return or create the profile for an executor's current claimed build."""

    return _profile_for_identity(
        session,
        executor.node_id,
        executor.backend_kind,
        executor.worker_version,
    )


def _profile_for_identity(
    session: Session,
    node_id: uuid.UUID,
    backend_kind: str,
    worker_version: str,
) -> ReputationProfile:
    profile = session.scalar(
        select(ReputationProfile).where(
            ReputationProfile.node_id == node_id,
            ReputationProfile.backend_kind == backend_kind,
            ReputationProfile.worker_version == worker_version,
        )
    )
    if profile is None:
        profile = ReputationProfile(
            node_id=node_id,
            backend_kind=backend_kind,
            worker_version=worker_version,
        )
        session.add(profile)
        session.flush()
    return profile


def needs_qualification(profile: ReputationProfile) -> bool:
    """Return whether known-result work must precede ordinary allocation."""

    return profile.successful_validations < QUALIFICATION_SUCCESSES


def audit_probability(profile: ReputationProfile) -> float:
    """Return the configured independent audit probability for this profile."""

    if profile.state == "established":
        return ESTABLISHED_AUDIT_RATE
    return BUILDING_AUDIT_RATE


def _record_event(
    session: Session,
    work_unit: WorkUnit,
    result: CompletionResult | None,
    profile: ReputationProfile | None,
    event_type: str,
    previous_state: str,
    new_state: str,
    detail: dict[str, object] | None = None,
) -> None:
    session.add(
        ValidationEvent(
            work_unit_id=work_unit.id,
            completion_result_id=result.id if result is not None else None,
            reputation_profile_id=profile.id if profile is not None else None,
            event_type=event_type,
            previous_state=previous_state,
            new_state=new_state,
            detail=json.dumps(detail or {}, sort_keys=True, separators=(",", ":")),
        )
    )


def _accepted_results(session: Session, work_unit_id) -> list[CompletionResult]:
    return list(
        session.scalars(
            select(CompletionResult)
            .join(Assignment)
            .where(
                Assignment.work_unit_id == work_unit_id,
                CompletionResult.accepted.is_(True),
                CompletionResult.quarantined_at.is_(None),
            )
            .order_by(CompletionResult.received_at, CompletionResult.id)
        )
    )


def _other_results(
    session: Session, result: CompletionResult
) -> list[CompletionResult]:
    return list(
        session.scalars(
            select(CompletionResult)
            .join(Assignment)
            .where(
                Assignment.work_unit_id == result.assignment.work_unit_id,
                CompletionResult.id != result.id,
                CompletionResult.outcome != "execution_error",
                CompletionResult.quarantined_at.is_(None),
            )
            .order_by(CompletionResult.received_at, CompletionResult.id)
        )
    )


def _validate_coverage(
    campaign: Campaign, work_unit: WorkUnit, now: dt.datetime
) -> None:
    if work_unit.validated_at is None:
        work_unit.validated_at = now
        campaign.validated_candidates += work_unit.candidate_count
    work_unit.validation_state = "validated"


def _remove_coverage(campaign: Campaign, work_unit: WorkUnit) -> None:
    if work_unit.validated_at is not None:
        if campaign.validated_candidates < work_unit.candidate_count:
            raise RuntimeError("campaign validated-candidate counter underflow")
        campaign.validated_candidates -= work_unit.candidate_count
        work_unit.validated_at = None
    work_unit.validation_state = "quarantined"


def _reward(
    session: Session,
    profile: ReputationProfile,
    work_unit: WorkUnit,
    result: CompletionResult,
    now: dt.datetime,
) -> None:
    existing = session.scalar(
        select(ValidationEvent.id).where(
            ValidationEvent.work_unit_id == work_unit.id,
            ValidationEvent.reputation_profile_id == profile.id,
            ValidationEvent.event_type == "reputation_confirmed",
        )
    )
    if existing is not None:
        return
    previous_profile_state = profile.state
    profile.successful_validations += 1
    profile.last_successful_audit_at = now
    profile.state = (
        "established"
        if profile.successful_validations >= ESTABLISHED_SUCCESSES
        else "building"
    )
    _record_event(
        session,
        work_unit,
        result,
        profile,
        "reputation_confirmed",
        work_unit.validation_state,
        work_unit.validation_state,
        {
            "previous_profile_state": previous_profile_state,
            "new_profile_state": profile.state,
            "successful_validations": profile.successful_validations,
        },
    )
    session.flush()


def _profile_for_result(
    session: Session, result: CompletionResult
) -> ReputationProfile:
    assignment = result.assignment
    return _profile_for_identity(
        session,
        assignment.executor.node_id,
        assignment.backend_kind,
        assignment.worker_version,
    )


def _quarantine_profile_history(
    session: Session,
    profile: ReputationProfile,
    now: dt.datetime,
    source_work_unit: WorkUnit,
    source_result: CompletionResult,
) -> None:
    """Quarantine this build's accepted work since its previous good audit."""

    boundary = profile.last_successful_audit_at
    query = (
        select(CompletionResult)
        .join(Assignment)
        .join(Executor)
        .where(
            Executor.node_id == profile.node_id,
            Assignment.backend_kind == profile.backend_kind,
            Assignment.worker_version == profile.worker_version,
            CompletionResult.accepted.is_(True),
            CompletionResult.quarantined_at.is_(None),
        )
        .order_by(CompletionResult.received_at, CompletionResult.id)
    )
    if boundary is not None:
        # Inclusive comparison is deliberately conservative when an injected or
        # coarse clock gives two decisions the same timestamp. The boundary WU
        # has independent matching evidence, so quarantining this profile's copy
        # cannot remove its canonical coverage.
        query = query.where(CompletionResult.validated_at >= boundary)
    for historical in session.scalars(query).all():
        historical.accepted = False
        historical.quarantined_at = now
        session.flush()
        work_unit = historical.assignment.work_unit
        campaign = work_unit.campaign
        previous_state = work_unit.validation_state
        remaining = [
            item
            for item in _accepted_results(session, work_unit.id)
            if item.id != historical.id
        ]
        if not remaining:
            _remove_coverage(campaign, work_unit)
        _record_event(
            session,
            work_unit,
            historical,
            profile,
            "result_quarantined",
            previous_state,
            work_unit.validation_state,
        )
    existing_reset = session.scalar(
        select(ValidationEvent.id).where(
            ValidationEvent.work_unit_id == source_work_unit.id,
            ValidationEvent.reputation_profile_id == profile.id,
            ValidationEvent.event_type == "reputation_reset",
        )
    )
    if existing_reset is None:
        previous_profile_state = profile.state
        profile.failed_validations += 1
        profile.successful_validations = 0
        profile.state = "reset"
        _record_event(
            session,
            source_work_unit,
            source_result,
            profile,
            "reputation_reset",
            source_work_unit.validation_state,
            source_work_unit.validation_state,
            {
                "previous_profile_state": previous_profile_state,
                "failed_validations": profile.failed_validations,
            },
        )
        session.flush()


def _resolve_with_trusted(
    session: Session,
    campaign: Campaign,
    work_unit: WorkUnit,
    result: CompletionResult,
    now: dt.datetime,
) -> ValidationOutcome:
    previous_state = work_unit.validation_state
    other_results = _other_results(session, result)
    conflicting_trusted = [
        other
        for other in other_results
        if other.assignment.executor.trusted and other.outcome != result.outcome
    ]
    if conflicting_trusted:
        work_unit.validation_state = "disputed"
        _record_event(
            session,
            work_unit,
            result,
            None,
            "trusted_conflict",
            previous_state,
            work_unit.validation_state,
            {"trusted_result_id": str(conflicting_trusted[0].id)},
        )
        return ValidationOutcome(False, work_unit.validation_state, "trusted_conflict")

    conflicting_profiles: dict[object, ReputationProfile] = {}
    for other in other_results:
        if other.assignment.executor.trusted:
            continue
        profile = _profile_for_result(session, other)
        if other.outcome == result.outcome:
            other.accepted = True
            other.validated_at = now
            _reward(session, profile, work_unit, other, now)
        else:
            conflicting_profiles[profile.id] = profile

    for profile in conflicting_profiles.values():
        _quarantine_profile_history(session, profile, now, work_unit, result)

    result.accepted = True
    result.validated_at = now
    work_unit.verification_priority = False
    _validate_coverage(campaign, work_unit, now)
    if previous_state in {"disputed", "quarantined"} or conflicting_profiles:
        event_type = "trusted_resolution"
    elif previous_state in {"pending_audit", "validated"}:
        event_type = "trusted_confirmation"
    else:
        event_type = "trusted_accepted"
    _record_event(
        session,
        work_unit,
        result,
        None,
        event_type,
        previous_state,
        work_unit.validation_state,
        {"conflicting_profiles": len(conflicting_profiles)},
    )
    return ValidationOutcome(True, work_unit.validation_state, event_type)


def _compare_contributor_result(
    session: Session,
    campaign: Campaign,
    work_unit: WorkUnit,
    result: CompletionResult,
    profile: ReputationProfile,
    now: dt.datetime,
) -> ValidationOutcome:
    previous_state = work_unit.validation_state
    others = _other_results(session, result)
    if not others:
        raise RuntimeError("audit or qualification result has no evidence to compare")
    reference = next(
        (item for item in others if item.assignment.executor.trusted),
        others[0],
    )
    if reference.outcome != result.outcome:
        event_type = (
            "qualification_mismatch"
            if result.assignment.purpose == "qualification"
            else "audit_mismatch"
        )
        if reference.assignment.executor.trusted:
            _quarantine_profile_history(session, profile, now, work_unit, result)
        else:
            work_unit.validation_state = "disputed"
        _record_event(
            session,
            work_unit,
            result,
            profile,
            event_type,
            previous_state,
            work_unit.validation_state,
            {"reference_result_id": str(reference.id)},
        )
        return ValidationOutcome(False, work_unit.validation_state, event_type)

    result.accepted = True
    result.validated_at = now
    reference.accepted = True
    if reference.validated_at is None:
        reference.validated_at = now
    _reward(session, profile, work_unit, result, now)
    if not reference.assignment.executor.trusted:
        _reward(
            session,
            _profile_for_result(session, reference),
            work_unit,
            reference,
            now,
        )
    _validate_coverage(campaign, work_unit, now)
    event_type = (
        "qualification_match"
        if result.assignment.purpose == "qualification"
        else "audit_match"
    )
    _record_event(
        session,
        work_unit,
        result,
        profile,
        event_type,
        previous_state,
        work_unit.validation_state,
        {"reference_result_id": str(reference.id)},
    )
    return ValidationOutcome(True, work_unit.validation_state, event_type)


def evaluate_completion(
    session: Session,
    result: CompletionResult,
    now: dt.datetime,
    random_value: Callable[[], float],
) -> ValidationOutcome:
    """Apply integrity policy to a newly persisted completion result.

    The caller must invoke this within the same transaction that creates the
    result. The work-unit and campaign rows are locked here so concurrent
    completions cannot double-count or race validation decisions.
    """

    campaign_id = result.assignment.work_unit.campaign_id
    # The worker API eagerly loads the campaign and work unit while checking
    # assignment ownership. If this transaction then waits for another
    # completion, those objects predate the row locks. Force SQLAlchemy to
    # replace their identity-map state with the values committed by the lock
    # holder before deriving either validation state or aggregate coverage.
    campaign = session.scalar(
        select(Campaign)
        .where(Campaign.id == campaign_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if campaign is None:
        raise RuntimeError("completion campaign disappeared during validation")
    work_unit = session.scalar(
        select(WorkUnit)
        .where(WorkUnit.id == result.assignment.work_unit_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if work_unit is None:
        raise RuntimeError("completion work unit disappeared during validation")

    executor = result.assignment.executor
    if executor.trusted:
        return _resolve_with_trusted(session, campaign, work_unit, result, now)

    profile = reputation_profile(session, executor)
    if result.assignment.purpose == "qualification":
        return _compare_contributor_result(
            session, campaign, work_unit, result, profile, now
        )
    if work_unit.validation_state == "disputed":
        _record_event(
            session,
            work_unit,
            result,
            profile,
            "disputed_evidence",
            work_unit.validation_state,
            work_unit.validation_state,
            {"outcome": result.outcome},
        )
        return ValidationOutcome(False, work_unit.validation_state, "disputed_evidence")
    if work_unit.validation_state in {"pending_audit", "validated"}:
        return _compare_contributor_result(
            session, campaign, work_unit, result, profile, now
        )

    probability = audit_probability(profile)
    draw = random_value()
    if not 0.0 <= draw < 1.0:
        raise RuntimeError("audit random provider must return a value in [0, 1)")
    previous_state = work_unit.validation_state
    if draw < probability:
        work_unit.validation_state = "pending_audit"
        event_type = "audit_requested"
        accepted = False
    else:
        result.accepted = True
        result.validated_at = now
        _validate_coverage(campaign, work_unit, now)
        event_type = "contributor_accepted"
        accepted = True
    _record_event(
        session,
        work_unit,
        result,
        profile,
        event_type,
        previous_state,
        work_unit.validation_state,
        {"audit_probability": probability, "random_value": draw},
    )
    return ValidationOutcome(accepted, work_unit.validation_state, event_type)
