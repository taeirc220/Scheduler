"""Construction/defaults for the scheduling types used by the solver and rules (SPEC §5, §6).

No rules are checked here (that's test_rules.py) — just that the types hold the right shape.
"""

from scheduler.models import (
    Lesson,
    LessonType,
    Location,
    Place,
    Request,
    Schedule,
    Settings,
    SolveResult,
    Unscheduled,
    WorkingRange,
)


def _settings(**overrides):
    base = {"working_hours": {0: (WorkingRange(8 * 60, 16 * 60),)}}
    base.update(overrides)
    return Settings(**base)


def test_settings_defaults_match_spec_5_1():
    s = _settings()
    assert s.standard_minutes == 60
    assert s.double_minutes == 80
    assert s.time_step_minutes == 5
    assert s.transfer_target_minutes == 7
    assert s.transfer_max_minutes == 10
    assert s.pickup_buffer_minutes == 0
    assert s.travel_time_scale == 1.0
    assert s.first_lesson_weight == 3
    assert s.extra_lesson_weight == 1
    assert s.solver_time_limit_seconds == 60


def test_settings_minutes_for_lesson_type():
    s = _settings()
    assert s.minutes_for(LessonType.STANDARD) == 60
    assert s.minutes_for(LessonType.DOUBLE) == 80


def test_settings_minutes_for_uses_configured_values():
    s = _settings(standard_minutes=45, double_minutes=90)
    assert s.minutes_for(LessonType.STANDARD) == 45
    assert s.minutes_for(LessonType.DOUBLE) == 90


def test_settings_ranges_for_day_off_is_empty():
    s = _settings()
    assert s.ranges_for(0) == (WorkingRange(8 * 60, 16 * 60),)
    assert s.ranges_for(1) == ()  # day missing from working_hours: a day off


def test_settings_working_hours_is_required_not_defaulted():
    # No default is offered for working_hours (SPEC §2): omitting it is a TypeError.
    try:
        Settings()  # type: ignore[call-arg]
    except TypeError:
        pass
    else:
        raise AssertionError("Settings() without working_hours should raise TypeError")


def test_location_defaults_to_verified():
    loc = Location(place=Place.HOME, key="S001:home")
    assert loc.verified is True


def test_location_can_be_unverified():
    loc = Location(place=Place.HOME, key="S001:home", verified=False)
    assert loc.verified is False


def test_lesson_defaults_unchained_and_unlocked():
    pickup = Location(Place.HOME, "S001:home")
    lesson = Lesson(
        student_id="S001",
        day=0,
        start=480,
        end=540,
        lesson_type=LessonType.STANDARD,
        pickup=pickup,
        drop=pickup,
    )
    assert lesson.chained is False
    assert lesson.locked is False


def test_schedule_holds_lessons_tuple():
    pickup = Location(Place.HOME, "S001:home")
    lesson = Lesson("S001", 0, 480, 540, LessonType.STANDARD, pickup, pickup)
    schedule = Schedule(lessons=(lesson,))
    assert schedule.lessons == (lesson,)


def test_request_defaults_to_priority_multiplier_one():
    request = Request(student_id="S001", lesson_type=LessonType.STANDARD)
    assert request.priority_multiplier == 1.0


def test_unscheduled_holds_student_type_and_reason():
    unscheduled = Unscheduled(
        student_id="S001", lesson_type=LessonType.DOUBLE, reason="NO_AVAILABILITY",
    )
    assert unscheduled.student_id == "S001"
    assert unscheduled.lesson_type == LessonType.DOUBLE
    assert unscheduled.reason == "NO_AVAILABILITY"


def test_solve_result_holds_schedule_status_gap_and_unscheduled():
    pickup = Location(Place.HOME, "S001:home")
    lesson = Lesson("S001", 0, 480, 540, LessonType.STANDARD, pickup, pickup)
    unscheduled = Unscheduled("S002", LessonType.STANDARD, "NO_FREE_SLOT")
    result = SolveResult(
        schedule=Schedule((lesson,)),
        status="OPTIMAL",
        objective_gap=0.0,
        unscheduled=(unscheduled,),
    )
    assert result.schedule.lessons == (lesson,)
    assert result.status == "OPTIMAL"
    assert result.objective_gap == 0.0
    assert result.unscheduled == (unscheduled,)
