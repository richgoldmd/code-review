# Function Specification: PriorityRateLimiter

## Signature
```python
class Priority(IntEnum):
    LOW = 0
    MEDIUM = 1
    HIGH = 2

class PriorityRateLimiter:
    def __init__(
        self,
        config: RateLimiterConfig,
        time_source: Callable[[], float] = time.time,
        lock: threading.Lock | None = None,
    ) -> None:
        ...

    def try_acquire(self, priority: Priority, cost: float = 1.0) -> bool:
        ...
```

## Types
```python
@dataclass(frozen=True)
class LaneConfig:
    rate: float       # tokens added per second
    capacity: float   # max burst size (tokens) for this lane

@dataclass(frozen=True)
class RateLimiterConfig:
    lanes: dict[Priority, LaneConfig]
    global_rate: float | None = None      # None = no aggregate cap across lanes
    global_capacity: float | None = None  # required if global_rate is set
```

## Design

Each `Priority` lane owns an independent **token bucket** (`rate` tokens/sec,
max `capacity` tokens), refilled lazily on access (no background thread/timer).
An optional **global bucket** (shared across all lanes) additionally caps
aggregate throughput system-wide — this is what makes "priority lanes"
meaningful: lanes can be configured with different allotments (e.g. `HIGH`
gets a bigger rate/burst than `LOW`), while the global bucket bounds total
load regardless of the mix of lanes in use.

`try_acquire(priority, cost)`:
1. Refill the target lane's bucket based on elapsed time since its last
   refill, clamped to its `capacity`.
2. If a global bucket is configured, refill it the same way.
3. If the lane bucket has `>= cost` tokens **and** (no global bucket, or the
   global bucket has `>= cost` tokens): deduct `cost` from both, return `True`.
4. Otherwise: deduct nothing, return `False`.

Steps 1–4 execute under a single critical section per call — no partial
deduction is ever visible (a caller never sees the lane charged while the
global check fails, or vice versa).

## Requirements
1. Every bucket (each lane, and the global bucket if configured) starts at
   `tokens == capacity` (full) at construction, allowing an immediate burst
   up to capacity before any refill is needed.
2. `try_acquire` atomically checks-and-deducts `cost` from the lane bucket
   and (if configured) the global bucket; on failure, deducts nothing from
   either.
3. Lane buckets refill continuously at their configured `rate`, capped at
   `capacity`; refill is computed lazily from elapsed time on each call, not
   via a background thread.
4. The optional global bucket refills and gates the same way, shared across
   all lanes.
5. Thread-safe: many threads may call `try_acquire` concurrently across any
   mix of lanes; no lost updates, no over-admission past a bucket's capacity.
6. `time_source` and `lock` are injectable (default `time.time`,
   `threading.Lock`) for deterministic tests and integration with existing
   locking schemes.
7. O(1) time and space per call, independent of lane count or call history.
8. `cost` may be fractional, for variable-weight requests.
9. `cost` and all `LaneConfig`/`RateLimiterConfig` numeric fields are
   validated NaN-safely (e.g. `not (x > 0)`, not `x <= 0`), since NaN
   satisfies neither a `<=` nor a `<` comparison against 0 and would
   otherwise bypass validation and corrupt bucket state.
10. A non-monotonic (backward or stalled) clock reading must be fully
    inert: it must not subtract tokens, and it must not shift a bucket's
    refill baseline (`last_refill`) either — only advance `last_refill`
    alongside an actually-applied refill. Otherwise a later forward-moving
    reading would compute elapsed time against an artificially lowered
    baseline and over-credit tokens beyond what real elapsed time earned.

## Edge Cases to Handle
- `cost <= 0`, or `cost` is `NaN` → raise `ValueError`.
- `priority` not present in `config.lanes` → raise `KeyError`.
- `rate == 0` lane (never refills beyond current tokens) — must not error.
- `capacity == 0` lane (always rejects, or admits only cost-0... n/a since
  cost must be > 0) — must not error, always returns `False`.
- `global_capacity` smaller than the sum of lane capacities — global bucket
  is the binding constraint; must resolve correctly.
- Clock non-monotonic or not advancing (`elapsed <= 0`) — treat as zero
  refill, never subtract tokens.
- Large elapsed gap since last call (long idle period) — refill clamps to
  `capacity`, no overflow.
- Concurrent `try_acquire` calls across threads/lanes — never allow combined
  successes to exceed a bucket's capacity between refills.
- `config.lanes` empty at construction → raise `ValueError`.
- Any `LaneConfig.rate < 0` or `LaneConfig.capacity < 0` → raise `ValueError`
  at construction.
- `global_rate` set without `global_capacity` (or vice versa) → raise
  `ValueError` at construction.

## Out of Scope
- Blocking/wait-for-tokens variant (only non-blocking `try_acquire`).
- Distributed/multi-process rate limiting.
- Metrics, logging, or observability hooks.
- Dynamic reconfiguration of rates/capacities after construction.
- CLI or network-facing entrypoint.
- Cross-lane borrowing or preemption (lanes are independent aside from the
  shared global cap).
