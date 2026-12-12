"""Authenticated worker protocol and transactional scheduling.

The HTTP layer validates untrusted syntax, authenticates the owning node, and
then delegates state transitions to small transaction-local operations. Mutation
outcomes are retained with a content digest so retries are safe and conflicting
reuse of an idempotency key is visible rather than silently accepted.
"""

import base64
import datetime as dt
import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Callable
from typing import Any

from flask import Blueprint, Response, current_app, g, jsonify, request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CandidateReport,
    CompletionResult,
    Executor,
    IdempotencyRecord,
    Node,
    WorkUnit,
)
from keysearcher_dash.reference import reference_verifier

worker_api = Blueprint("worker_api", __name__, url_prefix="/api/worker/v1")

JsonObject = dict[str, Any]
Mutation = Callable[[], tuple[JsonObject, int]]


class RequestConflictError(RuntimeError):
    """Raised when a syntactically valid mutation conflicts with ownership."""


def _problem(status: int, code: str, title: str, detail: str | None = None) -> Response:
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


def _json_object(required: set[str], optional: set[str] | None = None) -> JsonObject:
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


def _uuid(value: object, field: str) -> uuid.UUID:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a UUID string")
    try:
        return uuid.UUID(value)
    except ValueError as error:
        raise ValueError(f"{field} must be a UUID string") from error


def _positive_integer(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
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


def _credential_digest(credential: bytes) -> bytes:
    return hmac.digest(
        current_app.config["NODE_CREDENTIAL_PEPPER"], credential, "sha256"
    )


def _node_json(node: Node) -> JsonObject:
    return {
        "node_id": str(node.id),
        "registered_at": node.registered_at.isoformat(),
        "revoked": node.revoked_at is not None,
    }


def _authenticate_node(node_id: uuid.UUID) -> Node | Response:
    """Authenticate a bearer secret without exposing whether the UUID exists."""

    authorization = request.headers.get("Authorization", "")
    scheme, separator, value = authorization.partition(" ")
    if separator != " " or scheme.lower() != "bearer":
        return _problem(401, "invalid_node_credential", "Authentication required")
    try:
        supplied_digest = _credential_digest(_credential_bytes(value))
    except ValueError:
        return _problem(401, "invalid_node_credential", "Authentication required")

    node = database.session.get(Node, node_id)
    stored_digest = node.credential_digest if node is not None else bytes(32)
    credentials_match = hmac.compare_digest(stored_digest, supplied_digest)
    if node is None or node.revoked_at is not None or not credentials_match:
        return _problem(401, "invalid_node_credential", "Authentication required")
    g.worker_node = node
    return node


def _request_digest(body: JsonObject) -> bytes:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).digest()


def _idempotency_key() -> uuid.UUID:
    value = request.headers.get("Idempotency-Key")
    if value is None:
        raise ValueError("Idempotency-Key header is required")
    return _uuid(value, "Idempotency-Key")


