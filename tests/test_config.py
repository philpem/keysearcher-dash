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


def test_admin_oidc_configuration_is_all_or_nothing() -> None:
    environment = {
        "KEYSEARCHER_DEPLOYMENT": "testing",
        "KEYSEARCHER_DATABASE_URL": "sqlite+pysqlite:///:memory:",
        "KEYSEARCHER_SECRET_KEY": "test-secret",
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "test-pepper",
        "KEYSEARCHER_TRUSTED_HOSTS": "localhost",
        "KEYSEARCHER_ADMIN_OIDC_METADATA_URL": (
            "https://identity.example/.well-known/openid-configuration"
        ),
    }
    with pytest.raises(ConfigurationError, match="configuration is incomplete"):
        load_config(environment)

    environment.update(
        {
            "KEYSEARCHER_ADMIN_OIDC_METADATA_URL": "ftp://localhost/discovery",
            "KEYSEARCHER_ADMIN_OIDC_CLIENT_ID": "keysearcher",
            "KEYSEARCHER_ADMIN_OIDC_CLIENT_SECRET": "client-secret",
            "KEYSEARCHER_ADMIN_OIDC_ALLOWED_SUBJECTS": "admin-subject",
        }
    )
    with pytest.raises(ConfigurationError, match="must be an HTTPS URL"):
        load_config(environment)


def test_admin_oidc_requires_secure_metadata_and_explicit_subjects() -> None:
    environment = {
        "KEYSEARCHER_DEPLOYMENT": "production",
        "KEYSEARCHER_DATABASE_URL": "postgresql+psycopg://db/keysearcher",
        "KEYSEARCHER_SECRET_KEY": "x" * 32,
        "KEYSEARCHER_NODE_CREDENTIAL_PEPPER": "p" * 32,
        "KEYSEARCHER_TRUSTED_HOSTS": "search.example",
        "KEYSEARCHER_ADMIN_OIDC_METADATA_URL": (
            "http://identity.example/.well-known/openid-configuration"
        ),
        "KEYSEARCHER_ADMIN_OIDC_CLIENT_ID": "keysearcher",
        "KEYSEARCHER_ADMIN_OIDC_CLIENT_SECRET": "client-secret",
        "KEYSEARCHER_ADMIN_OIDC_ALLOWED_SUBJECTS": "admin-subject",
    }
    with pytest.raises(ConfigurationError, match="must be an HTTPS URL"):
        load_config(environment)

    environment["KEYSEARCHER_ADMIN_OIDC_METADATA_URL"] = (
        "https://identity.example/.well-known/openid-configuration"
    )
    config = load_config(environment)
    assert config["ADMIN_OIDC_ENABLED"] is True
    assert config["ADMIN_OIDC_ALLOWED_SUBJECTS"] == frozenset({"admin-subject"})
