"""Tests for `validate()` (SPEC §6).

Per-rule tests build a minimal schedule and parsed input by hand. The one integration test at the
end runs against the real anonymised fixture, to check the rules agree with the parser's actual
output and not just with hand-shaped test data.
"""

from pathlib import Path

from scheduler.models import (
    DayHours,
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
    Window,
    WorkingRange,
)
from scheduler.parser import parse_workbook
from scheduler.rules import internal_test_option_for_lesson, validate

HOME = Place.HOME
MALL = Place.MALL
FIXTURE = Path(__file__).parent / "fixtures" / "sample_week_anonymized.xlsx"


_OPEN_DAY = DayHours(0, 24 * 60)


def _settings(**overrides):
    # Every day wide open by default, so tests not about H6 don't need to think about it;
    # H6's own tests override working_hours explicitly.
    base = {"working_hours": {day: _OPEN_DAY for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _student(student_id, windows, **overrides):
    return Student(id=student_id, name="t", row=2, windows=tuple(windows), **overrides)


def _parsed(*students):
    return ParseResult(students=list(students), issues=[])


def _lesson(student_id, day, start, end, lesson_type, pickup_place, drop_place, **overrides):
    defaults = dict(
        student_id=student_id,
        day=day,
        start=start,
        end=end,
        lesson_type=lesson_type,
        pickup=Location(pickup_place, f"{student_id}:{pickup_place.value}"),
        drop=Location(drop_place, f"{student_id}:{drop_place.value}"),
    )
    defaults.update(overrides)
    return Lesson(**defaults)


def _codes(issues: list[Issue]) -> set[str]:
    return {i.code for i in issues}


# --- lesson shape -----------------------------------------------------------------------------


def test_standard_wrong_duration_fails():
    lesson = _lesson("S1", 0, 480, 520, LessonType.STANDARD, HOME, HOME)  # 40 min, not 60
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_DURATION" in _codes(issues)


def test_standard_must_drop_at_pickup_place():
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, MALL)  # wrong: home -> mall
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_DROP" in _codes(issues)


def test_double_home_to_mall_direction_passes_shape():
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, HOME, MALL)  # 80 min
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_DROP" not in _codes(issues)
    assert "H1_SHAPE_PICKUP" not in _codes(issues)


