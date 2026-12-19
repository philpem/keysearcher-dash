"""Shared read model for public status and authenticated operations telemetry.

This module owns the definition of a currently active executor and the effective
rate policy applied to it. Browser presentation and Prometheus encoding consume
the same immutable snapshots, preventing the two observability surfaces from
silently disagreeing about campaign selection, lease activity or capped rates.
"""

import datetime as dt
import math
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from keysearcher_dash.backend_kinds import ordered_backend_kinds
from keysearcher_dash.models import (
    AdministrativeEvent,
    Assignment,
    Campaign,
    Executor,
    Node,
    WorkUnit,
)
from keysearcher_dash.reference import reference_verifier
from keysearcher_dash.work_sizing import effective_executor_rate


@dataclass(frozen=True)
class ActiveExecutor:
    """One distinct executor holding an unexpired campaign lease."""

    executor_id: uuid.UUID
    node_id: uuid.UUID
    node_public_name: str | None
    backend_kind: str
    measured_rate: int | None
    last_seen_at: dt.datetime
    trusted: bool


@dataclass(frozen=True)
class BackendRate:
    """Estimated effective rate attributed to one public backend category."""

    backend_kind: str
    candidates_per_second: int


@dataclass(frozen=True)
class ActiveSearchStatus:
    """Disclosure-safe aggregate of executors with current campaign leases."""

    executor_count: int
    estimated_candidates_per_second: int
    backend_rates: tuple[BackendRate, ...]


@dataclass(frozen=True)
class CampaignOverview:
    """Campaign aggregates shared by browser and operations telemetry."""

    campaign: Campaign
    total_candidates: int
    remaining_candidates: int
    progress_percent: float
    estimated_seconds_remaining: int | None
    completion_elapsed_seconds: int | None
    active_executors: tuple[ActiveExecutor, ...]
    active_search: ActiveSearchStatus


def _selected_campaign(session: Session, *criteria: object) -> Campaign | None:
    """Select an active campaign first, then the most recently created match."""

    return session.scalar(
        select(Campaign)
        .where(*criteria)
        .order_by((Campaign.state == "active").desc(), Campaign.created_at.desc())
        .limit(1)
    )


def current_campaign(session: Session) -> Campaign | None:
    """Return the operational campaign without applying public disclosure policy."""

    return _selected_campaign(session)


def public_campaign(session: Session) -> Campaign | None:
    """Return the selected campaign explicitly approved for public disclosure."""

    return _selected_campaign(session, Campaign.publicly_visible.is_(True))


def test_campaign(session: Session) -> Campaign | None:
    """Return the selected test campaign for an authenticated browser preview."""

    return _selected_campaign(session, Campaign.kind == "test")


def active_executors(
    session: Session,
    campaign_id: uuid.UUID,
    now: dt.datetime,
) -> tuple[ActiveExecutor, ...]:
    """Return distinct executors holding leases that are active at ``now``."""

    rows = session.execute(
        select(
            Executor.id,
            Node.id,
            Node.public_name,
            Node.administrator_name_override,
            Executor.backend_kind,
            Executor.measured_rate,
            Executor.last_seen_at,
            Executor.trusted,
        )
        .join(Node, Node.id == Executor.node_id)
        .join(Assignment, Assignment.executor_id == Executor.id)
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .where(
            WorkUnit.campaign_id == campaign_id,
            Assignment.state == "leased",
            Assignment.lease_expires_at > now,
        )
        .distinct()
    ).all()
    executors = []
    for row in rows:
        (
            executor_id,
            node_id,
            owner_name,
            administrator_name,
            backend_kind,
            measured_rate,
            last_seen_at,
            trusted,
        ) = row
        public_name = administrator_name or owner_name
        executors.append(
            ActiveExecutor(
                executor_id=executor_id,
                node_id=node_id,
                node_public_name=public_name,
                backend_kind=backend_kind,
                measured_rate=measured_rate,
                last_seen_at=last_seen_at,
                trusted=trusted,
            )
        )
    return tuple(executors)


