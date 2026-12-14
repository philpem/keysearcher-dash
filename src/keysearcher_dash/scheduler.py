"""Transactional work allocation, lease expiry and reassignment policy.

The caller locks the active campaign by invoking ``allocate_work`` inside one
database transaction. Primary allocation consumes immutable traversal shards;
recovery assignments reference an existing work unit and never advance progress
or allocated-candidate counters a second time.
"""

import datetime as dt

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from keysearcher_dash.integrity import needs_qualification, reputation_profile
from keysearcher_dash.keyspace import end_for_candidate_budget
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CampaignShard,
    Executor,
    WorkUnit,
)
from keysearcher_dash.reference import reference_verifier


def expire_leases(session: Session, now: dt.datetime) -> int:
    """Mark every overdue active lease expired and return the changed count."""

    assignments = session.scalars(
        select(Assignment)
        .where(
            Assignment.state == "leased",
            Assignment.lease_expires_at <= now,
        )
        .with_for_update()
    ).all()
    for assignment in assignments:
        assignment.state = "expired"
    if assignments:
        # Sessions deliberately disable autoflush. Reassignment queries must see
        # these transitions in the same transaction before selecting abandoned WUs.
        session.flush()
    return len(assignments)


def _replacement_work_unit(
    session: Session, campaign: Campaign, executor: Executor
) -> WorkUnit | None:
    """Return the oldest abandoned WU not previously attempted by this node."""

    return session.scalar(
        select(WorkUnit)
        .join(Assignment)
        .where(
            WorkUnit.campaign_id == campaign.id,
            WorkUnit.validated_at.is_(None),
            Assignment.state.in_(["expired", "failed"]),
            ~WorkUnit.assignments.any(Assignment.state == "leased"),
            ~WorkUnit.assignments.any(
                Assignment.executor.has(Executor.node_id == executor.node_id)
            ),
        )
        .order_by(Assignment.lease_expires_at, WorkUnit.created_at)
        .with_for_update()
        .limit(1)
    )


def _qualification_work_unit(
    session: Session, campaign: Campaign, executor: Executor
) -> WorkUnit | None:
    """Select the smallest canonical WU not attempted by this node."""

    return session.scalar(
        select(WorkUnit)
        .where(
            WorkUnit.campaign_id == campaign.id,
            WorkUnit.validation_state == "validated",
            ~WorkUnit.assignments.any(
                and_(
                    Assignment.executor.has(Executor.node_id == executor.node_id),
                    Assignment.backend_kind == executor.backend_kind,
                    Assignment.worker_version == executor.worker_version,
                )
            ),
        )
        .order_by(WorkUnit.candidate_count, WorkUnit.created_at)
        .with_for_update()
        .limit(1)
    )


def _audit_work_unit(
    session: Session, campaign: Campaign, executor: Executor
) -> tuple[WorkUnit, str] | None:
    """Select pending integrity work without revealing its purpose to workers."""

    if executor.trusted:
        permitted_states = ["disputed", "pending_audit"]
    else:
        permitted_states = ["pending_audit"]
    work_unit = session.scalar(
        select(WorkUnit)
        .where(
            WorkUnit.campaign_id == campaign.id,
            WorkUnit.validation_state.in_(permitted_states),
            ~WorkUnit.assignments.any(Assignment.state == "leased"),
            ~WorkUnit.assignments.any(
                Assignment.executor.has(Executor.node_id == executor.node_id)
            ),
        )
        .order_by(
            WorkUnit.validation_state,
            WorkUnit.created_at,
        )
        .with_for_update()
        .limit(1)
    )
    if work_unit is None:
        return None
    purpose = "resolution" if executor.trusted else "audit"
    return work_unit, purpose


def _candidate_verification_work_unit(
    session: Session, campaign: Campaign, executor: Executor
) -> WorkUnit | None:
    """Select a candidate-bearing WU for one project-controlled rerun."""

    if not executor.trusted:
        return None
    return session.scalar(
        select(WorkUnit)
        .where(
            WorkUnit.campaign_id == campaign.id,
            WorkUnit.verification_priority.is_(True),
            ~WorkUnit.assignments.any(
                and_(
                    Assignment.state == "leased",
                    Assignment.executor.has(Executor.trusted.is_(True)),
                )
            ),
            ~WorkUnit.assignments.any(
                Assignment.executor.has(Executor.node_id == executor.node_id)
            ),
        )
        .order_by(WorkUnit.created_at)
        .with_for_update()
        .limit(1)
    )


