"""Scheduling rules and the validator (SPEC §6).

`validate()` is the single source of truth (CLAUDE.md): the solver, the UI's live checks and the
tests all call it. No rule is implemented anywhere else.

Checks, in the order `validate()` runs them: lesson shape (duration and drop place match the
lesson's type), H1 (window fit), H11 (a lesson's type matches its student's lesson-type stage,
added 2026-12-13), H2 (one car: overlap, chained consistency and leg length, unchained gap --
including the same-place handover floor, added 2026-11-25), H9 (at most 2 consecutive sessions
without a real break, added 2026-11-28), H3 (per student), H8 (max sessions per student per
week, added 2026-11-26), H7 (daily session cap, added 2026-11-25), H4 (locked lessons), H5
(verified location), H6 (working hours), driving tests (SPEC §6.x: overlapping tests are an
error; a test block outside working hours or a student's own window is only a warning -- the
licensing office's schedule is fixed, not something the instructor controls), H10 (an internal
test's own session must actually contain its fixed test time, added 2026-11-29).
`travel_minutes` is required for H2's drive-time checks and H10; a caller that doesn't supply it
gets every other rule checked, with those skipped.

Manual-edit overrides (SPEC §6.1/§8, added 2026-12-13): every rule above is still checked for
every lesson, but a lesson whose own `override_codes` names a matching rule gets that one
specific issue downgraded from ERROR to WARNING before `validate()` returns (see
`_downgrade_overridden`, `OVERRIDABLE_CODES`, `split_overridable`) -- the instructor confirmed
it once, on the edit that set those codes, and it must not block the schedule again on every
later validate() call. `H2_OVERLAP` and the structural checks (unknown student, H4, H5, H10)
are never in `OVERRIDABLE_CODES`, so they always block regardless of `override_codes`.
"""

import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace

from scheduler.models import (
    DrivingTest,
    InternalTest,
    InternalTestOption,
    Issue,
    Lesson,
    LessonType,
    LessonTypeMode,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    Severity,
    Student,
    drop_place_for,
)

TravelMinutes = Callable[[Location, Location], float | None]


def _student_by_id(parsed: ParseResult, student_id: str) -> Student | None:
    return next((s for s in parsed.students if s.id == student_id), None)


def _check_lesson_shape(lesson: Lesson, settings: Settings) -> Issue | None:
    """Duration matches type; STANDARD drops at the pickup place, DOUBLE at the opposite one
    (SPEC §3.1, A1/A2)."""
    expected = settings.minutes_for(lesson.lesson_type)
    if lesson.end - lesson.start != expected:
        return Issue(
            Severity.ERROR, "H1_SHAPE_DURATION", student_id=lesson.student_id,
            detail=f"{lesson.lesson_type.value} must be {expected} min, "
                   f"got {lesson.end - lesson.start}",
        )
    required_drop = drop_place_for(lesson.lesson_type, lesson.pickup.place)
    if required_drop is None:
        return Issue(
            Severity.ERROR, "H1_SHAPE_PICKUP", student_id=lesson.student_id,
            detail=f"no legal drop-off for a {lesson.lesson_type.value} "
                   f"picked up at {lesson.pickup.place.value}",
        )
    if lesson.drop.place != required_drop:
        return Issue(
            Severity.ERROR, "H1_SHAPE_DROP", student_id=lesson.student_id,
            detail=f"{lesson.lesson_type.value} picked up at {lesson.pickup.place.value} "
                   f"must drop off at {required_drop.value}",
        )
    return None


def _check_window_fit(lesson: Lesson, student: Student, settings: Settings) -> Issue | None:
    """H1 Window fit: the lesson's own time lies inside an offered window for its pickup place,
    on the time-step grid (SPEC §4, §6.1). An internal test (SPEC §6.7) is exempt from the
    window-fit part specifically -- the other instructor's own fixed schedule decides its time,
    not this student's submitted hours -- but stays on the grid like any other lesson, and a
    miss is only a warning, never a hard rejection."""
    if lesson.start % settings.time_step_minutes != 0:
        return Issue(
            Severity.ERROR, "H1_GRID", student_id=lesson.student_id,
            detail=f"start must be on the {settings.time_step_minutes}-minute grid",
        )
    fits = any(
        option.day == lesson.day
        and option.place == lesson.pickup.place
        and option.start <= lesson.start
        and lesson.end <= option.end
        for option in student.options
    )
    if not fits:
        severity = (
            Severity.WARNING if lesson.lesson_type == LessonType.INTERNAL_TEST
            else Severity.ERROR
        )
        return Issue(
            severity, "H1_WINDOW", student_id=lesson.student_id,
            detail="lesson does not fit inside an offered window",
        )
    return None


