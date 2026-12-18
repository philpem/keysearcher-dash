"""Bounded in-process abuse throttling for public HTTP entry points.

This is a defense-in-depth limit, not distributed accounting: each Gunicorn
process owns independent fixed-window tables. Pre-authentication traffic is keyed
by the Caddy-validated source address. Successfully authenticated worker traffic
is also keyed by node identity in a separate table, so attacker-selected bearer
values cannot exhaust the capacity reserved for legitimate workers. Each bounded
table fails closed for previously unseen keys when full.
"""

import math
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from flask import Flask, Response, current_app, jsonify, request


@dataclass
class _Window:
    """Request count retained for one fixed interval."""

    started_at: float
    requests: int
    interval_seconds: int


class FixedWindowLimiter:
    """Thread-safe fixed-window counters with a strict key-space bound."""

    def __init__(
        self,
        maximum_keys: int,
        time_provider: Callable[[], float] = time.monotonic,
    ) -> None:
        if maximum_keys <= 0:
            raise ValueError("rate limiter maximum_keys must be positive")
        self._maximum_keys = maximum_keys
        self._time_provider = time_provider
        self._windows: dict[tuple[str, str], _Window] = {}
        self._lock = threading.Lock()

    def acquire(
        self, category: str, subject: str, limit: int, interval_seconds: int
    ) -> int | None:
        """Count one request and return retry seconds when it is refused."""

        if limit <= 0 or interval_seconds <= 0:
            raise ValueError("rate limiter policy values must be positive")
        now = self._time_provider()
        key = (category, subject)
        with self._lock:
            window = self._windows.get(key)
            if window is not None and now - window.started_at >= interval_seconds:
                window = _Window(now, 0, interval_seconds)
                self._windows[key] = window
            if window is None:
                self._discard_expired(now)
                if len(self._windows) >= self._maximum_keys:
                    return interval_seconds
                window = _Window(now, 0, interval_seconds)
                self._windows[key] = window
            if window.requests >= limit:
                remaining = interval_seconds - (now - window.started_at)
                return max(1, math.ceil(remaining))
            window.requests += 1
            return None

    def _discard_expired(self, now: float) -> None:
        expired = [
            key
            for key, window in self._windows.items()
            if now - window.started_at >= window.interval_seconds
        ]
        for key in expired:
            del self._windows[key]


@dataclass(frozen=True)
class RateLimiters:
    """Independent capacity pools for public and authenticated subjects."""

    public: FixedWindowLimiter
    authenticated_worker: FixedWindowLimiter


def _limited_response(retry_after: int) -> Response:
    response = jsonify(
        type="about:blank#rate_limited",
        title="Too many requests",
        status=429,
        code="rate_limited",
    )
    response.status_code = 429
    response.content_type = "application/problem+json"
    response.headers["Retry-After"] = str(retry_after)
    return response


def enforce_authenticated_worker_rate_limit(node_id: uuid.UUID) -> Response | None:
    """Apply the per-node budget after bearer authentication has succeeded."""

    limiters: RateLimiters = current_app.extensions["keysearcher_rate_limiters"]
    retry_after = limiters.authenticated_worker.acquire(
        "worker-node",
        str(node_id),
        current_app.config["WORKER_CREDENTIAL_REQUESTS_PER_MINUTE"],
        60,
    )
    if retry_after is None:
        return None
    return _limited_response(retry_after)


def enforce_node_registration_rate_limit() -> Response | None:
    """Apply the creation quota after registration recovery is identified.

    Existing nodes prove possession of their credential in the registration
    body and do not create server state, so their startup recovery must remain
    available after the source has exhausted its new-node quota. The route calls
    this helper for every malformed, conflicting or genuinely new registration.
    """

    limiters: RateLimiters = current_app.extensions["keysearcher_rate_limiters"]
    source = request.remote_addr or "unknown"
    retry_after = limiters.public.acquire(
        "registration",
        source,
        current_app.config["NODE_REGISTRATIONS_PER_HOUR"],
        3600,
    )
    if retry_after is None:
        return None
    return _limited_response(retry_after)


def init_rate_limits(app: Flask) -> None:
    """Install worker-API limits using validated application configuration."""

    maximum_keys = app.config["RATE_LIMIT_MAXIMUM_KEYS"]
    time_provider = app.config["RATE_LIMIT_TIME_PROVIDER"]
    limiters = RateLimiters(
        public=FixedWindowLimiter(maximum_keys, time_provider),
        authenticated_worker=FixedWindowLimiter(maximum_keys, time_provider),
    )
    app.extensions["keysearcher_rate_limiters"] = limiters

    @app.before_request
    def enforce_public_rate_limits() -> Response | None:
        source = request.remote_addr or "unknown"
        if request.method == "POST" and request.path == "/test-access":
            retry_after = limiters.public.acquire(
                "test-password",
                source,
                app.config["TEST_PASSWORD_ATTEMPTS_PER_MINUTE"],
                60,
            )
            if retry_after is not None:
                return _limited_response(retry_after)
            return None

        if not request.path.startswith("/api/worker/v1/"):
            return None

        retry_after = limiters.public.acquire(
            "worker-source",
            source,
            app.config["WORKER_SOURCE_REQUESTS_PER_MINUTE"],
            60,
        )
        if retry_after is not None:
            return _limited_response(retry_after)

        return None
