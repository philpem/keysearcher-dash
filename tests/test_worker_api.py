"""End-to-end protocol test for the trusted CPU vertical slice.

The test uses PostgreSQL because allocation locking, uniqueness and transaction
boundaries are part of the behavior under test. It intentionally exercises the
public HTTP and CLI surfaces instead of invoking scheduler internals.
"""

import base64
import datetime as dt
import re
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import func, select

from keysearcher_dash.backend_kinds import OPTIONAL_GPU_BACKEND_KINDS
from keysearcher_dash.database import database
from keysearcher_dash.integrity import reputation_profile
from keysearcher_dash.models import (
    AdministrativeEvent,
    Assignment,
    Campaign,
    CompletionResult,
    Executor,
    ReputationProfile,
    SecurityEvent,
    ValidationEvent,
)
from keysearcher_dash.work_sizing import MAX_CANDIDATES_PER_SECOND, rate_from_completion

KNOWN_GROUP = 0x12F684C26
KNOWN_CANDIDATE = "23242526272829"
KNOWN_TARGET = "d79f844a0369d048"
DIAGNOSTIC_CANDIDATE = "00000000000000"


def _assert_dashboard_summary(response, label: str, value: int) -> None:
    """Assert a semantic summary value without depending on presentation spacing."""

    pattern = rf"<dt>{re.escape(label)}</dt>\s*<dd><strong>{value}</strong>"
    assert re.search(pattern, response.get_data(as_text=True))


class FixedClock:
    """Mutable deterministic clock used without real sleeps."""

    def __init__(self, value: dt.datetime):
        self.value = value

    def now(self) -> dt.datetime:
        return self.value

    def set(self, value: dt.datetime) -> None:
        self.value = value


class ConstantRandom:
    """Inject an exact audit-policy boundary without statistical assertions."""

    def __init__(self, value: float):
        self.value = value

    def __call__(self) -> float:
        return self.value


def _identity() -> tuple[str, str, dict[str, str]]:
    node_id = str(uuid.uuid4())
    credential = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    headers = {"Authorization": f"Bearer {credential}"}
    return node_id, credential, headers


def _idempotency(headers: dict[str, str]) -> dict[str, str]:
    return {**headers, "Idempotency-Key": str(uuid.uuid4())}


def _complete_executor_diagnostics(client, identity) -> None:
    """Pass every server-driven health check without requesting campaign work."""

    node_id, executor_id, auth = identity
    completed: set[str] = set()
    while len(completed) < 2:
        response = client.post(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/work",
            json={},
            headers=_idempotency(auth),
        )
        assert response.status_code == 201
        diagnostic = response.json["diagnostic"]
        diagnostic_id = diagnostic["diagnostic_id"]
        if diagnostic_id == "known-positive-v2":
            evidence = {
                "configuration_generation": diagnostic["configuration_generation"],
                "outcome": "candidate_reported",
                "candidate": DIAGNOSTIC_CANDIDATE,
            }
        else:
            assert diagnostic_id == "known-negative-v2"
            evidence = {
                "configuration_generation": diagnostic["configuration_generation"],
                "outcome": "not_found",
            }
        result = client.post(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/diagnostics/"
            f"{diagnostic_id}",
            json=evidence,
            headers=_idempotency(auth),
        )
        assert result.status_code == 201
        assert result.json["passed"] is True
        completed.add(diagnostic_id)


def _registered_executor(
    client, *, complete_diagnostics: bool = True
) -> tuple[str, str, dict[str, str]]:
    node_id, credential, auth = _identity()
    registration = client.post(
        "/api/worker/v1/nodes",
        json={"node_id": node_id, "credential": credential},
        headers=_idempotency({}),
    )
    assert registration.status_code == 201
    executor_id = str(uuid.uuid4())
    executor = client.put(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}",
        json=_executor_registration(),
        headers=_idempotency(auth),
    )
    assert executor.status_code == 201
    assert executor.json["backend_version"] == "cpu-test-v1"
    assert executor.json["configuration_fingerprint"] == "cpu-test-v1.threads-1"
    assert executor.json["hardware_model"] == "Test CPU"
    benchmark = client.post(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/benchmark",
        json={"candidates_per_second": 1},
        headers=_idempotency(auth),
    )
    assert benchmark.status_code == 200
    identity = node_id, executor_id, auth
    if complete_diagnostics:
        _complete_executor_diagnostics(client, identity)
    return identity


def _executor_registration(
    *,
    worker_version: str = "integration-test",
    backend_version: str = "cpu-test-v1",
    configuration_fingerprint: str = "cpu-test-v1.threads-1",
    hardware_model: str = "Test CPU",
) -> dict[str, str]:
    """Return the complete executor identity claimed by integration workers."""

    return {
        "backend_kind": "cpu",
        "worker_version": worker_version,
        "backend_version": backend_version,
        "configuration_fingerprint": configuration_fingerprint,
        "hardware_model": hardware_model,
    }


def _request_one_work(app, identity: tuple[str, str, dict[str, str]]):
    node_id, executor_id, auth = identity
    with app.test_client() as client:
        return client.post(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/work",
            json={},
            headers=_idempotency(auth),
        )


def _complete_not_found(client, identity, assignment):
    node_id, _executor_id, auth = identity
    return client.post(
        f"/api/worker/v1/nodes/{node_id}/assignments/"
        f"{assignment['assignment_id']}/completion",
        json={
            "outcome": "not_found",
            "candidates_tested": assignment["candidate_count"],
            "elapsed_ms": 1,
        },
        headers=_idempotency(auth),
    )


