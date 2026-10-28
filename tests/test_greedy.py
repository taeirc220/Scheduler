"""Tests for the greedy baseline (SPEC §12, M3). Comparison-only; never the production path."""

from scheduler.greedy import greedy_solve
from scheduler.models import (
    Lesson,
    LessonType,
    Location,
    ParseResult,
    Place,
    Request,
    Settings,
    Student,
    Window,
    WorkingRange,
)
from scheduler.rules import validate

HOME = Place.HOME
MALL = Place.MALL


def _settings(**overrides):
    base = {"working_hours": {day: (WorkingRange(0, 24 * 60),) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _student(student_id, windows):
    return Student(id=student_id, name="t", row=2, windows=tuple(windows))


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


def test_single_student_single_request_is_scheduled():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = greedy_solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1
    assert result.unscheduled == ()
    assert result.status == "FEASIBLE"


def test_result_passes_validate_cleanly():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = greedy_solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    issues = validate(
        result.schedule, _parsed(student), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert issues == []


def test_chains_when_the_leg_is_legal():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = greedy_solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(5), locations,
    )
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[1].chained is True
    assert lessons[1].start == lessons[0].end


def test_falls_back_to_unchained_when_leg_too_long():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    settings = _settings(transfer_max_minutes=10)
    result = greedy_solve(
        _parsed(student1, student2), requests, settings, _fixed_travel(20), locations,
    )
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[1].chained is False
    assert lessons[1].start - lessons[0].end >= 20


def test_second_lesson_same_day_moves_to_another_day():
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,)),
    ])
    requests = (Request("S1", LessonType.STANDARD), Request("S1", LessonType.STANDARD))
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = greedy_solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    days = {lesson.day for lesson in result.schedule.lessons}
    assert days == {0, 1}
    assert result.unscheduled == ()


def test_no_feasible_day_reports_no_free_slot():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])  # only one day offered
    requests = (Request("S1", LessonType.STANDARD), Request("S1", LessonType.STANDARD))
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = greedy_solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1
    reasons = [(u.student_id, u.lesson_type, u.reason) for u in result.unscheduled]
    assert reasons == [("S1", LessonType.STANDARD, "NO_FREE_SLOT")]


def test_first_request_priority_over_second_across_students():
    # S1 offers day 0 and day 1; S2 offers only day 1 (the same single slot S1 would use for a
    # 2nd lesson). Rank-based passes mean every student's 1st request is tried before anyone's
    # 2nd: S1 takes day 0 and S2 takes day 1 in pass 0, so S2 isn't starved by S1 grabbing both
    # of its own days first.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(1, 480, 540, (HOME,))])
    requests = (
        Request("S1", LessonType.STANDARD), Request("S1", LessonType.STANDARD),
        Request("S2", LessonType.STANDARD),
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = greedy_solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(0), locations,
    )
    counts = {}
    for lesson in result.schedule.lessons:
        counts[lesson.student_id] = counts.get(lesson.student_id, 0) + 1
    assert counts == {"S1": 1, "S2": 1}  # fair: nobody starved, S1's 2nd is the one dropped
    reasons = [(u.student_id, u.lesson_type, u.reason) for u in result.unscheduled]
    assert reasons == [("S1", LessonType.STANDARD, "NO_FREE_SLOT")]


def test_locked_lesson_is_kept_and_counts_against_requested():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    pickup = _verified(HOME, ":S1")
    locked = Lesson("S1", 0, 480, 540, LessonType.STANDARD, pickup, pickup, locked=True)
    requests = (Request("S1", LessonType.STANDARD),)  # already covered by the lock
    result = greedy_solve(
        _parsed(student), requests, _settings(), _fixed_travel(0), locations,
        locked_lessons=(locked,),
    )
    assert result.schedule.lessons == (locked,)
    assert result.unscheduled == ()


def test_deterministic_across_runs():
    student1 = _student("S1", [Window(0, 480, 700, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    first = greedy_solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(5), locations,
    )
    second = greedy_solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(5), locations,
    )
    assert first.schedule == second.schedule
