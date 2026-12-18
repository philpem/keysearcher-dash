"""Node registration and authenticated identity HTTP routes."""

import hmac
import uuid

from flask import Blueprint, Response, jsonify

from keysearcher_dash.database import database
from keysearcher_dash.models import Node
from keysearcher_dash.node_profiles import issue_profile_claim
from keysearcher_dash.rate_limits import enforce_node_registration_rate_limit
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
        limited_response = enforce_node_registration_rate_limit()
        if limited_response is not None:
            return limited_response
        return problem(422, "invalid_request", "Invalid request", str(error))

    existing = database.session.get(Node, node_id)
    credential_matches = existing is not None and hmac.compare_digest(
        existing.credential_digest,
        digest,
    )
    if not credential_matches:
        limited_response = enforce_node_registration_rate_limit()
        if limited_response is not None:
            return limited_response

    def operation() -> tuple[JsonObject, int]:
        if existing is not None:
            if not credential_matches:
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


def create_profile_claim(node_id: uuid.UUID) -> Response:
    """Issue a one-time browser link to edit the node's public profile."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    node = database.session.get(Node, node.id, with_for_update=True)
    if node is None:
        return problem(404, "node_not_found", "Node not found")
    profile_path = issue_profile_claim(node)
    database.session.commit()
    return jsonify({"profile_path": profile_path})


def register_node_routes(blueprint: Blueprint) -> None:
    """Register node endpoints on the worker v1 blueprint."""

    blueprint.add_url_rule("/nodes", view_func=register_node, methods=["POST"])
    blueprint.add_url_rule(
        "/nodes/<uuid:node_id>",
        view_func=get_node,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/nodes/<uuid:node_id>/profile-claim",
        view_func=create_profile_claim,
        methods=["POST"],
    )