def _complete_one_not_found(app, identity, assignment):
    """Submit one completion from an isolated client/session for race tests."""

    with app.test_client() as client:
        return _complete_not_found(client, identity, assignment)


def test_legacy_registration_is_retained_for_rolling_upgrade(postgres_app) -> None:
    """A server deploy must not strand workers using the original v1 fields."""

    with postgres_app.test_client() as client:
        node_id, credential, auth = _identity()
        registration = client.post(
            "/api/worker/v1/nodes",
            json={"node_id": node_id, "credential": credential},
            headers=_idempotency({}),
        )
        assert registration.status_code == 201
        executor = client.put(
            f"/api/worker/v1/nodes/{node_id}/executors/{uuid.uuid4()}",
            json={"backend_kind": "cpu", "worker_version": "legacy-worker"},
            headers=_idempotency(auth),
        )

    assert executor.status_code == 201
    assert executor.json["backend_version"] == "legacy-worker"
    assert executor.json["configuration_fingerprint"] == "legacy"
    assert executor.json["hardware_model"] is None


def test_executor_registration_retry_does_not_start_new_session(postgres_app) -> None:
    """Only a new registration operation marks an executor recovery boundary."""

    with postgres_app.test_client() as client:
        node_id, credential, auth = _identity()
        node = client.post(
            "/api/worker/v1/nodes",
            json={"node_id": node_id, "credential": credential},
            headers=_idempotency({}),
        )
        assert node.status_code == 201

        executor_id = uuid.uuid4()
        path = f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}"
        body = _executor_registration()
        registration_headers = _idempotency(auth)
        registered = client.put(path, json=body, headers=registration_headers)
        replayed = client.put(path, json=body, headers=registration_headers)
        restarted = client.put(path, json=body, headers=_idempotency(auth))

        assert registered.status_code == 201
        assert replayed.status_code == 201
        assert replayed.json == registered.json
        assert restarted.status_code == 200

    with postgres_app.app_context():
        executor = database.session.get(Executor, executor_id)
        assert executor is not None
        assert executor.session_generation == 2


@pytest.mark.parametrize("backend_kind", OPTIONAL_GPU_BACKEND_KINDS)
def test_extended_gpu_backend_registration(postgres_app, backend_kind: str) -> None:
    """Persist each optional GPU provider kind through the public API."""

    with postgres_app.test_client() as client:
        node_id, credential, auth = _identity()
        registration = client.post(
            "/api/worker/v1/nodes",
            json={"node_id": node_id, "credential": credential},
            headers=_idempotency({}),
        )
        assert registration.status_code == 201
        executor = client.put(
            f"/api/worker/v1/nodes/{node_id}/executors/{uuid.uuid4()}",
            json={
                "backend_kind": backend_kind,
                "worker_version": "provider-registration-test",
                "backend_version": f"{backend_kind}-test-v1",
                "configuration_fingerprint": f"{backend_kind}-test-device",
            },
            headers=_idempotency(auth),
        )

    assert executor.status_code == 201
    assert executor.json["backend_kind"] == backend_kind


def test_qualification_branch_backend_registration(postgres_app) -> None:
    """Accept a syntactically valid provider without a server-side allow-list."""

    with postgres_app.test_client() as client:
        node_id, credential, auth = _identity()
        registration = client.post(
            "/api/worker/v1/nodes",
            json={"node_id": node_id, "credential": credential},
            headers=_idempotency({}),
        )
        assert registration.status_code == 201
        executor = client.put(
            f"/api/worker/v1/nodes/{node_id}/executors/{uuid.uuid4()}",
            json={
                **_executor_registration(),
                "backend_kind": "experimental-2",
            },
            headers=_idempotency(auth),
        )

    assert executor.status_code == 201
    assert executor.json["backend_kind"] == "experimental-2"


@pytest.mark.parametrize("backend_kind", ["Metal", "2metal", "metal!", ["cpu"]])
def test_invalid_backend_kind_is_rejected(postgres_app, backend_kind: object) -> None:
    """Reject malformed names and non-string JSON at the public boundary."""

    with postgres_app.test_client() as client:
        node_id, credential, auth = _identity()
        registration = client.post(
            "/api/worker/v1/nodes",
            json={"node_id": node_id, "credential": credential},
            headers=_idempotency({}),
        )
        assert registration.status_code == 201
        executor = client.put(
            f"/api/worker/v1/nodes/{node_id}/executors/{uuid.uuid4()}",
            json={**_executor_registration(), "backend_kind": backend_kind},
            headers=_idempotency(auth),
        )

    assert executor.status_code == 422
    assert executor.json["code"] == "invalid_request"
    assert "lowercase 1 to 16 character identifier" in executor.json["detail"]


def test_benchmark_rejects_rate_larger_than_keyspace(postgres_app) -> None:
    client = postgres_app.test_client()
    node_id, executor_id, auth = _registered_executor(client)

    response = client.post(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/benchmark",
        json={"candidates_per_second": MAX_CANDIDATES_PER_SECOND + 1},
        headers=_idempotency(auth),
    )

    assert response.status_code == 422
    assert response.json["code"] == "invalid_request"


