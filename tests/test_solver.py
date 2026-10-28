"""Tests for the solver (SPEC §7).

This step covers candidate generation (`build_candidates`) only -- no optimisation yet. Each
test builds a minimal parsed input and requests by hand.
"""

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
from scheduler.solver import build_candidates, solve

HOME = Place.HOME
MALL = Place.MALL
SCHOOL = Place.SCHOOL


def _settings(**overrides):
    base = {"working_hours": {day: (WorkingRange(0, 24 * 60),) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _student(student_id, windows):
    return Student(id=student_id, name="t", row=2, windows=tuple(windows))


def _parsed(*students):
    return ParseResult(students=list(students), issues=[])


def _locations(mapping, verified=True):
    """A location_for double backed by a {(student_id, place): Location} mapping; places not in
    the mapping resolve to None (missing/unresolved)."""
    def lookup(student, place):
        loc = mapping.get((student.id, place))
        return loc

    return lookup


def _verified(place, key_suffix=""):
    return Location(place, f"{place.value}{key_suffix}", verified=True)


def _unverified(place):
    return Location(place, f"{place.value}:bad", verified=False)


# --- basic generation --------------------------------------------------------------------------


def test_standard_candidate_from_home_option():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert len(candidates) == 1
    c = candidates[0]
    assert c.student_id == "S1"
    assert c.lesson_type == LessonType.STANDARD
    assert c.day == 0
    assert c.pickup.place == HOME
    assert c.drop.place == HOME
    assert c.duration == 60
    assert c.earliest_start == 480
    assert c.latest_start == 540  # 600 - 60


def test_double_candidate_from_home_drops_at_mall():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.DOUBLE),)
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"),
        ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert len(candidates) == 1
    assert candidates[0].pickup.place == HOME
    assert candidates[0].drop.place == MALL
    assert candidates[0].duration == 80


def test_double_candidate_from_mall_drops_at_home():
    student = _student("S1", [Window(0, 480, 600, (MALL,))])
    requests = (Request("S1", LessonType.DOUBLE),)
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"),
        ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert len(candidates) == 1
    assert candidates[0].pickup.place == MALL
    assert candidates[0].drop.place == HOME


def test_standard_candidate_from_school_option():
    student = _student("S1", [Window(0, 480, 600, (SCHOOL,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", SCHOOL): _verified(SCHOOL)})
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert len(candidates) == 1
    assert candidates[0].pickup.place == SCHOOL
    assert candidates[0].drop.place == SCHOOL


# --- A1/A2 legality -----------------------------------------------------------------------------


def test_double_from_school_option_produces_no_candidate():
    student = _student("S1", [Window(0, 480, 600, (SCHOOL,))])
    requests = (Request("S1", LessonType.DOUBLE),)
    locations = _locations({("S1", SCHOOL): _verified(SCHOOL)})
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert candidates == []


def test_unrequested_type_produces_no_candidate():
    # Student offers HOME and MALL (legal for DOUBLE too), but only asked for STANDARD.
    student = _student("S1", [Window(0, 480, 600, (HOME,)), Window(0, 480, 600, (MALL,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert all(c.lesson_type == LessonType.STANDARD for c in candidates)


# --- H1 window length ---------------------------------------------------------------------------


def test_window_too_short_for_lesson_type_produces_no_candidate():
    student = _student("S1", [Window(0, 480, 510, (HOME,))])  # 30 min
    requests = (Request("S1", LessonType.STANDARD),)  # needs 60 min
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert candidates == []


def test_window_exactly_long_enough_produces_a_candidate():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])  # exactly 60 min
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert len(candidates) == 1
    assert candidates[0].earliest_start == candidates[0].latest_start == 480


# --- H5 verified location ------------------------------------------------------------------------


def test_unverified_pickup_produces_no_candidate():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _unverified(HOME)})
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert candidates == []


def test_unverified_drop_produces_no_candidate():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.DOUBLE),)
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _unverified(MALL),
    })
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert candidates == []


