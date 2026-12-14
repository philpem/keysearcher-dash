"""Compose the versioned worker HTTP resources on one public blueprint."""

from flask import Blueprint

from keysearcher_dash.worker_assignment_routes import register_assignment_routes
from keysearcher_dash.worker_executor_routes import register_executor_routes
from keysearcher_dash.worker_node_routes import register_node_routes

worker_api = Blueprint("worker_api", __name__, url_prefix="/api/worker/v1")

register_node_routes(worker_api)
register_executor_routes(worker_api)
register_assignment_routes(worker_api)
