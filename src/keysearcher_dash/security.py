"""Baseline response protections and cache policy for application responses."""

from flask import Response, request

from keysearcher_dash.static_assets import request_has_current_static_version

STATIC_CACHE_SECONDS = 3600
VERSIONED_STATIC_CACHE_SECONDS = 31536000


def apply_response_security(response: Response) -> Response:
    """Apply browser defenses and route-appropriate cache controls.

    Dynamic responses can contain current campaign or session state and must
    never be retained. Static assets are public and identical for every user,
    so a bounded cache lifetime avoids repeatedly serving and compressing the
    same stylesheets while still allowing deployments to update them promptly.
    """

    # The dashboard uses only content-versioned, same-origin styles and scripts.
    # Every other resource type remains disabled by default.
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; script-src 'self'; "
        "connect-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if request_has_current_static_version():
        response.headers["Cache-Control"] = (
            f"public, max-age={VERSIONED_STATIC_CACHE_SECONDS}, immutable"
        )
    elif request.endpoint == "static":
        # Keep direct, unversioned URLs bounded because their content can
        # change without changing the browser cache key.
        response.headers["Cache-Control"] = f"public, max-age={STATIC_CACHE_SECONDS}"
    else:
        response.headers["Cache-Control"] = "no-store"
    response.headers["Permissions-Policy"] = (
        "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
    )
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    response.headers["Strict-Transport-Security"] = (
        "max-age=31536000; includeSubDomains"
    )
    return response