def _new_primary_work_unit(
    session: Session, campaign: Campaign, executor: Executor
) -> WorkUnit | None:
    """Consume one adaptive interval from the current traversal shard."""

    shard = session.scalar(
        select(CampaignShard).where(
            CampaignShard.campaign_id == campaign.id,
            CampaignShard.order_index == campaign.current_shard_order,
        )
    )
    if shard is None:
        return None
    first_group = campaign.current_group
    if first_group is None or not shard.first_group <= first_group < shard.end_group:
        raise RuntimeError("campaign traversal cursor is outside its current shard")
    rate = executor.measured_rate
    if rate is None or rate <= 0:
        raise RuntimeError("executor has no valid measured rate")
    budget = rate * campaign.requested_work_seconds
    end_group = end_for_candidate_budget(first_group, shard.end_group, budget)
    candidate_count = reference_verifier.candidate_count(first_group, end_group)
    work_unit = WorkUnit(
        campaign=campaign,
        first_group=first_group,
        end_group=end_group,
        candidate_count=candidate_count,
        generator_version=campaign.work_generator_version,
    )
    session.add(work_unit)
    campaign.allocated_candidates += candidate_count
    if end_group == shard.end_group:
        campaign.current_shard_order += 1
        next_shard = session.scalar(
            select(CampaignShard).where(
                CampaignShard.campaign_id == campaign.id,
                CampaignShard.order_index == campaign.current_shard_order,
            )
        )
        campaign.current_group = (
            next_shard.first_group if next_shard is not None else campaign.end_group
        )
    else:
        campaign.current_group = end_group
    return work_unit


def _lease_assignment(
    session: Session,
    work_unit: WorkUnit,
    executor: Executor,
    now: dt.datetime,
    minimum_lease_seconds: int,
    purpose: str,
) -> Assignment:
    """Create one lease and update exact campaign activity peaks."""

    rate = executor.measured_rate or 1
    predicted_seconds = max(1, work_unit.candidate_count // rate)
    lease_seconds = max(minimum_lease_seconds, predicted_seconds * 4)
    assignment = Assignment(
        work_unit=work_unit,
        executor=executor,
        purpose=purpose,
        backend_kind=executor.backend_kind,
        worker_version=executor.worker_version,
        backend_version=executor.backend_version,
        configuration_fingerprint=executor.configuration_fingerprint,
        configuration_generation=executor.configuration_generation,
        lease_expires_at=now + dt.timedelta(seconds=lease_seconds),
        last_heartbeat_at=now,
    )
    executor.last_seen_at = now
    session.add(assignment)
    # Flush the new lease before projecting concurrency. The campaign lock
    # serializes allocators, and this separate statement sees both the current
    # transaction's assignment and every allocator committed before the lock was
    # acquired.
    session.flush()
    active_executor_rates = (
        select(Assignment.executor_id, Executor.measured_rate)
        .join(Executor, Executor.id == Assignment.executor_id)
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .where(
            WorkUnit.campaign_id == work_unit.campaign_id,
            Assignment.state == "leased",
        )
        .distinct()
        .subquery()
    )
    active_executor_count, active_search_rate = session.execute(
        select(
            func.count(active_executor_rates.c.executor_id),
            func.coalesce(func.sum(active_executor_rates.c.measured_rate), 0),
        )
    ).one()
    # The projection already includes the assignment flushed above.
    work_unit.campaign.peak_active_workers = max(
        work_unit.campaign.peak_active_workers,
        active_executor_count,
    )
    work_unit.campaign.peak_search_rate = max(
        work_unit.campaign.peak_search_rate,
        active_search_rate,
    )
    session.flush()
    return assignment


def allocate_work(
    session: Session,
    executor: Executor,
    now: dt.datetime,
    minimum_lease_seconds: int,
) -> Assignment | None:
    """Lease abandoned work first, otherwise consume the active schedule."""

    campaign = session.scalar(
        select(Campaign).where(Campaign.state == "active").with_for_update()
    )
    if campaign is None:
        return None
    expire_leases(session, now)
    existing_assignment = session.scalar(
        select(Assignment)
        .where(
            Assignment.executor_id == executor.id,
            Assignment.state == "leased",
        )
        .order_by(Assignment.leased_at)
        .with_for_update()
        .limit(1)
    )
    if existing_assignment is not None:
        return existing_assignment

    if not executor.trusted:
        profile = reputation_profile(session, executor)
        if needs_qualification(profile):
            work_unit = _qualification_work_unit(session, campaign, executor)
            if work_unit is None:
                return None
            return _lease_assignment(
                session,
                work_unit,
                executor,
                now,
                minimum_lease_seconds,
                "qualification",
            )

    candidate_work = _candidate_verification_work_unit(session, campaign, executor)
    if candidate_work is not None:
        return _lease_assignment(
            session,
            candidate_work,
            executor,
            now,
            minimum_lease_seconds,
            "resolution",
        )

    integrity_work = _audit_work_unit(session, campaign, executor)
    if integrity_work is not None:
        work_unit, purpose = integrity_work
        return _lease_assignment(
            session,
            work_unit,
            executor,
            now,
            minimum_lease_seconds,
            purpose,
        )

    work_unit = _replacement_work_unit(session, campaign, executor)
    if work_unit is None:
        work_unit = _new_primary_work_unit(session, campaign, executor)
    if work_unit is None:
        return None
    purpose = "reassignment" if work_unit.assignments else "primary"
    return _lease_assignment(
        session,
        work_unit,
        executor,
        now,
        minimum_lease_seconds,
        purpose,
    )
