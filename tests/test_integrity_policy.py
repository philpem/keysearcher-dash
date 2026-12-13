"""Deterministic integrity-policy scenarios with explicit evidence histories.

These tests exercise policy below HTTP syntax so audit decisions, clocks and
worker identities are exact. PostgreSQL remains in the loop because row locking,
coverage counters and quarantine queries are part of the policy contract.
"""

import datetime as dt
import uuid

from sqlalchemy import select

from keysearcher_dash.database import database
from keysearcher_dash.integrity import evaluate_completion, reputation_profile
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CompletionResult,
    Executor,
    Node,
    ValidationEvent,
    WorkUnit,
)


class ScriptedRandom:
    """Return one deterministic audit draw and reject accidental extra draws."""

    def __init__(self, value: float):
        self.value = value
        self.used = False

    def __call__(self) -> float:
        if self.used:
            raise AssertionError("integrity policy consumed an unexpected audit draw")
        self.used = True
        return self.value


def _campaign() -> Campaign:
    campaign = Campaign(
        slug=f"policy-{uuid.uuid4()}",
        display_name="Integrity policy test",
        kind="test",
        target=b"\xff" * 8,
        first_group=0,
        end_group=100,
        current_group=0,
        requested_work_seconds=1,
        state="active",
    )
    database.session.add(campaign)
    database.session.flush()
    return campaign


def _executor(*, trusted: bool = False, version: str = "test-v1") -> Executor:
    node = Node(id=uuid.uuid4(), credential_digest=b"d" * 32)
    executor = Executor(
        id=uuid.uuid4(),
        node=node,
        backend_kind="cpu",
        worker_version=version,
        backend_version="cpu-test-v1",
        configuration_fingerprint="cpu-test-v1.threads-1",
        measured_rate=1,
        trusted=trusted,
    )
    database.session.add_all([node, executor])
    database.session.flush()
    return executor


def _work_unit(
    campaign: Campaign,
    first_group: int,
    *,
    validated: bool = False,
    now: dt.datetime | None = None,
) -> WorkUnit:
    work_unit = WorkUnit(
        campaign=campaign,
        first_group=first_group,
        end_group=first_group + 1,
        candidate_count=10,
        generator_version=1,
        validation_state="validated" if validated else "unvalidated",
        validated_at=now if validated else None,
    )
    database.session.add(work_unit)
    database.session.flush()
    return work_unit


def _result(
    work_unit: WorkUnit,
    executor: Executor,
    purpose: str,
    outcome: str,
    now: dt.datetime,
    *,
    accepted: bool = False,
) -> CompletionResult:
    assignment = Assignment(
        work_unit=work_unit,
        executor=executor,
        purpose=purpose,
        backend_kind=executor.backend_kind,
        worker_version=executor.worker_version,
        backend_version=executor.backend_version,
        configuration_fingerprint=executor.configuration_fingerprint,
        configuration_generation=executor.configuration_generation,
        state="completed",
        leased_at=now,
        lease_expires_at=now + dt.timedelta(hours=1),
        last_heartbeat_at=now,
        completed_at=now,
    )
    result = CompletionResult(
        assignment=assignment,
        outcome=outcome,
        candidates_tested=work_unit.candidate_count,
        elapsed_ms=1,
        accepted=accepted,
        validated_at=now if accepted else None,
        received_at=now,
    )
    database.session.add_all([assignment, result])
    database.session.flush()
    return result


def _qualified(executor: Executor) -> None:
    profile = reputation_profile(database.session, executor)
    profile.state = "building"
    profile.successful_validations = 3
    database.session.flush()


