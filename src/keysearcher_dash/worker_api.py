"""Authenticated worker protocol and transactional scheduling.

The HTTP layer validates untrusted syntax, authenticates the owning node, and
then delegates state transitions to small transaction-local operations. Mutation
outcomes are retained with a content digest so retries are safe and conflicting
reuse of an idempotency key is visible rather than silently accepted.
"""

import base64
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

from keysearcher_dash.backend_kinds import BACKEND_KIND_LABEL, BACKEND_KIND_SET
from keysearcher_dash.database import database
from keysearcher_dash.diagnostics import DIAGNOSTIC_BY_ID, DIAGNOSTIC_VECTORS
from keysearcher_dash.integrity import evaluate_completion
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CandidateReport,
    CompletionResult,
    DiagnosticResult,
    Executor,
    IdempotencyRecord,
    Node,
    SecurityEvent,
    WorkUnit,
)
from keysearcher_dash.reference import reference_verifier
from keysearcher_dash.scheduler import allocate_work
from keysearcher_dash.work_sizing import (
    rate_from_completion,
    validate_benchmark_rate,
)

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


def _nonnegative_integer(value: object, field: str) -> int:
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
            worker_node = getattr(g, "worker_node", None)
            database.session.add(
                SecurityEvent(
                    node_id=worker_node.id if worker_node is not None else None,
                    event_type="idempotency_conflict",
                    scope=scope,
                    detail=json.dumps(
                        {"idempotency_key": str(key)}, separators=(",", ":")
                    ),
                )
            )
            database.session.commit()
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


def _executor_owned_by(
    node: Node, executor_id: uuid.UUID, *, for_update: bool = False
) -> Executor | Response:
    """Resolve an owned executor, optionally locking configuration changes."""

    executor = database.session.get(Executor, executor_id, with_for_update=for_update)
    if executor is None or executor.node_id != node.id:
        return _problem(404, "executor_not_found", "Executor not found")
    return executor


