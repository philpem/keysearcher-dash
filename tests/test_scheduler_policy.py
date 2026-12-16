"""Pure boundary tests for deployment-wide scheduler admission policy."""

import uuid

from keysearcher_dash.scheduler import AllocationLimits, allocation_capacity_available


def test_allocation_capacity_enforces_node_and_global_limits() -> None:
    limits = AllocationLimits(
        maximum_effective_rate=100,
        maximum_active_executors=3,
        maximum_active_executors_per_node=2,
        minimum_primary_work_candidates=2_000_000_000,
        maximum_adaptive_work_seconds=14_400,
    )
    first_node = uuid.uuid4()
    second_node = uuid.uuid4()

    assert allocation_capacity_available([], first_node, limits)
    assert allocation_capacity_available([first_node], first_node, limits)
    assert not allocation_capacity_available(
        [first_node, first_node], first_node, limits
    )
    assert not allocation_capacity_available(
        [first_node, first_node, second_node], uuid.uuid4(), limits
    )
