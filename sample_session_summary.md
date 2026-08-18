# Session: PriorityRateLimiter — Spec, Implementation, Multi-Lens Review

**Project**: `code-review` (demo project for agentic multi-lens code review)

**Date**: 2026-08-18

**Model**: Claude Sonnet-5
---

## 1. Request

> generate an efficient python function that enforces rate limits with thread safety and priority lanes

Per this project's `CLAUDE.md` workflow, work proceeds as: **spec → human approval → implementation + tests → multi-lens review → synthesis → fix pass**, rather than jumping straight to code.

---

## 2. Function Specification

Drafted `specs/function_spec_priority_rate_limiter.md` proposing a `PriorityRateLimiter` class:

- Three `Priority` lanes (`LOW`, `MEDIUM`, `HIGH`), each an independent **token bucket** (`rate` tokens/sec, `capacity` burst size).
- An **optional shared global bucket** that additionally caps aggregate throughput across all lanes combined — this is what gives "priority lanes" real meaning: lanes can be configured with different allotments while the global bucket bounds total system load regardless of the lane mix.
- Non-blocking `try_acquire(priority, cost) -> bool`, lazy refill (no background thread), single `threading.Lock` for atomicity, injectable `time_source` and `lock`.

**Design options presented to the user:**
1. Approve as-is (per-lane + optional global token buckets)
2. Drop the global cap (purely independent lanes)
3. Add cross-lane borrowing (higher priority borrows unused lower-priority capacity)
4. Edit something else

**User chose: Approve as-is.**

---

## 3. Implementation

Created:
- `src/code_review/priority_rate_limiter.py` — `Priority`, `LaneConfig`, `RateLimiterConfig`, `PriorityRateLimiter`
- `tests/test_priority_rate_limiter.py` — unit tests using a `FakeClock` for deterministic time control
- Added `pytest` as a dev dependency via `uv add --dev pytest`

Initial test run: 21/23 passed, 2 failures — both traced to **flawed test expectations**, not implementation bugs, and corrected:
- A non-monotonic-clock test asserted the wrong post-jump token count.
- A failed-global-check test used a global bucket with `rate=0`, making the assertion structurally unsatisfiable.

Result: **23/23 tests passing.**

---

## 4. Multi-Lens Code Review

Per `CLAUDE.md`'s `Agent Roles`, two reviewer subagents were spawned in parallel, each reading its role prompt and reviewing the spec + implementation + tests:

| Reviewer | Prompt | Output |
|---|---|---|
| Correctness | `prompts/correctness_reviewer.md` | `reviews/correctness_review_priority_rate_limiter.md` |
| Maintainability | `prompts/maintainability_reviewer.md` | `reviews/maintainability_review_priority_rate_limiter.md` |

### Correctness review — 2 Critical, 1 Medium, 4 Minor, 9 Verified Correct

**Critical #1 — NaN `cost` disables rate limiting.**
`cost <= 0` and `tokens < cost` are both `False` for `float('nan')` (IEEE 754), so validation is skipped and the check-then-admit logic unconditionally admits the request on an empty bucket, then sets `tokens = NaN`. Every subsequent call on that bucket (and the shared global bucket, if configured) then also passes unconditionally, until a refill silently snaps `tokens` back to full capacity via `min(capacity, NaN)`. Verified empirically.

**Critical #2 — Non-monotonic clock causes token over-crediting.**
`_refill` unconditionally wrote `bucket.last_refill = now`, even when `elapsed <= 0` (backward clock jump). This ratchets the refill baseline backward, so the *next* forward-moving reading computes `elapsed` against an artificially low baseline and over-credits tokens (reviewer demonstrated a 6x over-credit from a small jitter pair). Realistic in production since the default `time_source=time.time()` is not guaranteed monotonic.

**Medium** — the same NaN blind spot (`x < 0`) existed in `LaneConfig`/`RateLimiterConfig.__post_init__` validation.

**Minor/Questions** — spec silent on buckets starting full; float rounding drift over long uptimes (not a real concern); `ValueError` vs `KeyError` precedence when both apply; `threading.Lock | None` annotation fragility under eager evaluation.

**Verified correct**: atomicity of the refill→check→deduct critical section, concurrency/capacity integrity (1000 and 500-thread stress tests), zero-rate/zero-capacity lane behavior, large-idle-gap clamping, global-vs-lane binding-constraint behavior in both directions, non-NaN construction validation, O(1) per call, default-argument safety, config-copy aliasing safety.

