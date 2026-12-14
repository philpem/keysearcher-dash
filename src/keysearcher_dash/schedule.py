"""Bounded-memory traversal schedule generation.

Version 2 schedules divide a campaign into contiguous canonical ranges without
storing those ranges in the database. A range can be reconstructed directly
from its canonical index. Traversal policy maps an allocation-order index to a
canonical index; the seeded permutation uses a small Feistel network so it is a
bijective, reproducible mapping rather than sampling with replacement.

Workers still receive ordinary contiguous fibre intervals. The lazy mapping is
only a server-side allocation policy, and therefore adds no per-candidate work
to a client. Version 1 schedules remain represented by ``campaign_shard`` rows
and are handled by the scheduler for compatibility.
"""

import hashlib
import json
from dataclasses import dataclass

from keysearcher_dash.reference import reference_verifier

SCHEDULE_VERSION = 2
SUPPORTED_ORDERS = {"sequential", "permuted", "outside_in"}

_FEISTEL_ROUNDS = 8
_PERMUTATION_DOMAIN = b"keysearcher-shard-permutation-v2\0"
_MAXIMUM_SHARD_COUNT = (1 << 31) - 1


@dataclass(frozen=True)
class CompiledShard:
    """One contiguous canonical range at a particular traversal position."""

    order_index: int
    first_group: int
    end_group: int
    candidate_count: int


@dataclass(frozen=True)
class TraversalSchedule:
    """Immutable lazy schedule and its reproducibility digest.

    ``shard_at`` is constant-space. It first maps traversal position to a
    canonical range number, then derives that range's endpoints arithmetically.
    """

    first_group: int
    end_group: int
    order: str
    seed: bytes | None
    shard_candidate_target: int
    shard_count: int
    schedule_hash: bytes

    def shard_at(self, order_index: int) -> CompiledShard | None:
        """Return one scheduled range, or ``None`` after the final range."""

        if order_index < 0:
            raise ValueError("schedule order index must be non-negative")
        if order_index >= self.shard_count:
            return None

        canonical_index = self._canonical_index(order_index)
        group_count = self.end_group - self.first_group
        first = self.first_group + canonical_index * group_count // self.shard_count
        end = self.first_group + (canonical_index + 1) * group_count // self.shard_count
        return CompiledShard(
            order_index=order_index,
            first_group=first,
            end_group=end,
            candidate_count=reference_verifier.candidate_count(first, end),
        )

    def _canonical_index(self, order_index: int) -> int:
        """Map traversal position to a unique canonical range number."""

        if self.order == "sequential":
            return order_index
        if self.order == "outside_in":
            if order_index % 2 == 0:
                return order_index // 2
            return self.shard_count - 1 - order_index // 2
        if self.seed is None:  # Protected by ``compile_schedule`` validation.
            raise RuntimeError("permuted schedule has no seed")
        return _permute_index(order_index, self.shard_count, self.seed)


def _feistel_permute(value: int, half_bits: int, seed: bytes) -> int:
    """Apply a keyed bijection over an even-width power-of-two domain.

    Each round hashes the unchanged half and mixes the result into the other
    half. The construction is reversible regardless of the hash function; the
    hash supplies diffusion, not uniqueness. Eight rounds are inexpensive at
    allocation frequency and avoid visible structure in early schedule ranges.
    """

    half_mask = (1 << half_bits) - 1
    half_bytes = (half_bits + 7) // 8
    left = value >> half_bits
    right = value & half_mask
    for round_number in range(_FEISTEL_ROUNDS):
        digest = hashlib.sha256()
        digest.update(_PERMUTATION_DOMAIN)
        digest.update(seed)
        digest.update(bytes([round_number]))
        digest.update(right.to_bytes(half_bytes, "big"))
        round_value = int.from_bytes(digest.digest(), "big") & half_mask
        left, right = right, left ^ round_value
    return (left << half_bits) | right


def _permute_index(index: int, count: int, seed: bytes) -> int:
    """Permute ``[0, count)`` using cycle walking over a nearby binary domain."""

    if count == 1:
        return 0
    domain_bits = (count - 1).bit_length()
    if domain_bits % 2:
        domain_bits += 1
    half_bits = domain_bits // 2

    # Feistel operates on a power-of-two domain. Reapplying the bijection until
    # it returns to the requested sub-domain (cycle walking) preserves
    # uniqueness. Rounding to an even bit width makes the domain less than four
    # times ``count``, so the expected number of rounds is below four.
    value = _feistel_permute(index, half_bits, seed)
    while value >= count:
        value = _feistel_permute(value, half_bits, seed)
    return value


def compile_schedule(
    first_group: int,
    end_group: int,
    target_candidates: int,
    order: str,
    seed: bytes | None,
) -> TraversalSchedule:
    """Validate and compile a lazy, complete traversal schedule."""

    if first_group < 0 or end_group <= first_group:
        raise ValueError("schedule fibre interval must be non-empty")
    if target_candidates <= 0:
        raise ValueError("schedule shard candidate target must be positive")
    if order not in SUPPORTED_ORDERS:
        raise ValueError(f"unsupported traversal order: {order}")
    if order == "permuted":
        if seed is None or len(seed) != 32:
            raise ValueError("permuted traversal requires a 32-byte seed")
    elif seed is not None:
        raise ValueError("only permuted traversal accepts a seed")

    group_count = end_group - first_group
    candidate_count = reference_verifier.candidate_count(first_group, end_group)
    candidate_shards = (candidate_count + target_candidates - 1) // target_candidates
    # A shard must contain at least one complete fibre. Group-balanced ranges
    # are only an allocation-order unit; adaptive work-unit sizing remains exact
    # in candidate space within each range.
    shard_count = min(group_count, candidate_shards)
    if shard_count > _MAXIMUM_SHARD_COUNT:
        raise ValueError(
            "schedule requires more shards than the campaign cursor can represent"
        )

    hash_document = {
        "version": SCHEDULE_VERSION,
        "range_mapping": "equal-group-ranges-v1",
        "permutation": "feistel-sha256-8r-cycle-walk-v1",
        "first_group": first_group,
        "end_group": end_group,
        "target_candidates": target_candidates,
        "shard_count": shard_count,
        "order": order,
        "seed": seed.hex() if seed is not None else None,
    }
    encoded = json.dumps(hash_document, sort_keys=True, separators=(",", ":")).encode()
    return TraversalSchedule(
        first_group=first_group,
        end_group=end_group,
        order=order,
        seed=seed,
        shard_candidate_target=target_candidates,
        shard_count=shard_count,
        schedule_hash=hashlib.sha256(encoded).digest(),
    )
