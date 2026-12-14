"""Deterministic worker-API abuse-limit tests."""

from keysearcher_dash import create_app
from keysearcher_dash.rate_limits import FixedWindowLimiter, _credential_subject


class FixedMonotonicClock:
    """Controllable monotonic time source for exact window boundaries."""

    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        return self.value


def _limited_app(monkeypatch, clock: FixedMonotonicClock):
    monkeypatch.setenv("KEYSEARCHER_DEPLOYMENT", "testing")
    monkeypatch.setenv("KEYSEARCHER_DATABASE_URL", "sqlite+pysqlite:///:memory:")
    monkeypatch.setenv("KEYSEARCHER_SECRET_KEY", "unit-test-secret")
    monkeypatch.setenv("KEYSEARCHER_NODE_CREDENTIAL_PEPPER", "unit-test-pepper")
    monkeypatch.setenv("KEYSEARCHER_TRUSTED_HOSTS", "localhost")
    return create_app(
        {
            "TESTING": True,
            "RATE_LIMIT_TIME_PROVIDER": clock,
            "NODE_REGISTRATIONS_PER_HOUR": 2,
            "TEST_PASSWORD": "test password",
            "TEST_PASSWORD_ATTEMPTS_PER_MINUTE": 2,
        }
    )


def test_registration_limit_returns_retry_after_and_resets(monkeypatch) -> None:
    clock = FixedMonotonicClock()
    application = _limited_app(monkeypatch, clock)
    client = application.test_client()

    # Syntactically invalid attempts still consume the anonymous registration
    # budget; otherwise an attacker could bypass it before validation.
    assert client.post("/api/worker/v1/nodes", json={}).status_code == 422
    assert client.post("/api/worker/v1/nodes", json={}).status_code == 422
    refused = client.post("/api/worker/v1/nodes", json={})
    assert refused.status_code == 429
    assert refused.json["code"] == "rate_limited"
    assert refused.headers["Retry-After"] == "3600"

    clock.value += 3600
    assert client.post("/api/worker/v1/nodes", json={}).status_code == 422
    application.extensions["keysearcher_database"].engine.dispose()


def test_test_password_attempt_limit_returns_retry_after(monkeypatch) -> None:
    clock = FixedMonotonicClock()
    application = _limited_app(monkeypatch, clock)
    client = application.test_client()
    form = {"password": "wrong", "return_endpoint": "status.home"}

    assert client.post("/test-access", data=form).status_code == 401
    assert client.post("/test-access", data=form).status_code == 401
    refused = client.post("/test-access", data=form)
    assert refused.status_code == 429
    assert refused.json["code"] == "rate_limited"
    assert refused.headers["Retry-After"] == "60"

    clock.value += 60
    assert client.post("/test-access", data=form).status_code == 401
    application.extensions["keysearcher_database"].engine.dispose()


def test_security_headers_cover_html_and_api(client) -> None:
    response = client.post("/api/worker/v1/nodes", json={})
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert response.headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert response.headers["X-Permitted-Cross-Domain-Policies"] == "none"


def test_cleanup_preserves_each_categories_full_interval() -> None:
    clock = FixedMonotonicClock()
    limiter = FixedWindowLimiter(10, clock)
    assert limiter.acquire("registration", "source-a", 1, 3600) is None
    assert limiter.acquire("worker", "source-b", 1, 60) is None

    clock.value += 61
    assert limiter.acquire("worker", "source-c", 1, 60) is None
    assert limiter.acquire("registration", "source-a", 1, 3600) == 3539


def test_new_subject_fails_closed_when_key_table_is_full() -> None:
    clock = FixedMonotonicClock()
    limiter = FixedWindowLimiter(1, clock)
    assert limiter.acquire("worker", "first", 10, 60) is None
    assert limiter.acquire("worker", "second", 10, 60) == 60

    clock.value += 60
    assert limiter.acquire("worker", "second", 10, 60) is None


def test_credential_subject_uses_case_insensitive_bearer_syntax(app) -> None:
    """Authentication-equivalent schemes must share one credential throttle."""

    subjects = []
    for scheme in ("Bearer", "bearer", "BEARER"):
        with app.test_request_context(
            "/api/worker/v1/test",
            headers={"Authorization": f"{scheme} credential"},
        ):
            subjects.append(_credential_subject())
    assert subjects[0] is not None
    assert subjects == [subjects[0], subjects[0], subjects[0]]
