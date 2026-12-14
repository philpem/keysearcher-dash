"""Focused tests for adaptive executor-rate policy."""

import pytest

from keysearcher_dash.work_sizing import (
    MAX_CANDIDATES_PER_SECOND,
    effective_executor_rate,
    rate_from_completion,
    validate_benchmark_rate,
)


def test_effective_rate_caps_policy_without_rejecting_reported_rate() -> None:
    assert effective_executor_rate(99, 100) == 99
    assert effective_executor_rate(101, 100) == 100
    with pytest.raises(ValueError, match="must be positive"):
        effective_executor_rate(0, 100)


def test_benchmark_rate_is_bounded_by_campaign_keyspace() -> None:
    assert validate_benchmark_rate(MAX_CANDIDATES_PER_SECOND) == (
        MAX_CANDIDATES_PER_SECOND
    )
    with pytest.raises(ValueError, match="56-bit keyspace"):
        validate_benchmark_rate(MAX_CANDIDATES_PER_SECOND + 1)


def test_short_or_empty_completion_does_not_change_rate() -> None:
    assert rate_from_completion(1_000, 10_000, 4_999) is None
    assert rate_from_completion(1_000, 0, 10_000) is None


def test_completion_rate_converges_without_following_outliers() -> None:
    rate = 1_000
    rate = rate_from_completion(rate, 40_000, 10_000)
    assert rate == 1_750

    # The raw sample is 100 times slower. Clamping it to one quarter of the
    # current estimate means one report cannot collapse subsequent WUs.
    rate = rate_from_completion(rate, 175, 10_000)
    assert rate == 1_421


def test_completion_rate_never_exceeds_protocol_limit() -> None:
    assert (
        rate_from_completion(
            MAX_CANDIDATES_PER_SECOND,
            MAX_CANDIDATES_PER_SECOND * 10,
            5_000,
        )
        == MAX_CANDIDATES_PER_SECOND
    )
