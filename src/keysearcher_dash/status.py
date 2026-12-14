"""Disclosure-safe public campaign and contributor status.

Only aggregate campaign state and nodes with accepted work are shown. Candidate
bytes, credentials, executor identifiers and nodes that merely registered remain
private. Current activity is derived from live leases; the scheduler-owned
campaign aggregate supplies historical peak concurrency.
"""

import datetime as dt
import uuid
from dataclasses import dataclass

from flask import Blueprint, current_app, render_template
from flask.typing import ResponseReturnValue
from sqlalchemy import func, select

from keysearcher_dash.backend_kinds import BACKEND_KINDS
from keysearcher_dash.database import database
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
from keysearcher_dash.work_sizing import effective_executor_rate

status_blueprint = Blueprint("status", __name__)


@dataclass(frozen=True)
class ContributorStatus:
    """Public, consent-aware statistics for one contributing node."""

    display_name: str
    accepted_assignments: int
    accepted_candidates: int
    last_result_at: dt.datetime


@dataclass(frozen=True)
class BackendRate:
    """Estimated rate attributed to one public backend category."""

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
    """Campaign aggregates shared by the home and detailed statistics pages."""

    campaign: Campaign
    total_candidates: int
    progress_percent: float
    active_search: ActiveSearchStatus


def _redacted_node_id(node_id: uuid.UUID) -> str:
    text = str(node_id)
    return f"{text[:8]}…{text[-4:]}"


def _contributors(campaign_id: uuid.UUID) -> list[ContributorStatus]:
    rows = database.session.execute(
        select(
            Node.id,
            Node.public_name,
            func.count(CompletionResult.id),
            func.sum(CompletionResult.candidates_tested),
            func.max(Assignment.completed_at),
        )
        .join(Executor, Executor.node_id == Node.id)
        .join(Assignment, Assignment.executor_id == Executor.id)
        .join(CompletionResult, CompletionResult.assignment_id == Assignment.id)
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .where(
            WorkUnit.campaign_id == campaign_id,
            CompletionResult.accepted.is_(True),
        )
        .group_by(Node.id, Node.public_name)
        .order_by(func.sum(CompletionResult.candidates_tested).desc(), Node.id)
    ).all()
    contributors = []
    for row in rows:
        node_id, public_name, assignment_count, candidate_count, completed_at = row
        contributors.append(
            ContributorStatus(
                display_name=public_name or _redacted_node_id(node_id),
                accepted_assignments=assignment_count,
                accepted_candidates=candidate_count,
                last_result_at=completed_at,
            )
        )
    return contributors


def _active_search_status(
    campaign_id: uuid.UUID, now: dt.datetime
) -> ActiveSearchStatus:
    """Summarise current leases without exposing executor or node identity.

    The query deliberately selects distinct executor records. Under normal
    allocation an executor has at most one lease, but deduplication prevents a
    data anomaly from multiplying its smoothed rate on the public dashboard.
    Unbenchmarked executors still count as active while contributing no rate.
    """

    rows = database.session.execute(
        select(Executor.id, Executor.backend_kind, Executor.measured_rate)
        .join(Assignment, Assignment.executor_id == Executor.id)
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .where(
            WorkUnit.campaign_id == campaign_id,
            Assignment.state == "leased",
            Assignment.lease_expires_at > now,
        )
        .distinct()
    ).all()

    rate_by_backend = {backend_kind: 0 for backend_kind in BACKEND_KINDS}
    for _executor_id, backend_kind, measured_rate in rows:
        if measured_rate is not None:
            rate_by_backend[backend_kind] += effective_executor_rate(
                measured_rate,
                current_app.config["MAX_EFFECTIVE_EXECUTOR_RATE"],
            )

    backend_rates = tuple(
        BackendRate(backend_kind, rate_by_backend[backend_kind])
        for backend_kind in BACKEND_KINDS
        if rate_by_backend[backend_kind] > 0
    )
    return ActiveSearchStatus(
        executor_count=len(rows),
        estimated_candidates_per_second=sum(rate_by_backend.values()),
        backend_rates=backend_rates,
    )


def _format_count(value: int) -> str:
    """Format an exact integer for public display without losing precision."""

    return f"{value:,}"


def _human_rate(candidates_per_second: int) -> str:
    """Return a compact decimal rate while the template retains the exact value."""

    units = (
        (1_000_000_000_000, "trillion"),
        (1_000_000_000, "billion"),
        (1_000_000, "million"),
        (1_000, "thousand"),
    )
    for scale, label in units:
        if candidates_per_second >= scale:
            scaled_rate = candidates_per_second / scale
            if scaled_rate >= 100:
                precision = 0
            elif scaled_rate >= 10:
                precision = 1
            else:
                precision = 2
            return f"{scaled_rate:.{precision}f} {label} candidates/s"
    return f"{candidates_per_second:,} candidates/s"


def _selected_campaign() -> Campaign | None:
    """Return the active campaign, falling back to the most recent campaign."""

    return database.session.scalar(
        select(Campaign)
        .order_by((Campaign.state == "active").desc(), Campaign.created_at.desc())
        .limit(1)
    )


def _campaign_overview(campaign: Campaign) -> CampaignOverview:
    """Build the small aggregate shared by every public page header."""

    total_candidates = reference_verifier.candidate_count(
        campaign.first_group, campaign.end_group
    )
    return CampaignOverview(
        campaign=campaign,
        total_candidates=total_candidates,
        progress_percent=100.0 * campaign.validated_candidates / total_candidates,
        active_search=_active_search_status(
            campaign.id,
            current_app.config["TIME_PROVIDER"](),
        ),
    )


def _page_context(overview: CampaignOverview | None) -> dict[str, object]:
    """Return common presentation helpers and headline campaign figures."""

    return {
        "overview": overview,
        "format_count": _format_count,
        "human_rate": _human_rate,
    }


@status_blueprint.get("/")
def home() -> ResponseReturnValue:
    """Render project context with the current campaign headline figures."""

    campaign = _selected_campaign()
    overview = _campaign_overview(campaign) if campaign is not None else None
    return render_template("home.html", **_page_context(overview))


@status_blueprint.get("/join")
def join_project() -> ResponseReturnValue:
    """Render public worker installation and participation guidance."""

    campaign = _selected_campaign()
    overview = _campaign_overview(campaign) if campaign is not None else None
    return render_template("join.html", **_page_context(overview))


@status_blueprint.get("/stats")
def campaign_stats() -> ResponseReturnValue:
    """Render detailed disclosure-safe campaign and contributor statistics."""

    campaign = _selected_campaign()
    if campaign is None:
        return render_template("stats.html", **_page_context(None))

    overview = _campaign_overview(campaign)
    verified_candidates = database.session.execute(
        select(CandidateReport.candidate_key, CandidateReport.disclosed_at)
        .join(Assignment, CandidateReport.assignment_id == Assignment.id)
        .join(WorkUnit, Assignment.work_unit_id == WorkUnit.id)
        .where(
            CandidateReport.verification_state == "verified",
            WorkUnit.campaign_id == campaign.id,
        )
        .order_by(CandidateReport.received_at, CandidateReport.id)
    ).all()
    disclosed_candidates = [
        candidate_key.hex()
        for candidate_key, disclosed_at in verified_candidates
        if disclosed_at is not None
    ]
    contributors = _contributors(campaign.id)
    return render_template(
        "stats.html",
        **_page_context(overview),
        verified_candidate_count=len(verified_candidates),
        disclosed_candidates=disclosed_candidates,
        contributors=contributors,
    )