def _check_lesson_type_stage(schedule: Schedule, parsed: ParseResult) -> list[Issue]:
    """H11 Lesson-type stage (SPEC §6.1/§6.3, added 2026-12-13): a `STANDARD_ONLY` student may
    only get a `STANDARD` lesson, a `DOUBLE_ONLY` student only `DOUBLE` -- the same restriction
    `build_candidates` (solver.py) already applies when generating candidates, now also checked
    here so a manual edit (add/move/swap/type-change) that assigns the wrong type for a
    student's stage is caught too, not just a solver-produced schedule. `TRANSITIONING` allows
    either type (the day-ordering restriction that mode also carries is a stage-1 search
    constraint, not a rule a hand-picked single lesson can violate on its own)."""
    issues: list[Issue] = []
    for lesson in schedule.lessons:
        student = _student_by_id(parsed, lesson.student_id)
        if student is None:
            continue
        if (
            student.lesson_type_mode == LessonTypeMode.STANDARD_ONLY
            and lesson.lesson_type == LessonType.DOUBLE
        ) or (
            student.lesson_type_mode == LessonTypeMode.DOUBLE_ONLY
            and lesson.lesson_type == LessonType.STANDARD
        ):
            issues.append(Issue(
                Severity.ERROR, "H11_LESSON_TYPE_STAGE", student_id=lesson.student_id,
                detail=f"day {lesson.day}: {lesson.lesson_type.value} doesn't match the "
                       f"student's stage ({student.lesson_type_mode.value})",
            ))
    return issues


def _check_requests(schedule: Schedule) -> list[Issue]:
    """H3 Per student: at most one lesson per day (SPEC §6.1). The solver decides how many
    lessons a student gets (up to one per distinct available day, SPEC §6.3) -- there is no
    separate "no more than requested" cap any more."""
    issues: list[Issue] = []
    by_student_day: dict[tuple[str, int], int] = defaultdict(int)
    for lesson in schedule.lessons:
        by_student_day[(lesson.student_id, lesson.day)] += 1

    for (student_id, day), count in by_student_day.items():
        if count > 1:
            issues.append(Issue(
                Severity.ERROR, "H3_DOUBLE_BOOKED", student_id=student_id,
                detail=f"{count} lessons on day {day}, at most 1 allowed",
            ))
    return issues


def _check_max_sessions_per_week(schedule: Schedule, parsed: ParseResult) -> list[Issue]:
    """H8 Max sessions per week (SPEC §6.1, added 2026-11-26): a per-student cap on regular
    sessions this week (default 1, raised by the instructor on the Requests screen). A driving
    test's own block, including its pre-test lesson, never counts -- it's never a `Lesson` in
    `schedule.lessons` to begin with by the time validate() sees it."""
    issues: list[Issue] = []
    counts: dict[str, int] = defaultdict(int)
    for lesson in schedule.lessons:
        counts[lesson.student_id] += 1
    for student_id, count in counts.items():
        student = _student_by_id(parsed, student_id)
        limit = student.max_sessions_per_week if student is not None else 1
        if count > limit:
            issues.append(Issue(
                Severity.ERROR, "H8_TOO_MANY_SESSIONS_FOR_STUDENT", student_id=student_id,
                detail=f"{count} lessons this week, max {limit}",
            ))
    return issues


def _check_daily_session_cap(
    schedule: Schedule, driving_tests: tuple[DrivingTest, ...], settings: Settings,
) -> list[Issue]:
    """H7 Daily session cap (SPEC §6.1, added 2026-11-25): at most
    `max_sessions_per_day_exception` (8) sessions on any day, and at most `max_days_at_exception`
    (1) day in the week may reach that exception level -- every other day stays at
    `max_sessions_per_day` (7) or fewer. A driving-test block counts one session per student in
    it (a pair test counts as two, a single-student test as one), same as a regular lesson."""
    sessions_by_day: dict[int, int] = defaultdict(int)
    for lesson in schedule.lessons:
        sessions_by_day[lesson.day] += 1
    for test in driving_tests:
        sessions_by_day[test.day] += len(test.student_ids)

    issues: list[Issue] = []
    days_over_the_ordinary_cap: list[int] = []
    for day, count in sessions_by_day.items():
        if count > settings.max_sessions_per_day_exception:
            issues.append(Issue(
                Severity.ERROR, "H7_TOO_MANY_SESSIONS", day=day,
                detail=f"day {day}: {count} sessions, max "
                       f"{settings.max_sessions_per_day_exception}",
            ))
        elif count > settings.max_sessions_per_day:
            days_over_the_ordinary_cap.append(day)
    if len(days_over_the_ordinary_cap) > settings.max_days_at_exception:
        issues.append(Issue(
            Severity.ERROR, "H7_TOO_MANY_EXCEPTION_DAYS",
            detail=f"days {sorted(days_over_the_ordinary_cap)} all exceed "
                   f"{settings.max_sessions_per_day} sessions, but at most "
                   f"{settings.max_days_at_exception} day(s) may",
        ))
    return issues