def test_legacy_diagnostic_submission_does_not_satisfy_active_gate(
    postgres_app,
) -> None:
    """Accept an in-flight v1 result but continue to issue active v2 checks."""

    postgres_app.config["DIAGNOSTIC_CHOICE_PROVIDER"] = lambda vectors: vectors[0]
    with postgres_app.test_client() as client:
        node_id, executor_id, auth = _registered_executor(
            client, complete_diagnostics=False
        )
        legacy_result = client.post(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/diagnostics/"
            "known-positive-v1",
            json={
                "configuration_generation": 0,
                "outcome": "candidate_reported",
                "candidate": KNOWN_CANDIDATE,
            },
            headers=_idempotency(auth),
        )
        assert legacy_result.status_code == 201
        assert legacy_result.json["passed"] is True

        active_work = client.post(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/work",
            json={},
            headers=_idempotency(auth),
        )
        assert active_work.status_code == 201
        assert active_work.json["diagnostic"]["diagnostic_id"] == "known-positive-v2"


def test_failed_diagnostic_blocks_work_until_configuration_changes(
    postgres_app,
) -> None:
    postgres_app.config["DIAGNOSTIC_CHOICE_PROVIDER"] = lambda vectors: next(
        (vector for vector in vectors if vector.vector_id == "known-positive-v2"),
        vectors[0],
    )
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "diagnostic-gate",
            "--name",
            "Diagnostic gate",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            str(KNOWN_GROUP),
            "--end-group",
            str(KNOWN_GROUP + 4),
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "diagnostic-gate"])
    assert activation.exit_code == 0, activation.output

    with postgres_app.test_client() as client:
        identity = _registered_executor(client, complete_diagnostics=False)
        node_id, executor_id, auth = identity
        work_path = f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/work"
        diagnostic = client.post(work_path, json={}, headers=_idempotency(auth)).json[
            "diagnostic"
        ]
        assert diagnostic["diagnostic_id"] == "known-positive-v2"
        assert diagnostic["candidate_count"] == 1
        failed = client.post(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/diagnostics/"
            "known-positive-v2",
            json={
                "configuration_generation": 0,
                "outcome": "not_found",
            },
            headers=_idempotency(auth),
        )
        assert failed.status_code == 201
        assert failed.json["passed"] is False
        blocked = client.post(work_path, json={}, headers=_idempotency(auth))
        assert blocked.status_code == 409
        assert blocked.json["code"] == "diagnostic_failed"

        changed = client.put(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}",
            json=_executor_registration(
                configuration_fingerprint="cpu-test-v1.threads-2"
            ),
            headers=_idempotency(auth),
        )
        assert changed.status_code == 200
        assert changed.json["configuration_generation"] == 1
        benchmark_required = client.post(work_path, json={}, headers=_idempotency(auth))
        assert benchmark_required.status_code == 409
        assert benchmark_required.json["code"] == "benchmark_required"
        benchmark = client.post(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/benchmark",
            json={"candidates_per_second": 1},
            headers=_idempotency(auth),
        )
        assert benchmark.status_code == 200
        trusted = runner.invoke(args=["executor-trust", executor_id])
        assert trusted.exit_code == 0, trusted.output
        _complete_executor_diagnostics(client, identity)
        ordinary_work = client.post(work_path, json={}, headers=_idempotency(auth))
        assert ordinary_work.status_code == 201
        assert "assignment" in ordinary_work.json
    with postgres_app.app_context():
        executor = database.session.get(Executor, uuid.UUID(executor_id))
        assert executor is not None
        assert executor.measured_rate == 1