def _idempotent(scope: str, body: JsonObject, operation: Mutation) -> Response:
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
            return _problem(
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


def _executor_owned_by(node: Node, executor_id: uuid.UUID) -> Executor | Response:
    executor = database.session.get(Executor, executor_id)
    if executor is None or executor.node_id != node.id:
        return _problem(404, "executor_not_found", "Executor not found")
    return executor


def _assignment_owned_by(node: Node, assignment_id: uuid.UUID) -> Assignment | Response:
    assignment = database.session.scalar(
        select(Assignment)
        .options(
            joinedload(Assignment.executor),
            joinedload(Assignment.work_unit).joinedload(WorkUnit.campaign),
        )
        .where(Assignment.id == assignment_id)
    )
    if assignment is None or assignment.executor.node_id != node.id:
        return _problem(404, "assignment_not_found", "Assignment not found")
    return assignment


@worker_api.post("/nodes")
def register_node() -> Response:
    """Register or recover a client-generated anonymous node identity."""

    try:
        body = _json_object({"node_id", "credential"})
        node_id = _uuid(body["node_id"], "node_id")
        digest = _credential_digest(_credential_bytes(body["credential"]))
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        existing = database.session.get(Node, node_id)
        if existing is not None:
            if not hmac.compare_digest(existing.credential_digest, digest):
                raise RequestConflictError(
                    "node identity already exists with another credential"
                )
            return _node_json(existing), 200
        node = Node(id=node_id, credential_digest=digest)
        database.session.add(node)
        database.session.flush()
        return _node_json(node), 201

    try:
        return _idempotent(f"register-node:{node_id}", body, operation)
    except RequestConflictError as error:
        database.session.rollback()
        return _problem(
            409, "node_identity_conflict", "Node identity conflict", str(error)
        )
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.get("/nodes/<uuid:node_id>")
def get_node(node_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    return jsonify(_node_json(node))


@worker_api.put("/nodes/<uuid:node_id>/executors/<uuid:executor_id>")
def register_executor(node_id: uuid.UUID, executor_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    try:
        body = _json_object({"backend_kind", "worker_version"})
        backend_kind = body["backend_kind"]
        worker_version = body["worker_version"]
        if backend_kind not in {"cpu", "cuda", "fpga"}:
            raise ValueError("backend_kind must be cpu, cuda, or fpga")
        if not isinstance(worker_version, str) or not 1 <= len(worker_version) <= 64:
            raise ValueError("worker_version must contain 1 to 64 characters")
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        executor = database.session.get(Executor, executor_id)
        status = 200
        if executor is None:
            executor = Executor(
                id=executor_id,
                node_id=node.id,
                backend_kind=backend_kind,
                worker_version=worker_version,
            )
            database.session.add(executor)
            status = 201
        elif executor.node_id != node.id:
            raise RequestConflictError("executor identity belongs to another node")
        else:
            executor.backend_kind = backend_kind
            executor.worker_version = worker_version
            executor.last_seen_at = dt.datetime.now(dt.UTC)
        return {
            "executor_id": str(executor.id),
            "backend_kind": executor.backend_kind,
            "worker_version": executor.worker_version,
            "trusted": executor.trusted,
        }, status

    try:
        return _idempotent(f"executor:{node.id}:{executor_id}", body, operation)
    except RequestConflictError as error:
        database.session.rollback()
        return _problem(
            409, "executor_identity_conflict", "Executor conflict", str(error)
        )
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.post("/nodes/<uuid:node_id>/executors/<uuid:executor_id>/benchmark")
def report_benchmark(node_id: uuid.UUID, executor_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    executor = _executor_owned_by(node, executor_id)
    if isinstance(executor, Response):
        return executor
    try:
        body = _json_object({"candidates_per_second"})
        rate = _positive_integer(body["candidates_per_second"], "candidates_per_second")
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        executor.measured_rate = rate
        executor.last_seen_at = dt.datetime.now(dt.UTC)
        return {"candidates_per_second": rate}, 200

    try:
        return _idempotent(f"benchmark:{node.id}:{executor.id}", body, operation)
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


def _sized_end_group(campaign: Campaign, rate: int) -> int:
    """Choose the largest complete-fibre interval near the time budget."""

    first = campaign.current_group or campaign.first_group
    desired = rate * campaign.requested_work_seconds
    lower = first + 1
    upper = campaign.end_group
    first_prefix = reference_verifier.candidate_prefix(first)
    while lower < upper:
        middle = (lower + upper + 1) // 2
        count = reference_verifier.candidate_prefix(middle) - first_prefix
        if count <= desired:
            lower = middle
        else:
            upper = middle - 1
    # A single large fibre may exceed the target. Always make forward progress.
    if reference_verifier.candidate_prefix(lower) - first_prefix > desired:
        return first + 1
    return lower


@worker_api.post("/nodes/<uuid:node_id>/executors/<uuid:executor_id>/work")
def request_work(node_id: uuid.UUID, executor_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    executor = _executor_owned_by(node, executor_id)
    if isinstance(executor, Response):
        return executor
    try:
        body = _json_object(set())
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))
    if executor.measured_rate is None:
        return _problem(409, "benchmark_required", "Benchmark required")

    def operation() -> tuple[JsonObject, int]:
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.state == "active").with_for_update()
        )
        if campaign is None:
            return {"assignment": None, "retry_after_seconds": 30}, 200
        first_group = campaign.current_group or campaign.first_group
        if first_group >= campaign.end_group:
            return {"assignment": None, "retry_after_seconds": 30}, 200
        end_group = _sized_end_group(campaign, executor.measured_rate or 1)
        candidate_count = reference_verifier.candidate_count(first_group, end_group)
        now = dt.datetime.now(dt.UTC)
        predicted_seconds = max(1, candidate_count // (executor.measured_rate or 1))
        lease_seconds = max(3600, predicted_seconds * 4)
        work_unit = WorkUnit(
            campaign=campaign,
            first_group=first_group,
            end_group=end_group,
            candidate_count=candidate_count,
            generator_version=campaign.work_generator_version,
        )
        assignment = Assignment(
            work_unit=work_unit,
            executor=executor,
            lease_expires_at=now + dt.timedelta(seconds=lease_seconds),
            last_heartbeat_at=now,
        )
        database.session.add_all([work_unit, assignment])
        campaign.current_group = end_group
        campaign.allocated_candidates += candidate_count
        executor.last_seen_at = now
        database.session.flush()
        return {
            "assignment": {
                "assignment_id": str(assignment.id),
                "work_unit_id": str(work_unit.id),
                "campaign_id": str(campaign.id),
                "campaign_version": 1,
                "target": campaign.target.hex(),
                "first_group": first_group,
                "end_group": end_group,
                "candidate_count": candidate_count,
                "generator_version": campaign.work_generator_version,
                "lease_expires_at": assignment.lease_expires_at.isoformat(),
                "heartbeat_interval_seconds": 60,
            }
        }, 201

    try:
        return _idempotent(f"work:{node.id}:{executor.id}", body, operation)
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.post("/nodes/<uuid:node_id>/assignments/<uuid:assignment_id>/heartbeat")
def heartbeat(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    assignment = _assignment_owned_by(node, assignment_id)
    if isinstance(assignment, Response):
        return assignment
    try:
        body = _json_object({"groups_completed"})
        groups_completed = body["groups_completed"]
        if isinstance(groups_completed, bool) or not isinstance(groups_completed, int):
            raise ValueError("groups_completed must be a non-negative integer")
        group_count = assignment.work_unit.end_group - assignment.work_unit.first_group
        if not 0 <= groups_completed <= group_count:
            raise ValueError("groups_completed is outside the assignment range")
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        now = dt.datetime.now(dt.UTC)
        assignment.last_heartbeat_at = now
        assignment.executor.last_seen_at = now
        return {
            "state": assignment.state,
            "lease_expires_at": assignment.lease_expires_at.isoformat(),
        }, 200

    try:
        return _idempotent(f"heartbeat:{node.id}:{assignment.id}", body, operation)
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.post("/nodes/<uuid:node_id>/assignments/<uuid:assignment_id>/candidates")
def report_candidate(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    assignment = _assignment_owned_by(node, assignment_id)
    if isinstance(assignment, Response):
        return assignment
    try:
        body = _json_object({"candidate"})
        if (
            not isinstance(body["candidate"], str)
            or re.fullmatch(r"[0-9A-Fa-f]{14}", body["candidate"]) is None
        ):
            raise ValueError("candidate must encode seven bytes as hexadecimal")
        candidate = bytes.fromhex(body["candidate"])
    except (ValueError, TypeError) as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        group = reference_verifier.fibre_group(candidate)
        work_unit = assignment.work_unit
        if not work_unit.first_group <= group < work_unit.end_group:
            state = "outside_assignment"
        elif reference_verifier.verifies(candidate, work_unit.campaign.target):
            state = "verified"
        else:
            state = "invalid"
        report = CandidateReport(
            assignment_id=assignment.id,
            candidate_key=candidate,
            fibre_group=group,
            verification_state=state,
        )
        database.session.add(report)
        database.session.flush()
        return {
            "candidate_report_id": str(report.id),
            "verification_state": state,
        }, 201

    try:
        return _idempotent(f"candidate:{node.id}:{assignment.id}", body, operation)
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.post("/nodes/<uuid:node_id>/assignments/<uuid:assignment_id>/completion")
def complete_assignment(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    assignment = _assignment_owned_by(node, assignment_id)
    if isinstance(assignment, Response):
        return assignment
    try:
        body = _json_object({"outcome", "candidates_tested", "elapsed_ms"})
        if body["outcome"] not in {"not_found", "candidate_reported"}:
            raise ValueError("outcome must be not_found or candidate_reported")
        candidates_tested = _positive_integer(
            body["candidates_tested"], "candidates_tested"
        )
        elapsed_ms = _positive_integer(body["elapsed_ms"], "elapsed_ms")
        if candidates_tested != assignment.work_unit.candidate_count:
            raise ValueError(
                "candidates_tested must equal the work unit candidate count"
            )
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        existing = database.session.scalar(
            select(CompletionResult).where(
                CompletionResult.assignment_id == assignment.id
            )
        )
        if existing is not None:
            return {"accepted": existing.accepted, "state": assignment.state}, 200

        now = dt.datetime.now(dt.UTC)
        accepted = assignment.executor.trusted
        result = CompletionResult(
            assignment=assignment,
            outcome=body["outcome"],
            candidates_tested=candidates_tested,
            elapsed_ms=elapsed_ms,
            accepted=accepted,
        )
        assignment.state = "completed"
        assignment.completed_at = now
        assignment.executor.last_seen_at = now
        work_unit = assignment.work_unit
        if accepted and work_unit.validated_at is None:
            work_unit.validated_at = now
            work_unit.campaign.validated_candidates += work_unit.candidate_count
            if node.first_accepted_result_at is None:
                node.first_accepted_result_at = now
        database.session.add(result)
        return {"accepted": accepted, "state": assignment.state}, 201

    try:
        return _idempotent(f"completion:{node.id}:{assignment.id}", body, operation)
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.get("/nodes/<uuid:node_id>/assignments/<uuid:assignment_id>")
def get_assignment(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    assignment = _assignment_owned_by(node, assignment_id)
    if isinstance(assignment, Response):
        return assignment
    return jsonify(
        {
            "assignment_id": str(assignment.id),
            "state": assignment.state,
            "lease_expires_at": assignment.lease_expires_at.isoformat(),
        }
    )
