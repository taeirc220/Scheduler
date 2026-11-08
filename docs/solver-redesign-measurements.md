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

## Conclusion

Given as design decision: proceed with the two-stage production design (combined fairness tier,
60%/rest budget split, stage 2 as prototyped) despite the fairness tier not reaching proven
optimality -- the 91%/97% ceiling comparison and the zero-`validate()`-errors result were judged
close enough, with the known cause (search symmetry, not a model bug) understood and documented
here and in `solver.py` for anyone revisiting it later.