def test_trusted_cpu_vertical_slice_and_candidate_privacy(postgres_app) -> None:
    # Retain the million-candidate raw benchmark while proving scheduler and
    # public peak accounting use the independently configurable effective cap.
    postgres_app.config["MAX_EFFECTIVE_EXECUTOR_RATE"] = 100
    client = postgres_app.test_client()
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "known-key",
            "--name",
            "Known key",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            str(KNOWN_GROUP),
            "--end-group",
            str(KNOWN_GROUP + 1),
            "--work-seconds",
            "5",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "known-key"])
    assert activation.exit_code == 0, activation.output
    publication = runner.invoke(args=["campaign-publish", "known-key"])
    assert publication.exit_code == 0, publication.output

    node_id, credential, auth = _identity()
    registration_body = {"node_id": node_id, "credential": credential}
    registration_headers = _idempotency({})
    registered = client.post(
        "/api/worker/v1/nodes",
        json=registration_body,
        headers=registration_headers,
    )
    assert registered.status_code == 201
    replay = client.post(
        "/api/worker/v1/nodes",
        json=registration_body,
        headers=registration_headers,
    )
    assert replay.status_code == 201
    assert replay.json == registered.json

    executor_id = str(uuid.uuid4())
    executor = client.put(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}",
        json=_executor_registration(),
        headers=_idempotency(auth),
    )
    assert executor.status_code == 201
    _assert_dashboard_summary(client.get("/stats"), "Contributing nodes", 0)

    trusted = runner.invoke(args=["executor-trust", executor_id])
    assert trusted.exit_code == 0, trusted.output

    benchmark = client.post(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/benchmark",
        json={"candidates_per_second": 1_000_000},
        headers=_idempotency(auth),
    )
    assert benchmark.status_code == 200
    _complete_executor_diagnostics(client, (node_id, executor_id, auth))
    work = client.post(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/work",
        json={},
        headers=_idempotency(auth),
    )
    assert work.status_code == 201
    assignment = work.json["assignment"]
    assert assignment["first_group"] == KNOWN_GROUP
    assert assignment["end_group"] == KNOWN_GROUP + 1
    with postgres_app.app_context():
        campaign_record = database.session.scalar(
            select(Campaign).where(Campaign.slug == "known-key")
        )
        assert campaign_record is not None
        assert campaign_record.peak_search_rate == 100
    working_page = client.get("/stats")
    _assert_dashboard_summary(working_page, "Processors searching", 1)
    _assert_dashboard_summary(working_page, "Contributing nodes", 0)
    assert b"Most ever: 1" in working_page.data
    assert node_id[:8].encode() not in working_page.data

    candidate = client.post(
        f"/api/worker/v1/nodes/{node_id}/assignments/"
        f"{assignment['assignment_id']}/candidates",
        json={"candidate": KNOWN_CANDIDATE},
        headers=_idempotency(auth),
    )
    assert candidate.status_code == 201
    assert candidate.json["verification_state"] == "verified"
    candidate_report_id = candidate.json["candidate_report_id"]

    completed = client.post(
        f"/api/worker/v1/nodes/{node_id}/assignments/"
        f"{assignment['assignment_id']}/completion",
        json={
            "outcome": "candidate_reported",
            "candidates_tested": assignment["candidate_count"],
            "elapsed_ms": 5_000,
        },
        headers=_idempotency(auth),
    )
    assert completed.status_code == 201
    assert completed.json == {
        "accepted": True,
        "state": "completed",
        "validation_state": "validated",
    }
    with postgres_app.app_context():
        executor_record = database.session.get(Executor, uuid.UUID(executor_id))
        assert executor_record is not None
        assert executor_record.measured_rate == rate_from_completion(
            1_000_000, assignment["candidate_count"], 5_000
        )

    page = client.get("/stats")
    _assert_dashboard_summary(page, "Contributing nodes", 1)
    _assert_dashboard_summary(page, "Processors searching", 0)
    assert b"Most ever: 1" in page.data
    redacted_node = f"{node_id[:8]}…{node_id[-4:]}".encode()
    assert redacted_node in page.data
    assert str(assignment["candidate_count"]).encode() in page.data
    assert b"Verified by the server, awaiting human review" in page.data
    assert KNOWN_CANDIDATE.encode() not in page.data

    candidate_listing = runner.invoke(
        args=["candidate-list", "--campaign", "known-key"]
    )
    assert candidate_listing.exit_code == 0, candidate_listing.output
    assert candidate_report_id in candidate_listing.output
    assert KNOWN_CANDIDATE in candidate_listing.output
    assert "withheld" in candidate_listing.output
    assert node_id in candidate_listing.output
    assert executor_id in candidate_listing.output

    completion_decision = runner.invoke(
        args=["campaign-complete", "known-key", candidate_report_id]
    )
    assert completion_decision.exit_code == 0, completion_decision.output
    completed_page = client.get("/stats")
    assert b'state-completed">completed' in completed_page.data
    assert b"Verified by the server, awaiting human review" in completed_page.data
    assert KNOWN_CANDIDATE.encode() not in completed_page.data

    repeated_decision = runner.invoke(
        args=["campaign-complete", "known-key", candidate_report_id]
    )
    assert repeated_decision.exit_code == 0, repeated_decision.output
    assert "already completed" in repeated_decision.output

    disclosure = runner.invoke(args=["candidate-disclose", candidate_report_id])
    assert disclosure.exit_code == 0, disclosure.output
    assert KNOWN_CANDIDATE.encode() in client.get("/stats").data
    repeated_disclosure = runner.invoke(
        args=["candidate-disclose", candidate_report_id]
    )
    assert repeated_disclosure.exit_code == 0, repeated_disclosure.output
    assert "already disclosed" in repeated_disclosure.output

    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "known-key")
        )
        assert campaign is not None
        assert campaign.completion_candidate_report_id == uuid.UUID(candidate_report_id)
        administrative_events = database.session.scalars(
            select(AdministrativeEvent).where(
                AdministrativeEvent.event_type.in_(
                    ["campaign_completed", "candidate_disclosed"]
                )
            )
        ).all()
        assert len(administrative_events) == 2
        assert {event.event_type for event in administrative_events} == {
            "campaign_completed",
            "candidate_disclosed",
        }


def test_credential_and_idempotency_fail_closed(postgres_app) -> None:
    client = postgres_app.test_client()
    node_id, credential, auth = _identity()
    body = {"node_id": node_id, "credential": credential}
    headers = _idempotency({})
    registration = client.post("/api/worker/v1/nodes", json=body, headers=headers)
    assert registration.status_code == 201

    conflict = client.post(
        "/api/worker/v1/nodes",
        json={**body, "credential": "A" * 43},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json["code"] == "idempotency_conflict"
    repeated_conflict = client.post(
        "/api/worker/v1/nodes",
        json={**body, "credential": "B" * 43},
        headers=headers,
    )
    assert repeated_conflict.status_code == 409

    executor_id = uuid.uuid4()
    unauthenticated = client.put(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}",
        json=_executor_registration(worker_version="test"),
        headers=_idempotency({}),
    )
    assert unauthenticated.status_code == 401
    wrong_secret = client.put(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}",
        json=_executor_registration(worker_version="test"),
        headers=_idempotency({"Authorization": f"Bearer {'B' * 43}"}),
    )
    assert wrong_secret.status_code == 401
    assert auth["Authorization"] not in wrong_secret.text

    authenticated = client.put(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}",
        json=_executor_registration(worker_version="test"),
        headers=_idempotency(auth),
    )
    assert authenticated.status_code == 201
    runner = postgres_app.test_cli_runner()
    revoked = runner.invoke(args=["node-revoke", node_id])
    assert revoked.exit_code == 0, revoked.output
    assert (
        client.get(f"/api/worker/v1/nodes/{node_id}", headers=auth).status_code == 401
    )

    with postgres_app.app_context():
        security_events = list(database.session.scalars(select(SecurityEvent)))
        administrative_events = list(
            database.session.scalars(select(AdministrativeEvent))
        )
        assert len(security_events) == 1
        assert security_events[0].event_type == "idempotency_conflict"
        assert len(administrative_events) == 1
        assert administrative_events[0].event_type == "node_revoked"