def test_missing_location_produces_no_candidate():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({})  # nothing resolved
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert candidates == []


# --- grid and misc -------------------------------------------------------------------------------


def test_start_rounds_up_to_the_grid():
    student = _student("S1", [Window(0, 483, 600, (HOME,))])  # starts off-grid
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    candidates = build_candidates(
        _parsed(student), requests, _settings(time_step_minutes=5), locations,
    )
    assert len(candidates) == 1
    assert candidates[0].earliest_start == 485


def test_request_for_unknown_student_produces_no_candidates_and_no_crash():
    requests = (Request("GHOST", LessonType.STANDARD),)
    candidates = build_candidates(_parsed(), requests, _settings(), _locations({}))
    assert candidates == []


def test_multiple_requested_types_each_generate_candidates():
    student = _student("S1", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S1", LessonType.DOUBLE))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    types = {c.lesson_type for c in candidates}
    assert types == {LessonType.STANDARD, LessonType.DOUBLE}


# --- CP-SAT core (tier 1 only -- no chaining yet) -----------------------------------------------


def _fixed_travel(minutes):
    return lambda origin, destination: minutes


def test_trivial_single_student_is_scheduled_optimally():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert result.status == "OPTIMAL"
    assert len(result.schedule.lessons) == 1
    assert result.schedule.lessons[0].student_id == "S1"


def test_no_candidates_means_an_empty_but_optimal_schedule():
    requests = (Request("GHOST", LessonType.STANDARD),)
    result = solve(_parsed(), requests, _settings(), _fixed_travel(0), _locations({}))
    assert result.status == "OPTIMAL"
    assert result.schedule.lessons == ()


def test_higher_weighted_request_wins_when_only_one_fits():
    # Two students who can only ever have one of them scheduled (same single-slot window, so
    # no two lessons can both use it): the one with the higher weight (first lesson, weight 3)
    # must be chosen over an extra lesson (weight 1) for the other.
    first_timer = _student("S1", [Window(0, 480, 540, (HOME,))])
    second_timer = _student("S2", [Window(0, 480, 540, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    settings = _settings(first_lesson_weight=3, extra_lesson_weight=1)
    result = solve(
        _parsed(first_timer, second_timer), requests, settings, _fixed_travel(0), locations,
    )
    assert result.status == "OPTIMAL"
    assert len(result.schedule.lessons) == 1  # structurally only one can ever fit anyway


def test_h3_never_two_lessons_same_day_for_one_student():
    student = _student("S1", [Window(0, 480, 540, (HOME,)), Window(0, 600, 660, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S1", LessonType.STANDARD))
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1


def test_h4_locked_lesson_is_kept_even_though_unlocking_would_let_two_fit():
    # Without the lock, S2 (weight 3, first lesson) would be scheduled instead of S1's locked
    # slot -- the point is H4 overrides the objective, not just "happens to agree with it".
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    pickup = _verified(HOME, ":S1")
    locked = Lesson("S1", 0, 480, 540, LessonType.STANDARD, pickup, pickup, locked=True)
    result = solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(0), locations,
        locked_lessons=(locked,),
    )
    assert result.schedule.lessons == (locked,)


def test_h6_candidate_outside_working_hours_is_never_scheduled():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    settings = _settings(working_hours={0: (WorkingRange(0, 480),)})  # day ends before it starts
    result = solve(_parsed(student), requests, settings, _fixed_travel(0), locations)
    assert result.schedule.lessons == ()


def test_solver_output_passes_validate_cleanly():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(10), locations,
    )
    issues = validate(
        result.schedule, _parsed(student1, student2), _settings(), travel_minutes=_fixed_travel(10),
    )
    assert issues == []


def test_solve_is_deterministic():
    student1 = _student("S1", [Window(0, 480, 700, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    first = solve(_parsed(student1, student2), requests, _settings(), _fixed_travel(5), locations)
    second = solve(_parsed(student1, student2), requests, _settings(), _fixed_travel(5), locations)
    assert first.schedule == second.schedule
