"""Application factory for the CMD05 control plane.

The factory is the only place that composes configuration, database ownership,
HTTP routes and response security policy. Domain services remain independent of
Flask request globals so scheduling and integrity policy can be tested directly.
"""

from collections.abc import Mapping
from typing import Any

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from keysearcher_dash.commands import init_commands
from keysearcher_dash.config import load_config
from keysearcher_dash.database import database
from keysearcher_dash.health import health_blueprint
from keysearcher_dash.metrics import metrics_blueprint
from keysearcher_dash.node_profiles import node_profiles_blueprint
from keysearcher_dash.rate_limits import init_rate_limits
from keysearcher_dash.reference import reference_verifier
from keysearcher_dash.security import apply_response_security
from keysearcher_dash.static_assets import init_static_asset_urls
from keysearcher_dash.status import status_blueprint
from keysearcher_dash.worker_api import worker_api


def create_app(config_overrides: Mapping[str, Any] | None = None) -> Flask:
    """Create one configured application instance.

    Environment configuration is validated before extensions are initialized.
    Tests may supply explicit overrides, but production has no fallback database
    URL or session secret.
    """

    app = Flask(__name__)
    app.config.from_mapping(load_config())
    if config_overrides:
        app.config.from_mapping(config_overrides)

    if app.config["DEPLOYMENT"] == "production":
        # Production Compose does not publish the application port, so Caddy is
        # the sole direct peer. Trust exactly its one forwarded address/protocol
        # hop; trusting arbitrary hop counts would permit client spoofing.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    database.init_app(app)
    reference_verifier.init_app(app)
    init_static_asset_urls(app)
    init_rate_limits(app)
    init_commands(app)
    app.register_blueprint(health_blueprint)
    app.register_blueprint(metrics_blueprint)
    app.register_blueprint(worker_api)
    app.register_blueprint(status_blueprint)
    app.register_blueprint(node_profiles_blueprint)
    app.after_request(apply_response_security)
    return app


__all__ = ["create_app"]
