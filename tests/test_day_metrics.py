"""Tests for per-day/weekly schedule metrics (SPEC §6.2 item 3, added 2026-11-16)."""

from scheduler.day_metrics import break_suggestions, compute_week_metrics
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


# --- Break suggestions (SPEC §8, added 2026-11-30) ----------------------------------------------


def test_break_suggestion_for_the_later_lesson_when_removing_it_closes_the_gap():
    schedule = Schedule((
        _lesson("A", 0, 480, 540),
        _lesson("B", 0, 600, 660),  # 60-min gap after A, and nothing comes after it
    ))
    suggestions = break_suggestions(schedule, _settings())
    assert len(suggestions) == 1
    assert suggestions[0].day == 0
    assert suggestions[0].student_id == "B"
    assert suggestions[0].gap_minutes == 60


def test_break_suggestion_falls_back_to_the_earlier_lesson_when_only_that_closes_it():
    schedule = Schedule((
        _lesson("A", 0, 480, 540),
        _lesson("B", 0, 600, 660),  # removing B alone still leaves a long gap to C
        _lesson("C", 0, 665, 725),
    ))
    suggestions = break_suggestions(schedule, _settings())
    assert len(suggestions) == 1
    assert suggestions[0].student_id == "A"  # the only side that actually closes it


def test_no_break_suggestion_when_removal_would_not_close_the_gap():
    # Removing either A or B still leaves a long gap to/from the other neighbour.
    schedule = Schedule((
        _lesson("A", 0, 480, 540),
        _lesson("B", 0, 600, 660),
        _lesson("C", 0, 900, 960),
    ))
    assert break_suggestions(schedule, _settings()) == ()


def test_no_break_suggestion_for_a_day_with_two_long_gaps():
    schedule = Schedule((
        _lesson("A", 0, 480, 540),
        _lesson("B", 0, 600, 660),
        _lesson("C", 0, 900, 960),
        _lesson("D", 0, 965, 1025),
    ))
    # A->B (60) and C->D has no gap, but B->C (240) is a second long gap this day.
    assert break_suggestions(schedule, _settings()) == ()


def test_a_driving_test_block_is_never_the_suggested_lesson():
    from scheduler.models import Lesson

    mall = Location(Place.MALL, "shared:mall")
    test_block = Lesson(
        student_id="__test__", day=0, start=480, end=540, lesson_type=LessonType.TEST,
        pickup=mall, drop=mall, locked=True,
    )
    schedule = Schedule((test_block, _lesson("B", 0, 600, 660)))
    suggestions = break_suggestions(schedule, _settings())
    assert len(suggestions) == 1
    assert suggestions[0].student_id == "B"  # the test block itself is never suggested


def test_no_break_suggestion_when_the_only_side_that_would_close_it_is_locked():
    from scheduler.models import Lesson

    locked_a = Lesson(
        student_id="A", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_loc("home:A"), drop=_loc("home:A"), locked=True,
    )
    # Removing B alone still leaves a long gap to C (as in the fallback test above), and the
    # side that *would* close it -- A -- is locked, so no suggestion at all, not a fallback.
    schedule = Schedule((locked_a, _lesson("B", 0, 600, 660), _lesson("C", 0, 665, 725)))
    assert break_suggestions(schedule, _settings()) == ()
