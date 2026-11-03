# Instructor's answers to `docs/instructor-questions.md`

Recorded 2026-10-28, as stated by the instructor, with no interpretation. Question numbers refer to
Part B of the question sheet.

## Part B

**Q1:** Usually the current student drives to pick up the next student, who then drives the
previous student to their drop-off point. 7 minutes is OK.

**Q1 (double lessons):** The double-lesson student also picks up the next student from home, and
the next student then drops him off at the mall. So in a chain, the next student always drives the
previous student to that student's drop-off point: home for STANDARD, the mall for DOUBLE.

**Q2:** A longer transfer (9-10 minutes) is possible when needed.

**Q3:** No buffer.

**Q4:** Breaks are already blocked from student submission, so availability is clean working time.

**Q5:** No daily cap.

**Q6:** Students can only submit within his working hours, so it's covered.

**Q7:** Yes, keep the fairness rule. Also: a student must never get 2 lessons on the same day.

**Q8:** First and last lesson locations don't matter; he comes from and goes home.

**Q9:** No test priority; he handles special cases manually.

**Q10:** Before each run, he will manually enter his working days and hours for the upcoming week.

## Open decisions, answered later

Recorded separately, after SPEC's "Open decisions" (§12) raised them as follow-ups to Part B.
Numbered Q11/Q12, continuing past Part B's Q1-Q10, to avoid reusing those numbers for different
questions.

**Q11 (chained leg vs. availability window):** Yes. A chained student's passenger leg may end
after their availability window.

**Q12 (school-to-school chaining; what a school-tagged option means):** School-to-school lessons
do not happen. What actually happens: a `STANDARD` picked up at school drops the student at home
(school → home, not school → school). A `DOUBLE` picked up at school drops at the mall (school →
mall). Home and mall lessons are unchanged (home → home / mall → mall for `STANDARD`; home ↔ mall
for `DOUBLE`). Approved before M3 started; applied to SPEC and the code in M3 (previously
recorded as just "doesn't happen," without the drop-place detail).

**Q13 (`STANDARD` picked up at the mall):** Confirmed: mall → mall, unchanged from the original
default.

**Q14 (how the schedule reaches students, M4's Open decision):** Students get their lessons from
the instructor manually; M4's output is for the instructor only (screen + export, SPEC §12's
Open decisions). Student-facing delivery (sending each student their own schedule) stays a
future upgrade (SPEC §12 "Later (not v1)"), not part of v1.

**Q15 (start-time grid, A9):** Keep `time_step_minutes` at 5 — whatever maximises his schedule.
Confirmed, not changed.

## Part A (5 real drive-time pairs)

**Skipped for now (2026-11-03, instructor's decision).** Not deferred pending a future step --
he chose not to do it for the first real week. The provider decision (Google for both geocoding
and routing) stays provisional, and `travel_time_scale` stays at its current configured value
(default 1.0), neither recalibrated against his real driving. **Recorded as a known risk**: if
Google's free-flow times are meaningfully off from his actual driving, the schedule could be too
tight (missed transfers) or too loose (wasted capacity) until this is revisited. To revisit after
the first real week, once there's real experience to calibrate against.
