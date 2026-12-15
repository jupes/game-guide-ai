"""Property tests for the spent-state registry in service/google_oidc.py.

The registry is the replay control for the OAuth state parameter: if it cannot
remember even one state, or forgets states the instant they are seen, every
replay is reported as fresh and the control is silently off.
"""

from __future__ import annotations

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from service.google_oidc import SpentStates

STATE_POOL = ("a", "b", "c", "d")


@given(
    max_entries=st.integers(min_value=1, max_value=8),
    ttl_s=st.floats(min_value=0.5, max_value=600.0, allow_nan=False, allow_infinity=False),
    steps=st.lists(
        st.tuples(
            st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
            st.sampled_from(STATE_POOL),
        ),
        max_size=40,
    ),
)
def test_spent_states_matches_insertion_ordered_model(
    max_entries: int,
    ttl_s: float,
    steps: list[tuple[float, str]],
) -> None:
    now = [0.0]
    spent = SpentStates(ttl_s=ttl_s, max_entries=max_entries, clock=lambda: now[0])
    # Insertion-ordered expiry map mirroring mark(): entries with expiry <= now
    # are dropped from the front, a seen state is refused without touching its
    # order, and a new state is appended and evicted oldest-first past max_entries.
    model: dict[str, float] = {}
    for delta, state in steps:
        now[0] += delta
        while model:
            oldest = next(iter(model))
            if model[oldest] > now[0]:
                break
            del model[oldest]
        expected = state not in model
        if expected:
            model[state] = now[0] + ttl_s
            while len(model) > max_entries:
                del model[next(iter(model))]
        assert spent.mark(state) == expected


@given(
    max_entries=st.integers(min_value=1, max_value=8),
    ttl_s=st.floats(min_value=0.5, max_value=600.0, allow_nan=False, allow_infinity=False),
    state=st.sampled_from(STATE_POOL),
)
def test_same_state_with_no_clock_advance_is_accepted_then_refused(
    max_entries: int,
    ttl_s: float,
    state: str,
) -> None:
    now = [0.0]
    spent = SpentStates(ttl_s=ttl_s, max_entries=max_entries, clock=lambda: now[0])
    assert spent.mark(state) is True
    assert spent.mark(state) is False


@given(max_entries=st.integers(max_value=0))
@example(max_entries=0)
def test_spent_states_refuses_max_entries_below_one(max_entries: int) -> None:
    with pytest.raises(ValueError):
        SpentStates(ttl_s=600.0, max_entries=max_entries, clock=lambda: 0.0)


@given(
    ttl_s=st.one_of(
        st.floats(max_value=0.0, allow_nan=False, allow_infinity=False),
        st.sampled_from([float("nan"), float("inf"), float("-inf")]),
    ),
)
@example(ttl_s=0.0)
def test_spent_states_refuses_nonpositive_or_nonfinite_ttl(ttl_s: float) -> None:
    with pytest.raises(ValueError):
        SpentStates(ttl_s=ttl_s, max_entries=10, clock=lambda: 0.0)
