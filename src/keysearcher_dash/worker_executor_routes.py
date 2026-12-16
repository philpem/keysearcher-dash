"""Executor configuration, benchmark, diagnostic and work HTTP routes."""

import re
import uuid

from flask import Blueprint, Response, current_app

from keysearcher_dash.backend_kinds import BACKEND_KIND_LABEL, BACKEND_KIND_SET
from keysearcher_dash.database import database
from keysearcher_dash.diagnostics import DIAGNOSTIC_BY_ID
from keysearcher_dash.executor_lifecycle import (
    DiagnosticEvidenceConflictError,
    DiagnosticFailedError,
    DiagnosticSubmission,
    ExecutorConfiguration,
    ExecutorIdentityConflictError,
    choose_pending_diagnostic,
    record_benchmark,
    record_diagnostic_result,
    register_executor_configuration,
)
from keysearcher_dash.public_profiles import validate_hardware_model
from keysearcher_dash.reference import reference_verifier
from keysearcher_dash.scheduler import AllocationLimits, allocate_work
from keysearcher_dash.work_sizing import validate_benchmark_rate
from keysearcher_dash.worker_transport import (
    JsonObject,
    authenticate_node,
    executor_owned_by,
    idempotent,
    json_object,
    nonnegative_integer,
    positive_integer,
    problem,
)


def register_executor(node_id: uuid.UUID, executor_id: uuid.UUID) -> Response:
    """Register or update one independently schedulable compute backend."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    try:
        body = json_object(
            {"backend_kind", "worker_version"},
            {"backend_version", "configuration_fingerprint", "hardware_model"},
        )
        backend_kind = body["backend_kind"]
        worker_version = body["worker_version"]
        # API v1 originally registered only these two fields. Keep accepting
        # old released workers so the server can be deployed before clients;
        # their explicit legacy fingerprint forces one diagnostic cycle when
        # they later upgrade and report the complete identity.
        backend_version = body.get("backend_version", worker_version)
        configuration_fingerprint = body.get("configuration_fingerprint", "legacy")
        hardware_model_value = body.get("hardware_model")
        hardware_model = (
            validate_hardware_model(hardware_model_value)
            if hardware_model_value is not None
            else None
        )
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
        return problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        registration = register_executor_configuration(
            database.session,
            node.id,
            executor_id,
            ExecutorConfiguration(
                backend_kind=backend_kind,
                worker_version=worker_version,
                backend_version=backend_version,
                configuration_fingerprint=configuration_fingerprint,
            ),
            current_app.config["TIME_PROVIDER"](),
            hardware_model=hardware_model,
        )
        executor = registration.executor
        return {
            "executor_id": str(executor.id),
            "backend_kind": executor.backend_kind,
            "worker_version": executor.worker_version,
            "backend_version": executor.backend_version,
            "configuration_fingerprint": executor.configuration_fingerprint,
            "configuration_generation": executor.configuration_generation,
            "hardware_model": executor.hardware_model,
            "trusted": executor.trusted,
        }, 201 if registration.created else 200

    try:
        return idempotent(f"executor:{node.id}:{executor_id}", body, operation)
    except ExecutorIdentityConflictError as error:
        database.session.rollback()
        return problem(
            409, "executor_identity_conflict", "Executor conflict", str(error)
        )
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))


def report_benchmark(node_id: uuid.UUID, executor_id: uuid.UUID) -> Response:
    """Record a validated throughput benchmark for one executor."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    executor = executor_owned_by(node, executor_id, for_update=True)
    if isinstance(executor, Response):
        return executor
    try:
        body = json_object({"candidates_per_second"})
        rate = positive_integer(body["candidates_per_second"], "candidates_per_second")
        rate = validate_benchmark_rate(rate)
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        record_benchmark(executor, rate, current_app.config["TIME_PROVIDER"]())
        return {"candidates_per_second": rate}, 200

    try:
        return idempotent(f"benchmark:{node.id}:{executor.id}", body, operation)
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))


