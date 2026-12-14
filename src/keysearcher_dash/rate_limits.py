"""Bounded in-process abuse throttling for public HTTP entry points.

This is a defense-in-depth limit, not distributed accounting: each Gunicorn
process owns an independent fixed-window table. Anonymous registration is keyed
by the Caddy-validated source address, while normal worker traffic is additionally
keyed by a one-way digest of its bearer credential. The bounded table fails
closed for previously unseen keys when full, preventing memory-exhaustion attacks.
"""

import hashlib
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from flask import Flask, Response, jsonify, request

from keysearcher_dash.authorization import bearer_credential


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


def _credential_subject() -> str | None:
    credential = bearer_credential(request.headers.get("Authorization", ""))
    if credential is None:
        return None
    return hashlib.sha256(credential.encode("utf-8")).hexdigest()


def init_rate_limits(app: Flask) -> None:
    """Install worker-API limits using validated application configuration."""

    limiter = FixedWindowLimiter(
        app.config["RATE_LIMIT_MAXIMUM_KEYS"],
        app.config["RATE_LIMIT_TIME_PROVIDER"],
    )
    app.extensions["keysearcher_rate_limiter"] = limiter

    @app.before_request
    def enforce_public_rate_limits() -> Response | None:
        source = request.remote_addr or "unknown"
        if request.method == "POST" and request.path == "/test-access":
            retry_after = limiter.acquire(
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

        retry_after = limiter.acquire(
            "worker-source",
            source,
            app.config["WORKER_SOURCE_REQUESTS_PER_MINUTE"],
            60,
        )
        if retry_after is not None:
            return _limited_response(retry_after)

        if request.method == "POST" and request.path == "/api/worker/v1/nodes":
            retry_after = limiter.acquire(
                "registration",
                source,
                app.config["NODE_REGISTRATIONS_PER_HOUR"],
                3600,
            )
            if retry_after is not None:
                return _limited_response(retry_after)

        credential = _credential_subject()
        if credential is not None:
            retry_after = limiter.acquire(
                "worker-credential",
                credential,
                app.config["WORKER_CREDENTIAL_REQUESTS_PER_MINUTE"],
                60,
            )
            if retry_after is not None:
                return _limited_response(retry_after)
        return None
