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

## Conclusion

Given as design decision: proceed with the two-stage production design (combined fairness tier,
60%/rest budget split, stage 2 as prototyped) despite the fairness tier not reaching proven
optimality -- the 91%/97% ceiling comparison and the zero-`validate()`-errors result were judged
close enough, with the known cause (search symmetry, not a model bug) understood and documented
here and in `solver.py` for anyone revisiting it later.
