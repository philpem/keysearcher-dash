"""Minimal liveness and database-readiness endpoints.

Responses intentionally disclose no build, configuration, database or exception
details. Operators obtain diagnostics from structured server logs instead.
"""

import logging

from flask import Blueprint, Response, jsonify
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from keysearcher_dash.database import database

health_blueprint = Blueprint("health", __name__, url_prefix="/health")
logger = logging.getLogger(__name__)


def _health_response(status: str, status_code: int = 200) -> tuple[Response, int]:
    response = jsonify(status=status)
    response.headers["Cache-Control"] = "no-store"
    return response, status_code


@health_blueprint.get("/live")
def live() -> tuple[Response, int]:
    """Confirm that the HTTP process can serve a request."""

    return _health_response("ok")


@health_blueprint.get("/ready")
def ready() -> tuple[Response, int]:
    """Confirm that the process can execute a trivial database query."""

    try:
        database.session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        logger.exception("database readiness query failed")
        return _health_response("unavailable", 503)
    return _health_response("ok")
