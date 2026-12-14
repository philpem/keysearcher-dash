"""Shared fixtures for isolated HTTP and PostgreSQL integration tests."""

import json
import os
from pathlib import Path

import pytest
import yaml
from flask import request
from openapi_core import Config, OpenAPI
from openapi_core.contrib.flask import FlaskOpenAPIRequest, FlaskOpenAPIResponse

from keysearcher_dash import create_app
from keysearcher_dash.models import Base


@pytest.fixture(scope="session")
def worker_api_contract() -> OpenAPI:
    """Load the worker contract with a host-independent test server URL."""

    specification_path = (
        Path(__file__).resolve().parents[1] / "openapi" / "worker-v1.yaml"
    )
    with specification_path.open(encoding="utf-8") as specification_file:
        specification = yaml.safe_load(specification_file)

    # Production advertises its canonical host. Flask's test client uses localhost,
    # so retain the versioned base path while making the server host relative.
    specification["servers"] = [{"url": "/api/worker/v1"}]
    configuration = Config(
        extra_media_type_deserializers={"application/problem+json": json.loads}
    )
    return OpenAPI.from_dict(specification, config=configuration)


def _format_contract_errors(errors: list[Exception]) -> str:
    """Expose nested schema diagnostics instead of an opaque validation error."""

    diagnostics = []
    for error in errors:
        cause = error.__cause__
        diagnostics.append(f"{error!r}: {cause!r}" if cause else repr(error))
    return "; ".join(diagnostics)


def _install_worker_contract_validation(application, contract: OpenAPI) -> None:
    """Validate successful requests and every documented worker response."""

    @application.after_request
    def validate_worker_exchange(response):
        if not request.path.startswith("/api/worker/v1/"):
            return response

        openapi_request = FlaskOpenAPIRequest(request)
        # Flask's UUID converter exposes typed view arguments after routing.
        # OpenAPI validators consume the original wire representation instead.
        openapi_request.parameters.path = {
            name: str(value) for name, value in openapi_request.parameters.path.items()
        }
        if response.status_code < 400:
            request_errors = list(contract.iter_request_errors(openapi_request))
            assert not request_errors, _format_contract_errors(request_errors)

        response_errors = list(
            contract.iter_response_errors(
                openapi_request,
                FlaskOpenAPIResponse(response),
            )
        )
        assert not response_errors, _format_contract_errors(response_errors)
        return response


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
def postgres_app(monkeypatch: pytest.MonkeyPatch, worker_api_contract: OpenAPI):
    """Create an app against the migrated PostgreSQL integration database."""

    database_url = os.environ.get("KEYSEARCHER_DATABASE_URL", "")
    if not database_url.startswith("postgresql+"):
        pytest.skip("PostgreSQL integration database is not configured")
    monkeypatch.setenv("KEYSEARCHER_DEPLOYMENT", "testing")
    monkeypatch.setenv("KEYSEARCHER_SECRET_KEY", "integration-test-secret")
    monkeypatch.setenv("KEYSEARCHER_NODE_CREDENTIAL_PEPPER", "integration-pepper")
    monkeypatch.setenv("KEYSEARCHER_TRUSTED_HOSTS", "localhost")
    application = create_app({"TESTING": True})
    _install_worker_contract_validation(application, worker_api_contract)
    state = application.extensions["keysearcher_database"]
    with state.engine.begin() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            connection.execute(table.delete())
    yield application
    state.sessions.remove()
    state.engine.dispose()
