"""Scheduling rules and the validator (SPEC §6).

`validate()` is the single source of truth (CLAUDE.md): the solver, the UI's live checks and the
tests all call it. No rule is implemented anywhere else.

Checks, in the order `validate()` runs them: lesson shape (duration and drop place match the
lesson's type), H1 (window fit), H2 (one car: overlap, chained consistency and leg length,
unchained gap), H3 (per student), H4 (locked lessons), H5 (verified location), H6 (working
hours). `travel_minutes` is required for H2's drive-time checks; a caller that doesn't supply it
gets every other rule checked, with those skipped.
"""

import math
from collections import defaultdict
from collections.abc import Callable

from scheduler.models import (
    Issue,
    Lesson,
    LessonType,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    Severity,
    Student,
)

_DOUBLE_OPPOSITE = {Place.HOME: Place.MALL, Place.MALL: Place.HOME}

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
    if lesson.lesson_type == LessonType.STANDARD:
        if lesson.drop.place != lesson.pickup.place:
            return Issue(
                Severity.ERROR, "H1_SHAPE_DROP", student_id=lesson.student_id,
                detail="STANDARD must drop off at the pickup place",
            )
        return None
    opposite = _DOUBLE_OPPOSITE.get(lesson.pickup.place)
    if opposite is None:
        return Issue(
            Severity.ERROR, "H1_SHAPE_PICKUP", student_id=lesson.student_id,
            detail="DOUBLE pickup must be home or mall",
        )
    if lesson.drop.place != opposite:
        return Issue(
            Severity.ERROR, "H1_SHAPE_DROP", student_id=lesson.student_id,
            detail="DOUBLE must drop off at the opposite place",
        )
    return None


def _check_window_fit(lesson: Lesson, student: Student, settings: Settings) -> Issue | None:
    """H1 Window fit: the lesson's own time lies inside an offered window for its pickup place,
    on the time-step grid (SPEC §4, §6.1)."""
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
        return Issue(
            Severity.ERROR, "H1_WINDOW", student_id=lesson.student_id,
            detail="lesson does not fit inside an offered window",
        )
    return None


def _check_requests(
    schedule: Schedule, requested_counts: dict[str, int] | None,
) -> list[Issue]:
    """H3 Per student: at most one lesson per day, and no more than requested (SPEC §6.1)."""
    issues: list[Issue] = []
    by_student_day: dict[tuple[str, int], int] = defaultdict(int)
    by_student: dict[str, int] = defaultdict(int)
    for lesson in schedule.lessons:
        by_student_day[(lesson.student_id, lesson.day)] += 1
        by_student[lesson.student_id] += 1

    for (student_id, day), count in by_student_day.items():
        if count > 1:
            issues.append(Issue(
                Severity.ERROR, "H3_DOUBLE_BOOKED", student_id=student_id,
                detail=f"{count} lessons on day {day}, at most 1 allowed",
            ))

    if requested_counts is not None:
        for student_id, count in by_student.items():
            requested = requested_counts.get(student_id, 0)
            if count > requested:
                issues.append(Issue(
                    Severity.ERROR, "H3_OVER_REQUESTED", student_id=student_id,
                    detail=f"{count} scheduled, {requested} requested",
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


def _drive_minutes(
    origin: Location, destination: Location, travel_minutes: TravelMinutes, settings: Settings,
) -> float | None:
    """The scaled, whole-minute drive time for one leg (SPEC §5.1 `travel_time_scale`). Scaling
    happens exactly once, here, regardless of which rule needs a drive time."""
    raw = travel_minutes(origin, destination)
    if raw is None:
        return None
    return math.ceil(raw * settings.travel_time_scale)


def _check_transfers(
    schedule: Schedule, settings: Settings, travel_minutes: TravelMinutes,
) -> list[Issue]:
    """H2 unchained transfers: the instructor drives alone, with at least enough time to get
    there plus the buffer (SPEC §6.1). Chained pairs are checked in a later step."""
    issues: list[Issue] = []
    for day, lessons in _by_day(schedule).items():
        for prev, curr in zip(lessons, lessons[1:], strict=False):
            if curr.start < prev.end or curr.chained:
                continue  # overlap is _check_overlap's job; chained pairs come later
            drive = _drive_minutes(prev.drop, curr.pickup, travel_minutes, settings)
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
            leg = _drive_minutes(curr.pickup, prev.drop, travel_minutes, settings)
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
    """H6 Working hours: every lesson, including a chained lesson's first leg, lies entirely
    inside the instructor's working hours for that day (SPEC §6.1, §5.1 `working_hours`). The
    leg is already part of the lesson's own start/end, so no special-casing is needed here."""
    issues: list[Issue] = []
    for lesson in schedule.lessons:
        ranges = settings.ranges_for(lesson.day)
        fits = any(r.start <= lesson.start and lesson.end <= r.end for r in ranges)
        if not fits:
            issues.append(Issue(
                Severity.ERROR, "H6_OUTSIDE_HOURS", student_id=lesson.student_id,
                detail=f"day {lesson.day}: lesson falls outside working hours",
            ))
    return issues


def validate(
    schedule: Schedule,
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes | None = None,
    requested_counts: dict[str, int] | None = None,
    locked_lessons: tuple[Lesson, ...] | None = None,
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

    issues.extend(_check_overlap(schedule))
    issues.extend(_check_chain_consistency(schedule))
    if travel_minutes is not None:
        issues.extend(_check_transfers(schedule, settings, travel_minutes))
        issues.extend(_check_chain_legs(schedule, settings, travel_minutes))
    issues.extend(_check_requests(schedule, requested_counts))
    issues.extend(_check_locked_lessons(schedule, locked_lessons))
    issues.extend(_check_verified_locations(schedule))
    issues.extend(_check_working_hours(schedule, settings))

    # Deterministic order (CLAUDE.md): same input and settings always give the same issue list,
    # regardless of dict/set iteration order inside the individual checks above.
    return sorted(issues, key=lambda issue: (issue.student_id or "", issue.code, issue.detail))
