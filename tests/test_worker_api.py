"""End-to-end protocol test for the trusted CPU vertical slice.

The test uses PostgreSQL because allocation locking, uniqueness and transaction
boundaries are part of the behavior under test. It intentionally exercises the
public HTTP and CLI surfaces instead of invoking scheduler internals.
"""

import base64
import datetime as dt
import uuid
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, select

from keysearcher_dash.database import database
from keysearcher_dash.models import Assignment, Campaign, CompletionResult

KNOWN_GROUP = 0x12F684C26
KNOWN_CANDIDATE = "23242526272829"
KNOWN_TARGET = "d79f844a0369d048"


class FixedClock:
    """Mutable deterministic clock used without real sleeps."""

    def __init__(self, value: dt.datetime):
        self.value = value

    def now(self) -> dt.datetime:
        return self.value

    def set(self, value: dt.datetime) -> None:
        self.value = value


def _identity() -> tuple[str, str, dict[str, str]]:
    node_id = str(uuid.uuid4())
    credential = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    headers = {"Authorization": f"Bearer {credential}"}
    return node_id, credential, headers


def _idempotency(headers: dict[str, str]) -> dict[str, str]:
    return {**headers, "Idempotency-Key": str(uuid.uuid4())}


def _registered_executor(client) -> tuple[str, str, dict[str, str]]:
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
        json={"backend_kind": "cpu", "worker_version": "integration-test"},
        headers=_idempotency(auth),
    )
    assert executor.status_code == 201
    benchmark = client.post(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/benchmark",
        json={"candidates_per_second": 1},
        headers=_idempotency(auth),
    )
    assert benchmark.status_code == 200
    return node_id, executor_id, auth


def _request_one_work(app, identity: tuple[str, str, dict[str, str]]):
    node_id, executor_id, auth = identity
    with app.test_client() as client:
        return client.post(
            f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/work",
            json={},
            headers=_idempotency(auth),
        )


def test_trusted_cpu_vertical_slice_and_candidate_privacy(postgres_app) -> None:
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
        json={"backend_kind": "cpu", "worker_version": "integration-test"},
        headers=_idempotency(auth),
    )
    assert executor.status_code == 201
    assert client.get("/").data.count(b"Contributing nodes</dt><dd>0") == 1

    trusted = runner.invoke(args=["executor-trust", executor_id])
    assert trusted.exit_code == 0, trusted.output

    benchmark = client.post(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/benchmark",
        json={"candidates_per_second": 1_000_000},
        headers=_idempotency(auth),
    )
    assert benchmark.status_code == 200
    work = client.post(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}/work",
        json={},
        headers=_idempotency(auth),
    )
    assert work.status_code == 201
    assignment = work.json["assignment"]
    assert assignment["first_group"] == KNOWN_GROUP
    assert assignment["end_group"] == KNOWN_GROUP + 1

    candidate = client.post(
        f"/api/worker/v1/nodes/{node_id}/assignments/"
        f"{assignment['assignment_id']}/candidates",
        json={"candidate": KNOWN_CANDIDATE},
        headers=_idempotency(auth),
    )
    assert candidate.status_code == 201
    assert candidate.json["verification_state"] == "verified"

    completed = client.post(
        f"/api/worker/v1/nodes/{node_id}/assignments/"
        f"{assignment['assignment_id']}/completion",
        json={
            "outcome": "candidate_reported",
            "candidates_tested": assignment["candidate_count"],
            "elapsed_ms": 100,
        },
        headers=_idempotency(auth),
    )
    assert completed.status_code == 201
    assert completed.json == {"accepted": True, "state": "completed"}

    page = client.get("/")
    assert b"Contributing nodes</dt><dd>1" in page.data
    assert b"yes (withheld)" in page.data
    assert KNOWN_CANDIDATE.encode() not in page.data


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

    executor_id = uuid.uuid4()
    unauthenticated = client.put(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}",
        json={"backend_kind": "cpu", "worker_version": "test"},
        headers=_idempotency({}),
    )
    assert unauthenticated.status_code == 401
    wrong_secret = client.put(
        f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}",
        json={"backend_kind": "cpu", "worker_version": "test"},
        headers=_idempotency({"Authorization": f"Bearer {'B' * 43}"}),
    )
    assert wrong_secret.status_code == 401
    assert auth["Authorization"] not in wrong_secret.text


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

    with postgres_app.test_client() as client:
        first_identity = _registered_executor(client)
        second_identity = _registered_executor(client)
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
        clock.set(lease_expiry + dt.timedelta(seconds=1))

        replacement_work = _request_one_work(postgres_app, second)
        assert replacement_work.status_code == 201
        replacement = replacement_work.json["assignment"]
        assert replacement["work_unit_id"] == original["work_unit_id"]
        assert replacement["assignment_id"] != original["assignment_id"]

        original_status = client.get(
            f"/api/worker/v1/nodes/{first[0]}/assignments/{original['assignment_id']}",
            headers=first[2],
        )
        assert original_status.json["state"] == "expired"

        late_completion = client.post(
            f"/api/worker/v1/nodes/{first[0]}/assignments/"
            f"{original['assignment_id']}/completion",
            json={
                "outcome": "not_found",
                "candidates_tested": original["candidate_count"],
                "elapsed_ms": 1_000,
            },
            headers=_idempotency(first[2]),
        )
        assert late_completion.status_code == 201
        assert late_completion.json["accepted"] is True

        replacement_completion = client.post(
            f"/api/worker/v1/nodes/{second[0]}/assignments/"
            f"{replacement['assignment_id']}/completion",
            json={
                "outcome": "not_found",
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
