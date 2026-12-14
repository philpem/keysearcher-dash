"""Bounded 100-node concurrency verification for explicit and scheduled runs."""

from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise, repeat

import pytest
from sqlalchemy import select
from support.worker_fleet import (
    WorkerIdentity,
    complete_not_found,
    provision_workers,
    request_work,
)

from keysearcher_dash.database import database
from keysearcher_dash.models import Assignment, Campaign, WorkUnit
from keysearcher_dash.reference import reference_verifier

NODE_COUNT = 100


def _drain_campaign(application, worker: WorkerIdentity) -> list[tuple[int, int]]:
    """Lease and complete work until the shared campaign has no new interval."""

    completed_ranges = []
    for _attempt in range(401):
        response = request_work(application, worker)
        assert response.status_code in {200, 201}
        assignment = response.json.get("assignment")
        if assignment is None:
            return completed_ranges
        completed = complete_not_found(application, worker, assignment)
        assert completed.status_code == 201
        assert completed.json["accepted"] is True
        completed_ranges.append((assignment["first_group"], assignment["end_group"]))
    raise AssertionError("worker did not observe campaign exhaustion within 401 leases")


@pytest.mark.load
def test_hundred_nodes_allocate_disjoint_exact_coverage(postgres_app) -> None:
    """Run 100 authenticated schedulers and prove exact, non-overlapping coverage."""

    # All in-process clients share Flask's localhost source address. Give that
    # synthetic source enough budget for the bounded scheduler transcript.
    postgres_app.config["WORKER_SOURCE_REQUESTS_PER_MINUTE"] = 10_000
    runner = postgres_app.test_cli_runner()
    created = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "hundred-node-load",
            "--name",
            "Hundred node load",
            "--kind",
            "test",
            "--target",
            "ffffffffffffffff",
            "--first-group",
            "0",
            "--end-group",
            "400",
            "--work-seconds",
            "1",
        ]
    )
    assert created.exit_code == 0, created.output
    activated = runner.invoke(args=["campaign-activate", "hundred-node-load"])
    assert activated.exit_code == 0, activated.output
    workers = provision_workers(postgres_app, NODE_COUNT)

    with ThreadPoolExecutor(max_workers=NODE_COUNT) as executor:
        ranges = [
            item
            for worker_ranges in executor.map(
                _drain_campaign,
                repeat(postgres_app),
                workers,
            )
            for item in worker_ranges
        ]

    ordered_ranges = sorted(ranges)
    assert ordered_ranges[0][0] == 0
    assert ordered_ranges[-1][1] == 400
    assert all(left[1] == right[0] for left, right in pairwise(ordered_ranges))

    with postgres_app.app_context():
        campaign = database.session.scalar(select(Campaign))
        assert campaign is not None
        expected_candidates = reference_verifier.candidate_count(0, 400)
        assert campaign.allocated_candidates == expected_candidates
        assert campaign.validated_candidates == expected_candidates
        assert 2 <= campaign.peak_active_workers <= NODE_COUNT
        assert campaign.peak_search_rate == campaign.peak_active_workers
        assert database.session.scalars(select(WorkUnit)).all()
        assignments = database.session.scalars(select(Assignment)).all()
        assert all(assignment.state == "completed" for assignment in assignments)
