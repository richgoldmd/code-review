from __future__ import annotations

import threading

import pytest

from code_review.priority_rate_limiter import (
    LaneConfig,
    Priority,
    PriorityRateLimiter,
    RateLimiterConfig,
    _Bucket,
)


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


def make_limiter(
    *,
    rate: float = 1.0,
    capacity: float = 5.0,
    global_rate: float | None = None,
    global_capacity: float | None = None,
    clock: FakeClock | None = None,
) -> tuple[PriorityRateLimiter, FakeClock]:
    clock = clock or FakeClock()
    config = RateLimiterConfig(
        lanes={
            Priority.LOW: LaneConfig(rate=rate, capacity=capacity),
            Priority.MEDIUM: LaneConfig(rate=rate, capacity=capacity),
            Priority.HIGH: LaneConfig(rate=rate, capacity=capacity),
        },
        global_rate=global_rate,
        global_capacity=global_capacity,
    )
    return PriorityRateLimiter(config, time_source=clock), clock


# --- construction validation ---


def test_rejects_empty_lanes() -> None:
    with pytest.raises(ValueError):
        RateLimiterConfig(lanes={})


def test_rejects_negative_lane_rate() -> None:
    with pytest.raises(ValueError):
        LaneConfig(rate=-1.0, capacity=5.0)


def test_rejects_negative_lane_capacity() -> None:
    with pytest.raises(ValueError):
        LaneConfig(rate=1.0, capacity=-5.0)


def test_rejects_global_rate_without_capacity() -> None:
    with pytest.raises(ValueError):
        RateLimiterConfig(
            lanes={Priority.LOW: LaneConfig(rate=1.0, capacity=5.0)},
            global_rate=10.0,
        )


def test_rejects_global_capacity_without_rate() -> None:
    with pytest.raises(ValueError):
        RateLimiterConfig(
            lanes={Priority.LOW: LaneConfig(rate=1.0, capacity=5.0)},
            global_capacity=10.0,
        )


def test_rejects_negative_global_rate() -> None:
    with pytest.raises(ValueError):
        RateLimiterConfig(
            lanes={Priority.LOW: LaneConfig(rate=1.0, capacity=5.0)},
            global_rate=-1.0,
            global_capacity=10.0,
        )


def test_rejects_negative_global_capacity() -> None:
    with pytest.raises(ValueError):
        RateLimiterConfig(
            lanes={Priority.LOW: LaneConfig(rate=1.0, capacity=5.0)},
            global_rate=10.0,
            global_capacity=-1.0,
        )


def test_rejects_nan_lane_rate() -> None:
    with pytest.raises(ValueError):
        LaneConfig(rate=float("nan"), capacity=5.0)


def test_rejects_nan_lane_capacity() -> None:
    with pytest.raises(ValueError):
        LaneConfig(rate=1.0, capacity=float("nan"))


def test_rejects_nan_global_rate() -> None:
    with pytest.raises(ValueError):
        RateLimiterConfig(
            lanes={Priority.LOW: LaneConfig(rate=1.0, capacity=5.0)},
            global_rate=float("nan"),
            global_capacity=10.0,
        )


def test_rejects_nan_global_capacity() -> None:
    with pytest.raises(ValueError):
        RateLimiterConfig(
            lanes={Priority.LOW: LaneConfig(rate=1.0, capacity=5.0)},
            global_rate=1.0,
            global_capacity=float("nan"),
        )


# --- basic acquire behavior ---


def test_acquire_within_capacity_succeeds() -> None:
    limiter, _ = make_limiter(rate=1.0, capacity=5.0)
    for _ in range(5):
        assert limiter.try_acquire(Priority.HIGH) is True


def test_acquire_beyond_capacity_fails() -> None:
    limiter, _ = make_limiter(rate=0.0, capacity=3.0)
    for _ in range(3):
        assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is False


def test_failed_acquire_does_not_deduct_tokens() -> None:
    limiter, _ = make_limiter(rate=0.0, capacity=1.0)
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is False
    # A subsequent lane with independent capacity still has its full budget.
    assert limiter.try_acquire(Priority.HIGH) is True


def test_cost_must_be_positive() -> None:
    limiter, _ = make_limiter()
    with pytest.raises(ValueError):
        limiter.try_acquire(Priority.LOW, cost=0)
    with pytest.raises(ValueError):
        limiter.try_acquire(Priority.LOW, cost=-1)


