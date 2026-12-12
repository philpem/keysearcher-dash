"""Transactional work allocation, lease expiry and reassignment policy.

The caller locks the active campaign by invoking ``allocate_work`` inside one
database transaction. Primary allocation consumes immutable traversal shards;
recovery assignments reference an existing work unit and never advance progress
or allocated-candidate counters a second time.
"""

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session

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
            Assignment.state == "expired",
            ~WorkUnit.assignments.any(Assignment.state == "leased"),
            ~WorkUnit.assignments.any(
                Assignment.executor.has(Executor.node_id == executor.node_id)
            ),
        )
        .order_by(Assignment.lease_expires_at, WorkUnit.created_at)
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
) -> Assignment:
    rate = executor.measured_rate or 1
    predicted_seconds = max(1, work_unit.candidate_count // rate)
    lease_seconds = max(minimum_lease_seconds, predicted_seconds * 4)
    assignment = Assignment(
        work_unit=work_unit,
        executor=executor,
        lease_expires_at=now + dt.timedelta(seconds=lease_seconds),
        last_heartbeat_at=now,
    )
    executor.last_seen_at = now
    session.add(assignment)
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
    work_unit = _replacement_work_unit(session, campaign, executor)
    if work_unit is None:
        work_unit = _new_primary_work_unit(session, campaign, executor)
    if work_unit is None:
        return None
    return _lease_assignment(session, work_unit, executor, now, minimum_lease_seconds)