def _by_day(schedule: Schedule) -> dict[int, list[Lesson]]:
    by_day: dict[int, list[Lesson]] = defaultdict(list)
    for lesson in schedule.lessons:
        by_day[lesson.day].append(lesson)
    return {
        day: sorted(lessons, key=lambda lesson: lesson.start) for day, lessons in by_day.items()
    }


def _check_overlap(schedule: Schedule) -> list[Issue]:
    """H2 One car: lessons on a day never overlap. Needs no travel time, so it always runs."""
    issues: list[Issue] = []
    for day, lessons in _by_day(schedule).items():
        for prev, curr in zip(lessons, lessons[1:], strict=False):
            if curr.start < prev.end:
                issues.append(Issue(
                    Severity.ERROR, "H2_OVERLAP", student_id=curr.student_id,
                    detail=f"day {day}: overlaps the previous lesson",
                ))
    return issues


def drive_minutes(
    origin: Location, destination: Location, travel_minutes: TravelMinutes, settings: Settings,
) -> float | None:
    """The scaled, whole-minute drive time for one leg (SPEC §5.1 `travel_time_scale`). Scaling
    happens exactly once, here, regardless of which rule needs a drive time."""
    raw = travel_minutes(origin, destination)
    if raw is None:
        return None
    return math.ceil(raw * settings.travel_time_scale)


def _is_handover(prev: Lesson, curr: Lesson) -> bool:
    """H2 mall handover (SPEC §6.1, added 2026-11-25): the previous lesson's drop and this one's
    pickup are the exact same place -- nothing to drive between them."""
    return prev.drop.key == curr.pickup.key


def _check_transfers(
    schedule: Schedule, settings: Settings, travel_minutes: TravelMinutes,
) -> list[Issue]:
    """H2 unchained transfers: the instructor drives alone, with at least enough time to get
    there plus the buffer -- or, when the previous drop and this pickup are the same place (a
    handover, no driving at all, added 2026-11-25), at least `handover_break_minutes` (SPEC
    §6.1). Chained pairs are checked in a later step."""
    issues: list[Issue] = []
    for day, lessons in _by_day(schedule).items():
        for prev, curr in zip(lessons, lessons[1:], strict=False):
            if curr.start < prev.end or curr.chained:
                continue  # overlap is _check_overlap's job; chained pairs come later
            if _is_handover(prev, curr):
                required_gap = settings.handover_break_minutes
            else:
                drive = drive_minutes(prev.drop, curr.pickup, travel_minutes, settings)
                if drive is None:
                    issues.append(Issue(
                        Severity.ERROR, "H2_TRAVEL_UNKNOWN", student_id=curr.student_id,
                        detail=f"day {day}: no travel time available for this transfer",
                    ))
                    continue
                required_gap = drive + settings.pickup_buffer_minutes
            gap = curr.start - prev.end
            if gap < required_gap:
                issues.append(Issue(
                    Severity.ERROR, "H2_GAP_TOO_SHORT", student_id=curr.student_id,
                    detail=f"day {day}: gap {gap} min, needs {required_gap} min",
                ))
    return issues


# Three handover states (SPEC §6.1/H2, added 2026-11-25): same place is checked first (fixed
# bug, 2026-11-30 -- a chained pair whose places happen to match IS reachable: the solver used to
# let `chain_ok` pass for a 0-minute "chain" at the same place, before `chain_ok` was forced off
# for that case in `_build_stage1_model`; a pre-fix schedule, or a manually edited one, can still
# carry `chained=True` with the same place, and must still display -- and be validated -- as the
# handover it actually is, not as a free 0-minute chain).
TRANSFER_CHAINED = "CHAINED"
TRANSFER_HANDOVER = "HANDOVER"
TRANSFER_SOLO = "SOLO"


