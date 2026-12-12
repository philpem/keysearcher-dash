"""Shared fixtures for isolated HTTP and PostgreSQL integration tests."""

import os

import pytest

from keysearcher_dash import create_app
from keysearcher_dash.models import Base


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("KEYSEARCHER_DEPLOYMENT", "testing")
    monkeypatch.setenv("KEYSEARCHER_DATABASE_URL", "sqlite+pysqlite:///:memory:")
    monkeypatch.setenv("KEYSEARCHER_SECRET_KEY", "unit-test-secret")
    monkeypatch.setenv("KEYSEARCHER_NODE_CREDENTIAL_PEPPER", "unit-test-pepper")
    monkeypatch.setenv("KEYSEARCHER_TRUSTED_HOSTS", "localhost")
    application = create_app({"TESTING": True})
    yield application
    application.extensions["keysearcher_database"].engine.dispose()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def postgres_app(monkeypatch: pytest.MonkeyPatch):
    """Create an app against the migrated PostgreSQL integration database."""

    database_url = os.environ.get("KEYSEARCHER_DATABASE_URL", "")
    if not database_url.startswith("postgresql+"):
        pytest.skip("PostgreSQL integration database is not configured")
    monkeypatch.setenv("KEYSEARCHER_DEPLOYMENT", "testing")
    monkeypatch.setenv("KEYSEARCHER_SECRET_KEY", "integration-test-secret")
    monkeypatch.setenv("KEYSEARCHER_NODE_CREDENTIAL_PEPPER", "integration-pepper")
    monkeypatch.setenv("KEYSEARCHER_TRUSTED_HOSTS", "localhost")
    application = create_app({"TESTING": True})
    state = application.extensions["keysearcher_database"]
    with state.engine.begin() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            connection.execute(table.delete())
    yield application
    state.sessions.remove()
    state.engine.dispose()
