"""Deterministic worker-API abuse-limit tests."""

import base64
import hmac
import uuid

from keysearcher_dash import create_app
from keysearcher_dash.database import database
from keysearcher_dash.models import Base, Node
from keysearcher_dash.rate_limits import FixedWindowLimiter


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
            "RATE_LIMIT_MAXIMUM_KEYS": 2,
            "NODE_REGISTRATIONS_PER_HOUR": 2,
            "WORKER_CREDENTIAL_REQUESTS_PER_MINUTE": 2,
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


def test_existing_node_recovery_bypasses_registration_creation_limit(
    monkeypatch,
) -> None:
    """A restart must not lose durable work after new-node quota exhaustion."""

    clock = FixedMonotonicClock()
    application = _limited_app(monkeypatch, clock)
    client = application.test_client()
    with application.app_context():
        Base.metadata.create_all(database.state.engine)
    node_id = str(uuid.uuid4())
    credential = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    body = {"node_id": node_id, "credential": credential}

    created = client.post(
        "/api/worker/v1/nodes",
        json=body,
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert created.status_code == 201
    assert client.post("/api/worker/v1/nodes", json={}).status_code == 422
    assert client.post("/api/worker/v1/nodes", json={}).status_code == 429

    recovered = client.post(
        "/api/worker/v1/nodes",
        json=body,
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert recovered.status_code == 200
    assert recovered.json["node_id"] == node_id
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


def test_only_authenticated_nodes_consume_worker_subject_capacity(monkeypatch) -> None:
    """Attacker-selected bearer values cannot crowd out a valid node subject."""

    clock = FixedMonotonicClock()
    application = _limited_app(monkeypatch, clock)
    client = application.test_client()
    node_id = uuid.uuid4()
    credential_bytes = bytes(range(32))
    credential = base64.urlsafe_b64encode(credential_bytes).decode().rstrip("=")

    with application.app_context():
        Base.metadata.create_all(database.state.engine)
        database.session.add(
            Node(
                id=node_id,
                credential_digest=hmac.digest(
                    application.config["NODE_CREDENTIAL_PEPPER"],
                    credential_bytes,
                    "sha256",
                ),
            )
        )
        database.session.commit()

    path = f"/api/worker/v1/nodes/{node_id}"
    for index in range(10):
        invalid = client.get(
            path,
            headers={"Authorization": f"Bearer invalid-{index}"},
        )
        assert invalid.status_code == 401

    authorization = {"Authorization": f"bEaReR {credential}"}
    assert client.get(path, headers=authorization).status_code == 200
    assert client.get(path, headers=authorization).status_code == 200
    refused = client.get(path, headers=authorization)
    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "60"
    application.extensions["keysearcher_database"].engine.dispose()
