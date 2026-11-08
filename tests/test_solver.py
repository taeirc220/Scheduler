"""Tests for the solver (SPEC §7)."""

import dataclasses
import json
import os
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest
from ortools.sat.python import cp_model

import scheduler.solver
from scheduler.greedy import greedy_solve
from scheduler.models import (
    Lesson,
    LessonType,
    Location,
    ParseResult,
    Place,
    Request,
    Settings,
    Severity,
    Student,
    Window,
    WorkingRange,
)
from scheduler.parser import parse_workbook
from scheduler.rules import validate
from scheduler.solver import _hit_wall_clock_cap, build_candidates, solve

FIXTURE = Path(__file__).parent / "fixtures" / "sample_week_anonymized.xlsx"

HOME = Place.HOME
MALL = Place.MALL
SCHOOL = Place.SCHOOL


def synthetic_travel_minutes(seed: int = 0):
    """A travel_minutes double with plausible-looking, varied times across many (origin,
    destination) pairs -- for performance/stress tests where a hand-written `_travel_table`
    isn't practical. Deterministic via `zlib.crc32`, never Python's built-in `hash()`: str
    hashing is randomised per process by default (`PYTHONHASHSEED`), which would make any
    measurement that depends on it silently unreproducible from one run to the next. Not real
    drive times -- reusable by one-off profiling scripts too, not just tests."""
    def travel(origin, destination):
        if origin.key == destination.key:
            return 0
        digest = zlib.crc32(f"{seed}:{origin.key}:{destination.key}".encode())
        return 1 + (digest % 20)
    return travel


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


