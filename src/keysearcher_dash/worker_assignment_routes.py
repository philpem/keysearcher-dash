"""Assignment heartbeat, candidate, completion and status HTTP routes."""

import re
import uuid

from flask import Blueprint, Response, current_app, jsonify

from keysearcher_dash.assignment_lifecycle import (
    AssignmentNotActiveError,
    AssignmentTerminalError,
    CompletionEvidenceConflictError,
    CompletionSubmission,
    lock_owned_assignment,
    record_candidate,
    record_completion,
    record_heartbeat,
    require_candidate_assignment,
    validate_completion_submission,
    validate_heartbeat_progress,
)
from keysearcher_dash.database import database
from keysearcher_dash.worker_transport import (
    JsonObject,
    assignment_owned_by,
    authenticate_node,
    idempotent,
    json_object,
    nonnegative_integer,
    positive_integer,
    problem,
)


def heartbeat(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    """Record progress, recovering an expired lease when it remains unclaimed."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    try:
        body = json_object({"groups_completed"})
        groups_completed = body["groups_completed"]
        if isinstance(groups_completed, bool) or not isinstance(groups_completed, int):
            raise ValueError("groups_completed must be a non-negative integer")
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))
    assignment = lock_owned_assignment(database.session, node.id, assignment_id)
    if assignment is None:
        return problem(404, "assignment_not_found", "Assignment not found")
    try:
        validate_heartbeat_progress(assignment, groups_completed)
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))
    now = current_app.config["TIME_PROVIDER"]()

    def operation() -> tuple[JsonObject, int]:
        record_heartbeat(
            database.session,
            assignment,
            groups_completed,
            now,
            current_app.config["MINIMUM_LEASE_SECONDS"],
        )
        return {
            "state": assignment.state,
            "lease_expires_at": assignment.lease_expires_at.isoformat(),
        }, 200

    try:
        return idempotent(f"heartbeat:{node.id}:{assignment.id}", body, operation)
    except AssignmentNotActiveError:
        database.session.commit()
        return problem(409, "assignment_not_active", "Assignment is not active")
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))


def report_candidate(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    """Classify and retain one candidate reported for an assignment."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    assignment = assignment_owned_by(node, assignment_id, for_update=True)
    if isinstance(assignment, Response):
        return assignment
    try:
        require_candidate_assignment(assignment)
    except AssignmentTerminalError:
        return problem(409, "assignment_terminal", "Assignment is terminal")
    try:
        body = json_object({"candidate"})
        if (
            not isinstance(body["candidate"], str)
            or re.fullmatch(r"[0-9A-Fa-f]{14}", body["candidate"]) is None
        ):
            raise ValueError("candidate must encode seven bytes as hexadecimal")
        candidate = bytes.fromhex(body["candidate"])
    except (ValueError, TypeError) as error:
        return problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        recording = record_candidate(database.session, assignment, candidate)
        return {
            "candidate_report_id": str(recording.report.id),
            "verification_state": recording.report.verification_state,
        }, 201 if recording.created else 200

    try:
        return idempotent(f"candidate:{node.id}:{assignment.id}", body, operation)
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))


def complete_assignment(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    """Validate and retain immutable completion evidence."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    assignment = lock_owned_assignment(
        database.session,
        node.id,
        assignment_id,
    )
    if assignment is None:
        return problem(404, "assignment_not_found", "Assignment not found")
    try:
        body = json_object({"outcome", "candidates_tested", "elapsed_ms"})
        if body["outcome"] not in {
            "not_found",
            "candidate_reported",
            "execution_error",
        }:
            raise ValueError(
                "outcome must be not_found, candidate_reported or execution_error"
            )
        candidates_tested = nonnegative_integer(
            body["candidates_tested"], "candidates_tested"
        )
        elapsed_ms = positive_integer(body["elapsed_ms"], "elapsed_ms")
        submission = CompletionSubmission(
            outcome=body["outcome"],
            candidates_tested=candidates_tested,
            elapsed_ms=elapsed_ms,
        )
        validate_completion_submission(database.session, assignment, submission)
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        recording = record_completion(
            database.session,
            assignment,
            node,
            submission,
            current_app.config["TIME_PROVIDER"](),
            current_app.config["AUDIT_RANDOM_PROVIDER"],
        )
        return {
            "accepted": recording.accepted,
            "state": recording.assignment_state,
            "validation_state": recording.validation_state,
        }, 201 if recording.created else 200

    try:
        return idempotent(f"completion:{node.id}:{assignment.id}", body, operation)
    except CompletionEvidenceConflictError as error:
        database.session.rollback()
        return problem(
            409,
            "completion_conflict",
            "Completion evidence conflict",
            str(error),
        )
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))


def get_assignment(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    """Return disclosure-safe state for one owned assignment."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    assignment = assignment_owned_by(node, assignment_id)
    if isinstance(assignment, Response):
        return assignment
    return jsonify(
        {
            "assignment_id": str(assignment.id),
            "state": assignment.state,
            "lease_expires_at": assignment.lease_expires_at.isoformat(),
        }
    )


def register_assignment_routes(blueprint: Blueprint) -> None:
    """Register assignment endpoints on the worker v1 blueprint."""

    prefix = "/nodes/<uuid:node_id>/assignments/<uuid:assignment_id>"
    blueprint.add_url_rule(
        f"{prefix}/heartbeat",
        view_func=heartbeat,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        f"{prefix}/candidates",
        view_func=report_candidate,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        f"{prefix}/completion",
        view_func=complete_assignment,
        methods=["POST"],
    )
    blueprint.add_url_rule(prefix, view_func=get_assignment, methods=["GET"])
