"""Shared application fixture for isolated HTTP and configuration tests."""

import pytest

from keysearcher_dash import create_app


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("KEYSEARCHER_DEPLOYMENT", "testing")
    monkeypatch.setenv("KEYSEARCHER_DATABASE_URL", "sqlite+pysqlite:///:memory:")
    monkeypatch.setenv("KEYSEARCHER_SECRET_KEY", "unit-test-secret")
    monkeypatch.setenv("KEYSEARCHER_TRUSTED_HOSTS", "localhost")
    application = create_app({"TESTING": True})
    yield application
    application.extensions["keysearcher_database"].engine.dispose()


@pytest.fixture
def client(app):
    return app.test_client()