def _assignment_owned_by(
    node: Node, assignment_id: uuid.UUID, *, for_update: bool = False
) -> Assignment | Response:
    query = (
        select(Assignment)
        .options(
            joinedload(Assignment.executor),
            joinedload(Assignment.work_unit).joinedload(WorkUnit.campaign),
        )
        .where(Assignment.id == assignment_id)
    )
    if for_update:
        query = query.with_for_update(of=Assignment)
    assignment = database.session.scalar(query)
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
        body = _json_object(
            {"backend_kind", "worker_version"},
            {"backend_version", "configuration_fingerprint"},
        )
        backend_kind = body["backend_kind"]
        worker_version = body["worker_version"]
        # API v1 originally registered only these two fields. Keep accepting
        # old released workers so the server can be deployed before clients;
        # their explicit legacy fingerprint forces one diagnostic cycle when
        # they later upgrade and report the complete identity.
        backend_version = body.get("backend_version", worker_version)
        configuration_fingerprint = body.get("configuration_fingerprint", "legacy")
        if not isinstance(backend_kind, str) or backend_kind not in BACKEND_KIND_SET:
            raise ValueError(f"backend_kind must be one of: {BACKEND_KIND_LABEL}")
        if not isinstance(worker_version, str) or not 1 <= len(worker_version) <= 64:
            raise ValueError("worker_version must contain 1 to 64 characters")
        if not isinstance(backend_version, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:+,=-]{0,63}", backend_version
        ):
            raise ValueError("backend_version must be a safe 1 to 64 character token")
        if not isinstance(configuration_fingerprint, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:+,=-]{0,127}", configuration_fingerprint
        ):
            raise ValueError(
                "configuration_fingerprint must be a safe 1 to 128 character token"
            )
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        executor = database.session.get(Executor, executor_id, with_for_update=True)
        status = 200
        if executor is None:
            executor = Executor(
                id=executor_id,
                node_id=node.id,
                backend_kind=backend_kind,
                worker_version=worker_version,
                backend_version=backend_version,
                configuration_fingerprint=configuration_fingerprint,
                configuration_generation=0,
                trusted=False,
            )
            database.session.add(executor)
            status = 201
        elif executor.node_id != node.id:
            raise RequestConflictError("executor identity belongs to another node")
        else:
            configuration_changed = (
                executor.backend_kind != backend_kind
                or executor.worker_version != worker_version
                or executor.backend_version != backend_version
                or executor.configuration_fingerprint != configuration_fingerprint
            )
            executor.backend_kind = backend_kind
            executor.worker_version = worker_version
            executor.backend_version = backend_version
            executor.configuration_fingerprint = configuration_fingerprint
            if configuration_changed:
                executor.configuration_generation += 1
                executor.measured_rate = None
            executor.last_seen_at = current_app.config["TIME_PROVIDER"]()
        return {
            "executor_id": str(executor.id),
            "backend_kind": executor.backend_kind,
            "worker_version": executor.worker_version,
            "backend_version": executor.backend_version,
            "configuration_fingerprint": executor.configuration_fingerprint,
            "configuration_generation": executor.configuration_generation,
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
    executor = _executor_owned_by(node, executor_id, for_update=True)
    if isinstance(executor, Response):
        return executor
    try:
        body = _json_object({"candidates_per_second"})
        rate = _positive_integer(body["candidates_per_second"], "candidates_per_second")
        rate = validate_benchmark_rate(rate)
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        executor.measured_rate = rate
        executor.last_seen_at = current_app.config["TIME_PROVIDER"]()
        return {"candidates_per_second": rate}, 200

    try:
        return _idempotent(f"benchmark:{node.id}:{executor.id}", body, operation)
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.post("/nodes/<uuid:node_id>/executors/<uuid:executor_id>/work")
def request_work(node_id: uuid.UUID, executor_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    executor = _executor_owned_by(node, executor_id, for_update=True)
    if isinstance(executor, Response):
        return executor
    try:
        body = _json_object(set())
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))
    if executor.measured_rate is None:
        return _problem(409, "benchmark_required", "Benchmark required")

    def operation() -> tuple[JsonObject, int]:
        now = current_app.config["TIME_PROVIDER"]()
        diagnostic_results = database.session.scalars(
            select(DiagnosticResult).where(
                DiagnosticResult.executor_id == executor.id,
                DiagnosticResult.configuration_generation
                == executor.configuration_generation,
            )
        ).all()
        failed = next(
            (result for result in diagnostic_results if not result.passed), None
        )
        if failed is not None:
            raise RequestConflictError(
                f"diagnostic {failed.vector_id} failed for this executor configuration"
            )
        completed_vectors = {result.vector_id for result in diagnostic_results}
        pending_vectors = [
            vector
            for vector in DIAGNOSTIC_VECTORS
            if vector.vector_id not in completed_vectors
        ]
        if pending_vectors:
            vector = current_app.config["DIAGNOSTIC_CHOICE_PROVIDER"](pending_vectors)
            active_campaign_id = database.session.scalar(
                select(Campaign.id).where(Campaign.state == "active")
            )
            return {
                "diagnostic": {
                    "diagnostic_id": vector.vector_id,
                    "configuration_generation": executor.configuration_generation,
                    "target": vector.target.hex(),
                    "first_group": vector.first_group,
                    "end_group": vector.end_group,
                    "candidate_count": reference_verifier.candidate_count(
                        vector.first_group, vector.end_group
                    ),
                    # This remains outside campaign accounting. The identifier
                    # lets the deliberately faulty remote harness prove it is
                    # aimed at an explicitly selected staging campaign.
                    "active_campaign_id": (
                        str(active_campaign_id)
                        if active_campaign_id is not None
                        else None
                    ),
                }
            }, 201
        assignment = allocate_work(
            database.session,
            executor,
            now,
            current_app.config["MINIMUM_LEASE_SECONDS"],
        )
        if assignment is None:
            return {"assignment": None, "retry_after_seconds": 30}, 200
        work_unit = assignment.work_unit
        campaign = work_unit.campaign
        return {
            "assignment": {
                "assignment_id": str(assignment.id),
                "work_unit_id": str(work_unit.id),
                "campaign_id": str(campaign.id),
                "campaign_version": campaign.schedule_version,
                "target": campaign.target.hex(),
                "first_group": work_unit.first_group,
                "end_group": work_unit.end_group,
                "candidate_count": work_unit.candidate_count,
                "generator_version": campaign.work_generator_version,
                "lease_expires_at": assignment.lease_expires_at.isoformat(),
                "heartbeat_interval_seconds": current_app.config[
                    "HEARTBEAT_INTERVAL_SECONDS"
                ],
            }
        }, 201

    try:
        return _idempotent(f"work:{node.id}:{executor.id}", body, operation)
    except RequestConflictError as error:
        database.session.rollback()
        return _problem(
            409,
            "diagnostic_failed",
            "Executor diagnostic failed",
            str(error),
        )
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.post(
    "/nodes/<uuid:node_id>/executors/<uuid:executor_id>/diagnostics/<diagnostic_id>"
)
def complete_diagnostic(
    node_id: uuid.UUID, executor_id: uuid.UUID, diagnostic_id: str
) -> Response:
    """Retain one immutable known-answer result for an executor generation."""

    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    executor = _executor_owned_by(node, executor_id, for_update=True)
    if isinstance(executor, Response):
        return executor
    vector = DIAGNOSTIC_BY_ID.get(diagnostic_id)
    if vector is None:
        return _problem(404, "diagnostic_not_found", "Diagnostic not found")
    try:
        body = _json_object({"configuration_generation", "outcome"}, {"candidate"})
        generation = _nonnegative_integer(
            body["configuration_generation"], "configuration_generation"
        )
        outcome = body["outcome"]
        if outcome not in {"not_found", "candidate_reported"}:
            raise ValueError("outcome must be not_found or candidate_reported")
        candidate_text = body.get("candidate")
        if outcome == "candidate_reported":
            if (
                not isinstance(candidate_text, str)
                or re.fullmatch(r"[0-9A-Fa-f]{14}", candidate_text) is None
            ):
                raise ValueError(
                    "candidate_reported requires a seven-byte hexadecimal candidate"
                )
            candidate = bytes.fromhex(candidate_text)
        else:
            if candidate_text is not None:
                raise ValueError("not_found cannot include a candidate")
            candidate = None
    except (TypeError, ValueError) as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        if generation != executor.configuration_generation:
            raise RequestConflictError(
                "executor configuration changed while the diagnostic was running"
            )
        existing = database.session.scalar(
            select(DiagnosticResult).where(
                DiagnosticResult.executor_id == executor.id,
                DiagnosticResult.configuration_generation == generation,
                DiagnosticResult.vector_id == vector.vector_id,
            )
        )
        if existing is not None:
            if (
                existing.reported_outcome != outcome
                or existing.reported_candidate != candidate
            ):
                raise RequestConflictError(
                    "diagnostic already has different immutable evidence"
                )
            return {"passed": existing.passed}, 200

        if vector.expected_candidate is None:
            passed = outcome == "not_found"
        else:
            passed = outcome == "candidate_reported" and candidate == (
                vector.expected_candidate
            )
        now = current_app.config["TIME_PROVIDER"]()
        database.session.add(
            DiagnosticResult(
                executor=executor,
                configuration_generation=generation,
                backend_version=executor.backend_version,
                configuration_fingerprint=executor.configuration_fingerprint,
                vector_id=vector.vector_id,
                reported_outcome=outcome,
                reported_candidate=candidate,
                passed=passed,
                completed_at=now,
            )
        )
        executor.last_seen_at = now
        return {"passed": passed}, 201

    try:
        return _idempotent(
            f"diagnostic:{node.id}:{executor.id}:{vector.vector_id}", body, operation
        )
    except RequestConflictError as error:
        database.session.rollback()
        return _problem(
            409,
            "diagnostic_conflict",
            "Diagnostic evidence conflict",
            str(error),
        )
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))


