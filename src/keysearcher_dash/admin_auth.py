"""Optional OpenID Connect authentication boundary for administrators.

The provider performs authentication and signs the ID token; this application
authorizes only configured opaque ``sub`` identifiers. Tokens are used only
during the callback and are never retained in the browser session or database.
The first web milestone is intentionally read-only while shell administration
remains the sole mutation surface.
"""

import datetime as dt
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps

from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.flask_client import OAuth
from flask import (
    Blueprint,
    Flask,
    Response,
    abort,
    current_app,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import select

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CandidateReport,
    Executor,
    Node,
    WorkUnit,
)

admin_blueprint = Blueprint("admin", __name__, url_prefix="/admin")


@dataclass(frozen=True)
class CandidateEvidence:
    """Private candidate evidence with its worker and campaign provenance."""

    report_id: uuid.UUID
    campaign_slug: str
    candidate_hex: str
    fibre_group: int
    verification_state: str
    disclosed: bool
    received_at: dt.datetime
    node_id: uuid.UUID
    executor_id: uuid.UUID


def _candidate_evidence() -> list[CandidateEvidence]:
    """Return all candidate reports for authenticated administrative review."""

    rows = database.session.execute(
        select(
            CandidateReport.id,
            Campaign.slug,
            CandidateReport.candidate_key,
            CandidateReport.fibre_group,
            CandidateReport.verification_state,
            CandidateReport.disclosed_at,
            CandidateReport.received_at,
            Node.id,
            Executor.id,
        )
        .join(Assignment, Assignment.id == CandidateReport.assignment_id)
        .join(Executor, Executor.id == Assignment.executor_id)
        .join(Node, Node.id == Executor.node_id)
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .join(Campaign, Campaign.id == WorkUnit.campaign_id)
        .order_by(CandidateReport.received_at.desc(), CandidateReport.id)
    ).all()
    return [
        CandidateEvidence(
            report_id=report_id,
            campaign_slug=campaign_slug,
            candidate_hex=candidate_key.hex(),
            fibre_group=fibre_group,
            verification_state=verification_state,
            disclosed=disclosed_at is not None,
            received_at=received_at,
            node_id=node_id,
            executor_id=executor_id,
        )
        for (
            report_id,
            campaign_slug,
            candidate_key,
            fibre_group,
            verification_state,
            disclosed_at,
            received_at,
            node_id,
            executor_id,
        ) in rows
    ]


def _provider():
    """Return the app-owned Authlib remote client."""

    provider = current_app.extensions.get("keysearcher_admin_oidc")
    if provider is None:
        abort(404)
    return provider


def require_admin[**Parameters, ReturnValue](
    view: Callable[Parameters, ReturnValue],
) -> Callable[Parameters, ReturnValue | Response]:
    """Require a currently allowlisted OIDC subject for an admin view."""

    @wraps(view)
    def protected(*args: Parameters.args, **kwargs: Parameters.kwargs):
        if not current_app.config["ADMIN_OIDC_ENABLED"]:
            abort(404)
        subject = session.get("admin_subject")
        if subject not in current_app.config["ADMIN_OIDC_ALLOWED_SUBJECTS"]:
            session.clear()
            return redirect(url_for("admin.login"))
        return view(*args, **kwargs)

    return protected


@admin_blueprint.get("/login")
def login() -> Response:
    """Begin an authorization-code flow with nonce, state and PKCE protection."""

    provider = _provider()
    redirect_uri = url_for("admin.callback", _external=True)
    nonce = secrets.token_urlsafe(32)
    return provider.authorize_redirect(redirect_uri, nonce=nonce)


@admin_blueprint.get("/callback")
def callback() -> Response:
    """Accept a validated ID token and establish an allowlisted local session."""

    provider = _provider()
    try:
        token = provider.authorize_access_token()
        userinfo = token["userinfo"]
        subject = userinfo["sub"]
        if not isinstance(subject, str):
            raise ValueError("OpenID Connect subject is not a string")
    except (KeyError, OAuthError, TypeError, ValueError):
        current_app.logger.warning("administrator OpenID Connect callback failed")
        session.clear()
        abort(401)
    if subject not in current_app.config["ADMIN_OIDC_ALLOWED_SUBJECTS"]:
        current_app.logger.warning("unlisted OpenID Connect subject denied")
        session.clear()
        abort(403)

    display_name = userinfo.get("preferred_username", subject)
    if not isinstance(display_name, str):
        display_name = subject
    # Drop authorization state, nonce and any pre-login session identifier before
    # establishing the minimal authenticated session.
    session.clear()
    session["admin_subject"] = subject
    session["admin_display_name"] = display_name[:160]
    session["admin_csrf_token"] = secrets.token_urlsafe(32)
    session.permanent = True
    return redirect(url_for("admin.index"))


@admin_blueprint.get("/")
@require_admin
def index() -> str:
    """Render read-only campaign and candidate evidence for investigation."""

    campaigns = database.session.scalars(
        select(Campaign).order_by(Campaign.created_at.desc(), Campaign.id)
    ).all()
    return render_template(
        "admin/index.html",
        display_name=session["admin_display_name"],
        csrf_token=session["admin_csrf_token"],
        campaigns=campaigns,
        candidates=_candidate_evidence(),
    )


@admin_blueprint.post("/logout")
@require_admin
def logout() -> Response:
    """End the local admin session after validating a form CSRF token."""

    supplied_token = request.form.get("csrf_token", "")
    session_token = session.get("admin_csrf_token", "")
    if not supplied_token or not secrets.compare_digest(supplied_token, session_token):
        abort(400)
    session.clear()
    return redirect(url_for("status.campaign_status"))


def init_admin_auth(app: Flask) -> None:
    """Register the optional OIDC client and its routes for one app instance."""

    if app.config["ADMIN_OIDC_ENABLED"]:
        oauth = OAuth(app)
        provider = oauth.register(
            "keysearcher_admin",
            client_id=app.config["ADMIN_OIDC_CLIENT_ID"],
            client_secret=app.config["ADMIN_OIDC_CLIENT_SECRET"],
            server_metadata_url=app.config["ADMIN_OIDC_METADATA_URL"],
            client_kwargs={
                "scope": "openid profile",
                "code_challenge_method": "S256",
            },
        )
        app.extensions["keysearcher_admin_oidc"] = provider
    app.register_blueprint(admin_blueprint)