def test_concurrent_work_requests_allocate_disjoint_intervals(postgres_app) -> None:
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "concurrent-allocation",
            "--name",
            "Concurrent allocation",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            str(KNOWN_GROUP),
            "--end-group",
            str(KNOWN_GROUP + 4),
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "concurrent-allocation"])
    assert activation.exit_code == 0, activation.output
    publication = runner.invoke(args=["campaign-publish", "concurrent-allocation"])
    assert publication.exit_code == 0, publication.output

    with postgres_app.test_client() as client:
        first_identity = _registered_executor(client)
        second_identity = _registered_executor(client)
        for executor_id in (first_identity[1], second_identity[1]):
            trusted = runner.invoke(args=["executor-trust", executor_id])
            assert trusted.exit_code == 0, trusted.output
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(_request_one_work, postgres_app, first_identity)
        second_future = executor.submit(
            _request_one_work, postgres_app, second_identity
        )
        responses = [first_future.result(), second_future.result()]

    assert [response.status_code for response in responses] == [201, 201]
    intervals = sorted(
        (
            response.json["assignment"]["first_group"],
            response.json["assignment"]["end_group"],
        )
        for response in responses
    )
    assert intervals[0][1] <= intervals[1][0]
    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "concurrent-allocation")
        )
        assert campaign is not None
        assert campaign.peak_active_workers == 2
    with postgres_app.test_client() as client:
        page = client.get("/stats")
        _assert_dashboard_summary(page, "Processors searching", 2)
        _assert_dashboard_summary(page, "Contributing nodes", 0)
        assert b"Most ever: 2" in page.data
    repeated = _request_one_work(postgres_app, first_identity)
    assert repeated.status_code == 201
    assert (
        repeated.json["assignment"]["assignment_id"]
        == responses[0].json["assignment"]["assignment_id"]
    )

    assignments = [response.json["assignment"] for response in responses]
    with ThreadPoolExecutor(max_workers=2) as executor:
        completion_futures = [
            executor.submit(
                _complete_one_not_found,
                postgres_app,
                identity,
                assignment,
            )
            for identity, assignment in zip(
                (first_identity, second_identity), assignments, strict=True
            )
        ]
        completions = [future.result() for future in completion_futures]

    assert [response.status_code for response in completions] == [201, 201]
    assert all(response.json["accepted"] for response in completions)
    expected_validated_candidates = sum(
        assignment["candidate_count"] for assignment in assignments
    )
    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "concurrent-allocation")
        )
        assert campaign is not None
        assert campaign.validated_candidates == expected_validated_candidates


def test_global_executor_limit_preserves_existing_lease_and_defers_new_work(
    postgres_app,
) -> None:
    postgres_app.config["MAX_ACTIVE_EXECUTORS"] = 1
    postgres_app.config["MAX_ACTIVE_EXECUTORS_PER_NODE"] = 1
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "executor-capacity",
            "--name",
            "Executor capacity",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            str(KNOWN_GROUP),
            "--end-group",
            str(KNOWN_GROUP + 3),
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "executor-capacity"])
    assert activation.exit_code == 0, activation.output

    with postgres_app.test_client() as client:
        first = _registered_executor(client)
        second = _registered_executor(client)
        for executor_id in (first[1], second[1]):
            trusted = runner.invoke(args=["executor-trust", executor_id])
            assert trusted.exit_code == 0, trusted.output

        first_work = _request_one_work(postgres_app, first)
        assert first_work.status_code == 201
        deferred = _request_one_work(postgres_app, second)
        assert deferred.status_code == 200
        assert deferred.json == {"assignment": None, "retry_after_seconds": 30}

        repeated = _request_one_work(postgres_app, first)
        assert repeated.status_code == 201
        assert repeated.json == first_work.json

        completed = _complete_not_found(client, first, first_work.json["assignment"])
        assert completed.status_code == 201
        admitted = _request_one_work(postgres_app, second)
        assert admitted.status_code == 201
        assert admitted.json["assignment"] is not None