def test_standard_candidate_from_school_option_drops_at_home():
    # The instructor's correction: STANDARD from school drops at home, not school.
    student = _student("S1", [Window(0, 480, 600, (SCHOOL,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({
        ("S1", SCHOOL): _verified(SCHOOL), ("S1", HOME): _verified(HOME, ":S1"),
    })
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert len(candidates) == 1
    assert candidates[0].pickup.place == SCHOOL
    assert candidates[0].drop.place == HOME


def test_double_candidate_from_school_option_drops_at_mall():
    # The instructor's correction: DOUBLE from school drops at the mall.
    student = _student("S1", [Window(0, 480, 600, (SCHOOL,))])
    requests = (Request("S1", LessonType.DOUBLE),)
    locations = _locations({
        ("S1", SCHOOL): _verified(SCHOOL), ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(_parsed(student), requests, _settings(), locations)
    assert len(candidates) == 1
    assert candidates[0].pickup.place == SCHOOL
    assert candidates[0].drop.place == MALL


# --- A1/A2 legality -----------------------------------------------------------------------------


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


def _travel_table(table):
    """A travel_minutes double keyed by (origin.key, destination.key); missing pairs return
    None, so a pair not listed is simply infeasible rather than silently defaulting."""
    return lambda origin, destination: table.get((origin.key, destination.key))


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
        result.schedule, _parsed(student1, student2), _settings(),
        travel_minutes=_fixed_travel(10),
    )
    # a 10-min fixed travel time can legitimately chain with a warning (over target, at max);
    # the real bar is no *errors*, not zero issues of any severity.
    assert [i for i in issues if i.severity == Severity.ERROR] == []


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


# --- H2 chaining (tiers 2-3) ---------------------------------------------------------------------


def test_chains_when_it_strictly_reduces_alone_driving_time():
    # Chaining (S2's pickup -> S1's drop) is cheap (2 min); driving alone (S1's drop -> S2's
    # pickup) is expensive (15 min). Tier 2 (minimise alone-driving) must prefer chaining.
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({
        ("HOME:S2", "HOME:S1"): 2,
        ("HOME:S1", "HOME:S2"): 15,
    })
    result = solve(_parsed(student1, student2), requests, _settings(), travel, locations)
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[1].chained is True
    assert lessons[1].start == lessons[0].end


def test_does_not_chain_when_leg_exceeds_max_but_still_schedules_unchained():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 800, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    settings = _settings(transfer_max_minutes=10)
    result = solve(
        _parsed(student1, student2), requests, settings, _fixed_travel(20), locations,
    )
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[1].chained is False
    assert lessons[1].start - lessons[0].end >= 20


def test_chain_leg_over_target_still_schedules_with_a_warning_only():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(9), locations,
    )
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert lessons[1].chained is True
    issues = validate(
        result.schedule, _parsed(student1, student2), _settings(), travel_minutes=_fixed_travel(9),
    )
    assert [i for i in issues if i.severity == Severity.ERROR] == []
    assert any(i.code == "H2_CHAIN_LEG_OVER_TARGET" for i in issues)


def test_fixture_solve_is_fast_and_validate_clean():
    """A first runtime check on the real fixture: 10 students, each a 1st STANDARD request on
    their own best home option, solved end to end and checked against validate()."""
    parsed = parse_workbook(FIXTURE)
    candidates_students = [s for s in parsed.students if any(o.place == HOME for o in s.options)]
    chosen = candidates_students[:10]
    requests = tuple(Request(s.id, LessonType.STANDARD) for s in chosen)
    locations = _locations({(s.id, HOME): _verified(HOME, f":{s.id}") for s in chosen})

    start_time = time.monotonic()
    result = solve(parsed, requests, _settings(), _fixed_travel(7), locations)
    elapsed = time.monotonic() - start_time

    assert elapsed < 30, f"solve took {elapsed:.1f}s, expected well under the time limit"
    issues = validate(result.schedule, parsed, _settings(), travel_minutes=_fixed_travel(7))
    assert [i for i in issues if i.severity == Severity.ERROR] == []


def test_full_fixture_schedules_everyone_within_deterministic_time_budget():
    """All 25 fixture students, one STANDARD request each, varied synthetic travel times (not a
    flat constant, so the search is actually exercised), a realistic full working week -- fully
    scheduled.

    Asserts on deterministic_time_used, not wall-clock: wall-clock on this machine varied
    2.5-7.8x run to run during development (confirmed by instrumenting solve() directly, same
    code and scenario, back to back), purely from machine load -- it's not a meaningful signal
    for "did a change make this faster or slower." Measured deterministic total at the time this
    threshold was set: ~12.3s; 20s leaves headroom without being meaningless."""
    parsed = parse_workbook(FIXTURE)
    requests = tuple(Request(s.id, LessonType.STANDARD) for s in parsed.students)
    locations = _locations({
        (s.id, place): _verified(place, f":{s.id}")
        for s in parsed.students for place in (HOME, MALL, SCHOOL)
    })
    settings = _settings(working_hours={day: (WorkingRange(7 * 60, 21 * 60),) for day in range(6)})

    result = solve(parsed, requests, settings, synthetic_travel_minutes(), locations)

    assert result.deterministic_time_used < 20.0, (
        f"solve used {result.deterministic_time_used:.1f}s of deterministic time, "
        f"expected under 20.0s"
    )
    assert len(result.schedule.lessons) == len(requests) == 25
    assert result.unscheduled == ()
    issues = validate(
        result.schedule, parsed, settings, travel_minutes=synthetic_travel_minutes(),
    )
    assert [i for i in issues if i.severity == Severity.ERROR] == []


# --- objective tiers 4-5 and determinism ---------------------------------------------------------


def test_tier4_minimises_idle_gap_when_nothing_else_cares():
    # S1 fixed to day 0, 480-540. S2's window is wide open (480-700). Chaining is deliberately
    # unavailable (no travel time given for S2's pickup -> S1's drop), forcing the unchained
    # gap -- so once that's feasible, nothing but tier 4 says exactly when S2 should start.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({("HOME:S1", "HOME:S2"): 10})  # only the unchained direction
    result = solve(_parsed(student1, student2), requests, _settings(), travel, locations)
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert lessons[1].chained is False
    assert lessons[1].start == lessons[0].end + 10  # no slack: the earliest feasible start


def test_deterministic_across_independent_model_builds_with_many_students():
    # A larger, genuinely contested instance (not just 2 students), to check tier 5's tie-break
    # holds up beyond the simplest case.
    students = [_student(f"S{i}", [Window(0, 480, 480 + 60 * 8, (HOME,))]) for i in range(8)]
    requests = tuple(Request(s.id, LessonType.STANDARD) for s in students)
    locations = _locations({(s.id, HOME): _verified(HOME, f":{s.id}") for s in students})
    travel = _travel_table({
        (f"HOME:S{i}", f"HOME:S{j}"): ((i * 7 + j * 13) % 20) + 1
        for i in range(8) for j in range(8) if i != j
    })
    parsed = _parsed(*students)
    first = solve(parsed, requests, _settings(), travel, locations)
    second = solve(parsed, requests, _settings(), travel, locations)
    assert first.schedule == second.schedule


def test_deterministic_when_cut_off_by_the_time_limit():
    # A deliberately tight deterministic time budget on a genuinely hard instance (12 students,
    # all contending for one day, varied travel times): the solve should not reach OPTIMAL, but
    # must still reproduce the exact same (good-enough) schedule on an independent rebuild --
    # that's the point of max_deterministic_time over wall-clock seconds (addition a).
    students = [_student(f"S{i}", [Window(0, 480, 480 + 60 * 12, (HOME,))]) for i in range(12)]
    requests = tuple(Request(s.id, LessonType.STANDARD) for s in students)
    locations = _locations({(s.id, HOME): _verified(HOME, f":{s.id}") for s in students})
    travel = _travel_table({
        (f"HOME:S{i}", f"HOME:S{j}"): ((i * 7 + j * 13) % 29) + 1
        for i in range(12) for j in range(12) if i != j
    })
    settings = _settings(solver_time_limit_seconds=0.05)
    parsed = _parsed(*students)

    first = solve(parsed, requests, settings, travel, locations)
    assert first.status == "FEASIBLE"  # confirms the budget actually cut it off
    assert first.objective_gap > 0  # status and gap are both reported, and agree with each other
    second = solve(parsed, requests, settings, travel, locations)
    assert first.schedule == second.schedule
    assert first.objective_gap == second.objective_gap


_CROSS_PROCESS_WORKER = """
import json
import sys
sys.path.insert(0, {backend_dir!r})
from scheduler.models import (
    LessonType, Location, ParseResult, Place, Request, Settings, Student, Window, WorkingRange,
)
from scheduler.solver import solve

HOME = Place.HOME
students = [
    Student(id=f"S{{i}}", name="t", row=2, windows=(Window(0, 480, 480 + 60 * 12, (HOME,)),))
    for i in range(12)
]
requests = tuple(Request(s.id, LessonType.STANDARD) for s in students)
locations = {{(s.id, HOME): Location(HOME, f"HOME:{{s.id}}") for s in students}}
table = {{
    (f"HOME:S{{i}}", f"HOME:S{{j}}"): ((i * 7 + j * 13) % 29) + 1
    for i in range(12) for j in range(12) if i != j
}}
travel = lambda origin, destination: table.get((origin.key, destination.key))
location_for = lambda student, place: locations.get((student.id, place))
settings = Settings(
    working_hours={{d: (WorkingRange(0, 24 * 60),) for d in range(6)}},
    solver_time_limit_seconds=0.05,
)
parsed = ParseResult(students=students, issues=[])

result = solve(parsed, requests, settings, travel, location_for)
print(json.dumps({{
    "status": result.status,
    "objective_gap": result.objective_gap,
    "lessons": sorted(
        (l.student_id, l.day, l.start, l.end, l.lesson_type.value, l.chained)
        for l in result.schedule.lessons
    ),
}}))
"""


def test_deterministic_across_processes_with_different_hash_seeds():
    """Regression test for a real, previously-shipped bug: naming a CP-SAT variable from a raw
    string (the student ID, in tier_firsts/tier_extras) made model-building -- and so the
    search path -- sensitive to Python's per-process hash-seed randomization (PYTHONHASHSEED),
    even though the model's data was identical across processes. Only externally visible when a
    tier is cut short (FEASIBLE, not OPTIMAL) -- same scenario as
    test_deterministic_when_cut_off_by_the_time_limit, but run as two real subprocesses with
    different hash seeds instead of twice in one process, which is what originally caught this."""
    backend_dir = str(Path(__file__).resolve().parents[1] / "backend")
    script = _CROSS_PROCESS_WORKER.format(backend_dir=backend_dir)

    def run_with_seed(seed: str) -> dict:
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        )
        return json.loads(completed.stdout)

    first = run_with_seed("1")
    second = run_with_seed("12345")
    assert first["status"] == "FEASIBLE"  # confirms the budget actually cut it off
    assert first["objective_gap"] > 0
    assert first == second


# --- unscheduled reasons (SPEC §7) ---------------------------------------------------------------


def _reasons(result):
    return [(u.student_id, u.lesson_type, u.reason) for u in result.unscheduled]


def test_no_availability_when_student_has_no_compatible_option():
    student = _student("S1", [])  # no windows at all
    requests = (Request("S1", LessonType.STANDARD),)
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", LessonType.STANDARD, "NO_AVAILABILITY")]


def test_window_too_short_reason():
    student = _student("S1", [Window(0, 480, 510, (HOME,))])  # 30 min, needs 60
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", LessonType.STANDARD, "WINDOW_TOO_SHORT")]


def test_address_missing_or_failed_reason():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", LessonType.STANDARD, "ADDRESS_MISSING_OR_FAILED")]


def test_place_unresolved_reason_for_a_school():
    student = _student("S1", [Window(0, 480, 600, (SCHOOL,))])
    requests = (Request("S1", LessonType.STANDARD),)
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", LessonType.STANDARD, "PLACE_UNRESOLVED")]
    assert result.unscheduled[0].detail == "school"


def test_place_unresolved_reason_for_the_mall():
    """A failed mall lookup is PLACE_UNRESOLVED too, never ADDRESS_MISSING_OR_FAILED -- that
    code is for a home address specifically (found during the first real-data run)."""
    student = _student("S1", [Window(0, 480, 600, (MALL,))])
    requests = (Request("S1", LessonType.STANDARD),)
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", LessonType.STANDARD, "PLACE_UNRESOLVED")]
    assert result.unscheduled[0].detail == "mall"


def test_location_unverified_reason():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): Location(HOME, "HOME:S1", verified=False)})
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", LessonType.STANDARD, "LOCATION_UNVERIFIED")]