def transfer_info(
    prev: Lesson, curr: Lesson, settings: Settings, travel_minutes: TravelMinutes,
) -> tuple[str, float | None, float | None]:
    """Classifies one consecutive pair (SPEC §6.1/H2, added 2026-11-25) as `TRANSFER_CHAINED`
    (the next student drives the previous one to their drop), `TRANSFER_HANDOVER` (same place,
    no driving -- just the `handover_break_minutes` gap), or `TRANSFER_SOLO` (the instructor
    drives alone). Returns `(kind, chained_leg_minutes, solo_drive_minutes)` -- at most one of
    the two minute figures is set, matching the two display columns (SPEC §10) that replaced the
    old single, ambiguous "זמן מעבר" figure (which showed 0 for a handover exactly as it would
    for an actual zero-distance solo drive, hiding the difference from the instructor)."""
    if _is_handover(prev, curr):
        return TRANSFER_HANDOVER, None, None
    if curr.chained:
        leg = drive_minutes(curr.pickup, prev.drop, travel_minutes, settings)
        return TRANSFER_CHAINED, leg, None
    solo = drive_minutes(prev.drop, curr.pickup, travel_minutes, settings)
    return TRANSFER_SOLO, None, solo


def _check_chain_consistency(schedule: Schedule) -> list[Issue]:
    """H2 chained pairs must be back-to-back with a previous lesson that day: the first lesson
    of a day can't be chained, and a chained lesson must start exactly when the previous one
    ends (SPEC §6.1). Needs no travel time, so it always runs."""
    issues: list[Issue] = []
    for day, lessons in _by_day(schedule).items():
        for index, curr in enumerate(lessons):
            if not curr.chained:
                continue
            if index == 0:
                issues.append(Issue(
                    Severity.ERROR, "H2_CHAIN_NOT_CONSECUTIVE", student_id=curr.student_id,
                    detail=f"day {day}: the first lesson of the day can't be chained",
                ))
                continue
            prev = lessons[index - 1]
            if prev.end != curr.start:
                issues.append(Issue(
                    Severity.ERROR, "H2_CHAIN_NOT_CONSECUTIVE", student_id=curr.student_id,
                    detail=f"day {day}: a chained lesson must start exactly when the "
                           f"previous one ends",
                ))
            # SPEC §6.7 (added 2026-11-27, instructor correction): an internal test is never
            # chained on either side -- a chain into it would eat into the time needed to
            # reach the meeting point, and a chain out of it changes the post-test leg, neither
            # of which the candidate's own min_pre/min_post bounds account for.
            if curr.lesson_type == LessonType.INTERNAL_TEST:
                issues.append(Issue(
                    Severity.ERROR, "H2_INTERNAL_TEST_NEVER_CHAINED", student_id=curr.student_id,
                    detail=f"day {day}: an internal test can't be chained into",
                ))
            elif prev.lesson_type == LessonType.INTERNAL_TEST:
                issues.append(Issue(
                    Severity.ERROR, "H2_INTERNAL_TEST_NEVER_CHAINED", student_id=curr.student_id,
                    detail=f"day {day}: can't be chained out of an internal test",
                ))
    return issues


def _check_chain_legs(
    schedule: Schedule, settings: Settings, travel_minutes: TravelMinutes,
) -> list[Issue]:
    """H2 chained leg: at most transfer_max_minutes (hard); over transfer_target_minutes is a
    warning here and a penalty in the solver's objective (§6.2)."""
    issues: list[Issue] = []
    for day, lessons in _by_day(schedule).items():
        for index, curr in enumerate(lessons):
            if not curr.chained or index == 0:
                continue
            prev = lessons[index - 1]
            if prev.end != curr.start:
                continue  # already reported by _check_chain_consistency
            if _is_handover(prev, curr):
                # Fixed bug, 2026-11-30: the previous drop and this pickup are the same place --
                # a handover, not a chain (there's no one for curr's student to drive anywhere).
                # A chained pair here always has gap 0, short of the handover_break_minutes a
                # real handover needs, so this is never valid, not just mislabeled.
                issues.append(Issue(
                    Severity.ERROR, "H2_CHAIN_AT_SAME_PLACE", student_id=curr.student_id,
                    detail=f"day {day}: pickup and the previous drop are the same place -- "
                           f"that's a handover, needing a {settings.handover_break_minutes} "
                           f"min break, not a 0-min chain",
                ))
                continue
            leg = drive_minutes(curr.pickup, prev.drop, travel_minutes, settings)
            if leg is None:
                issues.append(Issue(
                    Severity.ERROR, "H2_TRAVEL_UNKNOWN", student_id=curr.student_id,
                    detail=f"day {day}: no travel time available for the chain leg",
                ))
                continue
            if leg > settings.transfer_max_minutes:
                issues.append(Issue(
                    Severity.ERROR, "H2_CHAIN_LEG_TOO_LONG", student_id=curr.student_id,
                    detail=f"day {day}: chain leg {leg} min, max is "
                           f"{settings.transfer_max_minutes} min",
                ))
            elif leg > settings.transfer_target_minutes:
                issues.append(Issue(
                    Severity.WARNING, "H2_CHAIN_LEG_OVER_TARGET", student_id=curr.student_id,
                    detail=f"day {day}: chain leg {leg} min, target is "
                           f"{settings.transfer_target_minutes} min",
                ))
    return issues


