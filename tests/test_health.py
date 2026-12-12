"""HTTP probe tests, including disclosure-safe database failure behavior."""

from keysearcher_dash import create_app


def test_liveness_has_security_headers(client) -> None:
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json == {"status": "ok"}
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Content-Security-Policy"].startswith("default-src 'none'")
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_readiness_queries_database(client) -> None:
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json == {"status": "ok"}


def test_readiness_hides_database_failure_details(monkeypatch) -> None:
    monkeypatch.setenv("KEYSEARCHER_DEPLOYMENT", "testing")
    monkeypatch.setenv(
        "KEYSEARCHER_DATABASE_URL", "sqlite+pysqlite:////missing/path/database.db"
    )
    monkeypatch.setenv("KEYSEARCHER_SECRET_KEY", "unit-test-secret")
    monkeypatch.setenv("KEYSEARCHER_NODE_CREDENTIAL_PEPPER", "unit-test-pepper")
    monkeypatch.setenv("KEYSEARCHER_TRUSTED_HOSTS", "localhost")
    application = create_app({"TESTING": True})

    response = application.test_client().get("/health/ready")

    assert response.status_code == 503
    assert response.json == {"status": "unavailable"}
    assert b"sqlite" not in response.data.lower()
    application.extensions["keysearcher_database"].engine.dispose()
