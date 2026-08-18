# Review Synthesis: priority_rate_limiter

Sources: `reviews/correctness_review_priority_rate_limiter.md`,
`reviews/maintainability_review_priority_rate_limiter.md`.

## P0 — Fix before merge (correctness bugs, both empirically verified)

1. **NaN `cost` disables rate limiting on the targeted bucket (and the shared
   global bucket, if configured), permanently until the next refill silently
   resets it to full capacity.**
   Root cause: `cost <= 0` and the later `tokens < cost` checks are all
   `False` for `float('nan')` under IEEE 754, so the guard is skipped, the
   call is admitted on an empty bucket, and `tokens -= cost` sets
   `tokens = NaN`. Every subsequent call on that bucket then also passes
   (`NaN < cost` is always `False`) until a refill with `elapsed > 0`
   re-clamps `tokens` to `capacity` via `min(capacity, NaN)`.
   **Fix**: validate with `if not (cost > 0): raise ValueError(...)` (NaN-safe
   by construction) in `try_acquire`.

2. **The same NaN blind spot exists in construction-time validation**
   (`LaneConfig.rate/capacity`, `RateLimiterConfig.global_rate/capacity` all
   use `x < 0`, which is `False` for NaN) — a config-time variant of #1 with
   the identical corruption mechanism.
   **Fix**: same NaN-safe pattern, e.g. `if not (self.rate >= 0): raise
   ValueError(...)`, applied to all four validated fields.

3. **A single backward clock reading permanently lowers a bucket's refill
   baseline, causing the next forward-moving reading to over-credit tokens**
   relative to real elapsed time (reviewer demonstrated a 6x over-credit from
   a 0.5s backward/forward jitter pair). Root cause: `_refill` writes
   `bucket.last_refill = now` unconditionally, even when `elapsed <= 0` — the
   `if elapsed > 0` guard protects `tokens` but not `last_refill`. Since the
   spec's default `time_source` is `time.time()`, which Python does not
   guarantee to be monotonic, this is a realistic production scenario, not
   just an adversarial one.
   **Fix**: only advance `last_refill` when a positive refill is applied
   (move the assignment inside `if elapsed > 0:`), so a backward/zero reading
   is fully ignored — no token change *and* no baseline change.

   Note: this also means `tests/test_priority_rate_limiter.py::test_non_monotonic_clock_does_not_grant_negative_refill`
   needs to be corrected — it currently asserts the *buggy* post-jump
   behavior (a fresh 1s forward step from the jumped-to baseline grants a
   token) rather than the fixed behavior (baseline stays anchored at the last
   real forward-moving reading).

## P1 — Structural, worth doing now while the file is small

4. **Collapse the three repeated `if self._global is not None:` branches in
   `try_acquire`** (refill / check / deduct) into iterating a `buckets =
   (lane,) if self._global is None else (lane, self._global)` tuple. Makes
   the "every participating bucket must clear before admission" invariant
   explicit in one place instead of three call sites that must be kept in
   sync by hand, and scales to a future third shared bucket type without new
   branches.

## P2 — Backlog / defer unless scope expands

- `_Bucket` duplicates `rate`/`capacity` already in `LaneConfig` — harmless
  today (config is copied once, never re-read), only matters if dynamic
  reconfiguration is ever added. No action now.
- Testability gaps: no test exercises the injected `lock` parameter is
  actually used; no dedicated test for negative `global_capacity` (only
  `global_rate` is covered); `_refill` arithmetic is only tested indirectly.
  Worth adding alongside the P0 fixes since new NaN/clock tests are being
  written anyway.
- Docstring gaps: `try_acquire` doesn't document its `ValueError`/`KeyError`
  contract; `LaneConfig`/`RateLimiterConfig` fields lack inline unit
  docs (tokens/sec vs tokens); the non-monotonic-clock `last_refill` behavior
  needs an inline comment explaining *why* once P0 #3 is fixed.
- Spec gap (minor): the spec doesn't explicitly state buckets start full at
  construction — true of the implementation and tests, just not written down
  as a requirement.
- Question (no action needed): `ValueError` (bad cost) always takes
  precedence over `KeyError` (unknown priority) when both apply — reasonable
  default, not spec'd either way.
- Note (no action needed): `lock: threading.Lock | None = None` relies on
  `from __future__ import annotations`; fine as written, flagged only as a
  fragility note for future eager-annotation tooling.

## No conflicts between reviewers

Both reviews independently flagged the non-monotonic-clock code path —
correctness as an exploitable over-crediting bug (P0 #3), maintainability as
a "this subtle invariant needs a comment" readability gap. These aren't in
tension: fixing #3 changes *what* the invariant is, and the maintainability
suggestion (explain *why* in a comment) still applies to the corrected logic.

## Recommended scope for this pass

Fix P0 (1–3) and P1 (4) now, since they're small, well-isolated changes to a
~120-line file and P0 are real correctness bugs. Add tests for NaN cost/config
and corrected clock-jitter behavior. Defer P2 items — none block correctness
or the stated spec; revisit if/when this becomes a shared library other
services depend on.