def test_matching_audit_validates_once_and_rewards_exact_profiles(postgres_app) -> None:
    now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    with postgres_app.app_context():
        campaign = _campaign()
        work_unit = _work_unit(campaign, 1)
        first = _executor()
        second = _executor()
        _qualified(first)
        _qualified(second)

        original = _result(work_unit, first, "primary", "not_found", now)
        pending = evaluate_completion(
            database.session, original, now, ScriptedRandom(0.0)
        )
        assert pending.accepted is False
        assert pending.work_unit_state == "pending_audit"
        assert campaign.validated_candidates == 0

        confirmation = _result(
            work_unit, second, "audit", "not_found", now + dt.timedelta(seconds=1)
        )
        matched = evaluate_completion(
            database.session,
            confirmation,
            now + dt.timedelta(seconds=1),
            ScriptedRandom(0.99),
        )
        assert matched.accepted is True
        assert work_unit.validation_state == "validated"
        assert campaign.validated_candidates == work_unit.candidate_count
        assert original.accepted is True
        assert confirmation.accepted is True
        assert reputation_profile(database.session, first).successful_validations == 4
        assert reputation_profile(database.session, second).successful_validations == 4
        database.session.flush()
        assert [
            event.event_type
            for event in database.session.scalars(
                select(ValidationEvent).order_by(ValidationEvent.created_at)
            )
        ] == [
            "audit_requested",
            "reputation_confirmed",
            "reputation_confirmed",
            "audit_match",
        ]


def test_trusted_resolution_quarantines_bad_history_since_last_audit(
    postgres_app,
) -> None:
    start = dt.datetime(2026, 2, 1, tzinfo=dt.UTC)
    with postgres_app.app_context():
        campaign = _campaign()
        bad = _executor()
        good = _executor()
        trusted = _executor(trusted=True)
        _qualified(bad)
        _qualified(good)
        bad_profile = reputation_profile(database.session, bad)
        bad_profile.last_successful_audit_at = start

        historical_work = _work_unit(
            campaign, 1, validated=True, now=start + dt.timedelta(seconds=1)
        )
        historical = _result(
            historical_work,
            bad,
            "primary",
            "not_found",
            start + dt.timedelta(seconds=1),
            accepted=True,
        )
        campaign.validated_candidates = historical_work.candidate_count

        disputed_work = _work_unit(campaign, 2)
        false_negative = _result(
            disputed_work,
            bad,
            "primary",
            "not_found",
            start + dt.timedelta(seconds=2),
        )
        evaluate_completion(
            database.session,
            false_negative,
            start + dt.timedelta(seconds=2),
            ScriptedRandom(0.0),
        )
        honest = _result(
            disputed_work,
            good,
            "audit",
            "candidate_reported",
            start + dt.timedelta(seconds=3),
        )
        mismatch = evaluate_completion(
            database.session,
            honest,
            start + dt.timedelta(seconds=3),
            ScriptedRandom(0.99),
        )
        assert mismatch.work_unit_state == "disputed"

        authority = _result(
            disputed_work,
            trusted,
            "resolution",
            "candidate_reported",
            start + dt.timedelta(seconds=4),
        )
        resolved = evaluate_completion(
            database.session,
            authority,
            start + dt.timedelta(seconds=4),
            ScriptedRandom(0.99),
        )
        assert resolved.event_type == "trusted_resolution"
        assert disputed_work.validation_state == "validated"
        assert honest.accepted is True
        assert authority.accepted is True
        assert false_negative.accepted is False
        assert historical.accepted is False
        assert historical.quarantined_at == start + dt.timedelta(seconds=4)
        assert historical_work.validation_state == "quarantined"
        assert campaign.validated_candidates == disputed_work.candidate_count
        assert bad_profile.state == "reset"
        assert bad_profile.successful_validations == 0
        assert bad_profile.failed_validations == 1


def test_trusted_qualification_mismatch_blocks_promotion_without_losing_coverage(
    postgres_app,
) -> None:
    now = dt.datetime(2026, 3, 1, tzinfo=dt.UTC)
    with postgres_app.app_context():
        campaign = _campaign()
        trusted = _executor(trusted=True)
        contributor = _executor()
        work_unit = _work_unit(campaign, 1, validated=True, now=now)
        canonical = _result(
            work_unit, trusted, "primary", "not_found", now, accepted=True
        )
        campaign.validated_candidates = work_unit.candidate_count

        wrong = _result(
            work_unit,
            contributor,
            "qualification",
            "candidate_reported",
            now + dt.timedelta(seconds=1),
        )
        outcome = evaluate_completion(
            database.session,
            wrong,
            now + dt.timedelta(seconds=1),
            ScriptedRandom(0.99),
        )
        profile = reputation_profile(database.session, contributor)
        assert canonical.accepted is True
        assert wrong.accepted is False
        assert outcome.event_type == "qualification_mismatch"
        assert work_unit.validation_state == "validated"
        assert campaign.validated_candidates == work_unit.candidate_count
        assert profile.state == "reset"
        assert profile.successful_validations == 0
        assert profile.failed_validations == 1


