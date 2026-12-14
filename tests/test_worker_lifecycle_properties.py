"""Generated worker lifecycle transcripts checked against database invariants.

Hypothesis varies traversal policy and operation order across leasing, heartbeat,
candidate evidence, completion and expiry. The assertions are deliberately
independent of route response construction: authoritative coverage, interval
ownership and immutable evidence are reconstructed from persisted state.
"""

import datetime as dt
from itertools import pairwise

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select
from support.worker_fleet import (
    WorkerIdentity,
    complete_not_found,
    idempotent_headers,
    provision_workers,
    request_work,
)

from keysearcher_dash.database import database
from keysearcher_dash.integrity import BUILDING_AUDIT_RATE, reputation_profile
from keysearcher_dash.models import (
    Assignment,
    Base,
    Campaign,
    CompletionResult,
    Executor,
    WorkUnit,
)


class MutableClock:
    """Deterministic time source advanced by generated lifecycle operations."""

    def __init__(self) -> None:
        self.value = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)

    def now(self) -> dt.datetime:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += dt.timedelta(seconds=seconds)


class ConstantRandom:
    """Return one fixed audit draw for every generated completion."""

    def __init__(self, value: float) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def _reset_database(application) -> None:
    """Give every generated example a clean authoritative state."""

    state = application.extensions["keysearcher_database"]
    with state.engine.begin() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            connection.execute(table.delete())


def _create_campaign(application, traversal_order: str) -> None:
    """Create and activate a small campaign through the operator interface."""

    runner = application.test_cli_runner()
    arguments = [
        "campaign-create",
        "--slug",
        "property-lifecycle",
        "--name",
        "Property lifecycle",
        "--kind",
        "test",
        "--target",
        "ffffffffffffffff",
        "--first-group",
        "0",
        "--end-group",
        "12",
        "--work-seconds",
        "1",
        "--traversal-order",
        traversal_order,
        "--shard-candidates",
        "4",
    ]
    if traversal_order == "permuted":
        arguments.extend(["--traversal-seed", "42" * 32])
    created = runner.invoke(args=arguments)
    assert created.exit_code == 0, created.output
    activated = runner.invoke(args=["campaign-activate", "property-lifecycle"])
    assert activated.exit_code == 0, activated.output


def _assert_persisted_invariants(application) -> None:
    """Reconstruct allocation and coverage truth without using API payloads."""

    with application.app_context():
        campaign = database.session.scalar(select(Campaign))
        assert campaign is not None
        work_units = database.session.scalars(
            select(WorkUnit).order_by(WorkUnit.first_group)
        ).all()
        ranges = [(unit.first_group, unit.end_group) for unit in work_units]
        assert all(left[1] <= right[0] for left, right in pairwise(ranges))
        assert all(
            campaign.first_group <= first < end <= campaign.end_group
            for first, end in ranges
        )
        assert campaign.allocated_candidates == sum(
            unit.candidate_count for unit in work_units
        )
        assert campaign.validated_candidates == sum(
            unit.candidate_count for unit in work_units if unit.validated_at is not None
        )

        leased_per_executor = database.session.execute(
            select(Assignment.executor_id, func.count(Assignment.id))
            .where(Assignment.state == "leased")
            .group_by(Assignment.executor_id)
        ).all()
        assert all(count == 1 for _executor_id, count in leased_per_executor)
        duplicate_evidence = database.session.execute(
            select(CompletionResult.assignment_id, func.count(CompletionResult.id))
            .group_by(CompletionResult.assignment_id)
            .having(func.count(CompletionResult.id) > 1)
        ).all()
        assert duplicate_evidence == []


OPERATIONS = st.lists(
    st.sampled_from(
        [
            "request-0",
            "request-1",
            "heartbeat-0",
            "heartbeat-1",
            "candidate-0",
            "candidate-1",
            "complete-0",
            "complete-1",
            "advance",
        ]
    ),
    min_size=1,
    max_size=24,
)