def test_unknown_priority_raises_keyerror() -> None:
    clock = FakeClock()
    config = RateLimiterConfig(lanes={Priority.HIGH: LaneConfig(rate=1.0, capacity=5.0)})
    limiter = PriorityRateLimiter(config, time_source=clock)
    with pytest.raises(KeyError):
        limiter.try_acquire(Priority.LOW)


def test_fractional_cost() -> None:
    limiter, _ = make_limiter(rate=0.0, capacity=1.0)
    assert limiter.try_acquire(Priority.LOW, cost=0.5) is True
    assert limiter.try_acquire(Priority.LOW, cost=0.5) is True
    assert limiter.try_acquire(Priority.LOW, cost=0.5) is False


def test_nan_cost_raises_value_error() -> None:
    limiter, _ = make_limiter(rate=0.0, capacity=1.0)
    with pytest.raises(ValueError):
        limiter.try_acquire(Priority.LOW, cost=float("nan"))


def test_nan_cost_does_not_corrupt_bucket_state() -> None:
    limiter, _ = make_limiter(rate=0.0, capacity=1.0)
    with pytest.raises(ValueError):
        limiter.try_acquire(Priority.LOW, cost=float("nan"))
    # A NaN cost must be rejected before any bucket state is touched: the
    # lane still behaves like a fresh, full, ordinary capacity=1 bucket.
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is False


# --- refill behavior ---


def test_refill_replenishes_over_time() -> None:
    limiter, clock = make_limiter(rate=1.0, capacity=2.0)
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is False

    clock.advance(1.0)
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is False


def test_refill_clamps_at_capacity_after_long_idle() -> None:
    limiter, clock = make_limiter(rate=1.0, capacity=2.0)
    limiter.try_acquire(Priority.LOW)
    limiter.try_acquire(Priority.LOW)

    clock.advance(1000.0)
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is False


def test_zero_rate_lane_never_refills() -> None:
    limiter, clock = make_limiter(rate=0.0, capacity=1.0)
    assert limiter.try_acquire(Priority.LOW) is True
    clock.advance(1_000_000.0)
    assert limiter.try_acquire(Priority.LOW) is False


def test_zero_capacity_lane_always_rejects() -> None:
    limiter, clock = make_limiter(rate=5.0, capacity=0.0)
    clock.advance(10.0)
    assert limiter.try_acquire(Priority.LOW) is False


def test_non_monotonic_clock_does_not_grant_negative_refill() -> None:
    limiter, clock = make_limiter(rate=1.0, capacity=1.0)
    assert limiter.try_acquire(Priority.LOW) is True  # tokens 1->0 at t=0
    assert limiter.try_acquire(Priority.LOW) is False  # still t=0, no refill

    clock.advance(-100.0)  # backward jump: must be fully ignored (t=-100)
    assert limiter.try_acquire(Priority.LOW) is False

    # Moving forward while still behind the last real reading (t=0) must not
    # grant any tokens -- the baseline is anchored at t=0, not at t=-100, so
    # this is NOT "1s of elapsed time" from the limiter's point of view.
    clock.advance(99.0)  # now t=-1
    assert limiter.try_acquire(Priority.LOW) is False

    clock.advance(1.0)  # now back to exactly t=0: no time has genuinely passed
    assert limiter.try_acquire(Priority.LOW) is False

    clock.advance(1.0)  # now t=1: genuinely 1s past the last real reading
    assert limiter.try_acquire(Priority.LOW) is True


def test_refill_clamps_and_ignores_non_forward_time() -> None:
    cases = [
        # (rate, capacity, tokens, last_refill, now) -> (expected_tokens, expected_last_refill)
        (1.0, 5.0, 2.0, 0.0, 1.0, 3.0, 1.0),  # ordinary forward refill
        (1.0, 5.0, 4.5, 0.0, 10.0, 5.0, 10.0),  # refill clamps at capacity
        (1.0, 5.0, 2.0, 10.0, 5.0, 2.0, 10.0),  # backward jump: fully ignored
        (1.0, 5.0, 2.0, 5.0, 5.0, 2.0, 5.0),  # zero elapsed: fully ignored
        (0.0, 5.0, 2.0, 0.0, 100.0, 2.0, 100.0),  # zero rate: no growth, baseline still advances
    ]
    for rate, capacity, tokens, last_refill, now, expected_tokens, expected_last_refill in cases:
        bucket = _Bucket(rate=rate, capacity=capacity, tokens=tokens, last_refill=last_refill)
        PriorityRateLimiter._refill(bucket, now)
        assert bucket.tokens == pytest.approx(expected_tokens)
        assert bucket.last_refill == pytest.approx(expected_last_refill)


