"""Adaptive work-unit sizing policy for heterogeneous executors.

Benchmarks provide the initial estimate because a new executor has no history.
Completed assignments then refine that estimate. Measurements are intentionally
bounded and smoothed: elapsed time is worker-supplied and may be noisy or
dishonest, but it only influences the reporting executor's future work size.
"""

MAX_CANDIDATES_PER_SECOND = 1 << 56
MINIMUM_TIMING_SAMPLE_MS = 5_000
RATE_CHANGE_FACTOR = 4
HISTORICAL_WEIGHT = 3


def primary_work_candidate_budget(
    effective_rate: int,
    requested_seconds: int,
    minimum_candidates: int,
    maximum_adaptive_seconds: int,
) -> int:
    """Return a rate-aware candidate budget for one new primary work unit.

    The configured duration determines the ordinary budget. Slow executors
    receive enough candidates to reach ``minimum_candidates`` where possible,
    but the adaptive extension is capped so a failed executor does not leave an
    unreasonably large amount of work to repeat. A configured duration that
    already exceeds the adaptive cap is never shortened.
    """

    if (
        min(
            effective_rate,
            requested_seconds,
            minimum_candidates,
            maximum_adaptive_seconds,
        )
        <= 0
    ):
        raise ValueError("work sizing inputs must be positive")

    requested_budget = effective_rate * requested_seconds
    adaptive_duration = max(requested_seconds, maximum_adaptive_seconds)
    adaptive_budget_limit = effective_rate * adaptive_duration
    return min(max(requested_budget, minimum_candidates), adaptive_budget_limit)


def effective_executor_rate(reported_rate: int, maximum_rate: int) -> int:
    """Bound a positive reported rate for scheduling and aggregate accounting."""

    if reported_rate <= 0 or maximum_rate <= 0:
        raise ValueError("reported and maximum executor rates must be positive")
    return min(reported_rate, maximum_rate)


def validate_benchmark_rate(rate: int) -> int:
    """Return a protocol benchmark rate or reject an implausible value.

    No executor can usefully test more distinct candidates per second than the
    complete 56-bit keyspace. The limit also keeps hostile JSON integers away
    from database and scheduling arithmetic boundaries.
    """

    if rate > MAX_CANDIDATES_PER_SECOND:
        raise ValueError("candidates_per_second exceeds the complete 56-bit keyspace")
    return rate


def rate_from_completion(
    previous_rate: int, candidates_tested: int, elapsed_ms: int
) -> int | None:
    """Estimate a stable rate from one complete, successful assignment.

    Samples shorter than five seconds are ignored because timer and setup costs
    dominate small qualification and test jobs. Longer samples are clamped to
    one quarter through four times the current estimate, then incorporated with
    a 75% historical weight. The return value is always positive.
    """

    if elapsed_ms < MINIMUM_TIMING_SAMPLE_MS or candidates_tested == 0:
        return None

    observed_rate = max(1, candidates_tested * 1_000 // elapsed_ms)
    minimum_rate = max(1, previous_rate // RATE_CHANGE_FACTOR)
    maximum_rate = min(MAX_CANDIDATES_PER_SECOND, previous_rate * RATE_CHANGE_FACTOR)
    bounded_rate = min(max(observed_rate, minimum_rate), maximum_rate)
    smoothed_rate = (previous_rate * HISTORICAL_WEIGHT + bounded_rate) // (
        HISTORICAL_WEIGHT + 1
    )
    return max(1, smoothed_rate)
