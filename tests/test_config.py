"""Configuration boundary tests for fail-closed production startup."""

import pytest

from keysearcher_dash.config import ConfigurationError, load_config


def test_required_database_url_is_not_defaulted() -> None:
    with pytest.raises(ConfigurationError, match="KEYSEARCHER_DATABASE_URL"):
        load_config({"KEYSEARCHER_SECRET_KEY": "test"})


def test_required_secret_key_is_not_defaulted() -> None:
    with pytest.raises(ConfigurationError, match="KEYSEARCHER_SECRET_KEY"):
        load_config({"KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:"})


def test_required_node_credential_pepper_is_not_defaulted() -> None:
    environment = {
        "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
        "KEYSEARCHER_SECRET_KEY": "test-secret",
    }
    with pytest.raises(ConfigurationError, match="KEYSEARCHER_NODE_CREDENTIAL_PEPPER"):
        load_config(environment)


def test_production_requires_explicit_trusted_hosts() -> None:
    environment = {
        "KEYSEARCHER_DEPLOYMENT": "production",
        "KEYSEARCHER_DATABASE_URL": "postgresql+psycopg://db/keysearcher",
        "KEYSEARCHER_SECRET_KEY": "x" * 32,
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "p" * 32,
    }
    with pytest.raises(ConfigurationError, match="KEYSEARCHER_TRUSTED_HOSTS"):
        load_config(environment)


def test_production_cookie_and_host_security() -> None:
    environment = {
        "KEYSEARCHER_DEPLOYMENT": "production",
        "KEYSEARCHER_DATABASE_URL": "postgresql+psycopg://db/keysearcher",
        "KEYSEARCHER_SECRET_KEY": "x" * 32,
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "p" * 32,
        "KEYSEARCHER_TRUSTED_HOSTS": "search.example,admin.search.example",
    }
    config = load_config(environment)
    assert config["SESSION_COOKIE_SECURE"] is True
    assert config["TRUSTED_HOSTS"] == [
        "search.example",
        "admin.search.example",
    ]


def test_production_rejects_short_secret_key() -> None:
    environment = {
        "KEYSEARCHER_DEPLOYMENT": "production",
        "KEYSEARCHER_DATABASE_URL": "postgresql+psycopg://db/keysearcher",
        "KEYSEARCHER_SECRET_KEY": "too-short",
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "p" * 32,
        "KEYSEARCHER_TRUSTED_HOSTS": "search.example",
    }
    with pytest.raises(ConfigurationError, match="at least 32 characters"):
        load_config(environment)


def test_production_rejects_short_credential_pepper() -> None:
    environment = {
        "KEYSEARCHER_DEPLOYMENT": "production",
        "KEYSEARCHER_DATABASE_URL": "postgresql+psycopg://db/keysearcher",
        "KEYSEARCHER_SECRET_KEY": "x" * 32,
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "too-short",
        "KEYSEARCHER_TRUSTED_HOSTS": "search.example",
    }
    with pytest.raises(ConfigurationError, match="PEPPER must contain at least 32"):
        load_config(environment)


def test_worker_scheduling_and_retention_defaults_are_bounded() -> None:
    config = load_config(
        {
            "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
            "KEYSEARCHER_SECRET_KEY": "test-secret",
            "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
        }
    )
    assert config["MAX_EFFECTIVE_EXECUTOR_RATE"] == 100_000_000_000
    assert config["MAX_ACTIVE_EXECUTORS"] == 4096
    assert config["MAX_ACTIVE_EXECUTORS_PER_NODE"] == 64
    assert config["MINIMUM_PRIMARY_WORK_CANDIDATES"] == 2_000_000_000
    assert config["MAXIMUM_ADAPTIVE_WORK_SECONDS"] == 14_400
    assert config["IDEMPOTENCY_RETENTION_DAYS"] == 7
    assert config["HEARTBEAT_IDEMPOTENCY_RETENTION_HOURS"] == 24
    assert config["SECURITY_EVENT_RETENTION_DAYS"] == 90
    assert config["METRICS_BEARER_TOKEN"] is None
    assert config["TEST_PASSWORD"] is None
    assert config["TEST_PASSWORD_ATTEMPTS_PER_MINUTE"] == 10


def test_test_password_is_preserved_without_a_machine_key_length_rule() -> None:
    password = "correct horse battery staple"  # noqa: S105 - test fixture
    config = load_config(
        {
            "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
            "KEYSEARCHER_SECRET_KEY": "test-secret",
            "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
            "KEYSEARCHER_TEST_ACCESS_KEY": password,
        }
    )
    assert config["TEST_PASSWORD"] == password


def test_metrics_token_must_be_long_when_endpoint_is_enabled() -> None:
    environment = {
        "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
        "KEYSEARCHER_SECRET_KEY": "test-secret",
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
        "KEYSEARCHER_METRICS_BEARER_TOKEN": "too-short",
    }
    with pytest.raises(ConfigurationError, match="METRICS_BEARER_TOKEN"):
        load_config(environment)


def test_metrics_token_is_preserved_for_authorization() -> None:
    token = "metrics-" + "a" * 32
    config = load_config(
        {
            "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
            "KEYSEARCHER_SECRET_KEY": "test-secret",
            "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
            "KEYSEARCHER_METRICS_BEARER_TOKEN": token,
        }
    )
    assert config["METRICS_BEARER_TOKEN"] == token


def test_worker_scheduling_limits_must_fit_rate_accounting() -> None:
    environment = {
        "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
        "KEYSEARCHER_SECRET_KEY": "test-secret",
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
        "KEYSEARCHER_MAX_EFFECTIVE_EXECUTOR_RATE": str(1 << 56),
        "KEYSEARCHER_MAX_ACTIVE_EXECUTORS": "128",
        "KEYSEARCHER_MAX_ACTIVE_EXECUTORS_PER_NODE": "1",
    }
    with pytest.raises(ConfigurationError, match="overflow campaign rate accounting"):
        load_config(environment)


def test_effective_rate_cannot_exceed_protocol_rate_bound() -> None:
    environment = {
        "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
        "KEYSEARCHER_SECRET_KEY": "test-secret",
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
        "KEYSEARCHER_MAX_EFFECTIVE_EXECUTOR_RATE": str((1 << 56) + 1),
    }
    with pytest.raises(ConfigurationError, match="complete-keyspace rate bound"):
        load_config(environment)


def test_primary_work_candidate_floor_cannot_exceed_keyspace() -> None:
    environment = {
        "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
        "KEYSEARCHER_SECRET_KEY": "test-secret",
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
        "KEYSEARCHER_MINIMUM_PRIMARY_WORK_CANDIDATES": str((1 << 56) + 1),
    }
    with pytest.raises(ConfigurationError, match="complete 56-bit keyspace"):
        load_config(environment)


def test_per_node_executor_limit_cannot_exceed_global_limit() -> None:
    environment = {
        "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
        "KEYSEARCHER_SECRET_KEY": "test-secret",
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
        "KEYSEARCHER_MAX_ACTIVE_EXECUTORS": "2",
        "KEYSEARCHER_MAX_ACTIVE_EXECUTORS_PER_NODE": "3",
    }
    with pytest.raises(ConfigurationError, match="must not exceed"):
        load_config(environment)