### Maintainability review — 2 Structural, 3 Testability, 3 Readability, 7 Positive Patterns

**Structural:**
1. `try_acquire` repeated `if self._global is not None:` three times (refill/check/deduct) — should collapse into a bucket-list loop so the all-or-nothing invariant is explicit.
2. `_Bucket` duplicated `rate`/`capacity` already held in the frozen config dataclasses — latent dual-source-of-truth risk only if dynamic reconfiguration is ever added (no action needed now).

**Testability gaps:** the injectable `lock` was never exercised by a test; no dedicated test for negative `global_capacity`; `_refill`'s arithmetic was only tested indirectly through higher-level acquire sequences.

**Readability:** `try_acquire` docstring omitted its `ValueError`/`KeyError` contract; `LaneConfig`/`RateLimiterConfig` fields lacked in-code unit docs; the "advance `last_refill` unconditionally" invariant needed an inline comment explaining why.

**Positive patterns kept**: clean time/lock DI, correct single-critical-section atomicity, fail-fast `__post_init__` validation, fully data-driven priority lanes (good Open/Closed extensibility), `_refill` factored as one shared routine, no background threads/global state, well-organized test suite.

---

## 5. Synthesis

Written to `reviews/synthesis_priority_rate_limiter.md`, merging both reviews into a priority-ordered plan:

- **P0 (fix before merge)**: NaN-safe `cost` validation; NaN-safe config validation; fix `_refill` to only advance `last_refill` on an applied refill.
- **P1 (worth doing now)**: collapse the repeated global-bucket branching into a bucket-list loop.
- **P2 (backlog)**: `_Bucket`/config duplication (no action needed), missing lock-injection test, missing negative-`global_capacity` test, indirect `_refill` coverage, docstring/unit-doc gaps, spec silence on buckets starting full.

No conflicts between reviewers — both flagged the same non-monotonic-clock code path from different lenses (exploitable bug vs. under-documented invariant); fixing the bug also satisfies the documentation ask once corrected.

**Presented to user for scope decision:**
1. P0 + P1 now (recommended)
2. P0 only
3. Everything (P0 + P1 + P2)
4. Review synthesis first

**User chose: Everything.**

---

## 6. Fix Pass

Applied to `src/code_review/priority_rate_limiter.py`:
- NaN-safe validation everywhere (`not (x > 0)` / `not (x >= 0)` instead of `<=`/`<` comparisons), with an inline comment explaining the IEEE 754 rationale.
- `_refill` now only advances `last_refill` inside the `if elapsed > 0:` branch, so a backward/stalled clock reading is fully inert — no token change and no baseline shift.
- Collapsed the three repeated `if self._global is not None:` branches in `try_acquire` into a `buckets = (lane,) if self._global is None else (lane, self._global)` tuple, iterated for refill/check/deduct.
- Added a `Raises:` section to `try_acquire`'s docstring and unit-documentation to `LaneConfig`/`RateLimiterConfig` fields.

Applied to `tests/test_priority_rate_limiter.py`:
- Corrected the non-monotonic-clock test to actually exercise the fixed behavior (multiple backward/forward jitters, asserting no over-credit until genuine forward elapsed time from the last real reading).
- Added: NaN-cost rejection + no-corruption test, NaN config rejection tests (lane rate/capacity, global rate/capacity), negative-`global_capacity` test, a table-driven direct test of `_refill`, and a lock-injection test using a spy wrapper that records `__enter__`/`__exit__` calls.

Applied to `specs/function_spec_priority_rate_limiter.md`:
- Added requirements stating buckets start full at construction, NaN-safe validation, and the non-monotonic-clock baseline-anchoring invariant.
- Updated the edge-case list to mention NaN cost explicitly.

**Final result: 32/32 tests passing** (9 new tests added during the fix pass).

---

## 7. Final Deliverables

| File | Purpose |
|---|---|
| `specs/function_spec_priority_rate_limiter.md` | Approved function specification |
| `src/code_review/priority_rate_limiter.py` | Implementation |
| `tests/test_priority_rate_limiter.py` | Unit tests (32 passing) |
| `reviews/correctness_review_priority_rate_limiter.md` | Correctness lens findings |
| `reviews/maintainability_review_priority_rate_limiter.md` | Maintainability lens findings |
| `reviews/synthesis_priority_rate_limiter.md` | Merged, prioritized synthesis |

Nothing was committed to git during this session.
