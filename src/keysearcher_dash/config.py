"""Validated environment configuration for the control plane.

Configuration names are centralized here so development, tests, containers and
deployment do not independently reinterpret environment variables. Missing
security-sensitive values fail during process startup with actionable messages.
"""

import os
import secrets
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from keysearcher_dash.clock import utc_now
from keysearcher_dash.work_sizing import MAX_CANDIDATES_PER_SECOND

_SIGNED_BIGINT_MAX = (1 << 63) - 1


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


def _metrics_bearer_token(environment: Mapping[str, str]) -> str | None:
    """Return the optional secret protecting the Prometheus endpoint.

    An absent token disables metrics entirely. When enabled, the minimum length
    makes online guessing impractical even if an operator uses printable text
    instead of the recommended randomly generated hexadecimal value.
    """

    token = environment.get("KEYSEARCHER_METRICS_BEARER_TOKEN", "").strip()
    if not token:
        return None
    if len(token) < 32:
        raise ConfigurationError(
            "KEYSEARCHER_METRICS_BEARER_TOKEN must contain at least 32 characters"
        )
    return token


def _test_password(environment: Mapping[str, str]) -> str | None:
    """Return the optional password protecting browser test-campaign access."""

    # Retain the deployed environment name so existing operator configuration
    # remains valid; its value is an ordinary human-entered password.
    password = environment.get("KEYSEARCHER_TEST_ACCESS_KEY", "")
    if not password:
        return None
    return password


def _positive_integer(environment: Mapping[str, str], name: str, default: int) -> int:
    """Return one positive integer policy value from the environment."""

    raw_value = environment.get(name, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError as error:
        raise ConfigurationError(f"{name} must be a positive integer") from error
    if value <= 0:
        raise ConfigurationError(f"{name} must be a positive integer")
    return value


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

    maximum_effective_rate = _positive_integer(
        values,
        "KEYSEARCHER_MAX_EFFECTIVE_EXECUTOR_RATE",
        100_000_000_000,
    )
    maximum_active_executors = _positive_integer(
        values,
        "KEYSEARCHER_MAX_ACTIVE_EXECUTORS",
        4096,
    )
    maximum_node_executors = _positive_integer(
        values,
        "KEYSEARCHER_MAX_ACTIVE_EXECUTORS_PER_NODE",
        64,
    )
    minimum_primary_work_candidates = _positive_integer(
        values,
        "KEYSEARCHER_MINIMUM_PRIMARY_WORK_CANDIDATES",
        2_000_000_000,
    )
    maximum_adaptive_work_seconds = _positive_integer(
        values,
        "KEYSEARCHER_MAXIMUM_ADAPTIVE_WORK_SECONDS",
        14_400,
    )
    if maximum_effective_rate > MAX_CANDIDATES_PER_SECOND:
        raise ConfigurationError(
            "KEYSEARCHER_MAX_EFFECTIVE_EXECUTOR_RATE must not exceed the "
            "protocol's complete-keyspace rate bound"
        )
    if maximum_node_executors > maximum_active_executors:
        raise ConfigurationError(
            "KEYSEARCHER_MAX_ACTIVE_EXECUTORS_PER_NODE must not exceed "
            "KEYSEARCHER_MAX_ACTIVE_EXECUTORS"
        )
    if maximum_effective_rate * maximum_active_executors > _SIGNED_BIGINT_MAX:
        raise ConfigurationError(
            "the configured effective executor rate and active-executor limit "
            "would overflow campaign rate accounting"
        )
    if minimum_primary_work_candidates > MAX_CANDIDATES_PER_SECOND:
        raise ConfigurationError(
            "KEYSEARCHER_MINIMUM_PRIMARY_WORK_CANDIDATES must not exceed the "
            "complete 56-bit keyspace"
        )

    return {
        "DEPLOYMENT": deployment,
        "DATABASE_URL": _required(values, "KEYSEARCHER_DATABASE_URL"),
        "SECRET_KEY": _secret_key(values, deployment),
        "NODE_CREDENTIAL_PEPPER": _credential_pepper(values, deployment),
        "METRICS_BEARER_TOKEN": _metrics_bearer_token(values),
        "TEST_PASSWORD": _test_password(values),
        "TRUSTED_HOSTS": _trusted_hosts(values, deployment),
        "MAX_CONTENT_LENGTH": 64 * 1024,
        "TIME_PROVIDER": utc_now,
        "MINIMUM_LEASE_SECONDS": 3600,
        "HEARTBEAT_INTERVAL_SECONDS": 60,
        "AUDIT_RANDOM_PROVIDER": secrets.SystemRandom().random,
        "DIAGNOSTIC_CHOICE_PROVIDER": secrets.SystemRandom().choice,
        "RATE_LIMIT_TIME_PROVIDER": time.monotonic,
        "RATE_LIMIT_MAXIMUM_KEYS": 10_000,
        "WORKER_SOURCE_REQUESTS_PER_MINUTE": 600,
        "WORKER_CREDENTIAL_REQUESTS_PER_MINUTE": 180,
        "NODE_REGISTRATIONS_PER_HOUR": 10,
        "TEST_PASSWORD_ATTEMPTS_PER_MINUTE": _positive_integer(
            values, "KEYSEARCHER_TEST_PASSWORD_ATTEMPTS_PER_MINUTE", 10
        ),
        # The raw benchmark remains available for diagnostics. Scheduling and public
        # accounting use this ceiling, so unusually fast systems receive shorter
        # work and return for another assignment without threatening global sums.
        "MAX_EFFECTIVE_EXECUTOR_RATE": maximum_effective_rate,
        "MAX_ACTIVE_EXECUTORS": maximum_active_executors,
        "MAX_ACTIVE_EXECUTORS_PER_NODE": maximum_node_executors,
        # A recovery-campaign candidate floor reduces durable rows from slow
        # executors. The time cap bounds cost if a longer assignment is lost.
        "MINIMUM_PRIMARY_WORK_CANDIDATES": minimum_primary_work_candidates,
        "MAXIMUM_ADAPTIVE_WORK_SECONDS": maximum_adaptive_work_seconds,
        "IDEMPOTENCY_RETENTION_DAYS": _positive_integer(
            values, "KEYSEARCHER_IDEMPOTENCY_RETENTION_DAYS", 7
        ),
        "HEARTBEAT_IDEMPOTENCY_RETENTION_HOURS": _positive_integer(
            values, "KEYSEARCHER_HEARTBEAT_IDEMPOTENCY_RETENTION_HOURS", 24
        ),
        "SECURITY_EVENT_RETENTION_DAYS": _positive_integer(
            values, "KEYSEARCHER_SECURITY_EVENT_RETENTION_DAYS", 90
        ),
        "SECURITY_EVENT_COALESCE_SECONDS": _positive_integer(
            values, "KEYSEARCHER_SECURITY_EVENT_COALESCE_SECONDS", 3600
        ),
        "REFERENCE_LIBRARY_PATH": values.get(
            "KEYSEARCHER_REFERENCE_LIBRARY", str(_DEFAULT_REFERENCE_LIBRARY)
        ),
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": deployment != "development",
    }
