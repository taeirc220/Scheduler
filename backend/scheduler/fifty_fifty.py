"""The 50/50 mode (SPEC §6.6): an optional comparison, never the default -- roughly half of
DOUBLE-eligible students' lessons as DOUBLE instead of maximising total students scheduled.

Built entirely on top of the existing solver via the already-existing per-student
lesson_type_mode override (SPEC §5.1/§6.3): no solver changes needed. The approach (from the
prototype measured earlier): before solving, assign DOUBLE_ONLY to about half of the AUTO
students whose windows legally fit an 80-minute DOUBLE pickup/drop (most window slack first,
deterministic), STANDARD_ONLY to the rest -- one candidate type per student, so stage 1's
candidate pool stays small. A student the instructor already set to STANDARD_ONLY or
DOUBLE_ONLY is never touched: the ~50% target, like the ratio metric, is only ever computed
over students the instructor left free to decide (SPEC §5.1/§6.3's "respects the per-student
setting" requirement).
"""

from dataclasses import dataclass, replace

from scheduler.models import (
    DrivingTest,
    Lesson,
    LessonType,
    LessonTypeMode,
    ParseResult,
    Settings,
    SolveResult,
    Student,
)
from scheduler.rules import TravelMinutes
from scheduler.solver import Candidate, LocationFor, _classify_option
from scheduler.solver import solve as solve_schedule


def _double_slack(student: Student, settings: Settings, location_for: LocationFor) -> int | None:
    """The most window slack (latest_start - earliest_start) among this student's options that
    legally support an 80-minute DOUBLE pickup/drop -- None if none do."""
    best: int | None = None
    for option in student.options:
        result = _classify_option(option, LessonType.DOUBLE, settings, location_for, student)
        if isinstance(result, Candidate):
            slack = result.latest_start - result.earliest_start
            if best is None or slack > best:
                best = slack
    return best


def assign_5050_modes(
    parsed: ParseResult, settings: Settings, location_for: LocationFor,
) -> tuple[ParseResult, frozenset[str]]:
    """A new ParseResult with about half of the DOUBLE-eligible AUTO students switched to
    DOUBLE_ONLY (most window slack first, deterministic -- ties broken by student ID) and the
    rest of the DOUBLE-eligible AUTO students to STANDARD_ONLY; an AUTO student with no
    DOUBLE-eligible option at all is left AUTO (switching them would change nothing, since no
    DOUBLE candidate could ever exist for them anyway). Also returns the set of student IDs
    *this function* switched to DOUBLE_ONLY, so a repair pass can tell "forced by the 50/50
    assignment" apart from the instructor's own DOUBLE_ONLY setting."""
    slack_by_student: dict[str, int] = {}
    for student in parsed.students:
        if student.lesson_type_mode != LessonTypeMode.AUTO:
            continue
        slack = _double_slack(student, settings, location_for)
        if slack is not None:
            slack_by_student[student.id] = slack

    eligible_ids = sorted(slack_by_student, key=lambda sid: (-slack_by_student[sid], sid))
    half = (len(eligible_ids) + 1) // 2
    double_ids = frozenset(eligible_ids[:half])

    students = []
    for student in parsed.students:
        if student.id in double_ids:
            students.append(replace(student, lesson_type_mode=LessonTypeMode.DOUBLE_ONLY))
        elif student.id in slack_by_student:
            students.append(replace(student, lesson_type_mode=LessonTypeMode.STANDARD_ONLY))
        else:
            students.append(student)
    return ParseResult(students=students, issues=parsed.issues), double_ids


@dataclass(frozen=True)
class FiftyFiftyResult:
    """`result` is the final schedule (after the repair pass, if one ran); `repaired` says
    whether it did."""

    result: SolveResult
    repaired: bool
    forced_double_ids: frozenset[str]


def solve_5050(
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...] = (),
    driving_tests: tuple[DrivingTest, ...] = (),
) -> FiftyFiftyResult:
    """Assigns the 50/50 modes, solves, and repairs once: any student left with zero lessons
    *because* they were forced to DOUBLE_ONLY (not a driving-test exclusion, HAS_TEST, which
    forcing them back to AUTO could never fix) is switched back to AUTO and the whole thing is
    solved again, a single time -- not iteratively, since the instructor's preference (SPEC
    §6.6) is to see a bounded number of solves, not chase a moving target."""
    adjusted, forced_double_ids = assign_5050_modes(parsed, settings, location_for)
    result = solve_schedule(
        adjusted, settings, travel_minutes, location_for, locked_lessons,
        driving_tests=driving_tests,
    )

    reason_by_student = {item.student_id: item.reason for item in result.unscheduled}
    needs_repair = {
        sid for sid in forced_double_ids
        if reason_by_student.get(sid) not in (None, "HAS_TEST")
    }
    if not needs_repair:
        return FiftyFiftyResult(result=result, repaired=False, forced_double_ids=forced_double_ids)

    repaired_students = [
        replace(s, lesson_type_mode=LessonTypeMode.AUTO) if s.id in needs_repair else s
        for s in adjusted.students
    ]
    repaired_parsed = ParseResult(students=repaired_students, issues=adjusted.issues)
    result = solve_schedule(
        repaired_parsed, settings, travel_minutes, location_for, locked_lessons,
        driving_tests=driving_tests,
    )
    return FiftyFiftyResult(
        result=result, repaired=True, forced_double_ids=forced_double_ids - needs_repair,
    )


@dataclass(frozen=True)
class ScheduleMetrics:
    """Comparable numbers for one schedule (SPEC §6.6): `double_ratio` is computed only over
    lessons of students the instructor did *not* set to STANDARD_ONLY (their own setting, read
    from `parsed` -- never the 50/50 run's own temporary override, so both schedules in a
    side-by-side comparison use the same denominator rule). `zero_lesson_student_ids` excludes
    HAS_TEST (SPEC §6.5: not a scheduling failure)."""

    scheduled_count: int
    total_lessons: int
    double_count: int
    double_ratio: float | None
    total_teaching_minutes: int
    zero_lesson_student_ids: tuple[str, ...]


def schedule_metrics(
    result: SolveResult, parsed: ParseResult, settings: Settings,
) -> ScheduleMetrics:
    mode_by_student = {s.id: s.lesson_type_mode for s in parsed.students}
    lessons = result.schedule.lessons
    eligible_lessons = [
        lesson for lesson in lessons
        if mode_by_student.get(lesson.student_id, LessonTypeMode.AUTO)
        != LessonTypeMode.STANDARD_ONLY
    ]
    eligible_double_count = sum(
        1 for lesson in eligible_lessons if lesson.lesson_type == LessonType.DOUBLE
    )
    ratio = eligible_double_count / len(eligible_lessons) if eligible_lessons else None
    return ScheduleMetrics(
        scheduled_count=len({lesson.student_id for lesson in lessons}),
        total_lessons=len(lessons),
        double_count=sum(1 for lesson in lessons if lesson.lesson_type == LessonType.DOUBLE),
        double_ratio=ratio,
        total_teaching_minutes=sum(settings.minutes_for(lesson.lesson_type) for lesson in lessons),
        zero_lesson_student_ids=tuple(
            item.student_id for item in result.unscheduled if item.reason != "HAS_TEST"
        ),
    )