def test_expired_work_is_reassigned_and_late_results_count_once(postgres_app) -> None:
    clock = FixedClock(dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    postgres_app.config.update(
        TIME_PROVIDER=clock.now,
        MINIMUM_LEASE_SECONDS=10,
    )
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "lease-recovery",
            "--name",
            "Lease recovery",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            str(KNOWN_GROUP),
            "--end-group",
            str(KNOWN_GROUP + 2),
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "lease-recovery"])
    assert activation.exit_code == 0, activation.output

    with postgres_app.test_client() as client:
        first = _registered_executor(client)
        second = _registered_executor(client)
        for executor_id in (first[1], second[1]):
            trusted = runner.invoke(args=["executor-trust", executor_id])
            assert trusted.exit_code == 0, trusted.output

        first_work = _request_one_work(postgres_app, first)
        assert first_work.status_code == 201
        original = first_work.json["assignment"]
        lease_expiry = dt.datetime.fromisoformat(original["lease_expires_at"])
        clock.set(lease_expiry)

        recovered_heartbeat = client.post(
            f"/api/worker/v1/nodes/{first[0]}/assignments/"
            f"{original['assignment_id']}/heartbeat",
            json={"groups_completed": 0},
            headers=_idempotency(first[2]),
        )
        assert recovered_heartbeat.status_code == 200
        assert recovered_heartbeat.json["state"] == "leased"
        recovered_expiry = dt.datetime.fromisoformat(
            recovered_heartbeat.json["lease_expires_at"]
        )
        assert recovered_expiry > lease_expiry

        # Once that recovered lease also expires, allocation may safely move the
        # work to another executor. The original attempt must not then revive.
        clock.set(recovered_expiry)
        replacement_work = _request_one_work(postgres_app, second)
        assert replacement_work.status_code == 201
        replacement = replacement_work.json["assignment"]
        assert replacement["work_unit_id"] == original["work_unit_id"]
        assert replacement["assignment_id"] != original["assignment_id"]

        superseded_heartbeat = client.post(
            f"/api/worker/v1/nodes/{first[0]}/assignments/"
            f"{original['assignment_id']}/heartbeat",
            json={"groups_completed": 0},
            headers=_idempotency(first[2]),
        )
        assert superseded_heartbeat.status_code == 409

        original_status = client.get(
            f"/api/worker/v1/nodes/{first[0]}/assignments/{original['assignment_id']}",
            headers=first[2],
        )
        assert original_status.json["state"] == "expired"

        # A worker may finish locally after its lease expires. Candidate
        # evidence from that original attempt remains valuable even after the
        # server has reassigned the interval: rejecting it could turn a real
        # recovery into an undetected false negative.
        late_candidate = client.post(
            f"/api/worker/v1/nodes/{first[0]}/assignments/"
            f"{original['assignment_id']}/candidates",
            json={"candidate": KNOWN_CANDIDATE},
            headers=_idempotency(first[2]),
        )
        assert late_candidate.status_code == 201
        assert late_candidate.json["verification_state"] == "verified"

        late_completion = client.post(
            f"/api/worker/v1/nodes/{first[0]}/assignments/"
            f"{original['assignment_id']}/completion",
            json={
                "outcome": "candidate_reported",
                "candidates_tested": original["candidate_count"],
                "elapsed_ms": 1_000,
            },
            headers=_idempotency(first[2]),
        )
        assert late_completion.status_code == 201
        assert late_completion.json["accepted"] is True

        replacement_candidate = client.post(
            f"/api/worker/v1/nodes/{second[0]}/assignments/"
            f"{replacement['assignment_id']}/candidates",
            json={"candidate": KNOWN_CANDIDATE},
            headers=_idempotency(second[2]),
        )
        assert replacement_candidate.status_code == 201
        assert replacement_candidate.json["verification_state"] == "verified"

        replacement_completion = client.post(
            f"/api/worker/v1/nodes/{second[0]}/assignments/"
            f"{replacement['assignment_id']}/completion",
            json={
                "outcome": "candidate_reported",
                "candidates_tested": replacement["candidate_count"],
                "elapsed_ms": 900,
            },
            headers=_idempotency(second[2]),
        )
        assert replacement_completion.status_code == 201
        assert replacement_completion.json["accepted"] is True

        next_work = _request_one_work(postgres_app, second)
        assert next_work.status_code == 201
        assert next_work.json["assignment"]["work_unit_id"] != original["work_unit_id"]

    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "lease-recovery")
        )
        completion_count = database.session.scalar(
            select(func.count(CompletionResult.id))
        )
        attempt_count = database.session.scalar(select(func.count(Assignment.id)))
        assert campaign is not None
        assert campaign.validated_candidates == original["candidate_count"]
        assert completion_count == 2
        assert attempt_count == 3