@worker_api.post("/nodes/<uuid:node_id>/assignments/<uuid:assignment_id>/heartbeat")
def heartbeat(node_id: uuid.UUID, assignment_id: uuid.UUID) -> Response:
    node = _authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    assignment = _assignment_owned_by(node, assignment_id, for_update=True)
    if isinstance(assignment, Response):
        return assignment
    now = current_app.config["TIME_PROVIDER"]()
    if assignment.state != "leased" or assignment.lease_expires_at <= now:
        if assignment.state == "leased":
            assignment.state = "expired"
            database.session.commit()
        return _problem(409, "assignment_not_active", "Assignment is not active")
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
    assignment = _assignment_owned_by(node, assignment_id, for_update=True)
    if isinstance(assignment, Response):
        return assignment
    if assignment.state in {"completed", "failed", "cancelled"}:
        return _problem(409, "assignment_terminal", "Assignment is terminal")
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
        existing = database.session.scalar(
            select(CandidateReport).where(
                CandidateReport.assignment_id == assignment.id,
                CandidateReport.candidate_key == candidate,
            )
        )
        if existing is not None:
            return {
                "candidate_report_id": str(existing.id),
                "verification_state": existing.verification_state,
            }, 200
        group = reference_verifier.fibre_group(candidate)
        work_unit = assignment.work_unit
        if not work_unit.first_group <= group < work_unit.end_group:
            state = "outside_assignment"
        elif reference_verifier.verifies(candidate, work_unit.campaign.target):
            state = "verified"
            work_unit.verification_priority = True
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
    # Allocation locks campaign before assignments. Preserve that order here to
    # avoid a completion/expiry deadlock, then reload and lock the owned attempt.
    locked_campaign_id = database.session.scalar(
        select(Campaign.id)
        .where(Campaign.id == assignment.work_unit.campaign_id)
        .with_for_update()
    )
    if locked_campaign_id is None:
        raise RuntimeError("assignment campaign disappeared during completion")
    assignment = _assignment_owned_by(node, assignment_id, for_update=True)
    if isinstance(assignment, Response):
        raise RuntimeError("assignment disappeared while acquiring completion lock")
    try:
        body = _json_object({"outcome", "candidates_tested", "elapsed_ms"})
        if body["outcome"] not in {
            "not_found",
            "candidate_reported",
            "execution_error",
        }:
            raise ValueError(
                "outcome must be not_found, candidate_reported or execution_error"
            )
        candidates_tested = _nonnegative_integer(
            body["candidates_tested"], "candidates_tested"
        )
        elapsed_ms = _positive_integer(body["elapsed_ms"], "elapsed_ms")
        if body["outcome"] != "execution_error" and (
            candidates_tested != assignment.work_unit.candidate_count
        ):
            raise ValueError(
                "candidates_tested must equal the work unit candidate count"
            )
        if (
            body["outcome"] == "execution_error"
            and candidates_tested > assignment.work_unit.candidate_count
        ):
            raise ValueError("candidates_tested exceeds the work unit candidate count")
        verified_candidate = database.session.scalar(
            select(CandidateReport.id).where(
                CandidateReport.assignment_id == assignment.id,
                CandidateReport.verification_state == "verified",
            )
        )
        if body["outcome"] == "candidate_reported" and verified_candidate is None:
            raise ValueError(
                "candidate_reported requires a verified candidate for this assignment"
            )
        if body["outcome"] == "not_found" and verified_candidate is not None:
            raise ValueError("not_found conflicts with a verified candidate report")
    except ValueError as error:
        return _problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        existing = database.session.scalar(
            select(CompletionResult).where(
                CompletionResult.assignment_id == assignment.id
            )
        )
        if existing is not None:
            if (
                existing.outcome != body["outcome"]
                or existing.candidates_tested != candidates_tested
                or existing.elapsed_ms != elapsed_ms
            ):
                raise RequestConflictError(
                    "assignment already has different immutable completion evidence"
                )
            return {
                "accepted": existing.accepted,
                "state": assignment.state,
                "validation_state": assignment.work_unit.validation_state,
            }, 200

        now = current_app.config["TIME_PROVIDER"]()
        result = CompletionResult(
            assignment=assignment,
            outcome=body["outcome"],
            candidates_tested=candidates_tested,
            elapsed_ms=elapsed_ms,
            accepted=False,
        )
        assignment.state = (
            "failed" if body["outcome"] == "execution_error" else "completed"
        )
        assignment.completed_at = now
        assignment.executor.last_seen_at = now
        database.session.add(result)
        database.session.flush()
        if body["outcome"] == "execution_error":
            return {
                "accepted": False,
                "state": assignment.state,
                "validation_state": assignment.work_unit.validation_state,
            }, 201
        updated_rate = rate_from_completion(
            assignment.executor.measured_rate or 1,
            candidates_tested,
            elapsed_ms,
        )
        if updated_rate is not None:
            assignment.executor.measured_rate = updated_rate
        outcome = evaluate_completion(
            database.session,
            result,
            now,
            current_app.config["AUDIT_RANDOM_PROVIDER"],
        )
        if outcome.accepted and node.first_accepted_result_at is None:
            node.first_accepted_result_at = now
        return {
            "accepted": outcome.accepted,
            "state": assignment.state,
            "validation_state": outcome.work_unit_state,
        }, 201

    try:
        return _idempotent(f"completion:{node.id}:{assignment.id}", body, operation)
    except RequestConflictError as error:
        database.session.rollback()
        return _problem(
            409,
            "completion_conflict",
            "Completion evidence conflict",
            str(error),
        )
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