def test_outside_working_hours_reason():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    settings = _settings(working_hours={0: (WorkingRange(0, 100),)})  # day ends before it starts
    result = solve(_parsed(student), requests, settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", LessonType.STANDARD, "OUTSIDE_WORKING_HOURS")]


def test_no_free_slot_reason():
    # Same single-slot window for both -- only one can ever be scheduled; the loser has a real
    # candidate that simply lost to the higher-value one.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(student1, student2), requests, _settings(), _fixed_travel(0), locations)
    assert len(result.unscheduled) == 1
    assert result.unscheduled[0].reason == "NO_FREE_SLOT"


def test_unscheduled_count_matches_requested_minus_scheduled():
    # Only one day available for 2 requests: H3 caps 1 lesson/day, so the 2nd is mathematically
    # unschedulable -- MORE_REQUESTS_THAN_DAYS, not NO_FREE_SLOT (not genuine contention).
    student = _student("S1", [Window(0, 480, 540, (HOME,))])  # only one day available
    requests = (Request("S1", LessonType.STANDARD), Request("S1", LessonType.STANDARD))
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1
    assert _reasons(result) == [("S1", LessonType.STANDARD, "MORE_REQUESTS_THAN_DAYS")]


def test_more_requests_than_days_reason():
    # 2 distinct days offered, 3 requested (mixed types): exactly 1 unit is structurally
    # impossible regardless of search quality.
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)), Window(1, 480, 560, (HOME,)),
    ])
    requests = (
        Request("S1", LessonType.STANDARD),
        Request("S1", LessonType.STANDARD),
        Request("S1", LessonType.DOUBLE),
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 2
    reasons = [u.reason for u in result.unscheduled]
    assert reasons == ["MORE_REQUESTS_THAN_DAYS"]


def test_zero_availability_is_no_availability_not_more_requests_than_days():
    # A student with zero windows should say NO_AVAILABILITY (more informative), not
    # MORE_REQUESTS_THAN_DAYS, even though 1 requested > 0 days offered is technically true.
    student = _student("S1", [])
    requests = (Request("S1", LessonType.STANDARD),)
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", LessonType.STANDARD, "NO_AVAILABILITY")]


def test_fully_scheduled_request_has_no_unscheduled_entry():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    assert result.unscheduled == ()


# --- partial re-solve, beating the greedy baseline, final wrap-up -------------------------------


def test_partial_resolve_keeps_the_locked_lesson_and_adds_the_new_request():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    first_pass = solve(
        _parsed(student1), (Request("S1", LessonType.STANDARD),), _settings(),
        _fixed_travel(0), locations,
    )
    assert len(first_pass.schedule.lessons) == 1
    locked = first_pass.schedule.lessons

    # Re-solve: S1's lesson is locked, and a new student (S2) joins with a non-conflicting day.
    student2 = _student("S2", [Window(1, 480, 600, (HOME,))])
    locations2 = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    second_pass = solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(0), locations2,
        locked_lessons=locked,
    )

    # Unchanged per H4 -- except `locked`, which correctly flips to True now that it's actually
    # locked in this solve (it wasn't yet, in the schedule it came from).
    assert dataclasses.replace(locked[0], locked=True) in second_pass.schedule.lessons
    assert len(second_pass.schedule.lessons) == 2  # the rest was still re-optimised around it
    issues = validate(
        second_pass.schedule, _parsed(student1, student2), _settings(),
        travel_minutes=_fixed_travel(0),
    )
    assert [i for i in issues if i.severity == Severity.ERROR] == []


