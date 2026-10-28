"""Tests for `validate()` (SPEC §6). Built up across M2's steps.

This step covers the lesson-shape check, H1 (window fit) and H3 (per student). Each test builds
a minimal schedule and parsed input by hand; no fixture file or geocoding is needed.
"""

from scheduler.models import (
    Issue,
    Lesson,
    LessonType,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    Student,
    Window,
)
from scheduler.rules import validate

HOME = Place.HOME
MALL = Place.MALL


def _settings(**overrides):
    base = {"working_hours": {0: ()}}
    base.update(overrides)
    return Settings(**base)


def _student(student_id, windows):
    return Student(id=student_id, name="t", row=2, windows=tuple(windows))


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


def test_double_pickup_at_school_fails_shape():
    lesson = _lesson("S1", 0, 480, 560, LessonType.DOUBLE, Place.SCHOOL, HOME)
    student = _student("S1", [Window(0, 480, 600, (Place.SCHOOL,))])
    issues = validate(Schedule((lesson,)), _parsed(student), _settings())
    assert "H1_SHAPE_PICKUP" in _codes(issues)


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


def test_over_requested_count_fails():
    student = _student("S1", [
        Window(0, 480, 600, (HOME,)), Window(1, 480, 600, (HOME,)),
    ])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S1", 1, 480, 540, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(
        Schedule(lessons), _parsed(student), _settings(), requested_counts={"S1": 1},
    )
    assert "H3_OVER_REQUESTED" in _codes(issues)


def test_within_requested_count_passes():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    issues = validate(
        Schedule((lesson,)), _parsed(student), _settings(), requested_counts={"S1": 1},
    )
    assert "H3_OVER_REQUESTED" not in _codes(issues)


def test_requested_counts_omitted_skips_that_check():
    student = _student("S1", [
        Window(0, 480, 600, (HOME,)), Window(1, 480, 600, (HOME,)),
    ])
    lessons = (
        _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME),
        _lesson("S1", 1, 480, 540, LessonType.STANDARD, HOME, HOME),
    )
    issues = validate(Schedule(lessons), _parsed(student), _settings())
    assert "H3_OVER_REQUESTED" not in _codes(issues)


def test_valid_schedule_has_no_issues():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    lesson = _lesson("S1", 0, 480, 540, LessonType.STANDARD, HOME, HOME)
    issues = validate(
        Schedule((lesson,)), _parsed(student), _settings(), requested_counts={"S1": 1},
    )
    assert issues == []
