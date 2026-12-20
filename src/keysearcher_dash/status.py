"""Disclosure-safe public campaign and authenticated test-preview status.

Only aggregate campaign state and nodes with accepted work are shown. Candidate
bytes, credentials, executor identifiers and nodes that merely registered remain
private. Contributing nodes disclose owner-provided profile text plus the client
versions, processor models and rates reported by active workers. A node is
marked trusted only when all of its active processors are trusted. Current
activity is derived from live leases; the scheduler-owned campaign aggregate
supplies historical peak concurrency.
"""

import datetime as dt
import hashlib
import hmac
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlencode

from flask import (
    Blueprint,
    abort,
    current_app,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask.typing import ResponseReturnValue
from sqlalchemy import func, select

from keysearcher_dash.backend_kinds import (
    backend_kind_public_label,
    backend_kind_sort_key,
)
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
from keysearcher_dash.reference import CANONICAL_GROUP_COUNT, reference_verifier
from keysearcher_dash.telemetry import (
    ActiveExecutor,
    CampaignOverview,
    campaign_overview,
    public_campaign,
    test_campaign,
)
from keysearcher_dash.work_sizing import effective_executor_rate

status_blueprint = Blueprint("status", __name__)

_TEST_PREVIEW_ENDPOINTS = {
    "status.home",
    "status.frequently_asked_questions",
    "status.join_project",
    "status.campaign_stats",
    "status.campaign_stats_live",
}
_TEST_PREVIEW_SESSION_KEY = "test_preview_authorization"

# A production RTX 4060 completed the full worker qualification path at this
# measured rate. The public estimator uses one concrete, reproducible reference
# rather than implying that every GPU has the same performance.
_REFERENCE_GPU_MODEL = "NVIDIA GeForce RTX 4060"
_REFERENCE_GPU_RATE = 35_730_092


@dataclass(frozen=True)
class ProcessorStatus:
    """Public presentation of one independently scheduled processor."""

    backend_label: str
    hardware_model: str | None
    current_rate: int | None


@dataclass(frozen=True)
class ContributorStatus:
    """Public, consent-aware statistics for one contributing node."""

    display_name: str
    public_description: str | None
    all_active_processors_trusted: bool
    client_versions: tuple[str, ...]
    processors: tuple[ProcessorStatus, ...]
    combined_current_rate: int | None
    accepted_candidates: int
    last_result_at: dt.datetime


@dataclass(frozen=True)
class SearchTimeStatus:
    """Consistent public wording for estimated or completed search duration."""

    title: str
    headline: str
    detail: str


@dataclass
class _ContributorAggregate:
    """Accumulate executor-level query rows into one public node record."""

    node_id: uuid.UUID
    public_name: str | None
    public_description: str | None
    client_versions: set[str] = field(default_factory=set)
    processors: list[tuple[str, uuid.UUID, ProcessorStatus, bool]] = field(
        default_factory=list
    )
    effective_rate: int = 0
    has_effective_rate: bool = False
    accepted_candidates: int = 0
    last_result_at: dt.datetime | None = None

    @property
    def all_active_processors_trusted(self) -> bool:
        """Return true only when this node has no untrusted active processor."""

        return bool(self.processors) and all(
            trusted for _kind, _executor_id, _processor, trusted in self.processors
        )

    def add_contribution(
        self,
        *,
        candidate_count: int,
        completed_at: dt.datetime,
    ) -> None:
        """Add accepted campaign totals from one executor."""

        self.accepted_candidates += candidate_count
        if self.last_result_at is None or completed_at > self.last_result_at:
            self.last_result_at = completed_at

    def add_processor(
        self,
        *,
        executor_id: uuid.UUID,
        backend_kind: str,
        worker_version: str,
        hardware_model: str | None,
        current_rate: int | None,
        trusted: bool,
        maximum_effective_rate: int,
    ) -> None:
        """Add one active processor, including its public client version and rate."""

        self.client_versions.add(worker_version)
        effective_rate = (
            effective_executor_rate(current_rate, maximum_effective_rate)
            if current_rate is not None
            else None
        )
        self.processors.append(
            (
                backend_kind,
                executor_id,
                ProcessorStatus(
                    backend_label=backend_kind_public_label(backend_kind),
                    hardware_model=hardware_model,
                    current_rate=effective_rate,
                ),
                trusted,
            )
        )
        if effective_rate is not None:
            self.effective_rate += effective_rate
            self.has_effective_rate = True


def _contributor_sort_key(
    contributor: _ContributorAggregate,
) -> tuple[int, uuid.UUID]:
    """Sort the leaderboard by accepted coverage with a stable tie-breaker."""

    return -contributor.accepted_candidates, contributor.node_id


def _test_access_authorization(password: str) -> str:
    """Derive a revocable session value without retaining the password."""

    secret_key = str(current_app.config["SECRET_KEY"]).encode("utf-8")
    return hmac.new(secret_key, password.encode("utf-8"), hashlib.sha256).hexdigest()


def _test_preview_is_authorized() -> bool:
    """Validate the signed session against the currently configured password."""

    password = current_app.config["TEST_PASSWORD"]
    authorization = session.get(_TEST_PREVIEW_SESSION_KEY)
    if password is None or not isinstance(authorization, str):
        return False
    return hmac.compare_digest(
        authorization,
        _test_access_authorization(password),
    )


def _test_access_form(endpoint: str, *, invalid: bool = False) -> str:
    """Render the same-origin preview login without putting secrets in the URL."""

    return render_template(
        "test_access.html",
        return_endpoint=endpoint,
        invalid=invalid,
        test_preview=False,
    )


@status_blueprint.before_request
def require_test_preview_access() -> ResponseReturnValue | None:
    """Gate every `?test=true` page before selecting any test campaign data."""

    if request.endpoint not in _TEST_PREVIEW_ENDPOINTS:
        return None
    if request.args.get("test") != "true":
        return None
    if current_app.config["TEST_PASSWORD"] is None:
        abort(404)
    if not _test_preview_is_authorized():
        return _test_access_form(request.endpoint)
    return None


@status_blueprint.post("/test-access")
def test_access() -> ResponseReturnValue:
    """Exchange the preview password for a signed browser-session cookie."""

    password = current_app.config["TEST_PASSWORD"]
    if password is None:
        abort(404)

    return_endpoint = request.form.get("return_endpoint", "")
    if return_endpoint not in _TEST_PREVIEW_ENDPOINTS:
        abort(400)
    supplied_password = request.form.get("password", "")
    supplied_authorization = _test_access_authorization(supplied_password)
    expected_authorization = _test_access_authorization(password)
    if not hmac.compare_digest(supplied_authorization, expected_authorization):
        return _test_access_form(return_endpoint, invalid=True), 401

    session[_TEST_PREVIEW_SESSION_KEY] = expected_authorization
    return redirect(
        f"{url_for(return_endpoint)}?{urlencode({'test': 'true'})}",
        code=303,
    )


def _redacted_node_id(node_id: uuid.UUID) -> str:
    text = str(node_id)
    return f"{text[:8]}…{text[-4:]}"


def _contributors(
    campaign_id: uuid.UUID,
    active_executors: tuple[ActiveExecutor, ...],
    maximum_effective_rate: int,
) -> list[ContributorStatus]:
    """Return accepted contributors with their currently active processors."""

    active_by_executor_id = {
        executor.executor_id: executor for executor in active_executors
    }
    current_rates = {
        executor_id: executor.measured_rate
        for executor_id, executor in active_by_executor_id.items()
    }

    rows = database.session.execute(
        select(
            Node.id,
            Node.public_name,
            Node.public_description,
            Node.administrator_name_override,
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
        .group_by(
            Node.id,
            Node.public_name,
            Node.public_description,
            Node.administrator_name_override,
        )
    ).all()

    aggregates: dict[uuid.UUID, _ContributorAggregate] = {}
    for row in rows:
        (
            node_id,
            public_name,
            public_description,
            administrator_name_override,
            candidate_count,
            completed_at,
        ) = row
        effective_name = administrator_name_override or public_name
        aggregate = aggregates.setdefault(
            node_id,
            _ContributorAggregate(
                node_id=node_id,
                public_name=effective_name,
                public_description=public_description,
            ),
        )
        aggregate.add_contribution(
            candidate_count=candidate_count,
            completed_at=completed_at,
        )

    # Accepted results establish the contributor's historical totals and make
    # its node visible. Processor rows describe current operating state, so only
    # executors with a live campaign lease belong here. Including every executor
    # that previously contributed would retain replaced or re-registered devices.
    active_executor_ids = set(current_rates)
    if aggregates and active_executor_ids:
        processor_rows = database.session.execute(
            select(
                Executor.id,
                Executor.node_id,
                Executor.backend_kind,
                Executor.worker_version,
                Executor.hardware_model,
            ).where(
                Executor.node_id.in_(aggregates),
                Executor.id.in_(active_executor_ids),
            )
        ).all()
        for (
            executor_id,
            node_id,
            backend_kind,
            worker_version,
            hardware_model,
        ) in processor_rows:
            aggregates[node_id].add_processor(
                executor_id=executor_id,
                backend_kind=backend_kind,
                worker_version=worker_version,
                hardware_model=hardware_model,
                current_rate=current_rates.get(executor_id),
                trusted=active_by_executor_id[executor_id].trusted,
                maximum_effective_rate=maximum_effective_rate,
            )

    contributors = []
    for aggregate in sorted(aggregates.values(), key=_contributor_sort_key):
        # Accepted results always have a completed timestamp. Keep the explicit
        # check here because the public dataclass promises a concrete datetime.
        if aggregate.last_result_at is None:
            raise RuntimeError(
                f"accepted contributor {aggregate.node_id} has no completion time"
            )
        sorted_processors = sorted(
            aggregate.processors,
            key=lambda item: (backend_kind_sort_key(item[0]), item[1]),
        )
        contributors.append(
            ContributorStatus(
                display_name=aggregate.public_name
                or _redacted_node_id(aggregate.node_id),
                public_description=aggregate.public_description,
                all_active_processors_trusted=(aggregate.all_active_processors_trusted),
                client_versions=tuple(
                    sorted(aggregate.client_versions, key=str.casefold)
                ),
                processors=tuple(
                    processor
                    for _kind, _executor_id, processor, _trusted in sorted_processors
                ),
                combined_current_rate=(
                    aggregate.effective_rate if aggregate.has_effective_rate else None
                ),
                accepted_candidates=aggregate.accepted_candidates,
                last_result_at=aggregate.last_result_at,
            )
        )
    return contributors


def _format_count(value: int) -> str:
    """Format an exact integer for public display without losing precision."""

    return f"{value:,}"


def _human_count(value: int) -> str:
    """Format a large candidate count for comparison while preserving exact totals."""

    units = (
        (1_000_000_000_000_000, "quadrillion"),
        (1_000_000_000_000, "trillion"),
        (1_000_000_000, "billion"),
        (1_000_000, "million"),
    )
    for scale, label in units:
        if value >= scale:
            scaled = value / scale
            precision = 1 if scaled >= 10 else 2
            return f"{scaled:.{precision}f} {label}"
    return _format_count(value)


def _format_percent(value: float) -> str:
    """Show useful early-campaign precision without cluttering mature progress."""

    if value == 0:
        return "0.00"
    if value < 0.00000001:
        return "<0.00000001"
    if value >= 1:
        precision = 2
    elif value >= 0.01:
        precision = 4
    elif value >= 0.0001:
        precision = 6
    else:
        precision = 8
    return f"{value:.{precision}f}"


def _si_hash_count(value: int) -> str:
    """Format a candidate total with an SI hash unit for compact table display."""

    units = (
        (1_000_000_000_000_000_000, "EH"),
        (1_000_000_000_000_000, "PH"),
        (1_000_000_000_000, "TH"),
        (1_000_000_000, "GH"),
        (1_000_000, "MH"),
        (1_000, "kH"),
    )
    for scale, suffix in units:
        if value >= scale:
            scaled = value / scale
            if scaled >= 100:
                precision = 0
            elif scaled >= 10:
                precision = 1
            else:
                precision = 2
            return f"{scaled:.{precision}f} {suffix}"
    return f"{value} H"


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


def _human_duration(seconds: float) -> str:
    """Format an estimated search duration using an appropriate calendar unit."""

    if seconds < 60:
        return "less than a minute"

    days = seconds / (24 * 60 * 60)
    if days >= 365.25:
        years = days / 365.25
        precision = 1 if years >= 10 else 2
        return f"{years:.{precision}f} years"
    if days >= 1:
        precision = 0 if days >= 10 else 1
        return f"{days:.{precision}f} days"

    hours = seconds / (60 * 60)
    if hours >= 1:
        return f"{hours:.1f} hours"
    return f"{seconds / 60:.1f} minutes"


def _megahash_rate(candidates_per_second: int) -> str:
    """Format a node's latest measured search rate in millions per second."""

    return f"{candidates_per_second / 1_000_000:.2f} MH/s"


def _campaign_overview(campaign: Campaign) -> CampaignOverview:
    """Build the small aggregate shared by every public page header."""

    return campaign_overview(
        database.session,
        campaign,
        current_app.config["TIME_PROVIDER"](),
        current_app.config["MAX_EFFECTIVE_EXECUTOR_RATE"],
    )


def _search_time_status(overview: CampaignOverview) -> SearchTimeStatus:
    """Describe search timing without duplicating state policy in templates."""

    campaign = overview.campaign
    search_completed = (
        campaign.state == "completed" or overview.remaining_candidates == 0
    )
    if search_completed:
        if overview.completion_elapsed_seconds is not None:
            headline = (
                f"Completed in {_human_duration(overview.completion_elapsed_seconds)}"
            )
        else:
            headline = "Completed"
        return SearchTimeStatus(
            title="Search completed",
            headline=headline,
            detail="Wall-clock time from campaign activation to completion.",
        )

    if campaign.state == "cancelled":
        return SearchTimeStatus(
            title="Search status",
            headline="Search ended",
            detail="The campaign ended before the whole keyspace was searched.",
        )

    if campaign.state == "paused":
        return SearchTimeStatus(
            title="Search status",
            headline="Allocation paused",
            detail="New work is paused, so no completion time is being estimated.",
        )

    if campaign.state == "draft":
        return SearchTimeStatus(
            title="Search status",
            headline="Not started",
            detail="The campaign has not been activated.",
        )

    if overview.estimated_seconds_remaining is not None:
        return SearchTimeStatus(
            title="Worst-case time left",
            headline=_human_duration(overview.estimated_seconds_remaining),
            detail="At the current rate, to search the whole keyspace.",
        )

    return SearchTimeStatus(
        title="Worst-case time left",
        headline="Not currently estimable",
        detail="A current measured search rate is required.",
    )


def _page_context(
    overview: CampaignOverview | None, *, test_preview: bool
) -> dict[str, object]:
    """Return common presentation helpers and headline campaign figures."""

    return {
        "overview": overview,
        "search_time": _search_time_status(overview) if overview is not None else None,
        "format_count": _format_count,
        "format_percent": _format_percent,
        "human_count": _human_count,
        "human_duration": _human_duration,
        "human_rate": _human_rate,
        "megahash_rate": _megahash_rate,
        "si_hash_count": _si_hash_count,
        "reference_gpu_model": _REFERENCE_GPU_MODEL,
        "reference_gpu_rate": _REFERENCE_GPU_RATE,
        "test_preview": test_preview,
    }


def _page_campaign() -> tuple[Campaign | None, bool]:
    """Apply public or authenticated-test campaign selection for one page."""

    preview = request.args.get("test") == "true"
    campaign = (
        test_campaign(database.session)
        if preview
        else public_campaign(database.session)
    )
    return campaign, preview


def _stats_context(
    campaign: Campaign | None, *, test_preview: bool
) -> dict[str, object]:
    """Build the disclosure-safe data shared by the page and live fragment."""

    if campaign is None:
        return _page_context(None, test_preview=test_preview)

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
    candidate_in_review_count = len(verified_candidates) - len(disclosed_candidates)
    contributors = _contributors(
        campaign.id,
        overview.active_executors,
        current_app.config["MAX_EFFECTIVE_EXECUTOR_RATE"],
    )
    return {
        **_page_context(overview, test_preview=test_preview),
        "candidate_in_review_count": candidate_in_review_count,
        "disclosed_candidates": disclosed_candidates,
        "contributors": contributors,
    }


@status_blueprint.get("/")
def home() -> ResponseReturnValue:
    """Render project context with the current campaign headline figures."""

    campaign, preview = _page_campaign()
    overview = _campaign_overview(campaign) if campaign is not None else None
    return render_template("home.html", **_page_context(overview, test_preview=preview))


@status_blueprint.get("/faq")
def frequently_asked_questions() -> ResponseReturnValue:
    """Explain the restoration goal and recovered conditional-access system."""

    campaign, preview = _page_campaign()
    overview = _campaign_overview(campaign) if campaign is not None else None
    complete_keyspace_candidates = reference_verifier.candidate_count(
        0, CANONICAL_GROUP_COUNT
    )
    return render_template(
        "faq.html",
        **_page_context(overview, test_preview=preview),
        complete_keyspace_candidates=complete_keyspace_candidates,
    )


@status_blueprint.get("/join")
def join_project() -> ResponseReturnValue:
    """Render public worker installation and participation guidance."""

    campaign, preview = _page_campaign()
    overview = _campaign_overview(campaign) if campaign is not None else None
    return render_template("join.html", **_page_context(overview, test_preview=preview))


@status_blueprint.get("/stats")
def campaign_stats() -> ResponseReturnValue:
    """Render detailed disclosure-safe campaign and contributor statistics."""

    campaign, preview = _page_campaign()
    return render_template(
        "stats.html",
        **_stats_context(campaign, test_preview=preview),
    )


@status_blueprint.get("/api/stats")
def campaign_stats_live() -> ResponseReturnValue:
    """Return a lightweight HTML stats fragment for same-origin refreshes."""

    campaign, preview = _page_campaign()
    return render_template(
        "stats.html",
        **_stats_context(campaign, test_preview=preview),
        base_template="_fragment_base.html",
    )