def _check_max_consecutive_without_a_break(
    schedule: Schedule, settings: Settings,
) -> list[Issue]:
    """H9 At most 2 consecutive sessions without a break of at least `handover_break_minutes`
    (added 2026-11-28): two sessions in a row with a short gap (chained -- gap 0 -- or any other
    pair under the break floor, e.g. a very short unchained drive) is fine, but a *third* in a
    row without that break is not -- the gap right after any such pair must be at least
    `handover_break_minutes`, the same floor a mall handover already guarantees on its own.
    Reuses that one setting rather than adding a second minimum-gap number: a handover's own
    gap already counts as "a break" here by construction (it's never under the floor), so this
    rule only ever bites on a *chained* pair or an unusually short solo drive. Checked as a
    sliding window of 3 consecutive lessons; one violation per such window, not per day."""
    issues: list[Issue] = []
    threshold = settings.handover_break_minutes
    for day, lessons in _by_day(schedule).items():
        for first, second, third in zip(lessons, lessons[1:], lessons[2:], strict=False):
            first_gap = second.start - first.end
            second_gap = third.start - second.end
            if first_gap < threshold and second_gap < threshold:
                issues.append(Issue(
                    Severity.ERROR, "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK",
                    student_id=third.student_id,
                    detail=f"day {day}: a third session in a row with under "
                           f"{threshold} min since the previous one -- needs a real break "
                           f"after 2",
                ))
    return issues


def _check_locked_lessons(
    schedule: Schedule, locked_lessons: tuple[Lesson, ...] | None,
) -> list[Issue]:
    """H4 Locked lessons: set by the instructor, fixed and respected on re-solve (SPEC §6.1)."""
    if not locked_lessons:
        return []
    present = set(schedule.lessons)
    issues: list[Issue] = []
    for locked in locked_lessons:
        if locked not in present:
            issues.append(Issue(
                Severity.ERROR, "H4_LOCK_VIOLATED", student_id=locked.student_id,
                detail=f"day {locked.day}: locked lesson is missing or was changed",
            ))
    return issues


def _check_verified_locations(schedule: Schedule) -> list[Issue]:
    """H5 Verified location: an option is schedulable only if its place has a verified location
    (SPEC §6.1). A lesson that made it into the schedule must use verified locations only."""
    issues: list[Issue] = []
    for lesson in schedule.lessons:
        if not lesson.pickup.verified:
            issues.append(Issue(
                Severity.ERROR, "H5_UNVERIFIED", student_id=lesson.student_id,
                detail=f"day {lesson.day}: pickup location is not verified",
            ))
        if not lesson.drop.verified:
            issues.append(Issue(
                Severity.ERROR, "H5_UNVERIFIED", student_id=lesson.student_id,
                detail=f"day {lesson.day}: drop-off location is not verified",
            ))
    return issues


def _check_working_hours(schedule: Schedule, settings: Settings) -> list[Issue]:
    """H6 Working hours (redefined 2026-11-14): every lesson, including a chained lesson's
    first leg, must START at or after `earliest_start` for that day AND END at or before
    `latest_end` -- both bounds apply (a DOUBLE ending at 19:00 must start by 17:40 if
    `latest_end` is 19:00). The lesson's full interval must also never overlap one of that
    day's explicit blocked ranges (e.g. a lunch break), independent of the start/end bounds.
    The leg is already part of the lesson's own start/end, so no special-casing is needed for
    it here."""
    issues: list[Issue] = []
    for lesson in schedule.lessons:
        hours = settings.hours_for(lesson.day)
        if hours is None:
            issues.append(Issue(
                Severity.ERROR, "H6_OUTSIDE_HOURS", student_id=lesson.student_id,
                detail=f"day {lesson.day}: not a working day",
            ))
            continue
        if not (hours.earliest_start <= lesson.start and lesson.end <= hours.latest_end):
            issues.append(Issue(
                Severity.ERROR, "H6_OUTSIDE_HOURS", student_id=lesson.student_id,
                detail=f"day {lesson.day}: [{lesson.start}, {lesson.end}] outside "
                       f"[{hours.earliest_start}, {hours.latest_end}]",
            ))
            continue
        if any(b.start < lesson.end and lesson.start < b.end for b in hours.blocked):
            issues.append(Issue(
                Severity.ERROR, "H6_OUTSIDE_HOURS", student_id=lesson.student_id,
                detail=f"day {lesson.day}: overlaps a blocked range",
            ))
    return issues


