"""Validated environment configuration for the control plane.

Configuration names are centralized here so development, tests, containers and
deployment do not independently reinterpret environment variables. Missing
security-sensitive values fail during process startup with actionable messages.
"""

import os
import secrets
import time
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from keysearcher_dash.clock import utc_now


class ConfigurationError(RuntimeError):
    """Raised when required process configuration is absent or inconsistent."""


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_REFERENCE_LIBRARY = (
    _PROJECT_ROOT / "vendor" / "keysearcher" / "build" / "libkeysearcher_reference.so"
)


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"required environment variable {name} is not set")
    return value


def _trusted_hosts(environment: Mapping[str, str], deployment: str) -> list[str]:
    raw_hosts = environment.get("KEYSEARCHER_TRUSTED_HOSTS", "")
    hosts = [host.strip() for host in raw_hosts.split(",") if host.strip()]
    if hosts:
        return hosts
    if deployment == "development":
        return ["localhost", "127.0.0.1"]
    raise ConfigurationError(
        "KEYSEARCHER_TRUSTED_HOSTS must list the accepted HTTP host names"
    )


def _secret_key(environment: Mapping[str, str], deployment: str) -> str:
    secret_key = _required(environment, "KEYSEARCHER_SECRET_KEY")
    if deployment == "production" and len(secret_key) < 32:
        raise ConfigurationError(
            "KEYSEARCHER_SECRET_KEY must contain at least 32 characters in production"
        )
    return secret_key


def _credential_pepper(environment: Mapping[str, str], deployment: str) -> bytes:
    """Return the server secret used to digest node bearer credentials."""

    pepper = _required(environment, "KEYSEARCHER_NODE_CREDENTIAL_PEPPER")
    if deployment == "production" and len(pepper) < 32:
        raise ConfigurationError(
            "KEYSEARCHER_NODE_CREDENTIAL_PEPPER must contain at least 32 "
            "characters in production"
        )
    return pepper.encode("utf-8")


def _admin_oidc_config(
    environment: Mapping[str, str], deployment: str
) -> dict[str, Any]:
    """Validate the optional administrator OpenID Connect client boundary."""

    names = {
        "metadata_url": "KEYSEARCHER_ADMIN_OIDC_METADATA_URL",
        "client_id": "KEYSEARCHER_ADMIN_OIDC_CLIENT_ID",
        "client_secret": "KEYSEARCHER_ADMIN_OIDC_CLIENT_SECRET",
        "allowed_subjects": "KEYSEARCHER_ADMIN_OIDC_ALLOWED_SUBJECTS",
    }
    values = {key: environment.get(name, "").strip() for key, name in names.items()}
    configured = [key for key, value in values.items() if value]
    if not configured:
        return {
            "ADMIN_OIDC_ENABLED": False,
            "ADMIN_OIDC_ALLOWED_SUBJECTS": frozenset(),
        }
    missing = [names[key] for key, value in values.items() if not value]
    if missing:
        raise ConfigurationError(
            "administrator OpenID Connect configuration is incomplete; missing "
            + ", ".join(missing)
        )

    metadata = urlsplit(values["metadata_url"])
    loopback_development = (
        deployment != "production"
        and metadata.scheme == "http"
        and metadata.hostname in {"127.0.0.1", "localhost"}
    )
    if (
        metadata.hostname is None
        or (metadata.scheme != "https" and not loopback_development)
        or metadata.username is not None
        or metadata.password is not None
        or metadata.query
        or metadata.fragment
    ):
        raise ConfigurationError(
            "KEYSEARCHER_ADMIN_OIDC_METADATA_URL must be an HTTPS URL without "
            "credentials, query or fragment"
        )
    allowed_subjects = frozenset(
        subject.strip()
        for subject in values["allowed_subjects"].split(",")
        if subject.strip()
    )
    if not allowed_subjects:
        raise ConfigurationError(
            "KEYSEARCHER_ADMIN_OIDC_ALLOWED_SUBJECTS must contain an administrator"
        )
    return {
        "ADMIN_OIDC_ENABLED": True,
        "ADMIN_OIDC_METADATA_URL": values["metadata_url"],
        "ADMIN_OIDC_CLIENT_ID": values["client_id"],
        "ADMIN_OIDC_CLIENT_SECRET": values["client_secret"],
        "ADMIN_OIDC_ALLOWED_SUBJECTS": allowed_subjects,
    }


def load_config(environment: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Translate process environment into Flask configuration.

    `KEYSEARCHER_DEPLOYMENT` is either `development`, `testing`, or `production`.
    Cookie security remains enabled outside explicit local development.
    """

    values = os.environ if environment is None else environment
    deployment = values.get("KEYSEARCHER_DEPLOYMENT", "development").strip()
    if deployment not in {"development", "testing", "production"}:
        raise ConfigurationError(
            "KEYSEARCHER_DEPLOYMENT must be development, testing, or production"
        )

    config = {
        "DEPLOYMENT": deployment,
        "DATABASE_URL": _required(values, "KEYSEARCHER_DATABASE_URL"),
        "SECRET_KEY": _secret_key(values, deployment),
        "NODE_CREDENTIAL_PEPPER": _credential_pepper(values, deployment),
        "TRUSTED_HOSTS": _trusted_hosts(values, deployment),
        "MAX_CONTENT_LENGTH": 64 * 1024,
        "TIME_PROVIDER": utc_now,
        "MINIMUM_LEASE_SECONDS": 3600,
        "HEARTBEAT_INTERVAL_SECONDS": 60,
        "AUDIT_RANDOM_PROVIDER": secrets.SystemRandom().random,
        "RATE_LIMIT_TIME_PROVIDER": time.monotonic,
        "RATE_LIMIT_MAXIMUM_KEYS": 10_000,
        "WORKER_SOURCE_REQUESTS_PER_MINUTE": 600,
        "WORKER_CREDENTIAL_REQUESTS_PER_MINUTE": 180,
        "NODE_REGISTRATIONS_PER_HOUR": 10,
        "ADMIN_AUTH_REQUESTS_PER_MINUTE": 30,
        "REFERENCE_LIBRARY_PATH": values.get(
            "KEYSEARCHER_REFERENCE_LIBRARY", str(_DEFAULT_REFERENCE_LIBRARY)
        ),
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_NAME": "keysearcher_admin_session",
        "SESSION_COOKIE_PATH": "/admin",
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": deployment != "development",
        "SESSION_REFRESH_EACH_REQUEST": False,
        "PERMANENT_SESSION_LIFETIME": timedelta(hours=8),
    }
    config.update(_admin_oidc_config(values, deployment))
    return config