def test_audit_rate_boundaries_and_worker_version_identity(postgres_app) -> None:
    now = dt.datetime(2026, 4, 1, tzinfo=dt.UTC)
    with postgres_app.app_context():
        campaign = _campaign()
        executor = _executor(version="build-a")
        profile_a = reputation_profile(database.session, executor)
        profile_a.state = "building"
        profile_a.successful_validations = 3

        building_work = _work_unit(campaign, 1)
        building_result = _result(building_work, executor, "primary", "not_found", now)
        building_boundary = evaluate_completion(
            database.session, building_result, now, ScriptedRandom(0.10)
        )
        assert building_boundary.accepted is True

        profile_a.state = "established"
        profile_a.successful_validations = 10
        established_work = _work_unit(campaign, 2)
        established_result = _result(
            established_work,
            executor,
            "primary",
            "not_found",
            now + dt.timedelta(seconds=1),
        )
        established_boundary = evaluate_completion(
            database.session,
            established_result,
            now + dt.timedelta(seconds=1),
            ScriptedRandom(0.05),
        )
        assert established_boundary.accepted is True
        assert campaign.validated_candidates == 20

        executor.worker_version = "build-b"
        profile_b = reputation_profile(database.session, executor)
        assert profile_b.id != profile_a.id
        assert profile_b.state == "probation"
        assert profile_b.successful_validations == 0
        assert profile_a.state == "established"


def test_dispute_cannot_be_resolved_by_majority_or_conflicting_trust(
    postgres_app,
) -> None:
    now = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
    with postgres_app.app_context():
        campaign = _campaign()
        work_unit = _work_unit(campaign, 1)
        first = _executor()
        second = _executor()
        third = _executor()
        trusted_one = _executor(trusted=True)
        trusted_two = _executor(trusted=True)
        for executor in (first, second, third):
            _qualified(executor)

        original = _result(work_unit, first, "primary", "not_found", now)
        evaluate_completion(database.session, original, now, ScriptedRandom(0.0))
        disagreement = _result(
            work_unit,
            second,
            "audit",
            "candidate_reported",
            now + dt.timedelta(seconds=1),
        )
        evaluate_completion(
            database.session,
            disagreement,
            now + dt.timedelta(seconds=1),
            ScriptedRandom(0.99),
        )
        majority = _result(
            work_unit,
            third,
            "audit",
            "not_found",
            now + dt.timedelta(seconds=2),
        )
        majority_outcome = evaluate_completion(
            database.session,
            majority,
            now + dt.timedelta(seconds=2),
            ScriptedRandom(0.99),
        )
        assert majority_outcome.event_type == "disputed_evidence"
        assert majority.accepted is False
        assert work_unit.validation_state == "disputed"
        assert campaign.validated_candidates == 0

        authority = _result(
            work_unit,
            trusted_one,
            "resolution",
            "not_found",
            now + dt.timedelta(seconds=3),
        )
        evaluate_completion(
            database.session,
            authority,
            now + dt.timedelta(seconds=3),
            ScriptedRandom(0.99),
        )
        conflicting_authority = _result(
            work_unit,
            trusted_two,
            "resolution",
            "candidate_reported",
            now + dt.timedelta(seconds=4),
        )
        conflict = evaluate_completion(
            database.session,
            conflicting_authority,
            now + dt.timedelta(seconds=4),
            ScriptedRandom(0.99),
        )
        assert conflict.event_type == "trusted_conflict"
        assert conflicting_authority.accepted is False
        assert work_unit.validation_state == "disputed"