def test_double_mall_to_home_direction_passes_shape():
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, MALL, HOME)  # 80 min
    student = _student("S1", [Window(0, 480, 600, (MALL,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_DROP" not in _codes(issues)
    assert "H1_SHAPE_PICKUP" not in _codes(issues)


def test_double_wrong_direction_fails_shape():
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, HOME, HOME)  # should drop at mall
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_DROP" in _codes(issues)


def test_double_pickup_at_school_drops_at_mall():
    # The instructor's correction: a DOUBLE picked up at school drops at the mall, not home.
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, Place.SCHOOL, MALL)
    student = _student("S1", [Window(0, 480, 600, (Place.SCHOOL,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_PICKUP" not in _codes(issues)
    assert "H1_SHAPE_DROP" not in _codes(issues)


def test_double_pickup_at_school_dropping_at_home_fails_shape():
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, Place.SCHOOL, HOME)  # should be mall
    student = _student("S1", [Window(0, 480, 600, (Place.SCHOOL,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_DROP" in _codes(issues)


def test_standard_pickup_at_school_drops_at_home():
    # The instructor's correction: a STANDARD picked up at school drops at home, not school.
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, Place.SCHOOL, HOME)
    student = _student("S1", [Window(0, 480, 600, (Place.SCHOOL,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_DROP" not in _codes(issues)


def test_standard_pickup_at_school_dropping_at_school_fails_shape():
    lesson = _lesson(
        "S1", 0, 480, 540, LessonType.STANDARD, Place.SCHOOL, Place.SCHOOL,
    )  # should be home, per the correction -- not school -> school
    student = _student("S1", [Window(0, 480, 600, (Place.SCHOOL,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_DROP" in _codes(issues)


# --- H1 window fit -----------------------------------------------------------------------------


def test_30_minute_window_cannot_host_60_minute_lesson():
    # SPEC §12's own example of a required M2 test.
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)  # 60 min
    student = _student("S1", [Window(0, 480, 510, (HOME,))])  # 30-min window
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_WINDOW" in _codes(issues)


def test_exact_fit_window_passes():
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)  # 60 min
    student = _student("S1", [Window(0, 480, 540, (HOME,))])  # exactly 60 min
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_WINDOW" not in _codes(issues)


def test_window_for_wrong_place_fails():
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    student = _student("S1", [Window(0, 480, 600, (MALL,))])  # offers mall, not home
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_WINDOW" in _codes(issues)


def test_start_off_grid_fails():
    lesson = _lesson("S1", 0, 483, 543, LessonType.STANDARD, HOME, HOME)
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings(time_step_minutes=5))
    assert "H1_GRID" in _codes(issues)


def test_lesson_for_unknown_student_is_reported_not_raised():
    lesson = _lesson("GHOST", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    issues = validate(Schedule((lesson,)), _parsed(), _settings())
    assert "H1_UNKNOWN_STUDENT" in _codes(issues)


# --- H3 per student ------------------------------------------------------------------------------


def test_two_lessons_same_day_fails():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S1", 0, 600, 660, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(Schedule(lessons), _parsed(student), _settings())
    assert "H3_DOUBLE_BOOKED" in _codes(issues)


def test_double_lesson_counts_as_one_lesson_that_day():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, HOME, MALL)
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H3_DOUBLE_BOOKED" not in _codes(issues)


def test_same_student_different_days_is_fine():
    student = _student("S1", [
        Window(0, 480, 600, (HOME,)), Window(1, 480, 600, (HOME,)),
    ])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S1", 1, 480, 540, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(Schedule(lessons), _parsed(student), _settings())
    assert "H3_DOUBLE_BOOKED" not in _codes(issues)


def test_any_number_of_lessons_on_different_days_passes():
    """SPEC §6.3: the solver decides how many lessons a student gets (up to one per distinct
    available day) -- there is no separate "requested count" cap any more."""
    student = _student("S1", [
        Window(0, 480, 600, (HOME,)), Window(1, 480, 600, (HOME,)),
    ])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S1", 1, 480, 540, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(Schedule(lessons), _parsed(student), _settings())
    assert "H3_DOUBLE_BOOKED" not in _codes(issues)


# --- H8 max sessions per student per week (SPEC §6.1, added 2026-11-26) ----------------------


def test_default_max_sessions_per_week_is_1():
    student = Student(id="S1", name="t", row=2, windows=())
    assert student.max_sessions_per_week == 1


def test_exceeding_the_default_cap_of_1_fails():
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,)),
    ])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S1", 1, 480, 540, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(Schedule(lessons), _parsed(student), _settings())
    assert "H8_TOO_MANY_SESSIONS_FOR_STUDENT" in _codes(issues)


def test_within_a_raised_cap_passes():
    student = Student(
        id="S1", name="t", row=2,
        windows=(Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,))),
        max_sessions_per_week=2,
    )
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S1", 1, 480, 540, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(Schedule(lessons), _parsed(student), _settings())
    assert "H8_TOO_MANY_SESSIONS_FOR_STUDENT" not in _codes(issues)


def test_a_driving_test_never_counts_toward_a_students_h8_cap():
    """A test block is never a Lesson in schedule.lessons, so it can never trip H8 by itself --
    a student with max 1 and a test can still get their one regular lesson."""
    student = Student(
        id="S1", name="t", row=2, windows=(Window(0, 480, 540, (HOME,)),),
        max_sessions_per_week=1,
    )
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    test = DrivingTest(day=3, test_start=14 * 60, student_ids=("S1",))
    issues = validate(Schedule((lesson,)), _parsed(student), _settings(), driving_tests=(test,))
    assert "H8_TOO_MANY_SESSIONS_FOR_STUDENT" not in _codes(issues)


# --- H7 daily session cap (SPEC §6.1, added 2026-11-25) --------------------------------------


def _lessons_on_day(day, count):
    return tuple(
        _lesson(f"S{i}", day, i * 100, i * 100 + 60, LessonType.STANDARD, HOME, HOME)
        for i in range(count)
    )


def test_8_sessions_in_a_day_passes():
    students = [_student(f"S{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(8)]
    issues = validate(Schedule(_lessons_on_day(0, 8)), _parsed(*students), _settings())
    assert "H7_TOO_MANY_SESSIONS" not in _codes(issues)
    assert "H7_TOO_MANY_EXCEPTION_DAYS" not in _codes(issues)


def test_9_sessions_in_a_day_fails():
    students = [_student(f"S{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(9)]
    issues = validate(Schedule(_lessons_on_day(0, 9)), _parsed(*students), _settings())
    assert "H7_TOO_MANY_SESSIONS" in _codes(issues)


def test_two_days_both_at_8_sessions_fails():
    """At most one day in the week may reach the 8-session exception level."""
    students = [
        _student(f"S{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(8)
    ] + [
        _student(f"T{i}", [Window(1, i * 100, i * 100 + 60, (HOME,))]) for i in range(8)
    ]
    lessons = _lessons_on_day(0, 8) + tuple(
        _lesson(f"T{i}", 1, i * 100, i * 100 + 60, LessonType.STANDARD, HOME, HOME)
        for i in range(8)
    )
    issues = validate(Schedule(lessons), _parsed(*students), _settings())
    assert "H7_TOO_MANY_EXCEPTION_DAYS" in _codes(issues)


def test_one_day_at_8_and_another_at_7_passes():
    students = [
        _student(f"S{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(8)
    ] + [
        _student(f"T{i}", [Window(1, i * 100, i * 100 + 60, (HOME,))]) for i in range(7)
    ]
    lessons = _lessons_on_day(0, 8) + tuple(
        _lesson(f"T{i}", 1, i * 100, i * 100 + 60, LessonType.STANDARD, HOME, HOME)
        for i in range(7)
    )
    issues = validate(Schedule(lessons), _parsed(*students), _settings())
    assert "H7_TOO_MANY_EXCEPTION_DAYS" not in _codes(issues)


def test_a_driving_tests_students_count_as_sessions_toward_the_cap():
    """A 2-student driving test plus 7 regular lessons is 9 sessions that day -- over the cap,
    even though there are only 7 *lessons* in the schedule itself."""
    students = [_student(f"S{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(7)]
    test = DrivingTest(day=0, test_start=20 * 60, student_ids=("S0", "S1"))
    issues = validate(
        Schedule(_lessons_on_day(0, 7)), _parsed(*students), _settings(), driving_tests=(test,),
    )
    assert "H7_TOO_MANY_SESSIONS" in _codes(issues)


# --- H2 overlap and unchained transfers -----------------------------------------------------


def _fixed_travel(minutes):
    """A travel_minutes double that always returns the same raw (unscaled) drive time."""
    return lambda origin, destination: minutes


def test_overlapping_lessons_fail_even_without_travel_minutes():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 500, 560, LessonType.STANDARD, HOME, HOME),  # starts before S1 ends
    )
    issues = validate(Schedule(lessons), _parsed(student, other), _settings())
    assert "H2_OVERLAP" in _codes(issues)


def test_unchained_gap_too_short_fails():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 545, 605, LessonType.STANDARD, HOME, HOME),  # only 5 min gap
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(7),
    )
    assert "H2_GAP_TOO_SHORT" in _codes(issues)


def test_unchained_gap_exactly_enough_passes():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 547, 607, LessonType.STANDARD, HOME, HOME),  # 7-min gap
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(7),
    )
    assert "H2_GAP_TOO_SHORT" not in _codes(issues)


def test_unchained_gap_includes_pickup_buffer():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 547, 607, LessonType.STANDARD, HOME, HOME),  # 7-min gap, no more
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(pickup_buffer_minutes=2),
        travel_minutes=_fixed_travel(7),
    )
    assert "H2_GAP_TOO_SHORT" in _codes(issues)  # needs 7 + 2 = 9 now


def test_travel_minutes_omitted_skips_transfer_checks():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 541, 601, LessonType.STANDARD, HOME, HOME),  # 1-min gap, clearly short
    )
    issues = validate(Schedule(lessons), _parsed(student, other), _settings())
    assert "H2_GAP_TOO_SHORT" not in _codes(issues)
    assert "H2_TRAVEL_UNKNOWN" not in _codes(issues)


def test_travel_minutes_returning_none_is_an_issue_not_an_exception():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 600, 660, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(None),
    )
    assert "H2_TRAVEL_UNKNOWN" in _codes(issues)


def test_travel_time_scale_is_applied_exactly_once():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    # raw drive time is 5 min; scale 2.0 means 10 min is required -- not 5 (unscaled) or
    # 20 (scaled twice).
    lessons_short = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 549, 609, LessonType.STANDARD, HOME, HOME),  # 9-min gap: fails
    )
    issues_short = validate(
        Schedule(lessons_short), _parsed(student, other), _settings(travel_time_scale=2.0),
        travel_minutes=_fixed_travel(5),
    )
    assert "H2_GAP_TOO_SHORT" in _codes(issues_short)

    lessons_ok = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 550, 610, LessonType.STANDARD, HOME, HOME),  # 10-min gap: passes
    )
    issues_ok = validate(
        Schedule(lessons_ok), _parsed(student, other), _settings(travel_time_scale=2.0),
        travel_minutes=_fixed_travel(5),
    )
    assert "H2_GAP_TOO_SHORT" not in _codes(issues_ok)


