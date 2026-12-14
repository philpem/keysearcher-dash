"""Disclosure-safe public campaign and authenticated test-preview status.

Only aggregate campaign state and nodes with accepted work are shown. Candidate
bytes, credentials, executor identifiers and nodes that merely registered remain
private. Current activity is derived from live leases; the scheduler-owned
campaign aggregate supplies historical peak concurrency.
"""

import datetime as dt
import hashlib
import hmac
import uuid
from dataclasses import dataclass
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
from keysearcher_dash.telemetry import (
    CampaignOverview,
    campaign_overview,
    public_campaign,
    test_campaign,
)

status_blueprint = Blueprint("status", __name__)

_TEST_PREVIEW_ENDPOINTS = {
    "status.home",
    "status.join_project",
    "status.campaign_stats",
}
_TEST_PREVIEW_SESSION_KEY = "test_preview_authorization"


@dataclass(frozen=True)
class ContributorStatus:
    """Public, consent-aware statistics for one contributing node."""

    display_name: str
    accepted_assignments: int
    accepted_candidates: int
    last_result_at: dt.datetime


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


def _campaign_overview(campaign: Campaign) -> CampaignOverview:
    """Build the small aggregate shared by every public page header."""

    return campaign_overview(
        database.session,
        campaign,
        current_app.config["TIME_PROVIDER"](),
        current_app.config["MAX_EFFECTIVE_EXECUTOR_RATE"],
    )


def _page_context(
    overview: CampaignOverview | None, *, test_preview: bool
) -> dict[str, object]:
    """Return common presentation helpers and headline campaign figures."""

    return {
        "overview": overview,
        "format_count": _format_count,
        "human_rate": _human_rate,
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


@status_blueprint.get("/")
def home() -> ResponseReturnValue:
    """Render project context with the current campaign headline figures."""

    campaign, preview = _page_campaign()
    overview = _campaign_overview(campaign) if campaign is not None else None
    return render_template("home.html", **_page_context(overview, test_preview=preview))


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
    if campaign is None:
        return render_template(
            "stats.html", **_page_context(None, test_preview=preview)
        )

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
        **_page_context(overview, test_preview=preview),
        verified_candidate_count=len(verified_candidates),
        disclosed_candidates=disclosed_candidates,
        contributors=contributors,
    )
