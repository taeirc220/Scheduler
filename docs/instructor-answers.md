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

## Part A (5 real drive-time pairs)

Deferred until real-data testing. It must be done before the solver runs on real data, and the
provider decision stays provisional until then.
