"""Node registration and authenticated identity HTTP routes."""

import hmac
import uuid

from flask import Blueprint, Response, jsonify

from keysearcher_dash.database import database
from keysearcher_dash.models import Node
from keysearcher_dash.worker_transport import (
    JsonObject,
    RequestConflictError,
    authenticate_node,
    credential_digest,
    idempotent,
    json_object,
    node_json,
    parse_uuid,
    problem,
)


def register_node() -> Response:
    """Register or recover a client-generated anonymous node identity."""

    try:
        body = json_object({"node_id", "credential"})
        node_id = parse_uuid(body["node_id"], "node_id")
        digest = credential_digest(body["credential"])
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        existing = database.session.get(Node, node_id)
        if existing is not None:
            if not hmac.compare_digest(existing.credential_digest, digest):
                raise RequestConflictError(
                    "node identity already exists with another credential"
                )
            return node_json(existing), 200
        node = Node(id=node_id, credential_digest=digest)
        database.session.add(node)
        database.session.flush()
        return node_json(node), 201

    try:
        return idempotent(f"register-node:{node_id}", body, operation)
    except RequestConflictError as error:
        database.session.rollback()
        return problem(
            409, "node_identity_conflict", "Node identity conflict", str(error)
        )
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))


def get_node(node_id: uuid.UUID) -> Response:
    """Return the authenticated node's disclosure-safe identity."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    return jsonify(node_json(node))


def register_node_routes(blueprint: Blueprint) -> None:
    """Register node endpoints on the worker v1 blueprint."""

    blueprint.add_url_rule("/nodes", view_func=register_node, methods=["POST"])
    blueprint.add_url_rule(
        "/nodes/<uuid:node_id>",
        view_func=get_node,
        methods=["GET"],
    )
