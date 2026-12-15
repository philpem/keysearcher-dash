"""Shared HTTP transport for the authenticated worker protocol.

This module owns exact JSON syntax, credential authentication, disclosure-safe
resource lookup, RFC 9457 problem responses and idempotent mutation commits.
Resource route modules use these helpers to map wire values to domain lifecycle
operations; domain modules never import Flask request state.
"""

import base64
import hashlib
import hmac
import json
import uuid
from collections.abc import Callable
from typing import Any

from flask import Response, current_app, g, jsonify, request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from keysearcher_dash.assignment_lifecycle import find_owned_assignment
from keysearcher_dash.authorization import bearer_credential
from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Assignment,
    Executor,
    IdempotencyRecord,
    Node,
)
from keysearcher_dash.protocol_retention import record_security_event
from keysearcher_dash.rate_limits import enforce_authenticated_worker_rate_limit

JsonObject = dict[str, Any]
Mutation = Callable[[], tuple[JsonObject, int]]


class RequestConflictError(RuntimeError):
    """Raised when a syntactically valid mutation conflicts with ownership."""


def problem(status: int, code: str, title: str, detail: str | None = None) -> Response:
    """Return a disclosure-limited RFC 9457-style problem response."""

    body: JsonObject = {
        "type": f"about:blank#{code}",
        "title": title,
        "status": status,
        "code": code,
    }
    if detail is not None:
        body["detail"] = detail
    response = jsonify(body)
    response.status_code = status
    response.content_type = "application/problem+json"
    return response


def json_object(required: set[str], optional: set[str] | None = None) -> JsonObject:
    """Read a JSON object with an exact, endpoint-specific field set."""

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    permitted = required | (optional or set())
    missing = required - body.keys()
    extra = body.keys() - permitted
    if missing:
        raise ValueError(f"missing fields: {', '.join(sorted(missing))}")
    if extra:
        raise ValueError(f"unknown fields: {', '.join(sorted(extra))}")
    return body


def parse_uuid(value: object, field: str) -> uuid.UUID:
    """Parse one UUID field without accepting non-string JSON values."""

    if not isinstance(value, str):
        raise ValueError(f"{field} must be a UUID string")
    try:
        return uuid.UUID(value)
    except ValueError as error:
        raise ValueError(f"{field} must be a UUID string") from error


def positive_integer(value: object, field: str) -> int:
    """Parse a positive JSON integer while rejecting booleans."""

    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def nonnegative_integer(value: object, field: str) -> int:
    """Parse a non-negative JSON integer while rejecting booleans."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer")
    return value


def _credential_bytes(value: object) -> bytes:
    if not isinstance(value, str) or len(value) != 43:
        raise ValueError("credential must be 32 random bytes encoded as base64url")
    try:
        decoded = base64.b64decode(value + "=", altchars=b"-_", validate=True)
    except (ValueError, base64.binascii.Error) as error:
        raise ValueError(
            "credential must be 32 random bytes encoded as base64url"
        ) from error
    if len(decoded) != 32:
        raise ValueError("credential must be 32 random bytes encoded as base64url")
    return decoded


def credential_digest(value: object) -> bytes:
    """Validate and digest a wire credential with the deployment pepper."""

    credential = _credential_bytes(value)
    return hmac.digest(
        current_app.config["NODE_CREDENTIAL_PEPPER"], credential, "sha256"
    )


def node_json(node: Node) -> JsonObject:
    """Serialize the public fields of one authenticated node."""

    return {
        "node_id": str(node.id),
        "registered_at": node.registered_at.isoformat(),
        "revoked": node.revoked_at is not None,
    }


def authenticate_node(node_id: uuid.UUID) -> Node | Response:
    """Authenticate a bearer secret without exposing whether the UUID exists."""

    value = bearer_credential(request.headers.get("Authorization", ""))
    if value is None:
        return problem(401, "invalid_node_credential", "Authentication required")
    try:
        supplied_digest = credential_digest(value)
    except ValueError:
        return problem(401, "invalid_node_credential", "Authentication required")

    node = database.session.get(Node, node_id)
    stored_digest = node.credential_digest if node is not None else bytes(32)
    credentials_match = hmac.compare_digest(stored_digest, supplied_digest)
    if node is None or node.revoked_at is not None or not credentials_match:
        return problem(401, "invalid_node_credential", "Authentication required")
    limited_response = enforce_authenticated_worker_rate_limit(node.id)
    if limited_response is not None:
        return limited_response
    g.worker_node = node
    return node


def _request_digest(body: JsonObject) -> bytes:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).digest()


def _idempotency_key() -> uuid.UUID:
    value = request.headers.get("Idempotency-Key")
    if value is None:
        raise ValueError("Idempotency-Key header is required")
    return parse_uuid(value, "Idempotency-Key")


def idempotent(scope: str, body: JsonObject, operation: Mutation) -> Response:
    """Execute one mutation or replay its byte-equivalent stored outcome."""

    key = _idempotency_key()
    digest = _request_digest(body)
    existing = database.session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.scope == scope,
            IdempotencyRecord.idempotency_key == key,
        )
    )
    if existing is not None:
        if not hmac.compare_digest(existing.request_digest, digest):
            worker_node = getattr(g, "worker_node", None)
            record_security_event(
                database.session,
                node_id=worker_node.id if worker_node is not None else None,
                event_type="idempotency_conflict",
                scope=scope,
                detail=json.dumps({"idempotency_key": str(key)}, separators=(",", ":")),
                now=current_app.config["TIME_PROVIDER"](),
                coalesce_seconds=current_app.config["SECURITY_EVENT_COALESCE_SECONDS"],
            )
            database.session.commit()
            return problem(
                409,
                "idempotency_conflict",
                "Idempotency key was reused with different content",
            )
        return current_app.response_class(
            existing.response_json,
            status=existing.response_status,
            content_type="application/json",
        )

    response_body, status = operation()
    serialized = json.dumps(response_body, sort_keys=True, separators=(",", ":"))
    database.session.add(
        IdempotencyRecord(
            scope=scope,
            idempotency_key=key,
            request_digest=digest,
            response_status=status,
            response_json=serialized,
        )
    )
    try:
        database.session.commit()
    except IntegrityError:
        # A concurrent identical retry may win the unique-key race. Re-read it;
        # any other constraint failure remains an internal error.
        database.session.rollback()
        raced = database.session.scalar(
            select(IdempotencyRecord).where(
                IdempotencyRecord.scope == scope,
                IdempotencyRecord.idempotency_key == key,
            )
        )
        if raced is None or not hmac.compare_digest(raced.request_digest, digest):
            raise
        serialized = raced.response_json
        status = raced.response_status
    return current_app.response_class(
        serialized, status=status, content_type="application/json"
    )


def executor_owned_by(
    node: Node,
    executor_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Executor | Response:
    """Resolve an owned executor, optionally locking configuration changes."""

    executor = database.session.get(Executor, executor_id, with_for_update=for_update)
    if executor is None or executor.node_id != node.id:
        return problem(404, "executor_not_found", "Executor not found")
    return executor


def assignment_owned_by(
    node: Node,
    assignment_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Assignment | Response:
    """Resolve an owned assignment without disclosing another node's resource."""

    assignment = find_owned_assignment(
        database.session,
        node.id,
        assignment_id,
        for_update=for_update,
    )
    if assignment is None:
        return problem(404, "assignment_not_found", "Assignment not found")
    return assignment
