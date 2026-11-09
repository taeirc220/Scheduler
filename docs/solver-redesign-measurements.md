# Solver-decided lesson count/type: final measurements (SPEC §6.2/§6.3)

Measured against the final, integrated two-stage production solver (`scheduler.solver.solve`),
real geocoded data, default settings (`solver_time_limit_seconds=60`), Sun-Thu 07:00-20:00 +
Friday 07:00-14:00 working hours. 2026-11-08.

| | Fixture (25 students) | Real week (32 students) |
|---|---|---|
| Status | FEASIBLE | FEASIBLE |
| Stage 1 tiers completed | 1 / 5 | 5 / 5 |
| Deterministic time used | 36.06s | 63.05s |
| `possibly_nonreproducible` | False | False |
| `validate()` errors | 0 | 0 |
| `validate()` warnings | 9 (`H2_CHAIN_LEG_OVER_TARGET`) | 5 (`H2_CHAIN_LEG_OVER_TARGET`) |
| Students, 0 lessons | 3 | 3 |
| Students, 1 lesson | 11 | 24 |
| Students, 2 lessons | 4 | 5 |
| Students, 3 lessons | 6 | 0 |
| Students, 4 lessons | 1 | 0 |
| STANDARD / DOUBLE | 35 / 6 | 26 / 8 |
| Total lessons | 41 | 34 |
| Total value (billing units, STANDARD=1.5/DOUBLE=2) | 64.5 | 55.0 |
| Total teaching minutes | 2580 | 2200 |
| Utilisation (teaching / working minutes) | 59.7% | 50.9% |

Zero `validate()` errors on both datasets confirms the two-stage design produces hard-rule-clean
schedules; the warnings are all `H2_CHAIN_LEG_OVER_TARGET` (soft, legal -- a chain leg over the
7-minute target but under the 10-minute hard cap), expected since the objective only minimises
*total* overage, not every individual leg.

## Viability: how close to the ceiling

Stage 1's fairness tier could not be *proven* optimal within its 60%-of-budget share on either
dataset (status `FEASIBLE`, not `OPTIMAL`, on the tier that matters most) -- the search finds a
good feasible point quickly but can't close the gap, a symptom of the heavy symmetry that zero-
or near-zero-cost tie structures create for CP-SAT, not a model defect (confirmed by porting the
identical model with index- vs. string-named variables and reproducing the exact same result
across independent, differently-hash-seeded processes -- see `backend/scheduler/solver.py`'s
`_build_stage1_model` comment and `tests/test_solver.py`'s
`test_deterministic_across_processes_with_different_hash_seeds`).

To gauge how far that leaves the real result from the true best case, travel time was forced to
0 (days become fully independent, since H3 is per-day only) and solved two ways: as one combined
model, and decomposed per day to proven `OPTIMAL` where the budget allowed. Most days still
didn't reach proven `OPTIMAL` in 120s/day (same symmetry issue, now visible even for a single
day), but both approaches independently converged on the same feasible count -- 46 (fixture) and
36 (real week) -- which is reasonable (not airtight) evidence that number is close to the true
ceiling. Against that ceiling, the real (travel-constrained) stage 1 result reached:

- Fixture: 42 / 46 lessons = **91%**
- Real week: 35 / 36 lessons = **97%**

(These stage-1-only counts are from the prototype spike that produced this ceiling comparison,
run with synthetic working hours slightly different from the measurement table above, which is
the final integrated result -- the two aren't meant to match lesson-for-lesson, only to establish
the ceiling's general order of magnitude.)

## Hour-band congestion (real week)

One instructor, no travel, lessons/week a band could physically hold (`band_overlap_minutes //
60` per day, summed) vs. how many (student, day) window-overlaps are offered in that band:

| Band | Capacity (lessons/week) | Demand (window-overlaps) |
|---|---|---|
| 07:00-12:00 | 30 | 15 |
| 12:00-15:00 | 17 | 30 |
| 15:00-20:00 | 25 | **58** |

The real week's demand clusters heavily in the 15:00-20:00 band (more than double its capacity)
while the morning is underused. This means at least part of the thin 2nd-lesson coverage on the
real week is genuine availability-side congestion, not purely the fairness tier failing to prove
optimal -- both factors are real and neither alone explains the gap.

## Fragility found in production testing (2026-11-09)

Testing the Solve/Review screens against the real week surfaced a much more severe version of
the viability risk above: overriding one flagged home (adding exactly one more candidate-
complete student, 32 vs. 31, otherwise identical data and settings) collapsed stage 1's result
from 34 lessons to **10**, with the fairness tier reporting `tiers_completed=5/5` but
`all_optimal=False, worst_gap=2.61` (a 261% gap) -- i.e. it finished within budget, confidently,
on a feasible point far below what's achievable (34+ lessons are known reachable with the
near-identical 31-student candidate set, so the 32-student optimum can only be >= that, by
construction: an extra candidate can never make the optimum worse). Adding a plausible
lunch-gap blocked range on top of the override gave a third, different result (30 lessons).
All three outcomes are individually deterministic (reproduced 3x each) but wildly different
from each other for near-identical inputs -- confirming the documented search-symmetry risk is
not just a "slightly below ceiling" issue but can swing the result by 70%+ from a one-student
input change. This was found while chasing an unrelated `RuntimeError` crash report (see below);
no single reproduction of that exact crash was achieved, but this fragility is the most likely
underlying cause of why a stage 2 model built on top of an unusually bad stage-1 result could
behave unexpectedly. **Open**: whether the combined-fairness-tier encoding needs a further
rework (e.g. explicit symmetry-breaking constraints, or a different formulation entirely) to be
production-ready, or whether this is tolerable given the two safety nets added below.

