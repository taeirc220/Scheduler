"""Scheduling rules and the validator (SPEC §6).

`validate()` is the single source of truth (CLAUDE.md): the solver, the UI's live checks and the
tests all call it. No rule is implemented anywhere else.

Built up across M2's steps; this step covers the lesson-shape check, H1 (window fit) and H3 (per
student). H2, H4, H5 and H6 follow in later steps.
"""

from collections import defaultdict

from scheduler.models import (
    Issue,
    Lesson,
    LessonType,
    ParseResult,
    Place,
    Schedule,
    Settings,
    Severity,
    Student,
)

_DOUBLE_OPPOSITE = {Place.HOME: Place.MALL, Place.MALL: Place.HOME}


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


def validate(
    schedule: Schedule,
    parsed: ParseResult,
    settings: Settings,
    requested_counts: dict[str, int] | None = None,
) -> list[Issue]:
    """Check every hard constraint (SPEC §6.1). Returns one `Issue` per violation; an empty list
    means the schedule is valid."""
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

    issues.extend(_check_requests(schedule, requested_counts))

    return issues