# --- global cap interaction ---


def test_global_cap_binds_across_lanes() -> None:
    limiter, _ = make_limiter(
        rate=0.0, capacity=10.0, global_rate=0.0, global_capacity=2.0
    )
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.HIGH) is True
    # Global bucket exhausted even though both lanes still have headroom.
    assert limiter.try_acquire(Priority.MEDIUM) is False
    assert limiter.try_acquire(Priority.LOW) is False


def test_lane_cap_binds_even_with_generous_global() -> None:
    limiter, _ = make_limiter(
        rate=0.0, capacity=1.0, global_rate=0.0, global_capacity=100.0
    )
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is False
    # Other lanes are unaffected.
    assert limiter.try_acquire(Priority.HIGH) is True


def test_lanes_independent_without_global_cap() -> None:
    limiter, _ = make_limiter(rate=0.0, capacity=1.0)
    assert limiter.try_acquire(Priority.LOW) is True
    assert limiter.try_acquire(Priority.LOW) is False
    assert limiter.try_acquire(Priority.MEDIUM) is True
    assert limiter.try_acquire(Priority.HIGH) is True


def test_failed_global_check_does_not_deduct_lane_tokens() -> None:
    limiter, clock = make_limiter(
        rate=0.0, capacity=3.0, global_rate=1.0, global_capacity=1.0
    )
    assert limiter.try_acquire(Priority.LOW) is True  # lane 3->2, global 1->0
    assert limiter.try_acquire(Priority.HIGH) is False  # global exhausted, blocks HIGH

    # If the failed HIGH attempt had wrongly deducted from HIGH's lane, it
    # would run out before 3 successes. Refill the (otherwise-limiting)
    # global bucket between each attempt so only HIGH's lane capacity gates.
    for _ in range(3):
        clock.advance(1.0)
        assert limiter.try_acquire(Priority.HIGH) is True
    clock.advance(1.0)
    assert limiter.try_acquire(Priority.HIGH) is False  # HIGH lane now exhausted


# --- lock injection ---


class _SpyLock:
    """Wraps a real threading.Lock and records enter/exit calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.enter_count = 0
        self.exit_count = 0

    def __enter__(self) -> None:
        self.enter_count += 1
        return self._lock.__enter__()

    def __exit__(self, *exc_info: object) -> None:
        self.exit_count += 1
        self._lock.__exit__(*exc_info)


def test_injected_lock_is_actually_used() -> None:
    clock = FakeClock()
    spy = _SpyLock()
    config = RateLimiterConfig(lanes={Priority.LOW: LaneConfig(rate=1.0, capacity=1.0)})
    limiter = PriorityRateLimiter(config, time_source=clock, lock=spy)

    assert spy.enter_count == 0
    limiter.try_acquire(Priority.LOW)
    assert spy.enter_count == 1
    assert spy.exit_count == 1

    limiter.try_acquire(Priority.LOW)
    assert spy.enter_count == 2
    assert spy.exit_count == 2


# --- thread safety ---


def test_concurrent_acquires_never_exceed_capacity() -> None:
    capacity = 100
    limiter, _ = make_limiter(rate=0.0, capacity=float(capacity))

    successes = []
    lock = threading.Lock()

    def worker() -> None:
        result = limiter.try_acquire(Priority.LOW)
        if result:
            with lock:
                successes.append(result)

    threads = [threading.Thread(target=worker) for _ in range(1000)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == capacity


def test_concurrent_acquires_respect_shared_global_cap() -> None:
    limiter, _ = make_limiter(
        rate=0.0, capacity=1000.0, global_rate=0.0, global_capacity=50.0
    )

    successes = []
    lock = threading.Lock()

    def worker(priority: Priority) -> None:
        result = limiter.try_acquire(priority)
        if result:
            with lock:
                successes.append(result)

    priorities = [Priority.LOW, Priority.MEDIUM, Priority.HIGH]
    threads = [
        threading.Thread(target=worker, args=(priorities[i % 3],)) for i in range(500)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == 50
