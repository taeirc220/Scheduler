"""Construction/defaults for the scheduling types used by the solver and rules (SPEC §5, §6).

No rules are checked here (that's test_rules.py) — just that the types hold the right shape.
"""

from scheduler.models import (
    DayHours,
    DrivingTest,
    Lesson,
    LessonType,
    Location,
    Place,
    Schedule,
    Settings,
    SolveResult,
    Unscheduled,
    WorkingRange,
)


def _settings(**overrides):
    base = {"working_hours": {0: DayHours(8 * 60, 16 * 60)}}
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
    assert s.solver_time_limit_seconds == 60
    assert s.test_lesson_minutes == 40
    assert s.test_wait_minutes == 10
    assert s.test_after_minutes == 45
    assert s.objective_mode == "legacy"
    assert s.solo_drive_cost_per_minute == 2.0
    assert s.idle_cost_per_minute == 0.3
    assert s.day_end_cost_per_minute == 0.08
    assert s.fairness_decay_per_lesson == 0.55
    assert s.fairness_boost_per_missed_week == 0.15
    assert s.fairness_boost_max == 1.0


def test_settings_minutes_for_lesson_type():
    s = _settings()
    assert s.minutes_for(LessonType.STANDARD) == 60
    assert s.minutes_for(LessonType.DOUBLE) == 80


def test_settings_minutes_for_uses_configured_values():
    s = _settings(standard_minutes=45, double_minutes=90)
    assert s.minutes_for(LessonType.STANDARD) == 45
    assert s.minutes_for(LessonType.DOUBLE) == 90


def test_settings_hours_for_day_off_is_none():
    s = _settings()
    assert s.hours_for(0) == DayHours(8 * 60, 16 * 60)
    assert s.hours_for(1) is None  # day missing from working_hours: a day off


def test_day_hours_defaults_to_no_blocked_ranges():
    hours = DayHours(8 * 60, 16 * 60)
    assert hours.blocked == ()


def test_day_hours_can_carry_blocked_ranges():
    hours = DayHours(8 * 60, 16 * 60, blocked=(WorkingRange(12 * 60, 13 * 60),))
    assert hours.blocked == (WorkingRange(12 * 60, 13 * 60),)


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


# --- DrivingTest (SPEC §6.x, added 2026-11-11; timing redefined 2026-11-14) -----------------
#
# The instructor's own worked example: a 14:00 test -> pickup at the mall 12:30 (2 students) or
# 13:10 (1 student), lessons back to back, a 10-minute wait, test 14:00, drop at the mall 14:45.


def test_two_student_test_block_matches_the_instructors_worked_example():
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S001", "S002"))
    settings = _settings()

    assert test.block_start(settings) == 12 * 60 + 30
    assert test.block_end(settings) == 14 * 60 + 45


def test_one_student_test_block_matches_the_instructors_worked_example():
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S001",))
    settings = _settings()

    assert test.block_start(settings) == 13 * 60 + 10
    assert test.block_end(settings) == 14 * 60 + 45


def test_driving_test_block_durations_come_from_settings_not_constants():
    test = DrivingTest(day=0, test_start=600, student_ids=("S001",))
    settings = _settings(
        test_lesson_minutes=30, test_wait_minutes=5, test_after_minutes=50,
    )

    assert test.block_start(settings) == 600 - 5 - 30
    assert test.block_end(settings) == 600 + 50


def test_unscheduled_holds_student_and_reason():
    unscheduled = Unscheduled(student_id="S001", reason="NO_AVAILABILITY")
    assert unscheduled.student_id == "S001"
    assert unscheduled.reason == "NO_AVAILABILITY"


def test_solve_result_holds_schedule_status_gap_and_unscheduled():
    pickup = Location(Place.HOME, "S001:home")
    lesson = Lesson("S001", 0, 480, 540, LessonType.STANDARD, pickup, pickup)
    unscheduled = Unscheduled("S002", "NO_FREE_SLOT")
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