def test_qualification_and_trusted_audit_are_indistinguishable_on_wire(
    postgres_app,
) -> None:
    postgres_app.config["AUDIT_RANDOM_PROVIDER"] = ConstantRandom(0.0)
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "qualification",
            "--name",
            "Qualification policy",
            "--kind",
            "test",
            "--target",
            "ffffffffffffffff",
            "--first-group",
            str(KNOWN_GROUP + 100),
            "--end-group",
            str(KNOWN_GROUP + 106),
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "qualification"])
    assert activation.exit_code == 0, activation.output

    with postgres_app.test_client() as client:
        trusted = _registered_executor(client)
        trusted_mark = runner.invoke(args=["executor-trust", trusted[1]])
        assert trusted_mark.exit_code == 0, trusted_mark.output

        canonical_work_ids: set[str] = set()
        for _index in range(3):
            work = _request_one_work(postgres_app, trusted)
            assert work.status_code == 201
            assignment = work.json["assignment"]
            canonical_work_ids.add(assignment["work_unit_id"])
            completed = _complete_not_found(client, trusted, assignment)
            assert completed.status_code == 201
            assert completed.json["accepted"] is True

        contributor = _registered_executor(client)
        qualification_work_ids: set[str] = set()
        for _index in range(3):
            work = _request_one_work(postgres_app, contributor)
            assert work.status_code == 201
            assignment = work.json["assignment"]
            assert "purpose" not in assignment
            qualification_work_ids.add(assignment["work_unit_id"])
            completed = _complete_not_found(client, contributor, assignment)
            assert completed.status_code == 201
            assert completed.json["accepted"] is True
        assert qualification_work_ids == canonical_work_ids

        primary = _request_one_work(postgres_app, contributor)
        assert primary.status_code == 201
        primary_assignment = primary.json["assignment"]
        pending = _complete_not_found(client, contributor, primary_assignment)
        assert pending.status_code == 201
        assert pending.json["accepted"] is False
        assert pending.json["validation_state"] == "pending_audit"

        trusted_audit = _request_one_work(postgres_app, trusted)
        assert trusted_audit.status_code == 201
        audit_assignment = trusted_audit.json["assignment"]
        assert audit_assignment["work_unit_id"] == primary_assignment["work_unit_id"]
        assert "purpose" not in audit_assignment
        confirmed = _complete_not_found(client, trusted, audit_assignment)
        assert confirmed.status_code == 201
        assert confirmed.json["accepted"] is True

        changed_build = client.put(
            f"/api/worker/v1/nodes/{contributor[0]}/executors/{contributor[1]}",
            json=_executor_registration(
                worker_version="integration-test-v2",
                backend_version="cpu-test-v2",
                configuration_fingerprint="cpu-test-v2.threads-1",
            ),
            headers=_idempotency(contributor[2]),
        )
        assert changed_build.status_code == 200
        benchmark = client.post(
            f"/api/worker/v1/nodes/{contributor[0]}/executors/{contributor[1]}"
            "/benchmark",
            json={"candidates_per_second": 1},
            headers=_idempotency(contributor[2]),
        )
        assert benchmark.status_code == 200
        _complete_executor_diagnostics(client, contributor)
        new_build_work = _request_one_work(postgres_app, contributor)
        assert new_build_work.status_code == 201
        assert new_build_work.json["assignment"]["work_unit_id"] in canonical_work_ids
        new_build_assignment_id = new_build_work.json["assignment"]["assignment_id"]

    with postgres_app.app_context():
        previous_assignment = database.session.get(
            Assignment, uuid.UUID(primary_assignment["assignment_id"])
        )
        new_build_assignment = database.session.get(
            Assignment, uuid.UUID(new_build_assignment_id)
        )
        assert previous_assignment is not None
        assert previous_assignment.backend_version == "cpu-test-v1"
        assert previous_assignment.configuration_fingerprint == (
            "cpu-test-v1.threads-1"
        )
        assert previous_assignment.configuration_generation == 0
        assert new_build_assignment is not None
        assert new_build_assignment.backend_version == "cpu-test-v2"
        assert new_build_assignment.configuration_fingerprint == (
            "cpu-test-v2.threads-1"
        )
        assert new_build_assignment.configuration_generation == 1
        profiles = list(
            database.session.scalars(
                select(ReputationProfile).where(
                    ReputationProfile.node_id == uuid.UUID(contributor[0])
                )
            )
        )
        profile = next(
            item for item in profiles if item.worker_version == "integration-test"
        )
        new_profile = next(
            item for item in profiles if item.worker_version == "integration-test-v2"
        )
        events = list(
            database.session.scalars(
                select(ValidationEvent).order_by(ValidationEvent.created_at)
            )
        )
        assert profile.state == "building"
        assert profile.successful_validations == 4
        assert new_profile.state == "probation"
        assert new_profile.successful_validations == 0
        assert [event.event_type for event in events].count("qualification_match") == 3
        assert events[-3].event_type == "audit_requested"
        assert events[-2].event_type == "reputation_confirmed"
        assert events[-1].event_type == "trusted_confirmation"


def test_candidate_anomalies_deduplicate_and_assignment_ownership_is_private(
    postgres_app,
) -> None:
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "candidate-anomalies",
            "--name",
            "Candidate anomaly handling",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            "0",
            "--end-group",
            "1",
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "candidate-anomalies"])
    assert activation.exit_code == 0, activation.output

    with postgres_app.test_client() as client:
        owner = _registered_executor(client)
        stranger = _registered_executor(client)
        trusted = runner.invoke(args=["executor-trust", owner[1]])
        assert trusted.exit_code == 0, trusted.output
        work = _request_one_work(postgres_app, owner)
        assert work.status_code == 201
        assignment = work.json["assignment"]
        assignment_path = (
            f"/api/worker/v1/nodes/{owner[0]}/assignments/{assignment['assignment_id']}"
        )

        enumerated = client.get(
            f"/api/worker/v1/nodes/{stranger[0]}/assignments/"
            f"{assignment['assignment_id']}",
            headers=stranger[2],
        )
        assert enumerated.status_code == 404

        invalid = client.post(
            assignment_path + "/candidates",
            json={"candidate": "00000000000000"},
            headers=_idempotency(owner[2]),
        )
        assert invalid.status_code == 201
        assert invalid.json["verification_state"] == "invalid"
        invalid_disclosure = runner.invoke(
            args=["candidate-disclose", invalid.json["candidate_report_id"]]
        )
        assert invalid_disclosure.exit_code == 1
        assert "only a server-verified candidate" in invalid_disclosure.output
        invalid_completion = runner.invoke(
            args=[
                "campaign-complete",
                "candidate-anomalies",
                invalid.json["candidate_report_id"],
            ]
        )
        assert invalid_completion.exit_code == 1
        assert "only a server-verified candidate" in invalid_completion.output
        duplicate = client.post(
            assignment_path + "/candidates",
            json={"candidate": "00000000000000"},
            headers=_idempotency(owner[2]),
        )
        assert duplicate.status_code == 200
        assert duplicate.json == invalid.json

        misplaced = client.post(
            assignment_path + "/candidates",
            json={"candidate": KNOWN_CANDIDATE},
            headers=_idempotency(owner[2]),
        )
        assert misplaced.status_code == 201
        assert misplaced.json["verification_state"] == "outside_assignment"
        malformed = client.post(
            assignment_path + "/candidates",
            json={"candidate": "not-a-key"},
            headers=_idempotency(owner[2]),
        )
        assert malformed.status_code == 422

        completed = _complete_not_found(client, owner, assignment)
        assert completed.status_code == 201
        assert completed.json["accepted"] is True
        identical_completion = _complete_not_found(client, owner, assignment)
        assert identical_completion.status_code == 200
        assert identical_completion.json == completed.json
        conflicting_completion = client.post(
            assignment_path + "/completion",
            json={
                "outcome": "not_found",
                "candidates_tested": assignment["candidate_count"],
                "elapsed_ms": 2,
            },
            headers=_idempotency(owner[2]),
        )
        assert conflicting_completion.status_code == 409
        assert conflicting_completion.json["code"] == "completion_conflict"
        terminal_candidate = client.post(
            assignment_path + "/candidates",
            json={"candidate": "00000000000000"},
            headers=_idempotency(owner[2]),
        )
        assert terminal_candidate.status_code == 409
        terminal_heartbeat = client.post(
            assignment_path + "/heartbeat",
            json={"groups_completed": 1},
            headers=_idempotency(owner[2]),
        )
        assert terminal_heartbeat.status_code == 409