def _check_test_overlap(
    driving_tests: tuple[DrivingTest, ...], settings: Settings,
) -> list[Issue]:
    """SPEC §6.x: two driving tests whose blocks overlap (on the same day) is an error -- the
    instructor has one car, so this can never actually happen in real life, unlike a test's
    block falling outside working hours or a student's own window (which is just how the
    licensing office's schedule sometimes lands, SPEC §6.x -- a warning there, not an error)."""
    issues: list[Issue] = []
    by_day: dict[int, list[DrivingTest]] = defaultdict(list)
    for test in driving_tests:
        by_day[test.day].append(test)
    for day, tests in by_day.items():
        for i, a in enumerate(tests):
            a_start, a_end = a.block_start(settings), a.block_end(settings)
            for b in tests[i + 1:]:
                b_start, b_end = b.block_start(settings), b.block_end(settings)
                if a_start < b_end and b_start < a_end:
                    issues.append(Issue(
                        Severity.ERROR, "TEST_OVERLAP",
                        detail=f"day {day}: two tests' blocks overlap",
                    ))
    return issues


def _check_test_bounds(
    driving_tests: tuple[DrivingTest, ...], parsed: ParseResult, settings: Settings,
) -> list[Issue]:
    """SPEC §6.x: a driving test is fixed by the licensing office, so it's allowed to fall
    outside working hours or either student's own windows -- but it's still worth a warning,
    the same way H6/H1 would flag it for a regular lesson."""
    issues: list[Issue] = []
    for test in driving_tests:
        start, end = test.block_start(settings), test.block_end(settings)
        hours = settings.hours_for(test.day)
        outside_hours = (
            hours is None or not (hours.earliest_start <= start and end <= hours.latest_end)
        )
        if hours is not None and not outside_hours:
            outside_hours = any(b.start < end and start < b.end for b in hours.blocked)
        if outside_hours:
            issues.append(Issue(
                Severity.WARNING, "TEST_OUTSIDE_WORKING_HOURS",
                detail=f"day {test.day}: block {start}-{end} outside working hours",
            ))
        for student_id in test.student_ids:
            student = _student_by_id(parsed, student_id)
            # A walk-in test student (SPEC §6.5, 2026-11-25) with no windows at all has nothing
            # to compare the block against -- "outside their own window" implies a known window
            # being violated, which isn't what "never submitted availability" means.
            if student is None or not student.windows:
                continue
            fits = any(
                w.day == test.day and Place.MALL in w.places
                and w.start <= start and end <= w.end
                for w in student.windows
            )
            if not fits:
                issues.append(Issue(
                    Severity.WARNING, "TEST_OUTSIDE_STUDENT_WINDOW", student_id=student_id,
                    detail=f"day {test.day}: block {start}-{end} outside the student's own "
                           "window",
                ))
    return issues


def internal_test_option_for_lesson(
    test: InternalTest,
    lesson: Lesson,
    settings: Settings,
    meeting_point: Location | None,
    travel_minutes: TravelMinutes,
) -> InternalTestOption | None:
    """SPEC §6.7/§8 (added 2026-11-29, instructor report -- critical display bug): which
    offered option a *solved* INTERNAL_TEST lesson actually came from. Matching by day alone
    is ambiguous whenever a student has 2+ offered options the same day: both the review
    screen and the export's messages sheet once did exactly that, each showing one option's
    test_start on a session whose solved start/end only actually fit a *different*, same-day
    option -- putting the displayed test time outside the session's own span. Uses the
    lesson's own already-resolved `pickup`/`drop` directly (no need to re-derive them via
    `location_for` -- every option on the same day shares the same pickup/drop, only the
    test's own time differs), so `pre`/`post` are computed once. Each option's own
    [earliest_start, latest_start] window is then a simple shift of any other same-day
    option's by their test_start difference, so at most one actually contains the lesson's own
    solved start; `None` only if none does (shouldn't happen for a lesson the solver itself
    produced from this test) or `meeting_point`/travel data is unavailable. Lives here, not in
    solver.py, so `_check_internal_test_bounds` below (and solver.py, which imports it back)
    can share the one implementation without a circular import."""
    if meeting_point is None:
        return None
    lesson_minutes = settings.internal_test_lesson_minutes
    pre = drive_minutes(lesson.pickup, meeting_point, travel_minutes, settings)
    post = drive_minutes(meeting_point, lesson.drop, travel_minutes, settings)
    if pre is None or post is None or pre + post > lesson_minutes:
        return None
    for option in test.options:
        if option.day != lesson.day:
            continue
        earliest_start = option.test_start - (lesson_minutes - post)
        remainder = earliest_start % settings.time_step_minutes
        if remainder != 0:
            earliest_start += settings.time_step_minutes - remainder
        latest_start = option.test_start - pre
        if earliest_start <= lesson.start <= latest_start:
            return option
    return None


