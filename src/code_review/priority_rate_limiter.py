from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Callable


class Priority(IntEnum):
    LOW = 0
    MEDIUM = 1
    HIGH = 2


@dataclass(frozen=True)
class LaneConfig:
    """A single priority lane's token-bucket allotment.

    rate: tokens added per second.
    capacity: max burst size (tokens) held by this lane.
    """

    rate: float
    capacity: float

    def __post_init__(self) -> None:
        # `not (x >= 0)` (rather than `x < 0`) also rejects NaN, which is
        # neither >= 0 nor < 0 under IEEE 754 and would otherwise silently
        # poison bucket state once tokens start being refilled/compared.
        if not (self.rate >= 0):
            raise ValueError(f"rate must be >= 0, got {self.rate}")
        if not (self.capacity >= 0):
            raise ValueError(f"capacity must be >= 0, got {self.capacity}")


@dataclass(frozen=True)
class RateLimiterConfig:
    """Configuration for a PriorityRateLimiter.

    lanes: per-Priority token-bucket allotment.
    global_rate: tokens added per second to the optional shared bucket that
        gates all lanes combined. Must be set together with
        global_capacity, or left as None for no aggregate cap.
    global_capacity: max burst size (tokens) for the shared global bucket.
    """

    lanes: dict[Priority, LaneConfig]
    global_rate: float | None = None
    global_capacity: float | None = None

    def __post_init__(self) -> None:
        if not self.lanes:
            raise ValueError("lanes must not be empty")
        if (self.global_rate is None) != (self.global_capacity is None):
            raise ValueError(
                "global_rate and global_capacity must both be set or both be None"
            )
        if self.global_rate is not None and not (self.global_rate >= 0):
            raise ValueError(f"global_rate must be >= 0, got {self.global_rate}")
        if self.global_capacity is not None and not (self.global_capacity >= 0):
            raise ValueError(
                f"global_capacity must be >= 0, got {self.global_capacity}"
            )


@dataclass
class _Bucket:
    rate: float
    capacity: float
    tokens: float
    last_refill: float


class PriorityRateLimiter:
    """Thread-safe rate limiter with independent per-priority token buckets
    and an optional shared global bucket capping aggregate throughput.

    Each priority lane refills at its own configured rate, capped at its own
    capacity. If a global rate/capacity is configured, every acquisition must
    also fit within the shared global bucket, bounding total load regardless
    of which lanes are in use.
    """

    def __init__(
        self,
        config: RateLimiterConfig,
        time_source: Callable[[], float] = time.time,
        lock: threading.Lock | None = None,
    ) -> None:
        self._time_source = time_source
        self._lock = lock if lock is not None else threading.Lock()

        now = self._time_source()
        self._lanes: dict[Priority, _Bucket] = {
            priority: _Bucket(
                rate=lane.rate,
                capacity=lane.capacity,
                tokens=lane.capacity,
                last_refill=now,
            )
            for priority, lane in config.lanes.items()
        }

        self._global: _Bucket | None = None
        if config.global_rate is not None and config.global_capacity is not None:
            self._global = _Bucket(
                rate=config.global_rate,
                capacity=config.global_capacity,
                tokens=config.global_capacity,
                last_refill=now,
            )

    def try_acquire(self, priority: Priority, cost: float = 1.0) -> bool:
        """Attempt to admit a request of the given priority and cost.

        Returns True and deducts `cost` tokens from the lane bucket (and the
        shared global bucket, if configured) if every participating bucket
        has sufficient tokens. Returns False and deducts nothing otherwise —
        a failed check on any one bucket leaves all buckets untouched.

        Raises:
            ValueError: if `cost` is not a positive number (`<= 0` or NaN).
            KeyError: if `priority` has no configured lane.
        """
        # `not (cost > 0)` (rather than `cost <= 0`) also rejects NaN, which
        # is neither > 0 nor <= 0 and would otherwise bypass this guard and
        # every downstream `tokens < cost` check, permanently corrupting the
        # bucket's token count to NaN.
        if not (cost > 0):
            raise ValueError(f"cost must be > 0, got {cost}")
        if priority not in self._lanes:
            raise KeyError(priority)

        with self._lock:
            now = self._time_source()
            lane = self._lanes[priority]
            buckets = (lane,) if self._global is None else (lane, self._global)

            for bucket in buckets:
                self._refill(bucket, now)

            if any(bucket.tokens < cost for bucket in buckets):
                return False

            for bucket in buckets:
                bucket.tokens -= cost
            return True

    @staticmethod
    def _refill(bucket: _Bucket, now: float) -> None:
        elapsed = now - bucket.last_refill
        if elapsed > 0:
            # last_refill only advances alongside an applied refill, so a
            # backward or stalled clock reading (elapsed <= 0) is fully
            # ignored: no tokens are added *and* the baseline stays anchored
            # at the last real forward-moving reading. Advancing last_refill
            # unconditionally would let a later forward reading compute
            # elapsed against an artificially-lowered baseline and over-credit
            # tokens beyond what real elapsed time earned.
            bucket.tokens = min(bucket.capacity, bucket.tokens + elapsed * bucket.rate)
            bucket.last_refill = now