def active_search_status(
    executors: tuple[ActiveExecutor, ...], maximum_effective_rate: int
) -> ActiveSearchStatus:
    """Aggregate one active-executor snapshot with the scheduling rate policy."""

    rate_by_backend: dict[str, int] = {}
    for executor in executors:
        if executor.measured_rate is not None:
            effective_rate = effective_executor_rate(
                executor.measured_rate,
                maximum_effective_rate,
            )
            rate_by_backend[executor.backend_kind] = (
                rate_by_backend.get(executor.backend_kind, 0) + effective_rate
            )
    backend_rates = tuple(
        BackendRate(backend_kind, rate_by_backend[backend_kind])
        for backend_kind in ordered_backend_kinds(rate_by_backend)
    )
    return ActiveSearchStatus(
        executor_count=len(executors),
        estimated_candidates_per_second=sum(rate_by_backend.values()),
        backend_rates=backend_rates,
    )


def _completion_elapsed_seconds(
    session: Session,
    campaign: Campaign,
    remaining_candidates: int,
) -> int | None:
    """Return wall-clock campaign duration when completion can be proven.

    Campaign creation may precede activation by an arbitrary amount, so the
    audited activation transition is the only suitable start time. Candidate
    completion is likewise an explicit audited transition. If the configured
    keyspace was exhausted without a candidate, the final validated work unit
    marks when authoritative coverage reached the end of the search.

    Older or directly-created campaigns may lack lifecycle audit records. In
    that case no duration is returned rather than substituting a misleading
    creation or update timestamp.
    """

    search_completed = campaign.state == "completed" or remaining_candidates == 0
    if not search_completed:
        return None

    activated_at = session.scalar(
        select(func.min(AdministrativeEvent.created_at)).where(
            AdministrativeEvent.target_id == campaign.id,
            AdministrativeEvent.event_type == "campaign_activated",
        )
    )
    if activated_at is None:
        return None

    if campaign.state == "completed":
        completed_at = session.scalar(
            select(func.max(AdministrativeEvent.created_at)).where(
                AdministrativeEvent.target_id == campaign.id,
                AdministrativeEvent.event_type == "campaign_completed",
            )
        )
    else:
        completed_at = session.scalar(
            select(func.max(WorkUnit.validated_at)).where(
                WorkUnit.campaign_id == campaign.id,
                WorkUnit.validated_at.is_not(None),
            )
        )
    if completed_at is None:
        return None

    elapsed_seconds = (completed_at - activated_at).total_seconds()
    if elapsed_seconds < 0:
        raise RuntimeError(
            f"campaign {campaign.id} completed before its audited activation"
        )
    return math.ceil(elapsed_seconds)


def campaign_overview(
    session: Session,
    campaign: Campaign,
    now: dt.datetime,
    maximum_effective_rate: int,
) -> CampaignOverview:
    """Build the authoritative observability snapshot for one campaign."""

    total_candidates = reference_verifier.candidate_count(
        campaign.first_group, campaign.end_group
    )
    remaining_candidates = total_candidates - campaign.validated_candidates
    if remaining_candidates < 0:
        raise RuntimeError(
            f"campaign {campaign.id} validated coverage exceeds its keyspace"
        )

    executors = active_executors(session, campaign.id, now)
    active_search = active_search_status(executors, maximum_effective_rate)
    estimated_seconds_remaining = None
    if (
        campaign.state == "active"
        and remaining_candidates > 0
        and active_search.estimated_candidates_per_second > 0
    ):
        rate = active_search.estimated_candidates_per_second
        estimated_seconds_remaining = (remaining_candidates + rate - 1) // rate

    return CampaignOverview(
        campaign=campaign,
        total_candidates=total_candidates,
        remaining_candidates=remaining_candidates,
        progress_percent=100.0 * campaign.validated_candidates / total_candidates,
        estimated_seconds_remaining=estimated_seconds_remaining,
        completion_elapsed_seconds=_completion_elapsed_seconds(
            session,
            campaign,
            remaining_candidates,
        ),
        active_executors=executors,
        active_search=active_search,
    )
