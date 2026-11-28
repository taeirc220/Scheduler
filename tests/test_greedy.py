"""Tests for the greedy baseline (SPEC §12, M3). Comparison-only; never the production path."""

from scheduler.greedy import greedy_solve
from scheduler.models import (
    DayHours,
    Lesson,
    LessonType,
    Location,
    ParseResult,
    Place,
    Settings,
    Student,
    Window,
)
from scheduler.rules import validate

HOME = Place.HOME
MALL = Place.MALL


def _settings(**overrides):
    base = {"working_hours": {day: DayHours(0, 24 * 60) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _student(student_id, windows, max_sessions_per_week=100):
    # Practically-unlimited cap by default (unlike the real Student model's own default of 1,
    # SPEC §6.1/H8), matching test_solver.py's own _student helper, so tests written before H8
    # existed keep exercising what they always meant to.
    return Student(
        id=student_id, name="t", row=2, windows=tuple(windows),
        max_sessions_per_week=max_sessions_per_week,
    )


def _parsed(*students):
    return ParseResult(students=list(students), issues=[])


def _locations(mapping):
    def lookup(student, place):
        return mapping.get((student.id, place))

    return lookup


def _verified(place, suffix=""):
    return Location(place, f"{place.value}{suffix}", verified=True)


def _fixed_travel(minutes):
    return lambda origin, destination: minutes


def test_single_student_is_scheduled():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = greedy_solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1
    assert result.unscheduled == ()
    assert result.status == "FEASIBLE"


def test_result_passes_validate_cleanly():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = greedy_solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    issues = validate(
        result.schedule, _parsed(student), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert issues == []


def test_chains_when_the_leg_is_legal():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = greedy_solve(_parsed(student1, student2), _settings(), _fixed_travel(5), locations)
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[1].chained is True
    assert lessons[1].start == lessons[0].end


def test_falls_back_to_unchained_when_leg_too_long():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    settings = _settings(transfer_max_minutes=10)
    result = greedy_solve(_parsed(student1, student2), settings, _fixed_travel(20), locations)
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[1].chained is False
    assert lessons[1].start - lessons[0].end >= 20


def test_second_lesson_uses_a_different_day():
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,)),
    ])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = greedy_solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    days = {lesson.day for lesson in result.schedule.lessons}
    assert days == {0, 1}
    assert result.unscheduled == ()


def test_rank_based_passes_prevent_one_student_starving_another():
    # S1 offers day 0 and day 1; S2 offers only day 1 (the same single slot S1 would use for a
    # 2nd lesson). Rank-based passes mean every student's 1st lesson is tried before anyone's
    # 2nd: S1 takes day 0 and S2 takes day 1 in rank 0, so S2 isn't starved by S1 grabbing both
    # of its own days first.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(1, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = greedy_solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)
    counts = {}
    for lesson in result.schedule.lessons:
        counts[lesson.student_id] = counts.get(lesson.student_id, 0) + 1
    assert counts == {"S1": 1, "S2": 1}  # fair: nobody starved, S1's 2nd is the one dropped
    assert result.unscheduled == ()  # S1 still has exactly one lesson -- not "unscheduled"


def test_locked_lesson_is_kept_exactly():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    pickup = _verified(HOME, ":S1")
    locked = Lesson("S1", 0, 480, 540, LessonType.STANDARD, pickup, pickup, locked=True)
    result = greedy_solve(
        _parsed(student), _settings(), _fixed_travel(0), locations, locked_lessons=(locked,),
    )
    assert result.schedule.lessons == (locked,)
    assert result.unscheduled == ()


def test_deterministic_across_runs():
    student1 = _student("S1", [Window(0, 480, 700, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    first = greedy_solve(_parsed(student1, student2), _settings(), _fixed_travel(5), locations)
    second = greedy_solve(_parsed(student1, student2), _settings(), _fixed_travel(5), locations)
    assert first.schedule == second.schedule


def test_never_chains_a_third_session_in_a_row():
    """H9 (added 2026-11-28): a third wide-open student, chained greedily like the first two,
    would be an invalid floor/hint for the real solver's own H9-constrained model -- same
    reasoning as H7/H8/TRANSITIONING. Three students with the same wide-open window and zero
    travel time would otherwise all chain back-to-back; the third must be forced to an
    unchained gap of at least handover_break_minutes instead."""
    student1 = _student("S1", [Window(0, 0, 1440, (HOME,))])
    student2 = _student("S2", [Window(0, 0, 1440, (HOME,))])
    student3 = _student("S3", [Window(0, 0, 1440, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
        ("S3", HOME): _verified(HOME, ":S3"),
    })

    result = greedy_solve(
        _parsed(student1, student2, student3), _settings(), _fixed_travel(0), locations,
    )

    by_student = {lesson.student_id: lesson for lesson in result.schedule.lessons}
    assert by_student["S2"].chained is True  # the first two still chain as before
    assert by_student["S3"].chained is False
    assert by_student["S3"].start - by_student["S2"].end >= 5
    issues = validate(
        result.schedule, _parsed(student1, student2, student3), _settings(),
        travel_minutes=_fixed_travel(0),
    )
    assert issues == []