def request_work(node_id: uuid.UUID, executor_id: uuid.UUID) -> Response:
    """Issue diagnostic work or allocate one campaign assignment."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    executor = executor_owned_by(node, executor_id, for_update=True)
    if isinstance(executor, Response):
        return executor
    try:
        body = json_object(set())
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))
    if executor.measured_rate is None:
        return problem(409, "benchmark_required", "Benchmark required")

    def operation() -> tuple[JsonObject, int]:
        now = current_app.config["TIME_PROVIDER"]()
        diagnostic_gate = choose_pending_diagnostic(
            database.session,
            executor,
            current_app.config["DIAGNOSTIC_CHOICE_PROVIDER"],
        )
        if diagnostic_gate is not None:
            vector = diagnostic_gate.vector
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
                    # Diagnostic work is outside campaign accounting. This ID
                    # lets the faulty remote harness prove that it targets an
                    # explicitly selected staging campaign.
                    "active_campaign_id": (
                        str(diagnostic_gate.active_campaign_id)
                        if diagnostic_gate.active_campaign_id is not None
                        else None
                    ),
                }
            }, 201
        assignment = allocate_work(
            database.session,
            executor,
            now,
            current_app.config["MINIMUM_LEASE_SECONDS"],
            AllocationLimits(
                maximum_effective_rate=current_app.config[
                    "MAX_EFFECTIVE_EXECUTOR_RATE"
                ],
                maximum_active_executors=current_app.config["MAX_ACTIVE_EXECUTORS"],
                maximum_active_executors_per_node=current_app.config[
                    "MAX_ACTIVE_EXECUTORS_PER_NODE"
                ],
                minimum_primary_work_candidates=current_app.config[
                    "MINIMUM_PRIMARY_WORK_CANDIDATES"
                ],
                maximum_adaptive_work_seconds=current_app.config[
                    "MAXIMUM_ADAPTIVE_WORK_SECONDS"
                ],
            ),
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
        return idempotent(f"work:{node.id}:{executor.id}", body, operation)
    except DiagnosticFailedError as error:
        database.session.rollback()
        return problem(
            409,
            "diagnostic_failed",
            "Executor diagnostic failed",
            str(error),
        )
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))


def complete_diagnostic(
    node_id: uuid.UUID,
    executor_id: uuid.UUID,
    diagnostic_id: str,
) -> Response:
    """Retain one immutable known-answer result for an executor generation."""

    node = authenticate_node(node_id)
    if isinstance(node, Response):
        return node
    executor = executor_owned_by(node, executor_id, for_update=True)
    if isinstance(executor, Response):
        return executor
    vector = DIAGNOSTIC_BY_ID.get(diagnostic_id)
    if vector is None:
        return problem(404, "diagnostic_not_found", "Diagnostic not found")
    try:
        body = json_object({"configuration_generation", "outcome"}, {"candidate"})
        generation = nonnegative_integer(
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
        return problem(422, "invalid_request", "Invalid request", str(error))

    def operation() -> tuple[JsonObject, int]:
        recording = record_diagnostic_result(
            database.session,
            executor,
            vector,
            DiagnosticSubmission(
                configuration_generation=generation,
                outcome=outcome,
                candidate=candidate,
            ),
            current_app.config["TIME_PROVIDER"](),
        )
        return {"passed": recording.passed}, 201 if recording.created else 200

    try:
        return idempotent(
            f"diagnostic:{node.id}:{executor.id}:{vector.vector_id}", body, operation
        )
    except DiagnosticEvidenceConflictError as error:
        database.session.rollback()
        return problem(
            409,
            "diagnostic_conflict",
            "Diagnostic evidence conflict",
            str(error),
        )
    except ValueError as error:
        return problem(422, "invalid_request", "Invalid request", str(error))


def register_executor_routes(blueprint: Blueprint) -> None:
    """Register executor endpoints on the worker v1 blueprint."""

    prefix = "/nodes/<uuid:node_id>/executors/<uuid:executor_id>"
    blueprint.add_url_rule(
        prefix,
        view_func=register_executor,
        methods=["PUT"],
    )
    blueprint.add_url_rule(
        f"{prefix}/benchmark",
        view_func=report_benchmark,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        f"{prefix}/work",
        view_func=request_work,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        f"{prefix}/diagnostics/<diagnostic_id>",
        view_func=complete_diagnostic,
        methods=["POST"],
    )