def _check_internal_test_bounds(
    schedule: Schedule, internal_tests: tuple[InternalTest, ...], settings: Settings,
    travel_minutes: TravelMinutes | None, meeting_point: Location | None,
) -> list[Issue]:
    """SPEC §6.7/§8 (added 2026-11-29, instructor report -- critical bug): the test itself must
    actually fall inside its own session -- `start + drive(pickup, meeting point) <= T` and
    `T + internal_test_duration_minutes + drive(meeting point, drop) <= end` -- found violated
    once by a stored/displayed test time that came from a *different* offered option than the
    one the solved session's own start/end actually matched (`internal_test_option_for_lesson`
    above now makes that pairing unambiguous, but this check guards the invariant itself,
    independent of any display code ever getting the pairing right). Duration
    (`end - start == internal_test_total_minutes`) is already covered generically by
    `_check_lesson_shape`'s H1_SHAPE_DURATION; overlap with any other lesson is already
    covered by `_check_overlap` -- neither is re-checked here."""
    if travel_minutes is None or not internal_tests:
        return []
    tests_by_student = {test.student_id: test for test in internal_tests}
    issues: list[Issue] = []
    for lesson in schedule.lessons:
        if lesson.lesson_type != LessonType.INTERNAL_TEST:
            continue
        test = tests_by_student.get(lesson.student_id)
        if test is None:
            continue
        option = internal_test_option_for_lesson(
            test, lesson, settings, meeting_point, travel_minutes,
        )
        if option is None:
            issues.append(Issue(
                Severity.ERROR, "H10_INTERNAL_TEST_OPTION_MISMATCH", student_id=lesson.student_id,
                detail=f"day {lesson.day}: session {lesson.start}-{lesson.end} matches none of "
                       "the offered options",
            ))
            continue
        pre = drive_minutes(lesson.pickup, meeting_point, travel_minutes, settings)
        post = drive_minutes(meeting_point, lesson.drop, travel_minutes, settings)
        test_start = option.test_start
        test_end = test_start + settings.internal_test_duration_minutes
        if pre is None or lesson.start + pre > test_start:
            issues.append(Issue(
                Severity.ERROR, "H10_INTERNAL_TEST_BOUNDS", student_id=lesson.student_id,
                detail=f"day {lesson.day}: not enough time from the session's start "
                       f"({lesson.start}) to the test ({test_start})",
            ))
        if post is None or test_end + post > lesson.end:
            issues.append(Issue(
                Severity.ERROR, "H10_INTERNAL_TEST_BOUNDS", student_id=lesson.student_id,
                detail=f"day {lesson.day}: not enough time from the test's end ({test_end}) "
                       f"to the session's end ({lesson.end})",
            ))
    return issues


# Manual-edit overrides (SPEC §6.1/§8, added 2026-12-13, instructor report): the instructor can
# confirm past any hard rule except H2_OVERLAP (two lessons can never share the one car) and the
# handful of structural/safety checks below it (an unknown student, a broken H4 lock, an
# unverified location, a driving/internal-test mismatch) -- those stay hard blocks regardless of
# confirmation, since overriding them would either be meaningless (the car really can't be in
# two places) or paper over a bug rather than a real scheduling trade-off. Shared between this
# module's own downgrade step below and main.py's edit endpoints (which need the same list to
# decide "blocked outright" vs. "needs confirmation") -- one definition, not two (CLAUDE.md).
OVERRIDABLE_CODES = frozenset({
    "H1_WINDOW",
    "H2_TRAVEL_UNKNOWN",
    "H2_GAP_TOO_SHORT",
    "H2_CHAIN_LEG_TOO_LONG",
    "H6_OUTSIDE_HOURS",
    "H7_TOO_MANY_SESSIONS",
    "H7_TOO_MANY_EXCEPTION_DAYS",
    "H8_TOO_MANY_SESSIONS_FOR_STUDENT",
    "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK",
    "H11_LESSON_TYPE_STAGE",
})


