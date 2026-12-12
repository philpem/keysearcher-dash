"""Fail-closed administrator OpenID Connect session tests.

The identity provider is replaced at the Authlib boundary. These tests exercise
local authorization, session minimization and output escaping without making a
network request or weakening Authlib's own state, nonce and token validation.
"""

from typing import Any

import pytest
from flask import Flask, redirect

from keysearcher_dash import create_app
from keysearcher_dash.models import Base


class FakeProvider:
    """Deterministic stand-in after the external protocol-validation boundary."""

    def __init__(self, userinfo: dict[str, Any]):
        self.userinfo = userinfo
        self.redirect_uri: str | None = None
        self.nonce: str | None = None

    def authorize_redirect(self, redirect_uri: str, nonce: str):
        self.redirect_uri = redirect_uri
        self.nonce = nonce
        return redirect("https://identity.example/authorize")

    def authorize_access_token(self) -> dict[str, Any]:
        return {"userinfo": self.userinfo, "access_token": "must-not-be-stored"}


@pytest.fixture
def oidc_app(monkeypatch: pytest.MonkeyPatch) -> Flask:
    monkeypatch.setenv("KEYSEARCHER_DEPLOYMENT", "testing")
    monkeypatch.setenv("KEYSEARCHER_DATABASE_URL", "sqlite+pysqlite:///:memory:")
    monkeypatch.setenv("KEYSEARCHER_SECRET_KEY", "oidc-test-secret")
    monkeypatch.setenv("KEYSEARCHER_NODE_CREDENTIAL_PEPPER", "oidc-test-pepper")
    monkeypatch.setenv("KEYSEARCHER_TRUSTED_HOSTS", "localhost")
    monkeypatch.setenv(
        "KEYSEARCHER_ADMIN_OIDC_METADATA_URL",
        "https://identity.example/.well-known/openid-configuration",
    )
    monkeypatch.setenv("KEYSEARCHER_ADMIN_OIDC_CLIENT_ID", "keysearcher-test")
    monkeypatch.setenv("KEYSEARCHER_ADMIN_OIDC_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("KEYSEARCHER_ADMIN_OIDC_ALLOWED_SUBJECTS", "admin-subject")
    application = create_app({"TESTING": True})
    state = application.extensions["keysearcher_database"]
    Base.metadata.create_all(state.engine)
    yield application
    state.engine.dispose()


def test_disabled_admin_surface_is_not_exposed(client) -> None:
    assert client.get("/admin/").status_code == 404
    assert client.get("/admin/login").status_code == 404


def test_login_uses_external_callback_and_fresh_nonce(oidc_app: Flask) -> None:
    provider = FakeProvider({})
    oidc_app.extensions["keysearcher_admin_oidc"] = provider

    response = oidc_app.test_client().get("/admin/login", base_url="https://localhost")

    assert response.status_code == 302
    assert response.location == "https://identity.example/authorize"
    assert provider.redirect_uri == "https://localhost/admin/callback"
    assert provider.nonce is not None
    assert len(provider.nonce) >= 32


def test_login_rate_limit_is_source_bounded(oidc_app: Flask) -> None:
    oidc_app.config["ADMIN_AUTH_REQUESTS_PER_MINUTE"] = 1
    oidc_app.extensions["keysearcher_admin_oidc"] = FakeProvider({})
    client = oidc_app.test_client()

    assert client.get("/admin/login", base_url="https://localhost").status_code == 302
    limited = client.get("/admin/login", base_url="https://localhost")
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "60"


def test_callback_keeps_only_allowlisted_minimal_identity(oidc_app: Flask) -> None:
    provider = FakeProvider(
        {"sub": "admin-subject", "preferred_username": "<project-admin>"}
    )
    oidc_app.extensions["keysearcher_admin_oidc"] = provider
    client = oidc_app.test_client()

    callback = client.get("/admin/callback", base_url="https://localhost")

    assert callback.status_code == 302
    assert callback.location == "/admin/"
    assert "HttpOnly" in callback.headers["Set-Cookie"]
    assert "Path=/admin" in callback.headers["Set-Cookie"]
    assert "SameSite=Lax" in callback.headers["Set-Cookie"]
    assert "Secure" in callback.headers["Set-Cookie"]
    with client.session_transaction(
        base_url="https://localhost/admin/"
    ) as browser_session:
        assert browser_session["admin_subject"] == "admin-subject"
        csrf_token = browser_session["admin_csrf_token"]
        assert "access_token" not in browser_session
        assert "userinfo" not in browser_session
    page = client.get("/admin/", base_url="https://localhost")
    assert page.status_code == 200
    assert b"&lt;project-admin&gt;" in page.data
    assert b"must-not-be-stored" not in page.data
    assert client.post("/admin/logout", base_url="https://localhost").status_code == 400

    logout = client.post(
        "/admin/logout",
        data={"csrf_token": csrf_token},
        base_url="https://localhost",
    )
    assert logout.status_code == 302
    assert logout.location == "/"
    assert (
        client.get("/admin/", base_url="https://localhost").location == "/admin/login"
    )


def test_callback_rejects_subject_outside_allowlist(oidc_app: Flask) -> None:
    oidc_app.extensions["keysearcher_admin_oidc"] = FakeProvider(
        {"sub": "different-subject", "preferred_username": "intruder"}
    )
    client = oidc_app.test_client()

    assert (
        client.get("/admin/callback", base_url="https://localhost").status_code == 403
    )
    with client.session_transaction(
        base_url="https://localhost/admin/"
    ) as browser_session:
        assert "admin_subject" not in browser_session