def test_mall_handover_requires_the_handover_break_not_drive_time():
    """SPEC §6.1/H2 (added 2026-11-25): the previous lesson's drop and this one's pickup are the
    exact same place (both at the mall) -- the minimum gap is handover_break_minutes (default
    5), not the (here, zero) drive time."""
    mall = Location(MALL, "shared:mall")
    student = _student("S1", [Window(0, 480, 800, (MALL,))])
    other = _student("S2", [Window(0, 480, 800, (MALL,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
        _lesson(
            "S2", 0, 543, 603, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall,
        ),  # only 3 min gap -- less than the 5-min handover break
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert "H2_GAP_TOO_SHORT" in _codes(issues)


def test_mall_handover_with_the_full_break_passes():
    mall = Location(MALL, "shared:mall")
    student = _student("S1", [Window(0, 480, 800, (MALL,))])
    other = _student("S2", [Window(0, 480, 800, (MALL,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
        _lesson("S2", 0, 545, 605, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert "H2_GAP_TOO_SHORT" not in _codes(issues)


def test_mall_handover_break_is_configurable():
    mall = Location(MALL, "shared:mall")
    student = _student("S1", [Window(0, 480, 800, (MALL,))])
    other = _student("S2", [Window(0, 480, 800, (MALL,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
        _lesson("S2", 0, 541, 601, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(handover_break_minutes=1),
        travel_minutes=_fixed_travel(0),
    )
    assert "H2_GAP_TOO_SHORT" not in _codes(issues)  # only 1 min needed now


def test_chained_pair_at_the_same_place_is_rejected_as_an_invalid_chain():
    """Fixed bug, 2026-11-30: a chained pair whose pickup and previous drop are the same place
    (e.g. two mall lessons back to back) is a handover, not a chain -- there's no one for
    curr's student to drive anywhere -- so it must be rejected even though the chain leg itself
    (drive from the same place to itself) is a free, trivially-legal 0 minutes."""
    mall = Location(MALL, "shared:mall")
    student = _student("S1", [Window(0, 480, 800, (MALL,))])
    other = _student("S2", [Window(0, 480, 800, (MALL,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
        _lesson(
            "S2", 0, 540, 600, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall,
            chained=True,
        ),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert "H2_CHAIN_AT_SAME_PLACE" in _codes(issues)


def test_different_places_are_not_treated_as_a_handover():
    """Two different locations of the same Place type (two different schools, say) are not a
    handover -- only the exact same place (SPEC §6.1) floors the gap."""
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        # Back to back, 0-minute gap, different students' (different-keyed) homes -- would fail
        # if the 5-min handover floor applied here, but it doesn't since the places differ.
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert "H2_GAP_TOO_SHORT" not in _codes(issues)


# --- H9: at most 2 consecutive sessions without a break (added 2026-11-28) -------------------


def test_three_chained_sessions_in_a_row_is_rejected():
    student1 = _student("S1", [Window(0, 480, 800, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 800, (HOME,))])
    student3 = _student("S3", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
        _lesson("S3", 0, 600, 660, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student1, student2, student3), _settings(),
        travel_minutes=_fixed_travel(0),
    )
    assert "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK" in _codes(issues)


def test_two_chained_sessions_then_a_real_break_is_fine():
    student1 = _student("S1", [Window(0, 480, 800, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 800, (HOME,))])
    student3 = _student("S3", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
        _lesson("S3", 0, 605, 665, LessonType.STANDARD, HOME, HOME),  # exactly 5 min later
    )
    issues = validate(
        Schedule(lessons), _parsed(student1, student2, student3), _settings(),
        travel_minutes=_fixed_travel(0),
    )
    assert "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK" not in _codes(issues)


def test_chained_then_a_too_short_unchained_gap_is_also_rejected():
    """Not just two chains in a row -- any third session, chained or not, that starts under
    the break threshold after a tight pair violates H9."""
    student1 = _student("S1", [Window(0, 480, 800, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 800, (HOME,))])
    student3 = _student("S3", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
        _lesson("S3", 0, 603, 663, LessonType.STANDARD, HOME, HOME),  # only 3 min later
    )
    issues = validate(
        Schedule(lessons), _parsed(student1, student2, student3), _settings(),
        travel_minutes=_fixed_travel(0),
    )
    assert "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK" in _codes(issues)


def test_mall_handovers_already_satisfy_the_break_and_never_trigger_h9():
    """SPEC: "mall handovers already have their 5-minute gap" -- back-to-back handovers, each
    exactly handover_break_minutes apart, must never trip H9."""
    mall = Location(MALL, "shared:mall")
    student1 = _student("S1", [Window(0, 480, 800, (MALL,))])
    student2 = _student("S2", [Window(0, 480, 800, (MALL,))])
    student3 = _student("S3", [Window(0, 480, 800, (MALL,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
        _lesson("S2", 0, 545, 605, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
        _lesson("S3", 0, 610, 670, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall),
    )
    issues = validate(
        Schedule(lessons), _parsed(student1, student2, student3), _settings(),
        travel_minutes=_fixed_travel(0),
    )
    assert "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK" not in _codes(issues)


def test_two_consecutive_lessons_alone_never_trigger_h9():
    """Needs a third session to even be checkable -- two tightly connected sessions on their
    own (the end of a day, say) are exactly what the rule allows."""
    student1 = _student("S1", [Window(0, 480, 800, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student1, student2), _settings(),
        travel_minutes=_fixed_travel(0),
    )
    assert "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK" not in _codes(issues)


# --- Transfer classification (SPEC §6.1/H2, added 2026-11-25) --------------------------------


def test_transfer_info_chained():
    from scheduler.rules import TRANSFER_CHAINED, transfer_info

    prev = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    curr = _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True)
    kind, chained_minutes, solo_minutes = transfer_info(
        prev, curr, _settings(), _fixed_travel(5),
    )
    assert kind == TRANSFER_CHAINED
    assert chained_minutes == 5
    assert solo_minutes is None


def test_transfer_info_handover():
    from scheduler.rules import TRANSFER_HANDOVER, transfer_info

    mall = Location(MALL, "shared:mall")
    prev = _lesson("S1", 0, 480, 540, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall)
    curr = _lesson(
        "S2", 0, 545, 605, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall,
    )
    kind, chained_minutes, solo_minutes = transfer_info(
        prev, curr, _settings(), _fixed_travel(0),
    )
    assert kind == TRANSFER_HANDOVER
    assert chained_minutes is None
    assert solo_minutes is None


def test_transfer_info_handover_even_when_marked_chained():
    """Fixed bug, 2026-11-30: a pair at the exact same place (e.g. two mall lessons back to
    back) must display as a handover -- with its real break, not a free 0-minute chain leg --
    even if `chained` is True (a pre-fix solve, or a manual edit, can still carry that flag)."""
    from scheduler.rules import TRANSFER_HANDOVER, transfer_info

    mall = Location(MALL, "shared:mall")
    prev = _lesson("S1", 0, 480, 540, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall)
    curr = _lesson(
        "S2", 0, 540, 600, LessonType.STANDARD, MALL, MALL, pickup=mall, drop=mall, chained=True,
    )
    kind, chained_minutes, solo_minutes = transfer_info(
        prev, curr, _settings(), _fixed_travel(0),
    )
    assert kind == TRANSFER_HANDOVER
    assert chained_minutes is None
    assert solo_minutes is None


def test_transfer_info_solo():
    from scheduler.rules import TRANSFER_SOLO, transfer_info

    prev = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    curr = _lesson("S2", 0, 550, 610, LessonType.STANDARD, HOME, HOME)
    kind, chained_minutes, solo_minutes = transfer_info(
        prev, curr, _settings(), _fixed_travel(7),
    )
    assert kind == TRANSFER_SOLO
    assert chained_minutes is None
    assert solo_minutes == 7


# --- H2 chained pairs -------------------------------------------------------------------------


def test_first_lesson_of_day_cannot_be_chained():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    lesson = _lesson(
        "S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME, chained=True,
    )
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H2_CHAIN_NOT_CONSECUTIVE" in _codes(issues)


def test_chained_lesson_with_a_gap_before_it_fails():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        # starts 10 min after the previous ends, not exactly when it ends
        _lesson("S2", 0, 550, 610, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert "H2_CHAIN_NOT_CONSECUTIVE" in _codes(issues)


def test_chained_lesson_back_to_back_passes_consistency():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert "H2_CHAIN_NOT_CONSECUTIVE" not in _codes(issues)


def test_chain_leg_within_target_has_no_warning():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(7),
    )
    assert "H2_CHAIN_LEG_OVER_TARGET" not in _codes(issues)
    assert "H2_CHAIN_LEG_TOO_LONG" not in _codes(issues)


def test_chain_leg_over_target_under_max_is_a_warning_not_an_error():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(9),
    )
    warnings = [i for i in issues if i.code == "H2_CHAIN_LEG_OVER_TARGET"]
    assert len(warnings) == 1
    assert warnings[0].severity == Severity.WARNING
    assert "H2_CHAIN_LEG_TOO_LONG" not in _codes(issues)


def test_chain_leg_over_max_is_a_hard_error():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(11),
    )
    errors = [i for i in issues if i.code == "H2_CHAIN_LEG_TOO_LONG"]
    assert len(errors) == 1
    assert errors[0].severity == Severity.ERROR


def test_chain_leg_travel_unknown_is_an_issue_not_an_exception():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 540, 600, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(),
        travel_minutes=_fixed_travel(None),
    )
    assert "H2_TRAVEL_UNKNOWN" in _codes(issues)


def test_double_ending_at_mall_chains_into_mall_pickup_with_zero_leg():
    # SPEC §6.2's mall-chaining example: a DOUBLE dropping at the mall, then a lesson picked up
    # at the mall, chains with a zero-minute leg.
    # DOUBLE_ONLY: a schedule-rule test, not a lesson-type-stage one -- H11 isn't what's
    # being exercised here, so S1's stage just needs to allow the DOUBLE this test gives them.
    student = _student(
        "S1", [Window(0, 480, 800, (HOME,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    other = _student("S2", [Window(0, 480, 800, (MALL,))])
    lessons = (
        _lesson("S1", 0, 480, 560, LessonType.DOUBLE, HOME, MALL),  # drops at the mall
        _lesson("S2", 0, 560, 620, LessonType.STANDARD, MALL, MALL, chained=True),
    )
    issues = validate(
        Schedule(lessons), _parsed(student, other), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert issues == []


# --- H4 locked lessons ------------------------------------------------------------------------


def test_missing_locked_lesson_fails():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locked = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    # the re-solved schedule doesn't contain the locked lesson at all
    issues = validate(
        Schedule(()), _parsed(student), _settings(), locked_lessons=(locked,),
    )
    assert "H4_LOCK_VIOLATED" in _codes(issues)


def test_altered_locked_lesson_fails():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locked = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    moved = _lesson("S1", 0, 490, 550, LessonType.STANDARD, HOME, HOME)  # moved 10 min
    issues = validate(
        Schedule((moved,)), _parsed(student), _settings(), locked_lessons=(locked,),
    )
    assert "H4_LOCK_VIOLATED" in _codes(issues)


def test_respected_locked_lesson_passes():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locked = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    issues = validate(
        Schedule((locked,)), _parsed(student), _settings(), locked_lessons=(locked,),
    )
    assert "H4_LOCK_VIOLATED" not in _codes(issues)


def test_no_locked_lessons_skips_that_check():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    issues = validate(Schedule(()), _parsed(student), _settings())
    assert "H4_LOCK_VIOLATED" not in _codes(issues)


# --- H5 verified location ---------------------------------------------------------------------


def test_unverified_pickup_fails():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    lesson = _lesson(
        "S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME,
        pickup=Location(HOME, "S1:home", verified=False),
        drop=Location(HOME, "S1:home", verified=False),
    )
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H5_UNVERIFIED" in _codes(issues)


def test_unverified_drop_fails():
    lesson = _lesson(
        "S1", 0, 480, 560, LessonType.DOUBLE, HOME, MALL,
        pickup=Location(HOME, "S1:home", verified=True),
        drop=Location(MALL, "mall", verified=False),
    )
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H5_UNVERIFIED" in _codes(issues)


def test_verified_locations_pass():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)  # verified by default
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H5_UNVERIFIED" not in _codes(issues)


# --- H6 working hours (redefined 2026-11-14: both the START and the END are bounded, by
# earliest_start and latest_end respectively. Blocked ranges still fully exclude the lesson's
# interval, independent of these bounds.) ------------------------------------------------------


def test_lesson_inside_working_hours_passes():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    settings = _settings(working_hours={0: DayHours(480, 600)})
    issues = validate(Schedule((lesson,)), _parsed(student), settings)
    assert "H6_OUTSIDE_HOURS" not in _codes(issues)


def test_lesson_starting_before_earliest_start_fails():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    settings = _settings(working_hours={0: DayHours(500, 600)})
    issues = validate(Schedule((lesson,)), _parsed(student), settings)
    assert "H6_OUTSIDE_HOURS" in _codes(issues)


def test_lesson_ending_exactly_at_latest_end_passes():
    student = _student("S1", [Window(0, 400, 600, (HOME,))])
    lesson = _lesson("S1", 0, 460, 520, LessonType.STANDARD, HOME, HOME)
    settings = _settings(working_hours={0: DayHours(400, 520)})  # latest_end == lesson.end
    issues = validate(Schedule((lesson,)), _parsed(student), settings)
    assert "H6_OUTSIDE_HOURS" not in _codes(issues)


def test_lesson_ending_after_latest_end_fails():
    student = _student("S1", [Window(0, 400, 600, (HOME,))])
    lesson = _lesson("S1", 0, 461, 521, LessonType.STANDARD, HOME, HOME)
    settings = _settings(working_hours={0: DayHours(400, 520)})
    issues = validate(Schedule((lesson,)), _parsed(student), settings)
    assert "H6_OUTSIDE_HOURS" in _codes(issues)


def test_lesson_starting_after_latest_end_minus_duration_fails():
    # A lesson that starts late enough that even though it starts before latest_end, its END
    # runs past it -- H6 now catches this (it did not before the 2026-11-14 redefinition).
    student = _student("S1", [Window(0, 400, 600, (HOME,))])
    lesson = _lesson("S1", 0, 500, 560, LessonType.STANDARD, HOME, HOME)
    settings = _settings(working_hours={0: DayHours(400, 520)})
    issues = validate(Schedule((lesson,)), _parsed(student), settings)
    assert "H6_OUTSIDE_HOURS" in _codes(issues)


def test_lesson_overlapping_a_blocked_range_fails():
    student = _student("S1", [Window(0, 480, 700, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    settings = _settings(
        working_hours={0: DayHours(480, 700, blocked=(WorkingRange(500, 560),))},
    )
    issues = validate(Schedule((lesson,)), _parsed(student), settings)
    assert "H6_OUTSIDE_HOURS" in _codes(issues)


def test_lesson_avoiding_a_blocked_range_passes():
    student = _student("S1", [Window(0, 480, 700, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    settings = _settings(
        working_hours={0: DayHours(480, 700, blocked=(WorkingRange(560, 600),))},
    )
    issues = validate(Schedule((lesson,)), _parsed(student), settings)
    assert "H6_OUTSIDE_HOURS" not in _codes(issues)


def test_day_with_no_working_hours_is_a_day_off():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    settings = _settings(working_hours={})
    issues = validate(Schedule((lesson,)), _parsed(student), settings)
    assert "H6_OUTSIDE_HOURS" in _codes(issues)


def test_chained_legs_own_start_still_bounded_by_earliest_start():
    # The chain leg is part of lesson j's own time, so lesson j's START (not its end) is what
    # H6 checks -- a chained lesson starting before earliest_start still fails, even though it
    # starts exactly when the previous lesson ends.
    student = _student("S1", [Window(0, 460, 800, (HOME,))])
    other = _student("S2", [Window(0, 460, 800, (HOME,))])
    lessons = (
        _lesson("S1", 0, 460, 520, LessonType.STANDARD, HOME, HOME),
        _lesson("S2", 0, 520, 580, LessonType.STANDARD, HOME, HOME, chained=True),
    )
    settings = _settings(working_hours={0: DayHours(480, 600)})  # earliest_start == 480
    issues = validate(
        Schedule(lessons), _parsed(student, other), settings, travel_minutes=_fixed_travel(0),
    )
    assert "H6_OUTSIDE_HOURS" in _codes(issues)


def test_valid_schedule_has_no_issues():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert issues == []


# --- driving tests (SPEC §6.x, added 2026-11-11) --------------------------------------------


def test_a_schedule_with_a_driving_test_and_no_other_issues_is_clean():
    settings = _settings()
    student1 = _student("S1", [Window(2, 12 * 60 + 30, 14 * 60 + 45, (MALL,))])
    student2 = _student("S2", [Window(2, 12 * 60 + 30, 14 * 60 + 45, (MALL,))])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1", "S2"))
    issues = validate(
        Schedule(()), _parsed(student1, student2), settings, driving_tests=(test,),
    )
    assert issues == []


def test_two_tests_on_the_same_day_with_overlapping_blocks_is_an_error():
    settings = _settings()
    test1 = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))  # block 13:10-14:45
    test2 = DrivingTest(day=2, test_start=14 * 60 + 30, student_ids=("S2",))  # block 13:40-15:15
    issues = validate(Schedule(()), _parsed(), settings, driving_tests=(test1, test2))
    assert "TEST_OVERLAP" in _codes(issues)
    assert [i for i in issues if i.code == "TEST_OVERLAP"][0].severity == Severity.ERROR


def test_two_tests_on_the_same_day_back_to_back_do_not_overlap():
    settings = _settings()
    test1 = DrivingTest(day=2, test_start=13 * 60, student_ids=("S1",))  # block 12:10-13:45
    test2 = DrivingTest(day=2, test_start=14 * 60 + 40, student_ids=("S2",))  # block 13:50-15:25
    issues = validate(Schedule(()), _parsed(), settings, driving_tests=(test1, test2))
    assert "TEST_OVERLAP" not in _codes(issues)


def test_two_tests_on_different_days_never_overlap_even_at_the_same_clock_time():
    settings = _settings()
    test1 = DrivingTest(day=1, test_start=14 * 60, student_ids=("S1",))
    test2 = DrivingTest(day=2, test_start=14 * 60, student_ids=("S2",))
    issues = validate(Schedule(()), _parsed(), settings, driving_tests=(test1, test2))
    assert "TEST_OVERLAP" not in _codes(issues)


def test_test_outside_working_hours_is_a_warning_not_an_error():
    # A day with no working hours configured at all (e.g. Friday, off by default).
    settings = _settings(working_hours={day: _OPEN_DAY for day in range(5)})  # no day 5
    test = DrivingTest(day=5, test_start=14 * 60, student_ids=("S1",))
    student = _student("S1", [Window(5, 0, 24 * 60, (MALL,))])
    issues = validate(Schedule(()), _parsed(student), settings, driving_tests=(test,))
    matching = [i for i in issues if i.code == "TEST_OUTSIDE_WORKING_HOURS"]
    assert len(matching) == 1
    assert matching[0].severity == Severity.WARNING


def test_test_inside_working_hours_has_no_warning():
    settings = _settings()  # every day wide open
    student = _student("S1", [Window(2, 0, 24 * 60, (MALL,))])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    issues = validate(Schedule(()), _parsed(student), settings, driving_tests=(test,))
    assert "TEST_OUTSIDE_WORKING_HOURS" not in _codes(issues)


def test_test_overlapping_a_blocked_range_is_a_warning():
    blocked_day = DayHours(0, 24 * 60, blocked=(WorkingRange(13 * 60, 15 * 60),))
    settings = _settings(working_hours={
        0: _OPEN_DAY, 1: _OPEN_DAY, 2: blocked_day, 3: _OPEN_DAY, 4: _OPEN_DAY, 5: _OPEN_DAY,
    })
    student = _student("S1", [Window(2, 0, 24 * 60, (MALL,))])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))  # block 13:10-14:45
    issues = validate(Schedule(()), _parsed(student), settings, driving_tests=(test,))
    assert "TEST_OUTSIDE_WORKING_HOURS" in _codes(issues)


def test_test_outside_a_students_own_window_is_a_warning():
    settings = _settings()
    # The student's only window doesn't cover the mall at the test's block time at all.
    student = _student("S1", [Window(2, 0, 60, (MALL,))])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    issues = validate(Schedule(()), _parsed(student), settings, driving_tests=(test,))
    matching = [i for i in issues if i.code == "TEST_OUTSIDE_STUDENT_WINDOW"]
    assert len(matching) == 1
    assert matching[0].severity == Severity.WARNING
    assert matching[0].student_id == "S1"


def test_test_inside_a_students_own_window_has_no_warning():
    settings = _settings()
    student = _student("S1", [Window(2, 12 * 60, 15 * 60, (MALL,))])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    issues = validate(Schedule(()), _parsed(student), settings, driving_tests=(test,))
    assert "TEST_OUTSIDE_STUDENT_WINDOW" not in _codes(issues)


def test_a_students_window_in_a_different_place_than_the_mall_does_not_count():
    settings = _settings()
    student = _student("S1", [Window(2, 0, 24 * 60, (HOME,))])  # covers the time, wrong place
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    issues = validate(Schedule(()), _parsed(student), settings, driving_tests=(test,))
    assert "TEST_OUTSIDE_STUDENT_WINDOW" in _codes(issues)


def test_a_two_student_test_checks_both_students_windows_independently():
    settings = _settings()
    fits = _student("S1", [Window(2, 12 * 60, 15 * 60, (MALL,))])
    does_not_fit = _student("S2", [Window(2, 0, 60, (MALL,))])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1", "S2"))
    issues = validate(Schedule(()), _parsed(fits, does_not_fit), settings, driving_tests=(test,))
    matching = [i for i in issues if i.code == "TEST_OUTSIDE_STUDENT_WINDOW"]
    assert [i.student_id for i in matching] == ["S2"]


def test_a_test_for_a_student_with_no_windows_at_all_has_no_window_warning():
    """SPEC §6.5 (2026-11-25): a walk-in (free-text) test student has no submitted availability
    at all -- "outside their own window" implies a known window being violated, which doesn't
    apply here, unlike a roster student whose stated window the block happens to miss."""
    settings = _settings()
    student = _student("S1", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    issues = validate(Schedule(()), _parsed(student), settings, driving_tests=(test,))
    assert "TEST_OUTSIDE_STUDENT_WINDOW" not in _codes(issues)


def test_a_test_for_a_student_not_in_parsed_is_skipped_not_a_crash():
    settings = _settings()
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("GHOST",))
    issues = validate(Schedule(()), _parsed(), settings, driving_tests=(test,))
    assert "TEST_OUTSIDE_STUDENT_WINDOW" not in _codes(issues)


def test_no_driving_tests_is_the_default_and_adds_no_issues():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert issues == []


# --- internal tests (SPEC §6.7, added 2026-11-27) --------------------------------------------


def test_internal_test_outside_every_window_is_only_a_warning():
    # No window at all for S1 that day -- would be H1_WINDOW (ERROR) for a regular lesson.
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    lesson = _lesson(
        "S1", 1, 900, 1000, LessonType.INTERNAL_TEST, HOME, MALL,
    )
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    window_issues = [i for i in issues if i.code == "H1_WINDOW"]
    assert len(window_issues) == 1
    assert window_issues[0].severity == Severity.WARNING


def test_internal_test_still_on_grid_is_a_hard_rule():
    student = _student("S1", [Window(0, 480, 1000, (HOME,))])
    lesson = _lesson("S1", 0, 481, 581, LessonType.INTERNAL_TEST, HOME, MALL)
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    grid_issues = [i for i in issues if i.code == "H1_GRID"]
    assert len(grid_issues) == 1
    assert grid_issues[0].severity == Severity.ERROR


def test_internal_test_cannot_be_chained_into():
    student1 = _student("S1", [Window(0, 480, 1000, (MALL,))])
    student2 = _student("S2", [Window(0, 480, 1000, (HOME,))])
    prev = _lesson("S1", 0, 480, 540, LessonType.STANDARD, MALL, MALL)
    test_lesson = _lesson(
        "S2", 0, 540, 640, LessonType.INTERNAL_TEST, HOME, MALL, chained=True,
    )
    issues = validate(Schedule((prev, test_lesson)), _parsed(student1, student2), _settings())
    assert "H2_INTERNAL_TEST_NEVER_CHAINED" in _codes(issues)


def test_internal_test_cannot_be_chained_out_of():
    student1 = _student("S1", [Window(0, 480, 1000, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 1000, (HOME,))])
    test_lesson = _lesson("S1", 0, 480, 580, LessonType.INTERNAL_TEST, HOME, MALL)
    after = _lesson(
        "S2", 0, 580, 640, LessonType.STANDARD, MALL, MALL, chained=True,
    )
    issues = validate(Schedule((test_lesson, after)), _parsed(student1, student2), _settings())
    assert "H2_INTERNAL_TEST_NEVER_CHAINED" in _codes(issues)


# --- H10: an internal test's own session must contain its fixed test time (added 2026-11-29,
# instructor report -- critical bug: a session shown with the test after it ended) ------------


def _travel_table(table):
    return lambda origin, destination: table.get((origin.key, destination.key))


def test_internal_test_option_for_lesson_disambiguates_same_day_options():
    """The exact bug: two offered options the same day (15:00 and 16:20) -- a session that
    structurally only fits the 15:00 one must never be matched to the 16:20 one just because
    it comes first/last in the tuple."""
    home = Location(Place.HOME, "home:S1")
    meeting = Location(Place.MALL, "place:meeting")
    mall = Location(Place.MALL, "place:mall")
    travel = _travel_table({
        ("home:S1", "place:meeting"): 30, ("place:meeting", "place:mall"): 45,
    })
    test = InternalTest("S1", (
        InternalTestOption(day=2, test_start=900),  # 15:00
        InternalTestOption(day=2, test_start=980),  # 16:20
    ))
    # 14:30-16:10 (870-970): only the 15:00 option's window (pre=30, post=45, so
    # [earliest 870, latest 870]) actually contains this session's start.
    lesson = Lesson(
        student_id="S1", day=2, start=870, end=970, lesson_type=LessonType.INTERNAL_TEST,
        pickup=home, drop=mall,
    )
    option = internal_test_option_for_lesson(test, lesson, _settings(), meeting, travel)
    assert option is not None
    assert option.test_start == 900


def _internal_test_lesson(student_id, day, start, pickup, drop):
    return Lesson(
        student_id=student_id, day=day, start=start, end=start + 100,
        lesson_type=LessonType.INTERNAL_TEST, pickup=pickup, drop=drop,
    )


def test_internal_test_bounds_pass_for_a_consistent_session():
    home = Location(Place.HOME, "home:S1")
    meeting = Location(Place.MALL, "place:meeting")
    mall = Location(Place.MALL, "place:mall")
    travel = _travel_table({
        ("home:S1", "place:meeting"): 30, ("place:meeting", "place:mall"): 45,
    })
    student = _student("S1", [Window(2, 0, 1440, (Place.HOME,))])
    lesson = _internal_test_lesson("S1", 2, 870, home, mall)  # 14:30-16:10, test at 15:00
    test = InternalTest("S1", (InternalTestOption(day=2, test_start=900),))

    issues = validate(
        Schedule((lesson,)), _parsed(student), _settings(), travel_minutes=travel,
        internal_tests=(test,), internal_test_meeting_point=meeting,
    )
    assert not any(i.code.startswith("H10_") for i in issues)


def test_internal_test_bounds_reject_a_test_time_after_the_session_ends():
    """The actual reported bug, reproduced directly: the *displayed/stored* test time (16:20)
    doesn't fit inside the session the solver actually produced for the *other* option
    (14:30-16:10) -- must be a hard rejection, not merely a display glitch."""
    home = Location(Place.HOME, "home:S1")
    meeting = Location(Place.MALL, "place:meeting")
    mall = Location(Place.MALL, "place:mall")
    travel = _travel_table({
        ("home:S1", "place:meeting"): 30, ("place:meeting", "place:mall"): 45,
    })
    student = _student("S1", [Window(2, 0, 1440, (Place.HOME,))])
    lesson = _internal_test_lesson("S1", 2, 870, home, mall)  # 14:30-16:10
    # Only the 16:20 option exists -- the session above was never actually feasible for it.
    test = InternalTest("S1", (InternalTestOption(day=2, test_start=980),))

    issues = validate(
        Schedule((lesson,)), _parsed(student), _settings(), travel_minutes=travel,
        internal_tests=(test,), internal_test_meeting_point=meeting,
    )
    assert "H10_INTERNAL_TEST_OPTION_MISMATCH" in _codes(issues)


def test_internal_test_bounds_reject_too_little_time_before_the_test():
    home = Location(Place.HOME, "home:S1")
    meeting = Location(Place.MALL, "place:meeting")
    mall = Location(Place.MALL, "place:mall")
    # The drive to the meeting point (40 min) no longer fits before the fixed test time, given
    # this session's own start.
    travel = _travel_table({
        ("home:S1", "place:meeting"): 40, ("place:meeting", "place:mall"): 10,
    })
    student = _student("S1", [Window(2, 0, 1440, (Place.HOME,))])
    lesson = _internal_test_lesson("S1", 2, 870, home, mall)  # 14:30-16:10, test at 15:00
    test = InternalTest("S1", (InternalTestOption(day=2, test_start=900),))

    issues = validate(
        Schedule((lesson,)), _parsed(student), _settings(), travel_minutes=travel,
        internal_tests=(test,), internal_test_meeting_point=meeting,
    )
    assert "H10_INTERNAL_TEST_OPTION_MISMATCH" in _codes(issues) \
        or "H10_INTERNAL_TEST_BOUNDS" in _codes(issues)


# --- H11 lesson-type stage (SPEC §6.1/§6.3, added 2026-12-13) -------------------------------


def test_double_only_student_given_a_standard_lesson_fails():
    student = _student(
        "S1", [Window(0, 480, 600, (HOME,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H11_LESSON_TYPE_STAGE" in _codes(issues)


def test_standard_only_student_given_a_double_lesson_fails():
    student = _student("S1", [Window(0, 480, 800, (HOME,))])  # default: STANDARD_ONLY
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, HOME, MALL)
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H11_LESSON_TYPE_STAGE" in _codes(issues)


def test_transitioning_student_may_get_either_type():
    standard = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    double = _lesson("S1", 1, 480, 560, LessonType.DOUBLE, HOME, MALL)
    student = _student(
        "S1",
        [Window(0, 480, 800, (HOME,)), Window(1, 480, 800, (HOME,))],
        lesson_type_mode=LessonTypeMode.TRANSITIONING,
        max_sessions_per_week=2,
    )
    issues = validate(Schedule((standard, double)), _parsed(student), _settings())
    assert "H11_LESSON_TYPE_STAGE" not in _codes(issues)


def test_matching_stage_and_type_has_no_h11_issue():
    student = _student(
        "S1", [Window(0, 480, 800, (HOME,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, HOME, MALL)
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H11_LESSON_TYPE_STAGE" not in _codes(issues)


# --- manual-edit overrides (SPEC §6.1/§8, added 2026-12-13) ----------------------------------


def test_override_downgrades_a_matching_issue_to_a_warning():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])  # window ends at 540
    # The lesson runs past the student's own window (H1_WINDOW), but this lesson's own
    # override_codes says the instructor already confirmed exactly that.
    lesson = _lesson(
        "S1", 0, 480, 560, LessonType.STANDARD, HOME, HOME, override_codes=("H1_WINDOW",),
    )
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    window_issues = [i for i in issues if i.code == "H1_WINDOW"]
    assert len(window_issues) == 1
    assert window_issues[0].severity == Severity.WARNING


def test_override_on_a_different_students_lesson_does_not_downgrade_this_one():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    other = _student("S2", [Window(0, 480, 800, (HOME,))])
    lesson = _lesson("S1", 0, 480, 560, LessonType.STANDARD, HOME, HOME)  # no override
    other_lesson = _lesson(
        "S2", 0, 600, 660, LessonType.STANDARD, HOME, HOME, override_codes=("H1_WINDOW",),
    )
    issues = validate(Schedule((lesson, other_lesson)), _parsed(student, other), _settings())
    window_issues = [i for i in issues if i.code == "H1_WINDOW" and i.student_id == "S1"]
    assert len(window_issues) == 1
    assert window_issues[0].severity == Severity.ERROR


def test_overlap_is_never_downgraded_even_with_a_matching_override_code():
    # H2_OVERLAP isn't in OVERRIDABLE_CODES at all, so even a (nonsensical) attempt to override
    # it by name must have no effect -- the one rule the instructor can never confirm past.
    student = _student("S1", [Window(0, 480, 800, (HOME,))])
    lessons = (
        _lesson(
            "S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME,
            override_codes=("H2_OVERLAP",),
        ),
        _lesson(
            "S1", 0, 500, 560, LessonType.STANDARD, HOME, HOME,
            override_codes=("H2_OVERLAP",),
        ),
    )
    issues = validate(Schedule(lessons), _parsed(student), _settings())
    overlap_issues = [i for i in issues if i.code == "H2_OVERLAP"]
    assert len(overlap_issues) == 1
    assert overlap_issues[0].severity == Severity.ERROR


def test_override_of_a_daily_session_cap_downgrades_by_day_not_student():
    # H7_TOO_MANY_SESSIONS has no student_id of its own (it's a whole-day count) -- matched by
    # day instead, via whichever lesson that day actually carries the override.
    settings = _settings()
    students = [_student(f"S{i}", [Window(0, 0, 1440, (HOME,))]) for i in range(9)]
    lessons = [
        _lesson(f"S{i}", 0, i * 40, i * 40 + 40, LessonType.STANDARD, HOME, HOME)
        for i in range(8)
    ]
    # the 9th session this day tips it over max_sessions_per_day_exception (8) -- confirmed by
    # the instructor on this one lesson specifically.
    lessons.append(_lesson(
        "S8", 0, 320, 360, LessonType.STANDARD, HOME, HOME,
        override_codes=("H7_TOO_MANY_SESSIONS",),
    ))
    issues = validate(Schedule(tuple(lessons)), _parsed(*students), settings)
    cap_issues = [i for i in issues if i.code == "H7_TOO_MANY_SESSIONS"]
    assert len(cap_issues) == 1
    assert cap_issues[0].severity == Severity.WARNING


# --- integration: the real fixture ---------------------------------------------------------


def test_fixture_schedule_passes_validate():
    """Two real students, each a 60-min STANDARD built from their own actual home availability,
    on two different days. Exercises the parser's real output against validate(), not just
    hand-built test data."""
    parsed = parse_workbook(FIXTURE)
    candidates = (
        (student, option)
        for student in parsed.students
        for option in student.options
        if option.place == HOME and option.end - option.start >= 60
    )

    lessons = []
    used_days: set[int] = set()
    used_students: set[str] = set()
    for student, option in candidates:
        if option.day in used_days or student.id in used_students:
            continue
        pickup = Location(HOME, f"{student.id}:home")
        lessons.append(_lesson(
            student.id, option.day, option.start, option.start + 60,
            LessonType.STANDARD, HOME, HOME, pickup=pickup, drop=pickup,
        ))
        used_days.add(option.day)
        used_students.add(student.id)
        if len(lessons) == 2:
            break

    assert len(lessons) == 2, "fixture sanity: expected at least 2 usable home options"
    issues = validate(Schedule(tuple(lessons)), parsed, _settings())
    assert issues == []
