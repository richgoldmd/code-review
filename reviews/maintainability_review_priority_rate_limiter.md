# Maintainability Review

## Structural Issues (refactor recommended)

- **Issue**: Repeated `if self._global is not None:` branching (three separate occurrences) in `try_acquire` for refill, check, and deduct.
  **Location**: `src/code_review/priority_rate_limiter.py` `PriorityRateLimiter.try_acquire:106-121`
  **Impact**: The lane bucket and the optional global bucket are logically "a set of buckets that must all clear before admission," but the code treats them as two hand-special-cased slots. Any future extension that adds another shared cap (e.g. a per-tenant bucket, a second-tier global cap) requires touching three separate `if` sites and risks the refill/check/deduct steps drifting out of sync (e.g. someone adds a check but forgets the matching deduct). It also makes the "all-or-nothing" invariant harder to see at a glance — a reader has to manually verify the three `if self._global is not None` blocks stay symmetric.
  **Suggestion**: Collect the participating buckets into a list once per call (`buckets = (lane, self._global) if self._global is not None else (lane,)`) and refill/check/deduct via a loop or two comprehensions. This makes the "every bucket in the set must have `>= cost`" invariant explicit and scales to N buckets without new branches.

- **Issue**: `_Bucket` re-declares `rate` and `capacity`, which are also stored (immutably) in `LaneConfig`/`RateLimiterConfig`.
  **Location**: `src/code_review/priority_rate_limiter.py:47-52` vs. `LaneConfig`/`RateLimiterConfig:16-44`
  **Impact**: Two sources of truth for the same values. Not a bug today (config is copied once at construction and never re-read), but a future "dynamic reconfiguration" feature (explicitly out of scope now, but a plausible V2 ask) would have to decide which copy is authoritative and keep them in sync.
  **Suggestion**: If reconfiguration is ever added, consider `_Bucket` holding only the mutable state (`tokens`, `last_refill`) and taking the immutable `rate`/`capacity` by reference from the config object, or clearly document `_Bucket` as an intentional runtime snapshot.

## Testability Gaps

- **Gap**: The `lock` constructor parameter (spec requirement #5, "injectable ... for integration with existing locking schemes") is never exercised by any test — every test either uses the default lock or the default `FakeClock`/no-lock path.
  **Location**: `tests/test_priority_rate_limiter.py` (no test passes a custom `lock=`)
  **Suggestion**: Add a test that constructs `PriorityRateLimiter` with a caller-supplied `threading.Lock` (or a spy/wrapper lock) and asserts it is actually acquired/released during `try_acquire` (e.g. via a lock subclass that records `acquire`/`release` calls). Without this, a future refactor could silently stop using the injected lock and no test would catch it.

- **Gap**: `RateLimiterConfig.__post_init__` validates `global_capacity < 0` (`priority_rate_limiter.py:43-44`), but only the negative-`global_rate` branch has a corresponding test (`test_rejects_negative_global_rate`). There is no `test_rejects_negative_global_capacity`.
  **Location**: `tests/test_priority_rate_limiter.py` (missing test), code at `priority_rate_limiter.py:43-44`
  **Suggestion**: Add the mirror test so both validation branches have direct coverage rather than relying on the other branch's shape being symmetric.

- **Gap**: `_refill` is a pure(-ish), independently reasoned staticmethod but is only ever exercised indirectly through `try_acquire`. A table-driven test directly calling `PriorityRateLimiter._refill` with varied `(rate, capacity, tokens, elapsed)` inputs would pin down the refill/clamp/non-monotonic-clock math in one place instead of inferring it from acquire/reject sequences spread across several higher-level tests.
  **Location**: `src/code_review/priority_rate_limiter.py:123-128`
  **Suggestion**: Optional, but would tighten coverage of the core arithmetic and serve as living documentation of the refill formula.

## Readability / Onboarding Friction

- **Issue**: `try_acquire`'s docstring documents the return value but not the exceptions it raises (`ValueError` for `cost <= 0`, `KeyError` for an unknown `priority`), even though both are load-bearing parts of the contract (spec "Edge Cases to Handle").
  **Location**: `src/code_review/priority_rate_limiter.py:94-100`
  **Suggestion**: Add a `Raises:` section to the docstring so the exception contract is discoverable without reading the implementation.

- **Issue**: `LaneConfig` and `RateLimiterConfig` have no docstrings/field comments explaining units (`rate` is tokens/sec, `capacity` is tokens, both are per-lane vs. aggregate). This is documented in the spec (`specs/function_spec_priority_rate_limiter.md`) but not in the code itself.
  **Location**: `src/code_review/priority_rate_limiter.py:16-44`
  **Suggestion**: A one-line docstring or inline comment per field would let a future maintainer understand the dataclasses without cross-referencing the spec doc, which tends to drift out of sync with code over time.

- **Issue**: The non-monotonic-clock behavior — `_refill` still advances `bucket.last_refill = now` even when `elapsed <= 0`, so a backward clock jump is "absorbed" and time resumes counting from the jumped-to value rather than the last real reading — is a subtle, easy-to-regress invariant. It's only discoverable by reading `_refill` closely and cross-referencing `test_non_monotonic_clock_does_not_grant_negative_refill`.
  **Location**: `src/code_review/priority_rate_limiter.py:123-128`
  **Suggestion**: Add a short comment at `bucket.last_refill = now` explaining *why* it's unconditional (e.g. "always advance last_refill, even on a backward/zero jump, so a subsequent forward tick is measured from the last observed reading rather than re-granting the elapsed gap").

## Positive Patterns (keep these)

- Clean dependency injection of both `time_source` and `lock`, enabling fully deterministic tests via `FakeClock` with no `sleep`-based flakiness.
- Single critical section per `try_acquire` call correctly implements the spec's "no partially-visible deduction" requirement, and the coarse-grained lock is a reasonable, easy-to-reason-about choice given the O(1) work inside it.
- Config validation is centralized in `__post_init__` on frozen dataclasses, so invalid configurations fail fast at construction rather than surfacing later as confusing runtime behavior.
- `Priority` lanes are fully data-driven via `config.lanes: dict[Priority, LaneConfig]` — adding a new priority level requires no changes to `PriorityRateLimiter` logic, only extending the enum and supplying a `LaneConfig`. Good Open/Closed behavior for the one axis the spec cares about.
- `_refill` factored out as a small, single-purpose `staticmethod` rather than inlined twice (once for lane, once for global) — keeps the refill formula in one place.
- No background thread/timer, no global mutable state outside the instance, no cleanup/lifecycle burden — matches the "lazy refill" design goal and keeps the class simple to own.
- Test suite is well-organized by section (construction validation / basic acquire / refill / global cap / thread safety) with clear, intention-revealing test names and comments explaining *why* each concurrency test's assertion holds.
