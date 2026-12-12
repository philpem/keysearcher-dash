"""Immutable candidate-balanced traversal schedule compiler.

All policies compile to the same ordered list of contiguous canonical ranges.
Workers therefore receive ordinary fibre intervals and pay no per-candidate cost
for sequential, deterministic permuted or outside-in traversal. The recorded hash
commits to every ordered endpoint and policy input.
"""

import hashlib
import json
from dataclasses import dataclass
from functools import partial

from keysearcher_dash.keyspace import end_for_candidate_budget
from keysearcher_dash.reference import reference_verifier

SCHEDULE_VERSION = 1
SUPPORTED_ORDERS = {"sequential", "permuted", "outside_in"}


@dataclass(frozen=True)
class CompiledShard:
    """One canonical range and its position in traversal order."""

    order_index: int
    first_group: int
    end_group: int
    candidate_count: int


@dataclass(frozen=True)
class CompiledSchedule:
    """Complete immutable schedule plus its reproducibility digest."""

    shards: tuple[CompiledShard, ...]
    schedule_hash: bytes


def _canonical_shards(
    first_group: int, end_group: int, target_candidates: int
) -> list[tuple[int, int, int]]:
    shards: list[tuple[int, int, int]] = []
    current = first_group
    while current < end_group:
        shard_end = end_for_candidate_budget(current, end_group, target_candidates)
        candidate_count = reference_verifier.candidate_count(current, shard_end)
        shards.append((current, shard_end, candidate_count))
        current = shard_end
    return shards


def _outside_in(
    shards: list[tuple[int, int, int]],
) -> list[tuple[int, int, int]]:
    ordered: list[tuple[int, int, int]] = []
    low = 0
    high = len(shards) - 1
    while low <= high:
        ordered.append(shards[low])
        low += 1
        if low <= high:
            ordered.append(shards[high])
            high -= 1
    return ordered


def _permutation_key(seed: bytes, shard: tuple[int, int, int]) -> bytes:
    first_group, end_group, _candidate_count = shard
    digest = hashlib.sha256()
    digest.update(b"keysearcher-shard-permutation-v1\0")
    digest.update(seed)
    digest.update(first_group.to_bytes(8, "big"))
    digest.update(end_group.to_bytes(8, "big"))
    return digest.digest()


def compile_schedule(
    first_group: int,
    end_group: int,
    target_candidates: int,
    order: str,
    seed: bytes | None,
) -> CompiledSchedule:
    """Compile and hash one complete non-overlapping traversal schedule."""

    if order not in SUPPORTED_ORDERS:
        raise ValueError(f"unsupported traversal order: {order}")
    if order == "permuted":
        if seed is None or len(seed) != 32:
            raise ValueError("permuted traversal requires a 32-byte seed")
    elif seed is not None:
        raise ValueError("only permuted traversal accepts a seed")

    canonical = _canonical_shards(first_group, end_group, target_candidates)
    if order == "sequential":
        ordered = canonical
    elif order == "outside_in":
        ordered = _outside_in(canonical)
    else:
        ordered = sorted(canonical, key=partial(_permutation_key, seed))

    shards = tuple(
        CompiledShard(index, first, end, candidates)
        for index, (first, end, candidates) in enumerate(ordered)
    )
    hash_document = {
        "version": SCHEDULE_VERSION,
        "order": order,
        "seed": seed.hex() if seed is not None else None,
        "shards": [
            [
                shard.order_index,
                shard.first_group,
                shard.end_group,
                shard.candidate_count,
            ]
            for shard in shards
        ],
    }
    encoded = json.dumps(hash_document, sort_keys=True, separators=(",", ":")).encode()
    return CompiledSchedule(shards, hashlib.sha256(encoded).digest())
