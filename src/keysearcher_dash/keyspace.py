"""Exact canonical-keyspace sizing shared by schedules and work allocation.

Fibre sizes vary by several orders of magnitude. These helpers choose endpoints
by candidate count while preserving complete-fibre work units and guaranteed
forward progress when one fibre alone exceeds the requested budget.
"""

from keysearcher_dash.reference import reference_verifier


def end_for_candidate_budget(first_group: int, maximum_end: int, budget: int) -> int:
    """Choose the largest non-empty complete-fibre interval within a budget.

    The returned endpoint is at most ``maximum_end``. If the first fibre exceeds
    ``budget``, it is returned alone because work units may not split fibres.
    """

    if first_group < 0 or maximum_end <= first_group:
        raise ValueError("candidate-budget interval must be non-empty")
    if budget <= 0:
        raise ValueError("candidate budget must be positive")

    first_prefix = reference_verifier.candidate_prefix(first_group)
    lower = first_group + 1
    upper = maximum_end
    while lower < upper:
        middle = (lower + upper + 1) // 2
        candidates = reference_verifier.candidate_prefix(middle) - first_prefix
        if candidates <= budget:
            lower = middle
        else:
            upper = middle - 1
    if reference_verifier.candidate_prefix(lower) - first_prefix > budget:
        return first_group + 1
    return lower