## Hardening added in response (2026-11-09)

Two defensive fixes, independent of pinning the exact root cause of the crash report:

1. **Stage 2 now fails safe.** "Never upgrade anything" is always a feasible point for stage 2
   (it's exactly stage 1's own schedule) -- if stage 2's own search nonetheless finds nothing
   (an OR-Tools quirk, not a genuinely infeasible model, as far as could be determined), `solve()`
   now returns stage 1's schedule unmodified (flagging `possibly_nonreproducible=True`) instead
   of raising and losing the whole run. Regression test:
   `test_stage2_failure_falls_back_to_stage1_schedule_instead_of_raising`.
2. **No raw exception ever reaches the UI.** `main.py`'s solve job now reports any non-`GeoError`
   failure as the generic category `SOLVE_FAILED` (translated to a clear Hebrew message by
   `solveErrorLabels.ts`), with the actual exception logged server-side only (`logging.exception`,
   never containing student PII since nothing in the solve path logs student records). Previously
   it reported the raw exception class name (e.g. literally "RuntimeError") to the instructor.
   Regression test: `test_solve_failure_reports_a_safe_category_never_the_exception_type_or_message`.

## Root cause of the fragility, and the edit-path chained-flag bug (2026-11-09)

Two separate bugs were found chasing the collapse above, neither a stale-matrix problem (checked
directly: the repaired home's drive-time pairs were all present and non-`None` in `week.drive_times`
before the collapsing solve ran).

1. **The collapse itself** is exactly the search-symmetry risk already documented above, just
   finally observed at its worst: CP-SAT's own unaided search can settle for a far-below-ceiling
   feasible point on the fairness tier and still report `tiers_completed=5/5` confidently, with
   nothing in the model telling it that point is bad. One extra candidate-complete student is
   enough to tip which local optimum the search lands in.
2. **The chained-flag bug** is independent, in `main.py`'s edit path: a lesson's `chained` flag is
   never set *by* an edit (lock/move/swap/...), only read back from before the edit. An edit that
   moves a lesson into a back-to-back slot (gap 0) that's actually a legal chain left `chained`
   stuck at its old `False`, so `validate()` correctly (but unhelpfully) rejected it as
   `H2_GAP_TOO_SHORT` -- a real gap that was never supposed to exist, not an unchainable one.
   Confirmed by direct reproduction of the edit path, not just the solve.

## Fixes (2026-11-09)

