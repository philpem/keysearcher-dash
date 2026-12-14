"""Lazy traversal schedule completeness, permutation and scale invariants."""

from itertools import pairwise

import pytest

from keysearcher_dash.reference import CANONICAL_GROUP_COUNT, reference_verifier
from keysearcher_dash.schedule import (
    TraversalSchedule,
    _permute_index,
    compile_schedule,
)

FIRST_GROUP = 0x12F684BA6
END_GROUP = 0x12F684CA6
SHARD_CANDIDATES = 20_000_000


def _shards(schedule: TraversalSchedule):
    """Materialise a small test schedule without adding this API to production."""

    shards = [schedule.shard_at(index) for index in range(schedule.shard_count)]
    assert all(shard is not None for shard in shards)
    return shards


def _canonical_ranges(schedule: TraversalSchedule) -> list[tuple[int, int, int]]:
    return sorted(
        (shard.first_group, shard.end_group, shard.candidate_count)
        for shard in _shards(schedule)
        if shard is not None
    )


@pytest.mark.parametrize(
    ("order", "seed"),
    [
        ("sequential", None),
        ("outside_in", None),
        ("permuted", bytes(range(32))),
    ],
)
def test_schedule_is_complete_candidate_exact_partition(app, order, seed) -> None:
    with app.app_context():
        schedule = compile_schedule(
            FIRST_GROUP, END_GROUP, SHARD_CANDIDATES, order, seed
        )
        ranges = _canonical_ranges(schedule)
        assert ranges[0][0] == FIRST_GROUP
        assert ranges[-1][1] == END_GROUP
        assert all(left[1] == right[0] for left, right in pairwise(ranges))
        assert sum(item[2] for item in ranges) == reference_verifier.candidate_count(
            FIRST_GROUP, END_GROUP
        )
        assert [shard.order_index for shard in _shards(schedule)] == list(
            range(schedule.shard_count)
        )
        assert schedule.shard_at(schedule.shard_count) is None


def test_permuted_schedule_is_reproducible_seeded_and_bijective(app) -> None:
    with app.app_context():
        first = compile_schedule(
            FIRST_GROUP, END_GROUP, SHARD_CANDIDATES, "permuted", b"A" * 32
        )
        repeated = compile_schedule(
            FIRST_GROUP, END_GROUP, SHARD_CANDIDATES, "permuted", b"A" * 32
        )
        different = compile_schedule(
            FIRST_GROUP, END_GROUP, SHARD_CANDIDATES, "permuted", b"B" * 32
        )
        assert first == repeated
        assert first.schedule_hash != different.schedule_hash
        assert _canonical_ranges(first) == _canonical_ranges(different)
        assert _shards(first) != _shards(different)
        assert len({shard.first_group for shard in _shards(first)}) == first.shard_count


@pytest.mark.parametrize("count", [2, 3, 4, 5, 7, 16, 17, 255, 256, 257, 1000])
def test_cycle_walk_permutation_covers_each_index_once(count) -> None:
    permuted = [_permute_index(index, count, b"P" * 32) for index in range(count)]
    assert sorted(permuted) == list(range(count))


def test_outside_in_alternates_canonical_extremes(app) -> None:
    with app.app_context():
        sequential = compile_schedule(
            FIRST_GROUP, END_GROUP, SHARD_CANDIDATES, "sequential", None
        )
        outside_in = compile_schedule(
            FIRST_GROUP, END_GROUP, SHARD_CANDIDATES, "outside_in", None
        )
        canonical = _shards(sequential)
        expected_first_groups: list[int] = []
        low = 0
        high = len(canonical) - 1
        while low <= high:
            expected_first_groups.append(canonical[low].first_group)
            low += 1
            if low <= high:
                expected_first_groups.append(canonical[high].first_group)
                high -= 1
        assert [shard.first_group for shard in _shards(outside_in)] == (
            expected_first_groups
        )


def test_full_recovery_schedule_compiles_without_materialising_shards(app) -> None:
    with app.app_context():
        schedule = compile_schedule(
            0,
            CANONICAL_GROUP_COUNT,
            100_000_000_000,
            "permuted",
            bytes(range(32)),
        )
        assert schedule.shard_count == 720_576
        assert not hasattr(schedule, "shards")
        first = schedule.shard_at(0)
        final = schedule.shard_at(schedule.shard_count - 1)
        assert first is not None
        assert final is not None
        assert first.first_group != 0
        assert final.end_group <= CANONICAL_GROUP_COUNT


def test_schedule_rejects_invalid_configuration(app) -> None:
    with app.app_context():
        with pytest.raises(ValueError, match="requires a 32-byte seed"):
            compile_schedule(FIRST_GROUP, END_GROUP, SHARD_CANDIDATES, "permuted", None)
        with pytest.raises(ValueError, match="only permuted"):
            compile_schedule(
                FIRST_GROUP, END_GROUP, SHARD_CANDIDATES, "sequential", b"A" * 32
            )
        with pytest.raises(ValueError, match="must be non-empty"):
            compile_schedule(
                FIRST_GROUP, FIRST_GROUP, SHARD_CANDIDATES, "sequential", None
            )
        with pytest.raises(ValueError, match="must be positive"):
            compile_schedule(FIRST_GROUP, END_GROUP, 0, "sequential", None)
