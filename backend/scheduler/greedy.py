"""The greedy baseline (SPEC §12, M3): a simple, deterministic heuristic used only to show CP-SAT
beats it. Never called by the real API -- `solver.solve()` is the production path.

Deliberately simple: each day's lessons are only ever appended in chronological order, never
inserted earlier or reordered. This keeps it obviously correct against H1-H6 (there's nothing to
re-validate when something changes, because nothing already placed ever moves), at the cost of
being worse than an optimiser that can plan a whole day's order at once.
"""

from collections import defaultdict

from scheduler.models import (
    DrivingTest,
    Lesson,
    LessonTypeMode,
    ParseResult,
    Schedule,
    Settings,
    SolveResult,
    Unscheduled,
)
from scheduler.rules import TravelMinutes, drive_minutes
from scheduler.solver import (
    Candidate,
    LessonType,
    LocationFor,
    _test_sentinel_id,
    _unscheduled_reason_for_student,
    build_candidates,
)


def _grid_aligned(value: int, time_step_minutes: int) -> bool:
    return value % time_step_minutes == 0


def _was_tight(day_lessons: list[Lesson], settings: Settings) -> bool:
    """H9 (added 2026-11-28): whether the connection into the day's current last lesson was
    itself under the break threshold -- chained (gap 0) or an unchained gap that happened to be
    that short. No lesson, or only one so far, is trivially not tight (nothing to be the third
    of yet)."""
    if len(day_lessons) < 2:
        return False
    prev, last = day_lessons[-2], day_lessons[-1]
    if last.chained:
        return True
    return last.start - prev.end < settings.handover_break_minutes


def _try_append(
    candidate: Candidate,
    day_lessons: list[Lesson],
    settings: Settings,
    travel_minutes: TravelMinutes,
) -> Lesson | None:
    """Try to add `candidate` after everything already scheduled that day, chained if that's
    legal and available, else unchained with enough of a gap (H2). Returns None if it doesn't
    fit -- the caller tries the next candidate or gives up on this request-unit.

    H9 (SPEC §6.1, added 2026-11-28): also respects "at most 2 consecutive sessions without a
    real break" -- a greedy schedule that chained (or packed unusually tight) a third session
    in a row would be an invalid floor/hint for the real model's own H9-constrained circuit,
    for the same reason H7/H8/TRANSITIONING already are above. If the connection into the
    day's last lesson was itself tight, this one is forced unchained with at least
    `handover_break_minutes`, even overriding an otherwise-legal chain."""
    last = day_lessons[-1] if day_lessons else None
    must_break = _was_tight(day_lessons, settings)

    if last is None:
        start = candidate.earliest_start
        chained = False
    else:
        chain_start = last.end
        leg = drive_minutes(candidate.pickup, last.drop, travel_minutes, settings)
        can_chain = (
            not must_break
            and last.lesson_type != LessonType.TEST  # SPEC §6.x: never chain into a test
            and leg is not None
            and leg <= settings.transfer_max_minutes
            and candidate.earliest_start <= chain_start <= candidate.latest_start
            and _grid_aligned(chain_start, settings.time_step_minutes)
        )
        if can_chain:
            start, chained = chain_start, True
        else:
            drive = drive_minutes(last.drop, candidate.pickup, travel_minutes, settings)
            if drive is None:
                return None
            minimum_gap = drive + settings.pickup_buffer_minutes
            if must_break:
                minimum_gap = max(minimum_gap, settings.handover_break_minutes)
            required = last.end + minimum_gap
            start = max(candidate.earliest_start, required)
            remainder = start % settings.time_step_minutes
            if remainder != 0:
                start += settings.time_step_minutes - remainder
            chained = False

    end = start + candidate.duration
    if start < candidate.earliest_start or end > candidate.latest_start + candidate.duration:
        return None

    hours = settings.hours_for(candidate.day)
    if hours is None or not (hours.earliest_start <= start and end <= hours.latest_end):
        return None
    if any(b.start < end and start < b.end for b in hours.blocked):
        return None

    return Lesson(
        student_id=candidate.student_id,
        day=candidate.day,
        start=start,
        end=end,
        lesson_type=candidate.lesson_type,
        pickup=candidate.pickup,
        drop=candidate.drop,
        chained=chained,
    )


