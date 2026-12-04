"""Tests for per-day/weekly schedule metrics (SPEC §6.2 item 3, added 2026-11-16)."""

from scheduler.day_metrics import compute_week_metrics
from scheduler.models import DayHours, LessonType, Location, Place, Schedule, Settings

HOME = Place.HOME


def _settings(**overrides):
    base = {"working_hours": {day: DayHours(0, 24 * 60) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _loc(key):
    return Location(HOME, key)


def _lesson(student_id, day, start, end, chained=False, pickup=None, drop=None):
    from scheduler.models import Lesson
    loc = _loc(f"home:{student_id}")
    return Lesson(
        student_id=student_id, day=day, start=start, end=end, lesson_type=LessonType.STANDARD,
        pickup=pickup or loc, drop=drop or loc, chained=chained,
    )


def _fixed_travel(minutes):
    return lambda origin, destination: minutes


def test_empty_schedule_has_no_days():
    metrics = compute_week_metrics(Schedule(()), _settings(), _fixed_travel(0))
    assert metrics.days == ()
    assert metrics.total_teaching_minutes == 0


def test_single_lesson_day():
    schedule = Schedule((_lesson("S1", 0, 480, 540),))
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(0))
    assert len(metrics.days) == 1
    day = metrics.days[0]
    assert day.day == 0
    assert day.first_start == 480
    assert day.last_end == 540
    assert day.teaching_minutes == 60
    assert day.idle_minutes == 0
    assert day.solo_drive_minutes == 0
    assert day.teaching_share == 1.0


def test_chained_pair_has_no_idle_or_solo_drive():
    schedule = Schedule((
        _lesson("S1", 0, 480, 540),
        _lesson("S2", 0, 540, 600, chained=True),
    ))
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(5))
    day = metrics.days[0]
    assert day.teaching_minutes == 120
    assert day.idle_minutes == 0
    assert day.solo_drive_minutes == 0
    assert day.teaching_share == 1.0  # fully compact: 120 min teaching over a 120 min span


def test_unchained_pair_counts_solo_drive_and_idle():
    # Gap is 30 min; the drive itself takes 10 -- 10 min solo driving, 20 min idle on top.
    schedule = Schedule((
        _lesson("S1", 0, 480, 540),
        _lesson("S2", 0, 570, 630),
    ))
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(10))
    day = metrics.days[0]
    assert day.solo_drive_minutes == 10
    assert day.idle_minutes == 20
    assert day.teaching_minutes == 120
    assert day.first_start == 480
    assert day.last_end == 630
    assert day.teaching_share == 120 / 150


def test_handover_pair_counts_zero_solo_drive_and_the_break_as_idle():
    """SPEC §6.1/H2 (added 2026-11-25): a same-place handover is 0 minutes driving (there's
    nothing to drive), with the 5-minute mandatory break showing up as idle/waiting instead --
    keeping the per-day totals consistent with the Review/export columns that replaced the old
    single, ambiguous "transfer time" figure."""
    mall = Location(Place.MALL, "shared:mall")
    schedule = Schedule((
        _lesson("S1", 0, 480, 540, pickup=mall, drop=mall),
        _lesson("S2", 0, 545, 605, pickup=mall, drop=mall),  # exactly the 5-min handover break
    ))
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(0))
    day = metrics.days[0]
    assert day.solo_drive_minutes == 0
    assert day.idle_minutes == 5


def test_teaching_share_is_none_only_for_a_zero_span_day():
    schedule = Schedule((_lesson("S1", 0, 480, 480),))  # degenerate, never real
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(0))
    assert metrics.days[0].teaching_share is None


def test_multiple_days_sorted_and_totalled():
    schedule = Schedule((
        _lesson("S1", 2, 480, 540),
        _lesson("S2", 0, 480, 540),
    ))
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(0))
    assert [day.day for day in metrics.days] == [0, 2]
    assert metrics.total_teaching_minutes == 120


def test_none_travel_minutes_treats_every_gap_as_pure_idle():
    # No week_routing yet (SPEC §8 edge case) -- drive is unknown, so nothing is charged as
    # solo-driving, but the gap still shows up as idle (it's dead time either way).
    schedule = Schedule((
        _lesson("S1", 0, 480, 540),
        _lesson("S2", 0, 570, 630),
    ))
    metrics = compute_week_metrics(schedule, _settings(), None)
    day = metrics.days[0]
    assert day.solo_drive_minutes == 0
    assert day.idle_minutes == 30


# Break-suggestion tests moved to tests/test_main.py (SPEC §8, reworked 2026-12-01): the
# suggestion logic now needs a real stage-2 reflow (`evaluate_break_removal`), which lives in
# main.py, not here -- this module only computes display metrics from a plain `Schedule`.


# --- a test block's own teaching-minutes credit (SPEC §6.5/§6.7, added 2026-12-04, instructor
# report): only the pre-test lesson(s)/internal-test teaching portion counts, not the whole
# block -- the wait/test/drive-back portion is busy, neither teaching nor idle ---------------


def _test_block(day, start, end, student_count):
    from scheduler.models import Lesson
    mall = Location(Place.MALL, "shared:mall")
    return Lesson(
        student_id=f"__test__{day}_{start}", day=day, start=start, end=end,
        lesson_type=LessonType.TEST, pickup=mall, drop=mall, locked=True,
        test_session_count=student_count,
    )


def test_driving_test_block_credits_only_its_pre_test_lessons_as_teaching():
    # Default settings: test_lesson_minutes=40, so a 1-student block's own 95-minute span
    # (40 pre-test + 10 wait + 45 test/drive-back) credits only 40 minutes of teaching.
    schedule = Schedule((_test_block(0, 480, 575, student_count=1),))
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(0))
    day = metrics.days[0]
    assert day.teaching_minutes == 40
    assert day.idle_minutes == 0  # nothing else that day to be idle against


def test_driving_test_block_credits_both_students_pre_test_lessons():
    # A 2-student block credits 40 minutes each (80 total), still well under its own span.
    schedule = Schedule((_test_block(0, 480, 615, student_count=2),))
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(0))
    assert metrics.days[0].teaching_minutes == 80


def test_internal_test_lesson_credits_only_its_own_teaching_portion():
    from scheduler.models import Lesson

    # Default settings: internal_test_total_minutes=100, internal_test_duration_minutes=25, so
    # the teaching portion is 75 minutes, not the full 100-minute session.
    meeting = Location(Place.MALL, "shared:meeting")
    schedule = Schedule((
        Lesson(
            student_id="S1", day=0, start=480, end=580, lesson_type=LessonType.INTERNAL_TEST,
            pickup=_loc("home:S1"), drop=meeting,
        ),
    ))
    metrics = compute_week_metrics(schedule, _settings(), _fixed_travel(0))
    assert metrics.days[0].teaching_minutes == 75
