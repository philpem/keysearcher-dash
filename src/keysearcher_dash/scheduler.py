"""Transactional work allocation, lease expiry and reassignment policy.

The caller locks the active campaign by invoking ``allocate_work`` inside one
database transaction. Primary allocation consumes immutable traversal shards;
recovery assignments reference an existing work unit and never advance progress
or allocated-candidate counters a second time.
"""

import datetime as dt
import uuid
from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import and_, select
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
from keysearcher_dash.schedule import SCHEDULE_VERSION, CompiledShard, compile_schedule
from keysearcher_dash.work_sizing import (
    effective_executor_rate,
    primary_work_candidate_budget,
)


@dataclass(frozen=True)
class AllocationLimits:
    """Deployment-wide bounds for work sizing and concurrent executors.

    Configuration validation guarantees that the effective-rate and global-count
    product fits the campaign's signed 64-bit peak-rate representation.
    """

    maximum_effective_rate: int
    maximum_active_executors: int
    maximum_active_executors_per_node: int
    minimum_primary_work_candidates: int
    maximum_adaptive_work_seconds: int


def allocation_capacity_available(
    active_node_ids: Collection[uuid.UUID],
    requesting_node_id: uuid.UUID,
    limits: AllocationLimits,
) -> bool:
    """Return whether global and per-node concurrent-executor limits allow work."""

    if len(active_node_ids) >= limits.maximum_active_executors:
        return False
    active_for_node = sum(node_id == requesting_node_id for node_id in active_node_ids)
    return active_for_node < limits.maximum_active_executors_per_node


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
    session: Session,
    campaign: Campaign,
    executor: Executor,
    limits: AllocationLimits,
) -> WorkUnit | None:
    """Consume one adaptive interval from the current traversal shard."""

    shard = _scheduled_shard(session, campaign, campaign.current_shard_order)
    if shard is None:
        return None
    first_group = campaign.current_group
    if first_group is None or not shard.first_group <= first_group < shard.end_group:
        raise RuntimeError("campaign traversal cursor is outside its current shard")
    rate = executor.measured_rate
    if rate is None or rate <= 0:
        raise RuntimeError("executor has no valid measured rate")
    effective_rate = effective_executor_rate(rate, limits.maximum_effective_rate)
    budget = effective_rate * campaign.requested_work_seconds
    if campaign.kind == "recovery":
        # Recovery searches benefit from reducing durable work-unit history.
        # Test campaigns retain their exact configured duration because their
        # deliberately small assignments exercise concurrency and qualification.
        budget = primary_work_candidate_budget(
            effective_rate,
            campaign.requested_work_seconds,
            limits.minimum_primary_work_candidates,
            limits.maximum_adaptive_work_seconds,
        )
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
        next_shard = _scheduled_shard(session, campaign, campaign.current_shard_order)
        campaign.current_group = (
            next_shard.first_group if next_shard is not None else campaign.end_group
        )
    else:
        campaign.current_group = end_group
    return work_unit


def _scheduled_shard(
    session: Session,
    campaign: Campaign,
    order_index: int,
) -> CampaignShard | CompiledShard | None:
    """Resolve one range from a stored v1 or bounded-memory v2 schedule.

    Version 1 is retained for already-active historical campaigns. Version 2
    reconstructs ranges from immutable campaign policy and verifies the stored
    activation hash before using them.
    """

    if campaign.schedule_version == 1:
        return session.scalar(
            select(CampaignShard).where(
                CampaignShard.campaign_id == campaign.id,
                CampaignShard.order_index == order_index,
            )
        )
    if campaign.schedule_version != SCHEDULE_VERSION:
        raise RuntimeError(
            f"campaign has unsupported schedule version {campaign.schedule_version}"
        )

    schedule = compile_schedule(
        campaign.first_group,
        campaign.end_group,
        campaign.shard_candidate_target,
        campaign.traversal_order,
        campaign.traversal_seed,
    )
    if campaign.schedule_hash != schedule.schedule_hash:
        raise RuntimeError("campaign traversal policy does not match its schedule hash")
    return schedule.shard_at(order_index)


def _lease_assignment(
    session: Session,
    work_unit: WorkUnit,
    executor: Executor,
    now: dt.datetime,
    minimum_lease_seconds: int,
    purpose: str,
    limits: AllocationLimits,
) -> Assignment:
    """Create one lease and update policy-bounded campaign activity peaks."""

    rate = effective_executor_rate(
        executor.measured_rate or 1,
        limits.maximum_effective_rate,
    )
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
        executor_session_generation=executor.session_generation,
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
    active_executor_rows = session.execute(
        select(Assignment.executor_id, Executor.measured_rate)
        .join(Executor, Executor.id == Assignment.executor_id)
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .where(
            WorkUnit.campaign_id == work_unit.campaign_id,
            Assignment.state == "leased",
        )
        .distinct()
    ).all()
    active_executor_count = len(active_executor_rows)
    active_search_rate = sum(
        effective_executor_rate(measured_rate, limits.maximum_effective_rate)
        for _executor_id, measured_rate in active_executor_rows
        if measured_rate is not None
    )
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
    limits: AllocationLimits,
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

    active_executor_nodes = session.execute(
        select(Assignment.executor_id, Executor.node_id)
        .join(Executor, Executor.id == Assignment.executor_id)
        .where(Assignment.state == "leased")
        .distinct()
    ).all()
    active_node_ids = [node_id for _executor_id, node_id in active_executor_nodes]
    if not allocation_capacity_available(active_node_ids, executor.node_id, limits):
        return None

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
                limits,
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
            limits,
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
            limits,
        )

    work_unit = _replacement_work_unit(session, campaign, executor)
    if work_unit is None:
        work_unit = _new_primary_work_unit(session, campaign, executor, limits)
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
        limits,
    )