def greedy_solve(
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...] = (),
    driving_tests: tuple[DrivingTest, ...] = (),
) -> SolveResult:
    """A deterministic, append-only greedy schedule, STANDARD-only (SPEC §6.3: the solver
    decides count and type now; this baseline doesn't attempt the DOUBLE-upgrade stage, since
    it only needs to be a baseline CP-SAT beats, not a faithful comparison of that stage).
    Each student may get up to one lesson per distinct available day. Processes one day-rank
    per pass (pass 0 is every student's 1st lesson, pass 1 their 2nd, ...), students in
    `student_id` order within a pass. Candidates are tried in (day, earliest_start) order; the
    first that fits wins.

    H7 (SPEC §6.1, added 2026-11-25): also respects the daily session cap -- a greedy schedule
    that violated it would be an invalid floor/hint for `solver.solve()`'s own H7-constrained
    model (SPEC §6.2's fragility fix), making that model's hard floor constraint infeasible and
    silently falling back to this (H7-violating) schedule verbatim. Best-effort, not optimal:
    once some day has claimed the one allowed exception slot (session count > 7), no other day
    is allowed to grow past 7 either, exactly mirroring the real hard rule, just greedily.

    H8 (SPEC §6.1, added 2026-11-26): also respects each student's own max_sessions_per_week,
    for the same reason -- an H8-violating floor would make the real model's hard per-student
    cap infeasible."""
    test_session_counts = {
        _test_sentinel_id(test): len(test.student_ids) for test in driving_tests
    }
    max_sessions_by_student = {s.id: s.max_sessions_per_week for s in parsed.students}
    # TRANSITIONING (SPEC §6.3, added 2026-11-26): same reason as H7/H8 above -- a greedy
    # schedule that mixed STANDARD/DOUBLE out of order for this student would be an invalid
    # floor/hint for the real model's own TRANSITIONING ordering constraint.
    transitioning_ids = frozenset(
        s.id for s in parsed.students if s.lesson_type_mode == LessonTypeMode.TRANSITIONING
    )
    day_lessons: dict[int, list[Lesson]] = defaultdict(list)
    scheduled_days: dict[str, set[int]] = defaultdict(set)
    sessions_by_day: dict[int, int] = defaultdict(int)
    exception_day: int | None = None
    lessons: list[Lesson] = list(locked_lessons)

    for locked in locked_lessons:
        day_lessons[locked.day].append(locked)
        day_lessons[locked.day].sort(key=lambda lesson: lesson.start)
        scheduled_days[locked.student_id].add(locked.day)
        sessions_by_day[locked.day] += test_session_counts.get(locked.student_id, 1)
    for day, count in sessions_by_day.items():
        if count > settings.max_sessions_per_day:
            exception_day = day

    candidates = build_candidates(
        parsed, settings, location_for, lesson_types=(LessonType.STANDARD,),
    )
    by_student: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        by_student[candidate.student_id].append(candidate)
    for group in by_student.values():
        group.sort(key=lambda c: (c.day, c.earliest_start))

    student_ids = sorted(by_student)
    max_rank = max((len({c.day for c in by_student[s]}) for s in student_ids), default=0)

    for rank in range(max_rank):
        for student_id in student_ids:
            if len(scheduled_days[student_id]) != rank:
                continue  # already at (or past) this rank from an earlier pass
            if rank >= max_sessions_by_student.get(student_id, 1):
                continue  # H8: already at this student's own weekly cap
            for candidate in by_student[student_id]:
                if candidate.day in scheduled_days[student_id]:
                    continue
                if student_id in transitioning_ids:
                    wants_double = len(scheduled_days[student_id]) > 0
                    if (candidate.lesson_type == LessonType.DOUBLE) != wants_double:
                        continue  # not this student's day-ordered type yet
                day = candidate.day
                current_sessions = sessions_by_day[day]
                if current_sessions >= settings.max_sessions_per_day_exception:
                    continue  # H7 hard cap: this day is already full
                if (
                    current_sessions == settings.max_sessions_per_day
                    and exception_day is not None and exception_day != day
                ):
                    continue  # H7: another day already claimed the one exception slot
                lesson = _try_append(
                    candidate, day_lessons[day], settings, travel_minutes,
                )
                if lesson is None:
                    continue
                day_lessons[day].append(lesson)
                scheduled_days[student_id].add(day)
                sessions_by_day[day] += 1
                if sessions_by_day[day] > settings.max_sessions_per_day:
                    exception_day = day
                lessons.append(lesson)
                break

    scheduled_student_ids = {lesson.student_id for lesson in lessons}
    node_student_ids = {candidate.student_id for candidate in candidates}
    unscheduled: list[Unscheduled] = []
    for student in sorted(parsed.students, key=lambda s: s.id):
        if student.id in scheduled_student_ids:
            continue
        reason, detail = _unscheduled_reason_for_student(
            student, settings, location_for, student.id in node_student_ids,
        )
        unscheduled.append(Unscheduled(student.id, reason, detail))

    return SolveResult(
        schedule=Schedule(tuple(lessons)),
        status="FEASIBLE",
        objective_gap=float("nan"),  # a heuristic has no optimality gap
        unscheduled=tuple(unscheduled),
    )