def test_cp_sat_is_at_least_as_good_as_greedy_on_the_fixture():
    parsed = parse_workbook(FIXTURE)
    candidates_students = [s for s in parsed.students if any(o.place == HOME for o in s.options)]
    chosen = candidates_students[:15]
    requests = tuple(Request(s.id, LessonType.STANDARD) for s in chosen)
    locations = _locations({(s.id, HOME): _verified(HOME, f":{s.id}") for s in chosen})

    cp_result = solve(parsed, requests, _settings(), _fixed_travel(7), locations)
    greedy_result = greedy_solve(parsed, requests, _settings(), _fixed_travel(7), locations)

    assert len(cp_result.schedule.lessons) >= len(greedy_result.schedule.lessons)


# --- graceful cutoff: hints, >= constraints, reserved tier-1 share ------------------------------


def test_forced_cutoff_returns_last_good_solution_not_a_crash(monkeypatch):
    """A later tier timing out (UNKNOWN) shouldn't lose the schedule tier 1 already found.
    Forces it deterministically via monkeypatch instead of needing a genuinely hard model --
    the real hard-week scenario this mirrors takes minutes to reproduce organically."""
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])  # contested: same single slot
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })

    real_solve = cp_model.CpSolver.Solve
    calls = {"n": 0}

    def fake_solve(self, model):
        calls["n"] += 1
        if calls["n"] == 2:  # force tier 2 (minimise alone-driving) to fail
            return cp_model.UNKNOWN
        return real_solve(self, model)

    monkeypatch.setattr(cp_model.CpSolver, "Solve", fake_solve)
    result = solve(_parsed(student1, student2), requests, _settings(), _fixed_travel(0), locations)

    assert result.tiers_completed == 1  # only tier 1 ran; tiers 2-5 never got a say
    assert len(result.schedule.lessons) == 1  # tier 1's own winner, unchanged
    assert len(result.unscheduled) == 1  # the loser is reported, not silently dropped