def test_execution_error_retains_evidence_and_reassigns_without_coverage(
    postgres_app,
) -> None:
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "execution-error",
            "--name",
            "Execution error recovery",
            "--kind",
            "test",
            "--target",
            "ffffffffffffffff",
            "--first-group",
            "0",
            "--end-group",
            "2",
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "execution-error"])
    assert activation.exit_code == 0, activation.output

    with postgres_app.test_client() as client:
        first = _registered_executor(client)
        second = _registered_executor(client)
        for executor_id in (first[1], second[1]):
            trusted = runner.invoke(args=["executor-trust", executor_id])
            assert trusted.exit_code == 0, trusted.output

        initial = _request_one_work(postgres_app, first)
        assert initial.status_code == 201
        initial_assignment = initial.json["assignment"]
        failed = client.post(
            f"/api/worker/v1/nodes/{first[0]}/assignments/"
            f"{initial_assignment['assignment_id']}/completion",
            json={
                "outcome": "execution_error",
                "candidates_tested": 0,
                "elapsed_ms": 1,
            },
            headers=_idempotency(first[2]),
        )
        assert failed.status_code == 201
        assert failed.json == {
            "accepted": False,
            "state": "failed",
            "validation_state": "unvalidated",
        }

        replacement = _request_one_work(postgres_app, second)
        assert replacement.status_code == 201
        replacement_assignment = replacement.json["assignment"]
        assert (
            replacement_assignment["work_unit_id"] == initial_assignment["work_unit_id"]
        )
        completed = _complete_not_found(client, second, replacement_assignment)
        assert completed.status_code == 201
        assert completed.json["accepted"] is True

    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "execution-error")
        )
        results = list(database.session.scalars(select(CompletionResult)))
        assert campaign is not None
        assert (
            campaign.validated_candidates == replacement_assignment["candidate_count"]
        )
        assert {result.outcome for result in results} == {
            "execution_error",
            "not_found",
        }


def test_verified_candidate_prioritizes_indistinguishable_trusted_rerun(
    postgres_app,
) -> None:
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "candidate-priority",
            "--name",
            "Candidate priority",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            str(KNOWN_GROUP),
            "--end-group",
            str(KNOWN_GROUP + 2),
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "candidate-priority"])
    assert activation.exit_code == 0, activation.output

    with postgres_app.test_client() as client:
        contributor = _registered_executor(client)
        verifier = _registered_executor(client)
        trusted = runner.invoke(args=["executor-trust", verifier[1]])
        assert trusted.exit_code == 0, trusted.output
        with postgres_app.app_context():
            executor = database.session.get(Executor, uuid.UUID(contributor[1]))
            assert executor is not None
            profile = reputation_profile(database.session, executor)
            profile.state = "building"
            profile.successful_validations = 3
            database.session.commit()

        primary = _request_one_work(postgres_app, contributor)
        assert primary.status_code == 201
        primary_assignment = primary.json["assignment"]
        candidate = client.post(
            f"/api/worker/v1/nodes/{contributor[0]}/assignments/"
            f"{primary_assignment['assignment_id']}/candidates",
            json={"candidate": KNOWN_CANDIDATE},
            headers=_idempotency(contributor[2]),
        )
        assert candidate.status_code == 201
        assert candidate.json["verification_state"] == "verified"

        priority = _request_one_work(postgres_app, verifier)
        assert priority.status_code == 201
        priority_assignment = priority.json["assignment"]
        assert priority_assignment["work_unit_id"] == primary_assignment["work_unit_id"]
        assert "purpose" not in priority_assignment
        verifier_candidate = client.post(
            f"/api/worker/v1/nodes/{verifier[0]}/assignments/"
            f"{priority_assignment['assignment_id']}/candidates",
            json={"candidate": KNOWN_CANDIDATE},
            headers=_idempotency(verifier[2]),
        )
        assert verifier_candidate.status_code == 201
        verified = client.post(
            f"/api/worker/v1/nodes/{verifier[0]}/assignments/"
            f"{priority_assignment['assignment_id']}/completion",
            json={
                "outcome": "candidate_reported",
                "candidates_tested": priority_assignment["candidate_count"],
                "elapsed_ms": 1,
            },
            headers=_idempotency(verifier[2]),
        )
        assert verified.status_code == 201
        assert verified.json["accepted"] is True

        contributor_completion = client.post(
            f"/api/worker/v1/nodes/{contributor[0]}/assignments/"
            f"{primary_assignment['assignment_id']}/completion",
            json={
                "outcome": "candidate_reported",
                "candidates_tested": primary_assignment["candidate_count"],
                "elapsed_ms": 2,
            },
            headers=_idempotency(contributor[2]),
        )
        assert contributor_completion.status_code == 201
        assert contributor_completion.json["accepted"] is True

    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "candidate-priority")
        )
        assert campaign is not None
        assert campaign.validated_candidates == primary_assignment["candidate_count"]