def split_overridable(issues: list[Issue]) -> tuple[list[Issue], list[Issue]]:
    """Splits `issues` into `(blocking, overridable)` ERROR issues -- a WARNING is in neither
    list, since it already doesn't block anything. Lets a caller (main.py's edit endpoints)
    decide: any `blocking` issue rejects the edit outright; `overridable` issues only need the
    instructor's confirmation."""
    blocking: list[Issue] = []
    overridable: list[Issue] = []
    for issue in issues:
        if issue.severity != Severity.ERROR:
            continue
        (overridable if issue.code in OVERRIDABLE_CODES else blocking).append(issue)
    return blocking, overridable


def _downgrade_overridden(issues: list[Issue], schedule: Schedule) -> list[Issue]:
    """A lesson's own `override_codes` (set by main.py once the instructor confirms "לבצע בכל
    זאת" for that lesson) downgrades a matching issue from ERROR to WARNING here -- the one
    place that actually decides a confirmed override no longer blocks the schedule (CLAUDE.md:
    validate() is the only place rules, including this policy, are implemented). Matched by
    student (every overridable code but H7's two day-level ones has a `student_id`) or by day
    (H7_TOO_MANY_SESSIONS has no single student to blame) or, for H7_TOO_MANY_EXCEPTION_DAYS
    specifically (a week-level count, not tied to one day or student), by the code alone being
    present on *any* lesson's override_codes."""
    codes_by_student: dict[str, set[str]] = defaultdict(set)
    codes_by_day: dict[int, set[str]] = defaultdict(set)
    any_overridden_codes: set[str] = set()
    for lesson in schedule.lessons:
        for code in lesson.override_codes:
            codes_by_student[lesson.student_id].add(code)
            codes_by_day[lesson.day].add(code)
            any_overridden_codes.add(code)

    def _is_overridden(issue: Issue) -> bool:
        if issue.code == "H7_TOO_MANY_EXCEPTION_DAYS":
            return issue.code in any_overridden_codes
        if issue.student_id is not None and issue.code in codes_by_student.get(
            issue.student_id, (),
        ):
            return True
        return issue.day is not None and issue.code in codes_by_day.get(issue.day, ())

    return [
        replace(issue, severity=Severity.WARNING)
        if issue.severity == Severity.ERROR and issue.code in OVERRIDABLE_CODES
        and _is_overridden(issue)
        else issue
        for issue in issues
    ]


def validate(
    schedule: Schedule,
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes | None = None,
    locked_lessons: tuple[Lesson, ...] | None = None,
    driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
) -> list[Issue]:
    """Check every hard constraint (SPEC §6.1). Returns one `Issue` per violation; an empty list
    means the schedule is valid. `travel_minutes` is required for the H2 transfer checks; without
    it (e.g. in a test that doesn't need them), those checks are skipped."""
    issues: list[Issue] = []

    for lesson in schedule.lessons:
        shape_issue = _check_lesson_shape(lesson, settings)
        if shape_issue is not None:
            issues.append(shape_issue)

        student = _student_by_id(parsed, lesson.student_id)
        if student is None:
            issues.append(Issue(
                Severity.ERROR, "H1_UNKNOWN_STUDENT", student_id=lesson.student_id,
                detail="lesson refers to a student not in the parsed input",
            ))
            continue
        window_issue = _check_window_fit(lesson, student, settings)
        if window_issue is not None:
            issues.append(window_issue)

    issues.extend(_check_lesson_type_stage(schedule, parsed))
    issues.extend(_check_overlap(schedule))
    issues.extend(_check_chain_consistency(schedule))
    issues.extend(_check_max_consecutive_without_a_break(schedule, settings))
    if travel_minutes is not None:
        issues.extend(_check_transfers(schedule, settings, travel_minutes))
        issues.extend(_check_chain_legs(schedule, settings, travel_minutes))
    issues.extend(_check_requests(schedule))
    issues.extend(_check_max_sessions_per_week(schedule, parsed))
    issues.extend(_check_daily_session_cap(schedule, driving_tests, settings))
    issues.extend(_check_locked_lessons(schedule, locked_lessons))
    issues.extend(_check_verified_locations(schedule))
    issues.extend(_check_working_hours(schedule, settings))
    issues.extend(_check_test_overlap(driving_tests, settings))
    issues.extend(_check_test_bounds(driving_tests, parsed, settings))
    issues.extend(_check_internal_test_bounds(
        schedule, internal_tests, settings, travel_minutes, internal_test_meeting_point,
    ))

    issues = _downgrade_overridden(issues, schedule)

    # Deterministic order (CLAUDE.md): same input and settings always give the same issue list,
    # regardless of dict/set iteration order inside the individual checks above.
    return sorted(issues, key=lambda issue: (issue.student_id or "", issue.code, issue.detail))