1. **Greedy floor (solver.py).** Stage 1 now runs the cheap, deterministic `greedy_solve()`
   baseline first and never returns worse than it: `_build_stage1_model` adds a hard constraint
   (`tier_fairness >= greedy's own fairness score`) plus a *complete* hint derived from greedy's
   schedule (every node's scheduled/start, every day's arc/chained/start/end circuit variables) --
   a node-only hint was tried first and measured to leave one real-file scenario unable to even
   reach `FEASIBLE` within budget (see measurements below), so the hint needed to cover the
   circuit's own arc variables too, not just which candidates are scheduled. If stage 1 still
   somehow ends up worse than greedy (`_solve_stage1`'s own safety-net check), greedy's schedule
   is used directly instead of CP-SAT's. Regression tests: `test_stage1_fairness_floor_matches_
   greedy_and_is_enforced`, `test_stage1_never_regresses_below_greedy_floor`,
   `test_only_tier1_failure_falls_back_to_greedy`.
2. **Edit-path chaining (main.py).** `_clear_stale_chain_flags` is replaced by
   `_resolve_chain_flags`, which resolves `chained` in *both* directions after every edit: clears
   a stale `True` (as before) and now also sets a legal back-to-back pair to `True` when it isn't
   already, so `validate()` only ever rejects a back-to-back pair that is genuinely not a legal
   chain. Regression tests: `test_move_into_a_back_to_back_slot_is_chained_automatically`,
   `test_move_into_a_back_to_back_slot_with_no_legal_chain_is_rejected`.

An initial version of this fix (greedy hint only, no unhinted run at all) measured the fixture
dropping from 41 to 29 lessons -- reported at the time as a real quality trade-off of the hint.
**That finding was wrong**, caught re-measuring for this section: the measurement script itself
had a day-index bug (Friday is working-hours day index 5, not 4), so every fixture measurement
in this session before now was quietly missing Friday entirely and running Thursday as a half
day instead -- a capacity loss that had nothing to do with the greedy hint. With that fixed, the
*same* greedy-hinted-only model actually reaches 42 lessons on the fixture, at least matching the
historical 41. The real-file scenarios were unaffected (that script never touched Friday, by
design, matching the original fragility measurement above) -- so the "10 → 35" and "34 → 35"
numbers already reported stand.

## "Best of two" (2026-11-09)

Even with the measurement bug fixed, relying on the greedy hint alone is still a single, fixed
bet: nothing guarantees the hinted search is the better of the two on every input, only that it's
*no worse than greedy itself*. SPEC §6.2's fix was reworked to run stage 1 **twice**, each with
the model's full `solver_time_limit_seconds` budget -- once with no greedy involvement at all
(CP-SAT's own unaided search, exactly as before any of this), and once with the greedy floor and
hint -- and keep whichever of the two actually scores higher on the fairness tier (ties: more
lessons, then less alone-driving). This roughly doubles stage 1's time, reported as the *summed*
`deterministic_time_used` of both runs. No averaging, no half-budget split: either variant alone
was measured to be the worse choice on some real input (unhinted collapsed on the real week's
repaired-home scenario before the floor existed; greedy-hinted-only would have been stuck below
the unhinted baseline if the fixture's true ceiling were ever *above* what greedy's shape
reaches, even though that didn't turn out to be the case here once the measurement bug was
fixed) -- picking the actual winner per input is the only way to get the best of both.

Final measurements, all three cases, with the day-index bug fixed and "best of two" in place
(same settings as the table above; `transfer_max_minutes=10`, `pickup_buffer_minutes=0`):

| | Fixture (25 students) | Real week, home excluded (31) | Real week, home repaired (32) |
|---|---|---|---|
| Status | FEASIBLE | FEASIBLE | FEASIBLE |
| Stage 1 tiers completed | 1 / 5 | 1 / 5 | 5 / 5 |
| Deterministic time used (both variants, summed) | 72.00s | 99.05s | 102.42s |
| Wall time | 306.3s | 299.7s | 257.5s |
| `possibly_nonreproducible` | False | False | False |
| `validate()` errors | 0 | 0 | 0 |
| Total lessons | **42** | **35** | **35** |
| STANDARD / DOUBLE | 38 / 4 | 28 / 7 | 27 / 8 |
| Students, 0 lessons | 2 | 3 | 2 |
| Students, 1 lesson | 9 | 24 | 26 |
| Students, 2 lessons | 9 | 4 | 3 |
| Students, 3+ lessons | 5 | 1 | 1 |

All three targets are met: the fixture is back to ~41 (42, slightly better), both real-file
scenarios hold >= 35 (no collapse either way), and every scenario validates clean. Determinism
was checked directly, not just assumed from the fixed-seed/single-worker settings: the fixture
scenario was solved twice in separate Python processes (one with the default `PYTHONHASHSEED`,
one with it forced to a different fixed value, since `_build_stage1_model` names CP-SAT
variables from strings and a prior hash-seed-sensitivity bug in this exact area was already
fixed once this session) -- both runs produced a byte-identical schedule (same SHA-256 digest of
every lesson's full field tuple).

`_build_stage1_model`'s two call sites (one per variant) must build a model with genuinely no
greedy involvement when given no greedy lessons -- an earlier draft of the "complete hint"
unconditionally hinted every unmatched node's `scheduled` to `0` and every day's `empty` arc
according to greedy's own day usage, even with an empty greedy schedule, which quietly biased
the "unhinted" variant toward scheduling nothing. Both hint sites are now guarded on
`greedy_lessons` being non-empty; this is what makes the unhinted variant in the table above a
faithful "as before" baseline rather than a crippled one.

## Conclusion

Given as design decision: proceed with the two-stage production design (combined fairness tier,
60%/rest budget split, stage 2 as prototyped) despite the fairness tier not reaching proven
optimality -- the 91%/97% ceiling comparison and the zero-`validate()`-errors result were judged
close enough, with the known cause (search symmetry, not a model bug) understood and documented
here and in `solver.py` for anyone revisiting it later. The greedy floor above closes the specific
failure mode that made this tolerable judgment call unsafe in practice (search symmetry regressing
the result when nothing about the input got harder) without requiring the deeper symmetry-breaking
rework contemplated above.
