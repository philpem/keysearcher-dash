"""One-time claim links and browser editing for public node profiles.

Node UUIDs are identifiers, never authorization. An authenticated worker may
issue a short-lived random claim which is stored only as a keyed digest. The
browser consumes that claim once, redirects to a clean URL, and subsequently
uses the signed session plus a per-session CSRF token for profile changes.
"""

import datetime as dt
import hmac
import secrets
import uuid

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from keysearcher_dash.database import database
from keysearcher_dash.models import Node
from keysearcher_dash.public_profiles import (
    update_public_profile,
    validate_public_description,
    validate_public_name,
)

node_profiles_blueprint = Blueprint("node_profiles", __name__)

_PROFILE_SESSION_KEY = "node_profile_authorization"
_PROFILE_CSRF_KEY = "node_profile_csrf"
_CLAIM_LIFETIME = dt.timedelta(days=30)


def _claim_digest(token: str) -> bytes:
    secret = str(current_app.config["SECRET_KEY"]).encode("utf-8")
    return hmac.digest(secret, b"node-profile-v1\0" + token.encode("ascii"), "sha256")


def issue_profile_claim(node: Node) -> str:
    """Replace a node's outstanding claim and return its one-time browser path."""

    token = secrets.token_urlsafe(32)
    node.profile_claim_digest = _claim_digest(token)
    node.profile_claim_expires_at = (
        current_app.config["TIME_PROVIDER"]() + _CLAIM_LIFETIME
    )
    return url_for("node_profiles.profile", node_id=node.id, token=token)


def _authorized_node(node_id: uuid.UUID) -> Node:
    if session.get(_PROFILE_SESSION_KEY) != str(node_id):
        abort(404)
    node = database.session.get(Node, node_id)
    if node is None or node.revoked_at is not None:
        abort(404)
    return node


def _render_profile(
    node: Node,
    *,
    error: str | None = None,
    supplied_name: str | None = None,
    supplied_description: str | None = None,
) -> str:
    csrf_token = session.get(_PROFILE_CSRF_KEY)
    if not isinstance(csrf_token, str):
        csrf_token = secrets.token_urlsafe(32)
        session[_PROFILE_CSRF_KEY] = csrf_token
    return render_template(
        "node_profile.html",
        node=node,
        csrf_token=csrf_token,
        saved=request.args.get("saved") == "true",
        error=error,
        supplied_name=supplied_name,
        supplied_description=supplied_description,
        test_preview=False,
        overview=None,
    )


@node_profiles_blueprint.get("/nodes/<uuid:node_id>/profile")
def profile(node_id: uuid.UUID) -> str | Response:
    """Consume an optional one-time claim or render an authorized edit form."""

    token = request.args.get("token")
    if token is not None:
        node = database.session.get(Node, node_id, with_for_update=True)
        now = current_app.config["TIME_PROVIDER"]()
        if node is None or node.revoked_at is not None:
            abort(404)
        expires_at = node.profile_claim_expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=dt.UTC)
        try:
            supplied_digest = _claim_digest(token)
        except (UnicodeEncodeError, ValueError):
            abort(404)
        if (
            node.profile_claim_digest is None
            or expires_at is None
            or expires_at <= now
            or not hmac.compare_digest(node.profile_claim_digest, supplied_digest)
        ):
            abort(404)
        node.profile_claim_digest = None
        node.profile_claim_expires_at = None
        database.session.commit()
        session[_PROFILE_SESSION_KEY] = str(node.id)
        session[_PROFILE_CSRF_KEY] = secrets.token_urlsafe(32)
        return redirect(url_for("node_profiles.profile", node_id=node.id), code=303)

    node = _authorized_node(node_id)
    return _render_profile(node)


@node_profiles_blueprint.post("/nodes/<uuid:node_id>/profile")
def update_profile(node_id: uuid.UUID) -> str | Response:
    """Validate and persist one authorized public profile edit."""

    node = _authorized_node(node_id)
    supplied_csrf = request.form.get("csrf_token", "")
    expected_csrf = session.get(_PROFILE_CSRF_KEY, "")
    if not expected_csrf or not hmac.compare_digest(supplied_csrf, expected_csrf):
        abort(400)

    supplied_name = request.form.get("public_name", "")
    supplied_description = request.form.get("public_description", "")
    try:
        public_name = validate_public_name(supplied_name)
        public_description = validate_public_description(supplied_description)
    except ValueError as error:
        return (
            _render_profile(
                node,
                error=str(error),
                supplied_name=supplied_name,
                supplied_description=supplied_description,
            ),
            422,
        )

    try:
        update_public_profile(
            database.session, node.id, public_name, public_description
        )
    except LookupError:
        abort(404)
    database.session.commit()
    return redirect(
        url_for("node_profiles.profile", node_id=node.id, saved="true"), code=303
    )