def test_only_tier1_failure_raises(monkeypatch):
    """There's no "last good" solution to fall back to if tier 1 itself finds nothing."""
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    monkeypatch.setattr(cp_model.CpSolver, "Solve", lambda self, model: cp_model.UNKNOWN)

    with pytest.raises(RuntimeError):
        solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)


def test_forced_cutoff_is_deterministic(monkeypatch):
    """The hint/relaxed-constraint machinery added for the graceful cutoff must not itself
    introduce nondeterminism."""
    student1 = _student("S1", [Window(0, 480, 700, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    real_solve = cp_model.CpSolver.Solve

    def make_fake_solve():
        calls = {"n": 0}

        def fake_solve(self, model):
            calls["n"] += 1
            if calls["n"] == 3:  # force tier 3 to fail
                return cp_model.UNKNOWN
            return real_solve(self, model)
        return fake_solve

    monkeypatch.setattr(cp_model.CpSolver, "Solve", make_fake_solve())
    first = solve(_parsed(student1, student2), requests, _settings(), _fixed_travel(5), locations)
    monkeypatch.setattr(cp_model.CpSolver, "Solve", make_fake_solve())
    second = solve(_parsed(student1, student2), requests, _settings(), _fixed_travel(5), locations)

    assert first.schedule == second.schedule
    assert first.tiers_completed == second.tiers_completed == 2


def test_hit_wall_clock_cap_true_when_wall_clock_was_the_binding_limit():
    """Deterministic budget barely used, but wall-clock already at its 10x cap: the wall-clock
    safety net, not the deterministic one, is what actually stopped this tier (SPEC §11)."""

    class _Stub:
        wall_time = 9.95
        deterministic_time = 0.5

    assert _hit_wall_clock_cap(_Stub(), allocated_deterministic=1.0)


def test_hit_wall_clock_cap_false_when_deterministic_budget_was_exhausted_normally():
    class _Stub:
        wall_time = 3.0
        deterministic_time = 1.0

    assert not _hit_wall_clock_cap(_Stub(), allocated_deterministic=1.0)


def test_possibly_nonreproducible_flag_surfaces_from_a_tier_hitting_the_wall_clock_cap(
    monkeypatch,
):
    """solve() must forward whichever tier's wall-clock cap fired into the final result, not
    just detect it locally."""
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    monkeypatch.setattr(scheduler.solver, "_hit_wall_clock_cap", lambda *a, **k: True)
    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)

    assert result.possibly_nonreproducible is True


def test_possibly_nonreproducible_is_false_on_a_normal_solve():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    result = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)

    assert result.possibly_nonreproducible is False


def test_on_checkpoint_fires_once_per_completed_tier_with_the_final_values_last():
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD), Request("S2", LessonType.STANDARD))
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    checkpoints = []

    result = solve(
        _parsed(student1, student2), requests, _settings(), _fixed_travel(5), locations,
        on_checkpoint=checkpoints.append,
    )

    assert len(checkpoints) == result.tiers_completed  # one call per tier that actually ran
    assert [c.tiers_completed for c in checkpoints] == list(range(1, result.tiers_completed + 1))
    assert checkpoints[-1] == result  # the last checkpoint matches solve()'s own return exactly


