"""Tests for the solver (SPEC §7).

This step covers candidate generation (`build_candidates`) only -- no optimisation yet. Each
test builds a minimal parsed input and requests by hand.
"""

from scheduler.models import (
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
from scheduler.solver import build_candidates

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
