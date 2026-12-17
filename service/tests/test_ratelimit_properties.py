"""Property tests for the sliding-window rate limiter (service/ratelimit.py).

The limiter's retry_after is whole seconds, but expiry itself is a float comparison.
A caller who waits exactly the advertised retry_after must be admitted, the window
must never hold more than `limit` admitted hits, and retry_after must stay bounded
by the window rather than drifting with float rounding.
"""

from __future__ import annotations

import math

from hypothesis import example, given
from hypothesis import strategies as st

from service.ratelimit import RateLimited, SlidingWindowLimiter

_WINDOWS = st.one_of(
    st.floats(min_value=0.001, max_value=86400, allow_nan=False, allow_infinity=False),
    st.integers(1, 3600),
)
_STARTS = st.floats(min_value=0, max_value=1e9, allow_nan=False, allow_infinity=False)
_GAPS = st.floats(min_value=0, max_value=100_000, allow_nan=False, allow_infinity=False)


@given(
    limit=st.integers(1, 5),
    window=_WINDOWS,
    start=_STARTS,
    gaps=st.lists(_GAPS, min_size=1, max_size=30),
)
@example(limit=1, window=10, start=12.72, gaps=[0.0, 0.0])
@example(limit=1, window=1, start=1.8, gaps=[0.0, 0.0])
def test_waiting_retry_after_is_enough(
    limit: int, window: float, start: float, gaps: list[float]
) -> None:
    limiter = SlidingWindowLimiter(limit=limit, window_seconds=window)
    admitted: list[float] = []
    now = start
    for gap in gaps:
        now += gap
        try:
            limiter.check("k", now=now)
        except RateLimited as exc:
            retry_after = exc.retry_after
            assert isinstance(retry_after, int)
            assert retry_after >= 1
            # Replay the admitted calls on a fresh limiter so checking the
            # advertised retry time does not disturb the arrival sequence.
            replay = SlidingWindowLimiter(limit=limit, window_seconds=window)
            for admitted_at in admitted:
                replay.check("k", now=admitted_at)
            replay.check("k", now=now + retry_after)
        else:
            admitted.append(now)


@given(
    limit=st.integers(1, 5),
    window=_WINDOWS,
    start=_STARTS,
    gaps=st.lists(_GAPS, min_size=1, max_size=30),
)
def test_at_most_limit_admitted_hits_in_any_window(
    limit: int, window: float, start: float, gaps: list[float]
) -> None:
    limiter = SlidingWindowLimiter(limit=limit, window_seconds=window)
    admitted: list[float] = []
    now = start
    for gap in gaps:
        now += gap
        try:
            limiter.check("k", now=now)
        except RateLimited:
            continue
        admitted.append(now)
        in_window = sum(1 for admitted_at in admitted if admitted_at > now - window)
        assert in_window <= limit


@given(
    limit=st.integers(1, 5),
    window=_WINDOWS,
    start=_STARTS,
    gaps=st.lists(_GAPS, min_size=1, max_size=30),
)
def test_retry_after_is_never_absurd(
    limit: int, window: float, start: float, gaps: list[float]
) -> None:
    limiter = SlidingWindowLimiter(limit=limit, window_seconds=window)
    now = start
    for gap in gaps:
        now += gap
        try:
            limiter.check("k", now=now)
        except RateLimited as exc:
            retry_after = exc.retry_after
            assert isinstance(retry_after, int)
            assert 1 <= retry_after <= math.ceil(window) + 1
