"""Tests for the 50/50 mode (SPEC §6.6): an optional comparison, never the default."""

from scheduler.fifty_fifty import (
    assign_5050_modes,
    schedule_metrics,
    solve_5050,
)
from scheduler.models import (
    DayHours,
    DrivingTest,
    Lesson,
    LessonType,
    LessonTypeMode,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    SolveResult,
    Student,
    Unscheduled,
    Window,
)

HOME = Place.HOME
MALL = Place.MALL


def _settings(**overrides):
    base = {"working_hours": {day: DayHours(0, 24 * 60) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _student(student_id, windows, lesson_type_mode=LessonTypeMode.AUTO):
    return Student(
        id=student_id, name="t", row=2, windows=tuple(windows), lesson_type_mode=lesson_type_mode,
    )


def _parsed(*students):
    return ParseResult(students=list(students), issues=[])


def _locations(mapping):
    def lookup(student, place):
        return mapping.get((student.id, place))
    return lookup


def _verified(place, key_suffix=""):
    return Location(place, f"{place.value}{key_suffix}", verified=True)


def _fixed_travel(minutes):
    return lambda origin, destination: minutes


def _home_and_mall(*student_ids):
    """DOUBLE picked up at HOME drops at MALL (A1/A2) -- every DOUBLE-eligibility test needs
    both resolved, not just the pickup place."""
    mapping = {}
    for sid in student_ids:
        mapping[(sid, HOME)] = _verified(HOME, f":{sid}")
        mapping[(sid, MALL)] = _verified(MALL)
    return _locations(mapping)


# --- assign_5050_modes -----------------------------------------------------------------------


def test_assign_5050_modes_splits_eligible_auto_students_roughly_in_half():
    settings = _settings()
    students = [_student(f"S{i}", [Window(0, 0, 200, (HOME,))]) for i in range(4)]
    locations = _home_and_mall(*(s.id for s in students))

    adjusted, double_ids = assign_5050_modes(_parsed(*students), settings, locations)

    modes = {s.lesson_type_mode for s in adjusted.students}
    assert modes == {LessonTypeMode.DOUBLE_ONLY, LessonTypeMode.STANDARD_ONLY}
    assert len(double_ids) == 2  # half of 4


def test_assign_5050_modes_picks_most_window_slack_first():
    settings = _settings()
    # S1 has the most slack (200 minutes of window beyond the 80-minute DOUBLE), S2 the least
    # (exactly 80, zero slack).
    wide = _student("S1", [Window(0, 0, 280, (HOME,))])
    tight = _student("S2", [Window(0, 0, 80, (HOME,))])
    locations = _home_and_mall("S1", "S2")

    _adjusted, double_ids = assign_5050_modes(_parsed(wide, tight), settings, locations)

    assert double_ids == {"S1"}  # half of 2 -- the one with more slack wins


def test_assign_5050_modes_never_touches_an_instructor_set_standard_only():
    settings = _settings()
    student = _student("S1", [Window(0, 0, 200, (HOME,))], LessonTypeMode.STANDARD_ONLY)
    locations = _home_and_mall("S1")

    adjusted, double_ids = assign_5050_modes(_parsed(student), settings, locations)

    assert adjusted.students[0].lesson_type_mode == LessonTypeMode.STANDARD_ONLY
    assert double_ids == frozenset()


def test_assign_5050_modes_never_touches_an_instructor_set_double_only():
    settings = _settings()
    student = _student("S1", [Window(0, 0, 200, (HOME,))], LessonTypeMode.DOUBLE_ONLY)
    locations = _home_and_mall("S1")

    adjusted, double_ids = assign_5050_modes(_parsed(student), settings, locations)

    assert adjusted.students[0].lesson_type_mode == LessonTypeMode.DOUBLE_ONLY
    # Not "forced by us" -- it was already DOUBLE_ONLY before this function ran.
    assert double_ids == frozenset()


def test_assign_5050_modes_leaves_a_non_double_eligible_auto_student_as_auto():
    settings = _settings()
    # A 60-minute window: enough for STANDARD, never for an 80-minute DOUBLE.
    student = _student("S1", [Window(0, 0, 60, (HOME,))])
    locations = _home_and_mall("S1")

    adjusted, double_ids = assign_5050_modes(_parsed(student), settings, locations)

    assert adjusted.students[0].lesson_type_mode == LessonTypeMode.AUTO
    assert double_ids == frozenset()


def test_assign_5050_modes_with_an_odd_count_rounds_the_double_half_up():
    settings = _settings()
    students = [_student(f"S{i}", [Window(0, 0, 200, (HOME,))]) for i in range(3)]
    locations = _home_and_mall(*(s.id for s in students))

    _adjusted, double_ids = assign_5050_modes(_parsed(*students), settings, locations)

    assert len(double_ids) == 2  # ceil(3 / 2)


# --- solve_5050 -------------------------------------------------------------------------------


def test_solve_5050_never_assigns_double_to_a_standard_only_student():
    settings = _settings()
    student = _student("S1", [Window(0, 0, 200, (HOME,))], LessonTypeMode.STANDARD_ONLY)
    locations = _home_and_mall("S1")

    outcome = solve_5050(_parsed(student), settings, _fixed_travel(0), locations)

    assert all(
        lesson.lesson_type == LessonType.STANDARD for lesson in outcome.result.schedule.lessons
    )


def test_solve_5050_keeps_a_double_only_student_as_double():
    settings = _settings()
    student = _student("S1", [Window(0, 0, 200, (HOME,))], LessonTypeMode.DOUBLE_ONLY)
    locations = _home_and_mall("S1")

    outcome = solve_5050(_parsed(student), settings, _fixed_travel(0), locations)

    assert [lesson.lesson_type for lesson in outcome.result.schedule.lessons] == [LessonType.DOUBLE]


def test_solve_5050_does_not_repair_a_forced_double_student_who_fits_fine():
    settings = _settings()
    # Exactly 80 minutes: DOUBLE-eligible with zero slack. The only AUTO student, so the 50/50
    # split (half of 1, rounded up) forces them to DOUBLE_ONLY -- and it fits exactly, so no
    # repair should be needed.
    student = _student("S1", [Window(0, 0, 80, (HOME,))])
    locations = _home_and_mall("S1")

    outcome = solve_5050(_parsed(student), settings, _fixed_travel(0), locations)

    assert outcome.repaired is False
    assert len(outcome.result.schedule.lessons) == 1
    assert outcome.result.schedule.lessons[0].lesson_type == LessonType.DOUBLE


def test_solve_5050_repairs_when_the_forced_double_student_ends_up_unscheduled(monkeypatch):
    # Reproducing a real "forced DOUBLE loses a packing conflict" scenario end-to-end needs a
    # genuinely contested multi-student instance; monkeypatching the inner solve() call lets
    # this test the repair *decision* itself deterministically: first call (the 50/50-adjusted
    # parsed) comes back with the forced student unscheduled, second call (after repair resets
    # them to AUTO) comes back with a lesson for them.
    import scheduler.fifty_fifty as fifty_fifty_module

    settings = _settings()
    student = _student("S1", [Window(0, 0, 80, (HOME,))])
    locations = _home_and_mall("S1")
    home = _verified(HOME, ":S1")

    first_result = _result([], unscheduled=[Unscheduled(student_id="S1", reason="NO_FREE_SLOT")])
    second_result = _result([Lesson("S1", 0, 0, 60, LessonType.STANDARD, home, home)])
    calls = {"n": 0, "modes": []}

    def fake_solve(parsed, *args, **kwargs):
        calls["n"] += 1
        calls["modes"].append(parsed.students[0].lesson_type_mode)
        return first_result if calls["n"] == 1 else second_result

    monkeypatch.setattr(fifty_fifty_module, "solve_schedule", fake_solve)

    outcome = solve_5050(_parsed(student), settings, _fixed_travel(0), locations)

    assert calls["n"] == 2
    assert calls["modes"] == [LessonTypeMode.DOUBLE_ONLY, LessonTypeMode.AUTO]
    assert outcome.repaired is True
    assert outcome.result is second_result
    assert outcome.forced_double_ids == frozenset()  # repaired away, no longer "forced"


def test_solve_5050_does_not_repair_a_has_test_student():
    settings = _settings()
    student = _student("S1", [Window(0, 0, 200, (HOME,))])
    locations = _home_and_mall("S1")
    test = DrivingTest(day=0, test_start=100, student_ids=("S1",))

    outcome = solve_5050(
        _parsed(student), settings, _fixed_travel(0), locations, driving_tests=(test,),
    )

    # S1's only day is the test day itself, so they get no regular lesson regardless of mode --
    # repair (switching back to AUTO) could never fix this, so it must not even attempt to.
    assert outcome.result.schedule.lessons == ()
    assert outcome.repaired is False


def test_solve_5050_respects_locked_lessons():
    settings = _settings()
    student = _student("S1", [Window(0, 0, 200, (HOME,))], LessonTypeMode.STANDARD_ONLY)
    locations = _home_and_mall("S1")
    locked = Lesson(
        student_id="S1", day=0, start=0, end=60, lesson_type=LessonType.STANDARD,
        pickup=_verified(HOME, ":S1"), drop=_verified(HOME, ":S1"), locked=True,
    )

    outcome = solve_5050(
        _parsed(student), settings, _fixed_travel(0), locations, locked_lessons=(locked,),
    )

    assert outcome.result.schedule.lessons[0].locked is True
    assert outcome.result.schedule.lessons[0].start == 0


# --- schedule_metrics -------------------------------------------------------------------------


def _result(lessons, unscheduled=()):
    return SolveResult(
        schedule=Schedule(tuple(lessons)), status="FEASIBLE", objective_gap=0.0,
        unscheduled=tuple(unscheduled), tiers_completed=5, deterministic_time_used=1.0,
        possibly_nonreproducible=False,
    )


def test_schedule_metrics_basic_counts():
    settings = _settings()
    home = _verified(HOME, ":S1")
    lesson = Lesson("S1", 0, 0, 60, LessonType.STANDARD, home, home)
    student = _student("S1", [Window(0, 0, 60, (HOME,))])

    metrics = schedule_metrics(_result([lesson]), _parsed(student), settings)

    assert metrics.scheduled_count == 1
    assert metrics.total_lessons == 1
    assert metrics.double_count == 0
    assert metrics.total_teaching_minutes == 60


def test_schedule_metrics_ratio_excludes_standard_only_students():
    settings = _settings()
    home1, home2 = _verified(HOME, ":S1"), _verified(HOME, ":S2")
    standard_lesson = Lesson("S1", 0, 0, 60, LessonType.STANDARD, home1, home1)
    double_lesson = Lesson("S2", 0, 0, 80, LessonType.DOUBLE, home2, home2)
    standard_only = _student("S1", [], LessonTypeMode.STANDARD_ONLY)
    auto = _student("S2", [])

    metrics = schedule_metrics(
        _result([standard_lesson, double_lesson]), _parsed(standard_only, auto), settings,
    )

    # S1 (STANDARD_ONLY) is excluded from the denominator entirely -- only S2's lesson counts,
    # and it's a DOUBLE, so the ratio is 1.0, not 0.5.
    assert metrics.double_ratio == 1.0
    assert metrics.double_count == 1  # the plain count is unaffected, still counts both lessons


def test_schedule_metrics_ratio_is_none_with_no_eligible_lessons():
    settings = _settings()
    home = _verified(HOME, ":S1")
    lesson = Lesson("S1", 0, 0, 60, LessonType.STANDARD, home, home)
    standard_only = _student("S1", [], LessonTypeMode.STANDARD_ONLY)

    metrics = schedule_metrics(_result([lesson]), _parsed(standard_only), settings)

    assert metrics.double_ratio is None


def test_schedule_metrics_zero_lesson_students_exclude_has_test():
    settings = _settings()
    unscheduled = [
        Unscheduled(student_id="S1", reason="HAS_TEST"),
        Unscheduled(student_id="S2", reason="NO_AVAILABILITY"),
    ]
    metrics = schedule_metrics(_result([], unscheduled), _parsed(), settings)

    assert metrics.zero_lesson_student_ids == ("S2",)