@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    traversal_order=st.sampled_from(["sequential", "outside_in", "permuted"]),
    operations=OPERATIONS,
)
def test_generated_worker_lifecycle_preserves_authoritative_invariants(
    postgres_app,
    traversal_order: str,
    operations: list[str],
) -> None:
    """Run generated API transcripts and check state after every transition."""

    _reset_database(postgres_app)
    clock = MutableClock()
    postgres_app.config["TIME_PROVIDER"] = clock.now
    _create_campaign(postgres_app, traversal_order)
    workers = provision_workers(postgres_app, 2)
    assignments: list[dict | None] = [None, None]

    for operation in operations:
        if operation == "advance":
            clock.advance(postgres_app.config["MINIMUM_LEASE_SECONDS"] + 1)
            _assert_persisted_invariants(postgres_app)
            continue

        action, worker_index_text = operation.split("-")
        worker_index = int(worker_index_text)
        worker = workers[worker_index]
        assignment = assignments[worker_index]

        if action == "request":
            response = request_work(postgres_app, worker)
            assert response.status_code in {200, 201}
            assignments[worker_index] = response.json.get("assignment")
        elif assignment is None:
            continue
        elif action == "heartbeat":
            response = _heartbeat(postgres_app, worker, assignment)
            assert response.status_code in {200, 409}
            if response.status_code == 409:
                assignments[worker_index] = None
        elif action == "candidate":
            response = _candidate(postgres_app, worker, assignment)
            assert response.status_code in {200, 201, 409}
        else:
            response = complete_not_found(postgres_app, worker, assignment)
            assert response.status_code in {200, 201, 409}
            assignments[worker_index] = None

        _assert_persisted_invariants(postgres_app)


@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    traversal_order=st.sampled_from(["sequential", "outside_in", "permuted"]),
    audit_draw=st.sampled_from(
        [0.0, BUILDING_AUDIT_RATE / 2, BUILDING_AUDIT_RATE, 0.99]
    ),
)
def test_generated_audit_draw_matches_reference_policy(
    postgres_app,
    traversal_order: str,
    audit_draw: float,
) -> None:
    """Check the exact audit boundary through scheduling and completion APIs."""

    _reset_database(postgres_app)
    clock = MutableClock()
    postgres_app.config["TIME_PROVIDER"] = clock.now
    postgres_app.config["AUDIT_RANDOM_PROVIDER"] = ConstantRandom(audit_draw)
    _create_campaign(postgres_app, traversal_order)
    worker = provision_workers(postgres_app, 1, trusted=False)[0]
    with postgres_app.app_context():
        executor = database.session.get(Executor, worker.executor_id)
        assert executor is not None
        profile = reputation_profile(database.session, executor)
        profile.state = "building"
        profile.successful_validations = 3
        database.session.commit()

    leased = request_work(postgres_app, worker)
    assert leased.status_code == 201
    completed = complete_not_found(postgres_app, worker, leased.json["assignment"])
    assert completed.status_code == 201
    if audit_draw < BUILDING_AUDIT_RATE:
        assert completed.json["accepted"] is False
        assert completed.json["validation_state"] == "pending_audit"
    else:
        assert completed.json["accepted"] is True
        assert completed.json["validation_state"] == "validated"
    _assert_persisted_invariants(postgres_app)


def _heartbeat(application, worker: WorkerIdentity, assignment: dict):
    """Report bounded progress for one generated active assignment."""

    with application.test_client() as client:
        return client.post(
            f"/api/worker/v1/nodes/{worker.node_id}/assignments/"
            f"{assignment['assignment_id']}/heartbeat",
            json={"groups_completed": 0},
            headers=idempotent_headers(worker),
        )


def _candidate(application, worker: WorkerIdentity, assignment: dict):
    """Submit deterministic non-secret candidate evidence."""

    with application.test_client() as client:
        return client.post(
            f"/api/worker/v1/nodes/{worker.node_id}/assignments/"
            f"{assignment['assignment_id']}/candidates",
            json={"candidate": "00000000000000"},
            headers=idempotent_headers(worker),
        )