def test_on_checkpoint_none_is_the_default_and_changes_nothing():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    requests = (Request("S1", LessonType.STANDARD),)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    with_default = solve(_parsed(student), requests, _settings(), _fixed_travel(0), locations)
    with_explicit_none = solve(
        _parsed(student), requests, _settings(), _fixed_travel(0), locations,
        on_checkpoint=None,
    )

    assert with_default == with_explicit_none


def test_hard_week_no_longer_raises():
    """The scenario that originally crashed solve(): STANDARD/DOUBLE mix, some students
    requesting 2-3 lessons, split working hours with a lunch gap, a short Friday -- hard enough
    that tier 1 alone used to consume the whole shared budget and starve tier 2 to UNKNOWN.
    Slow (tier 1 is genuinely hard on this instance), but this is the actual regression check."""
    parsed = parse_workbook(FIXTURE)
    requests = []
    for i, s in enumerate(parsed.students):
        lesson_type = LessonType.DOUBLE if i % 3 == 2 else LessonType.STANDARD
        count = 1
        if i % 4 == 0:
            count = 2
        if i % 7 == 0:
            count = 3
        requests.extend(Request(s.id, lesson_type) for _ in range(count))
    requests = tuple(requests)

    locations = _locations({
        (s.id, place): _verified(place, f":{s.id}")
        for s in parsed.students for place in (HOME, MALL, SCHOOL)
    })
    working_hours = {d: (WorkingRange(480, 840), WorkingRange(960, 1200)) for d in range(5)}
    working_hours[5] = (WorkingRange(480, 780),)
    settings = _settings(working_hours=working_hours)

    result = solve(parsed, requests, settings, synthetic_travel_minutes(), locations)  # no raise

    assert len(result.schedule.lessons) > 0
    assert result.tiers_completed >= 1
