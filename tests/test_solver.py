"""Tests for the solver (SPEC §7)."""

import dataclasses
import json
import os
import subprocess
import sys
import time
import zlib
from collections import defaultdict
from pathlib import Path
from unittest import mock

import pytest
from ortools.sat.python import cp_model

import scheduler.solver
from scheduler.greedy import greedy_solve
from scheduler.models import (
    DayHours,
    DrivingTest,
    InternalTest,
    InternalTestOption,
    Lesson,
    LessonType,
    LessonTypeMode,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    Severity,
    SolveResult,
    Student,
    Unscheduled,
    Window,
    WorkingRange,
)
from scheduler.parser import parse_workbook
from scheduler.rules import internal_test_option_for_lesson, validate
from scheduler.solver import (
    Candidate,
    _hit_wall_clock_cap,
    _Node,
    _solve_stage2,
    build_candidates,
    build_internal_test_candidates,
    solve,
)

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
    base = {"working_hours": {day: DayHours(0, 24 * 60) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _student(
    student_id, windows, lesson_type_mode=LessonTypeMode.STANDARD_ONLY, must_schedule=False,
    max_sessions_per_week=100,
):
    # Defaults to a practically-unlimited cap (unlike the real Student model's own default of
    # 1, SPEC §6.1/H8) so every test written before H8 existed keeps exercising what it always
    # meant to -- "how many lessons can this student get across their available days" -- without
    # being incidentally capped. Tests about H8 itself pass max_sessions_per_week explicitly.
    return Student(
        id=student_id, name="t", row=2, windows=tuple(windows),
        lesson_type_mode=lesson_type_mode, must_schedule=must_schedule,
        max_sessions_per_week=max_sessions_per_week,
    )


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
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.STANDARD,),
    )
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
    student = _student(
        "S1", [Window(0, 480, 600, (HOME,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"),
        ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.DOUBLE,),
    )
    assert len(candidates) == 1
    assert candidates[0].pickup.place == HOME
    assert candidates[0].drop.place == MALL
    assert candidates[0].duration == 80


def test_double_candidate_from_mall_drops_at_home():
    student = _student(
        "S1", [Window(0, 480, 600, (MALL,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"),
        ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.DOUBLE,),
    )
    assert len(candidates) == 1
    assert candidates[0].pickup.place == MALL
    assert candidates[0].drop.place == HOME


def test_standard_candidate_from_school_option_drops_at_home():
    # The instructor's correction: STANDARD from school drops at home, not school.
    student = _student("S1", [Window(0, 480, 600, (SCHOOL,))])
    locations = _locations({
        ("S1", SCHOOL): _verified(SCHOOL), ("S1", HOME): _verified(HOME, ":S1"),
    })
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.STANDARD,),
    )
    assert len(candidates) == 1
    assert candidates[0].pickup.place == SCHOOL
    assert candidates[0].drop.place == HOME


def test_double_candidate_from_school_option_drops_at_mall():
    # The instructor's correction: DOUBLE from school drops at the mall.
    student = _student(
        "S1", [Window(0, 480, 600, (SCHOOL,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    locations = _locations({
        ("S1", SCHOOL): _verified(SCHOOL), ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.DOUBLE,),
    )
    assert len(candidates) == 1
    assert candidates[0].pickup.place == SCHOOL
    assert candidates[0].drop.place == MALL


# --- A1/A2 legality -----------------------------------------------------------------------------


def test_default_lesson_types_includes_both_for_a_transitioning_student():
    # SPEC §6.3 (redefined 2026-11-26): every student's own stage decides, overriding whatever
    # a caller asked for -- TRANSITIONING is the one stage that still builds both types.
    student = _student(
        "S1", [Window(0, 480, 700, (HOME,))], lesson_type_mode=LessonTypeMode.TRANSITIONING,
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(_parsed(student), _settings(), locations)
    types = {c.lesson_type for c in candidates}
    assert types == {LessonType.STANDARD, LessonType.DOUBLE}


def test_lesson_types_filter_restricts_to_what_stage_1_needs():
    student = _student("S1", [Window(0, 480, 700, (HOME,)), Window(0, 480, 700, (MALL,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.STANDARD,),
    )
    assert all(c.lesson_type == LessonType.STANDARD for c in candidates)


# --- H1 window length ---------------------------------------------------------------------------


def test_window_too_short_for_lesson_type_produces_no_candidate():
    student = _student("S1", [Window(0, 480, 510, (HOME,))])  # 30 min
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.STANDARD,),
    )  # needs 60 min
    assert candidates == []


def test_window_exactly_long_enough_produces_a_candidate():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])  # exactly 60 min
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.STANDARD,),
    )
    assert len(candidates) == 1
    assert candidates[0].earliest_start == candidates[0].latest_start == 480


# --- H5 verified location ------------------------------------------------------------------------


def test_unverified_pickup_produces_no_candidate():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _unverified(HOME)})
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.STANDARD,),
    )
    assert candidates == []


def test_unverified_drop_produces_no_candidate():
    student = _student(
        "S1", [Window(0, 480, 600, (HOME,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _unverified(MALL),
    })
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.DOUBLE,),
    )
    assert candidates == []


def test_missing_location_produces_no_candidate():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({})  # nothing resolved
    candidates = build_candidates(
        _parsed(student), _settings(), locations, lesson_types=(LessonType.STANDARD,),
    )
    assert candidates == []


# --- grid and misc -------------------------------------------------------------------------------


def test_start_rounds_up_to_the_grid():
    student = _student("S1", [Window(0, 483, 600, (HOME,))])  # starts off-grid
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    candidates = build_candidates(
        _parsed(student), _settings(time_step_minutes=5), locations,
        lesson_types=(LessonType.STANDARD,),
    )
    assert len(candidates) == 1
    assert candidates[0].earliest_start == 485


def test_empty_parsed_produces_no_candidates():
    candidates = build_candidates(_parsed(), _settings(), _locations({}))
    assert candidates == []


# --- CP-SAT core (fairness tier only -- no chaining yet) ----------------------------------------


def _fixed_travel(minutes):
    return lambda origin, destination: minutes


def _travel_table(table):
    """A travel_minutes double keyed by (origin.key, destination.key); missing pairs return
    None, so a pair not listed is simply infeasible rather than silently defaulting."""
    return lambda origin, destination: table.get((origin.key, destination.key))


def test_trivial_single_student_is_scheduled_optimally():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert result.status == "OPTIMAL"
    assert len(result.schedule.lessons) == 1
    assert result.schedule.lessons[0].student_id == "S1"


def test_no_students_means_an_empty_but_optimal_schedule():
    result = solve(_parsed(), _settings(), _fixed_travel(0), _locations({}))
    assert result.status == "OPTIMAL"
    assert result.schedule.lessons == ()


def test_h3_never_two_lessons_same_day_for_one_student():
    student = _student("S1", [Window(0, 480, 540, (HOME,)), Window(0, 600, 660, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1


def test_h3_allows_one_lesson_per_distinct_day():
    # SPEC §6.3: up to one lesson per distinct available day -- not capped at a fixed count.
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,)), Window(2, 480, 540, (HOME,)),
    ])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 3


# --- H8 max sessions per student per week (SPEC §6.1, added 2026-11-26) ----------------------


def test_h8_default_cap_of_1_limits_a_student_with_several_available_days():
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,)), Window(2, 480, 540, (HOME,)),
    ], max_sessions_per_week=1)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1


def test_h8_raised_cap_allows_more_lessons_up_to_the_cap():
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)), Window(1, 480, 540, (HOME,)), Window(2, 480, 540, (HOME,)),
    ], max_sessions_per_week=2)
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 2


def test_h8_a_driving_test_never_counts_toward_the_cap():
    """SPEC §6.1 (added 2026-11-26): a test block, including its pre-test lesson, is never a
    session for H8 -- a student with max 1 and a test this week can still get one regular
    lesson, on a day before the test."""
    settings = _settings()
    student = _student("S1", [Window(0, 480, 540, (MALL,))], max_sessions_per_week=1)
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    mall = _verified(MALL)
    locations = _locations({("S1", MALL): mall})
    result = solve(
        _parsed(student), settings, _fixed_travel(0), locations, driving_tests=(test,),
    )
    assert len(result.schedule.lessons) == 1
    assert result.schedule.lessons[0].day == 0


# --- H7 daily session cap (SPEC §6.1, added 2026-11-25) --------------------------------------


def test_h7_hard_cap_schedules_at_most_8_sessions_in_a_day():
    """9 fully independent, non-conflicting candidates all wanting the same day -- the hard
    max_sessions_per_day_exception (8) still binds, even though fairness alone would schedule
    all 9."""
    settings = _settings()
    students = [
        _student(f"S{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(9)
    ]
    locations = _locations({
        (s.id, HOME): _verified(HOME, f":{s.id}") for s in students
    })
    result = solve(_parsed(*students), settings, _fixed_travel(0), locations)
    day0 = [lesson for lesson in result.schedule.lessons if lesson.day == 0]
    assert len(day0) == 8  # one of the 9 stays unscheduled, not all 9 squeezed in


def test_h7_at_most_one_day_may_reach_the_8_session_exception():
    """Two days, each independently able to support 9 candidates -- fairness alone would want
    8+8=16, but at most one day may actually reach 8 (the exception level); the other is capped
    at 7, so the achievable total is 15."""
    settings = _settings()
    day0_students = [
        _student(f"A{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(9)
    ]
    day1_students = [
        _student(f"B{i}", [Window(1, i * 100, i * 100 + 60, (HOME,))]) for i in range(9)
    ]
    all_students = day0_students + day1_students
    locations = _locations({
        (s.id, HOME): _verified(HOME, f":{s.id}") for s in all_students
    })
    result = solve(_parsed(*all_students), settings, _fixed_travel(0), locations)
    day0_count = sum(1 for lesson in result.schedule.lessons if lesson.day == 0)
    day1_count = sum(1 for lesson in result.schedule.lessons if lesson.day == 1)
    assert sorted([day0_count, day1_count]) == [7, 8]
    assert len(result.schedule.lessons) == 15


def test_h7_soft_tier_never_drops_a_schedulable_student_to_hit_the_daily_ideal():
    """7 independent, non-conflicting candidates, all only available on the same single day --
    the soft preference for <=6 sessions a day (ideal_sessions_per_day) must never cost a
    student their only schedulable lesson: a 7th lesson is still better than no lesson (SPEC
    §6.1), since the soft tier runs strictly after fairness, which already fixed the count."""
    settings = _settings()
    students = [
        _student(f"S{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(7)
    ]
    locations = _locations({
        (s.id, HOME): _verified(HOME, f":{s.id}") for s in students
    })
    result = solve(_parsed(*students), settings, _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 7


def test_h7_counts_a_driving_test_block_as_sessions_for_its_students():
    """A 2-student driving test counts as 2 sessions on its day -- 7 regular lessons plus the
    test's 2 sessions would be 9, over the 8-session hard cap, so one regular lesson must give
    way."""
    settings = _settings()
    test = DrivingTest(day=0, test_start=20 * 60, student_ids=("T1", "T2"))
    mall = _verified(MALL)
    regular_students = [
        _student(f"S{i}", [Window(0, i * 100, i * 100 + 60, (HOME,))]) for i in range(7)
    ]
    tested_students = [_student("T1", []), _student("T2", [])]
    all_students = regular_students + tested_students
    locations = _locations({
        **{(s.id, HOME): _verified(HOME, f":{s.id}") for s in regular_students},
        ("T1", MALL): mall, ("T2", MALL): mall,
    })
    result = solve(
        _parsed(*all_students), settings, _fixed_travel(0), locations, driving_tests=(test,),
    )
    day0 = [lesson for lesson in result.schedule.lessons if lesson.day == 0]
    assert len(day0) == 6  # 6 regular + the test's 2 sessions = 8, the hard cap


def test_h4_locked_lesson_is_kept_even_though_unlocking_would_let_a_contender_in():
    # Without the lock, S2 could take S1's slot instead -- the point is H4 overrides the
    # objective, not just "happens to agree with it".
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    pickup = _verified(HOME, ":S1")
    locked = Lesson("S1", 0, 480, 540, LessonType.STANDARD, pickup, pickup, locked=True)
    result = solve(
        _parsed(student1, student2), _settings(), _fixed_travel(0), locations,
        locked_lessons=(locked,),
    )
    assert result.schedule.lessons == (locked,)


def test_h4_locked_double_lesson_is_kept_exactly():
    # A lock may be DOUBLE even though stage 1's own candidates are STANDARD-only -- H4 holds
    # whatever was locked, not just what stage 1 would have generated on its own.
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    pickup, drop = _verified(HOME, ":S1"), _verified(MALL)
    locked = Lesson("S1", 0, 480, 560, LessonType.DOUBLE, pickup, drop, locked=True)
    result = solve(
        _parsed(student), _settings(), _fixed_travel(0), locations, locked_lessons=(locked,),
    )
    assert result.schedule.lessons == (locked,)


def test_must_schedule_wins_a_shared_slot_over_the_ordinary_tie_break():
    # S1 and S2 offer the exact same single slot -- only one can ever be scheduled. Without
    # must_schedule, the ordinary deterministic tie-break picks one of them (confirmed below,
    # not assumed); S2.must_schedule=True must flip the outcome to S2 specifically, since
    # "חובה לשבץ" (SPEC §6.2) outranks even the fairness tier, not just the tie-break.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })

    baseline = solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)
    assert len(baseline.schedule.lessons) == 1
    baseline_winner = baseline.schedule.lessons[0].student_id
    loser_id = "S2" if baseline_winner == "S1" else "S1"

    forced = _student(loser_id, [Window(0, 480, 540, (HOME,))], must_schedule=True)
    other = student1 if loser_id == "S2" else student2
    result = solve(_parsed(other, forced), _settings(), _fixed_travel(0), locations)

    assert len(result.schedule.lessons) == 1
    assert result.schedule.lessons[0].student_id == loser_id


def test_must_schedule_is_soft_never_blocks_the_solve():
    # A forced student with zero candidates at all (no verified location) must not make the
    # whole solve fail -- they simply end up unscheduled, with the ordinary §7 reason, while
    # everyone else is scheduled normally.
    forced = _student("S1", [Window(0, 480, 540, (HOME,))], must_schedule=True)
    other = _student("S2", [Window(0, 480, 540, (HOME,))])
    locations = _locations({("S2", HOME): _verified(HOME, ":S2")})  # S1's home never resolves

    result = solve(_parsed(forced, other), _settings(), _fixed_travel(0), locations)

    assert [lesson.student_id for lesson in result.schedule.lessons] == ["S2"]
    assert [u.student_id for u in result.unscheduled] == ["S1"]


def test_must_schedule_with_a_feasible_candidate_adds_no_extra_tier():
    """Fixed 2026-12-06 (instructor report): marking more students must_schedule used to cost
    an extra tier sharing the fairness budget pool (a real extra `Solve()` call) even when that
    student had an easy, uncontested candidate -- degrading the whole week's schedule for zero
    behavioral gain. "חובה לשבץ" is now a hard constraint baked into the model at build time
    (`must_schedule_hard_ids`) whenever a quick feasibility probe confirms it's safe, so it adds
    no separate tier at all: `tiers_total` must be identical to the plain run, and the forced
    student must still get scheduled."""
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 605, 665, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })

    plain = solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)

    forced1 = _student("S1", [Window(0, 480, 540, (HOME,))], must_schedule=True)
    with_forced = solve(_parsed(forced1, student2), _settings(), _fixed_travel(0), locations)

    assert with_forced.tiers_total == plain.tiers_total
    assert any(lesson.student_id == "S1" for lesson in with_forced.schedule.lessons)


def test_must_schedule_falls_back_to_soft_tier_when_hard_constraints_are_infeasible_together():
    """Two students both marked must_schedule, but H3 (<=1 lesson/day) and each having only one
    shared day/window means hard-constraining both `first_lesson_y == 1` at once is infeasible.
    The solve must still succeed (never fail because of must_schedule, per the instructor's own
    requirement) -- it should fall back to the soft, capped tier for the whole must-schedule
    set, scheduling at least one of the two rather than finding nothing at all."""
    same_window = [Window(0, 480, 540, (HOME,))]
    student1 = _student("S1", same_window, must_schedule=True)
    student2 = _student("S2", same_window, must_schedule=True)
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })

    result = solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)

    assert len(result.schedule.lessons) >= 1


def test_h6_candidate_outside_working_hours_is_never_scheduled():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    # latest_start (100) is well before the student's window even opens (480) -- H6, not H1.
    settings = _settings(working_hours={0: DayHours(0, 100)})
    result = solve(_parsed(student), settings, _fixed_travel(0), locations)
    assert result.schedule.lessons == ()


def test_solver_output_passes_validate_cleanly():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(student1, student2), _settings(), _fixed_travel(10), locations)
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
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    first = solve(_parsed(student1, student2), _settings(), _fixed_travel(5), locations)
    second = solve(_parsed(student1, student2), _settings(), _fixed_travel(5), locations)
    assert first.schedule == second.schedule


# --- H2 chaining (tiers 2-3) ---------------------------------------------------------------------


def test_chains_when_it_strictly_reduces_alone_driving_time():
    # Chaining (S2's pickup -> S1's drop) is cheap (2 min); driving alone (S1's drop -> S2's
    # pickup) is expensive (15 min). The alone-driving tier must prefer chaining.
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({
        ("HOME:S2", "HOME:S1"): 2,
        ("HOME:S1", "HOME:S2"): 15,
    })
    result = solve(_parsed(student1, student2), _settings(), travel, locations)
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[1].chained is True
    assert lessons[1].start == lessons[0].end


def test_does_not_chain_when_leg_exceeds_max_but_still_schedules_unchained():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 800, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    settings = _settings(transfer_max_minutes=10)
    result = solve(_parsed(student1, student2), settings, _fixed_travel(20), locations)
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[1].chained is False
    assert lessons[1].start - lessons[0].end >= 20


def test_chain_leg_over_target_still_schedules_with_a_warning_only():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(student1, student2), _settings(), _fixed_travel(9), locations)
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert lessons[1].chained is True
    issues = validate(
        result.schedule, _parsed(student1, student2), _settings(), travel_minutes=_fixed_travel(9),
    )
    assert [i for i in issues if i.severity == Severity.ERROR] == []
    assert any(i.code == "H2_CHAIN_LEG_OVER_TARGET" for i in issues)


def test_fixture_solve_is_fast_and_validate_clean():
    """A first runtime check on the real fixture: 10 students, each on their own best home
    option, solved end to end and checked against validate()."""
    parsed = parse_workbook(FIXTURE)
    candidates_students = [s for s in parsed.students if any(o.place == HOME for o in s.options)]
    chosen = _parsed(*candidates_students[:10])
    locations = _locations({(s.id, HOME): _verified(HOME, f":{s.id}") for s in chosen.students})

    start_time = time.monotonic()
    result = solve(chosen, _settings(), _fixed_travel(7), locations)
    elapsed = time.monotonic() - start_time

    assert elapsed < 30, f"solve took {elapsed:.1f}s, expected well under the time limit"
    issues = validate(result.schedule, chosen, _settings(), travel_minutes=_fixed_travel(7))
    assert [i for i in issues if i.severity == Severity.ERROR] == []


def test_full_fixture_solves_within_deterministic_time_budget():
    """All 25 fixture students, varied synthetic travel times (not a flat constant, so the
    search is actually exercised), a realistic full working week. SPEC §6.3: the solver decides
    count/type itself, so "everyone gets exactly one lesson" is no longer the expected outcome
    (some may get more, some none, depending on fairness/contention) -- this checks the solve
    completes within budget and the result is clean, not full coverage.

    Asserts on deterministic_time_used, not wall-clock: wall-clock on this machine varied
    2.5-7.8x run to run during development (confirmed by instrumenting solve() directly, same
    code and scenario, back to back), purely from machine load -- it's not a meaningful signal
    for "did a change make this faster or slower." The budget check allows ~2x a single stage
    1 budget, not 1x: SPEC §6.2's "best of two" fragility fix runs stage 1 twice (unhinted, then
    greedy-hinted) and reports their summed deterministic time, by design (the user-facing cost
    of no longer regressing below greedy on some inputs)."""
    parsed = parse_workbook(FIXTURE)
    locations = _locations({
        (s.id, place): _verified(place, f":{s.id}")
        for s in parsed.students for place in (HOME, MALL, SCHOOL)
    })
    settings = _settings(working_hours={day: DayHours(7 * 60, 21 * 60) for day in range(6)})

    result = solve(parsed, settings, synthetic_travel_minutes(), locations)

    assert result.deterministic_time_used < 2 * settings.solver_time_limit_seconds + 5, (
        f"solve used {result.deterministic_time_used:.1f}s of deterministic time, "
        f"expected well under 2x the {settings.solver_time_limit_seconds}s budget "
        f"(stage 1 runs twice: unhinted, then greedy-hinted)"
    )
    assert len(result.schedule.lessons) > 0
    issues = validate(
        result.schedule, parsed, settings, travel_minutes=synthetic_travel_minutes(),
    )
    assert [i for i in issues if i.severity == Severity.ERROR] == []


# --- objective tiers 4-5 and determinism ---------------------------------------------------------


def test_tier4_minimises_idle_gap_when_nothing_else_cares():
    # S1 fixed to day 0, 480-540. S2's window is wide open (480-700). Chaining is deliberately
    # unavailable (no travel time given for S2's pickup -> S1's drop), forcing the unchained
    # gap -- so once that's feasible, nothing but the idle tier says exactly when S2 should start.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({("HOME:S1", "HOME:S2"): 10})  # only the unchained direction
    result = solve(_parsed(student1, student2), _settings(), travel, locations)
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert lessons[1].chained is False
    assert lessons[1].start == lessons[0].end + 10  # no slack: the earliest feasible start


def test_deterministic_across_independent_model_builds_with_many_students():
    # A larger, genuinely contested instance (not just 2 students), to check the tie-break tier
    # holds up beyond the simplest case.
    students = [_student(f"S{i}", [Window(0, 480, 480 + 60 * 8, (HOME,))]) for i in range(8)]
    locations = _locations({(s.id, HOME): _verified(HOME, f":{s.id}") for s in students})
    travel = _travel_table({
        (f"HOME:S{i}", f"HOME:S{j}"): ((i * 7 + j * 13) % 20) + 1
        for i in range(8) for j in range(8) if i != j
    })
    parsed = _parsed(*students)
    first = solve(parsed, _settings(), travel, locations)
    second = solve(parsed, _settings(), travel, locations)
    assert first.schedule == second.schedule


def test_deterministic_when_cut_off_by_the_time_limit():
    # A deliberately tight deterministic time budget on a genuinely hard instance (16 students,
    # each contending for either of two days, varied travel times): the solve should not reach
    # OPTIMAL, but must still reproduce the exact same (good-enough) schedule on an independent
    # rebuild -- that's the point of max_deterministic_time over wall-clock seconds. (Spread
    # across two days, not all 12 on one: SPEC §6.1's H7 daily session cap, added 2026-11-25,
    # made a single-day version of this scenario trivial to solve to OPTIMAL instantly.)
    students = [
        _student(f"S{i}", [
            Window(0, 480, 480 + 60 * 16, (HOME,)), Window(1, 480, 480 + 60 * 16, (HOME,)),
        ])
        for i in range(16)
    ]
    locations = _locations({(s.id, HOME): _verified(HOME, f":{s.id}") for s in students})
    travel = _travel_table({
        (f"HOME:S{i}", f"HOME:S{j}"): ((i * 7 + j * 13) % 29) + 1
        for i in range(16) for j in range(16) if i != j
    })
    settings = _settings(solver_time_limit_seconds=0.05)
    parsed = _parsed(*students)

    first = solve(parsed, settings, travel, locations)
    assert first.status == "FEASIBLE"  # confirms the budget actually cut it off
    assert first.objective_gap > 0  # status and gap are both reported, and agree with each other
    second = solve(parsed, settings, travel, locations)
    assert first.schedule == second.schedule
    assert first.objective_gap == second.objective_gap


_CROSS_PROCESS_WORKER = """
import json
import sys
sys.path.insert(0, {backend_dir!r})
from scheduler.models import (
    DayHours, LessonType, Location, ParseResult, Place, Settings, Student, Window,
)
from scheduler.solver import solve

HOME = Place.HOME
students = [
    Student(id=f"S{{i}}", name="t", row=2, windows=(
        Window(0, 480, 480 + 60 * 16, (HOME,)), Window(1, 480, 480 + 60 * 16, (HOME,)),
    ))
    for i in range(16)
]
locations = {{(s.id, HOME): Location(HOME, f"HOME:{{s.id}}") for s in students}}
table = {{
    (f"HOME:S{{i}}", f"HOME:S{{j}}"): ((i * 7 + j * 13) % 29) + 1
    for i in range(16) for j in range(16) if i != j
}}
travel = lambda origin, destination: table.get((origin.key, destination.key))
location_for = lambda student, place: locations.get((student.id, place))
settings = Settings(
    working_hours={{d: DayHours(0, 24 * 60) for d in range(6)}},
    solver_time_limit_seconds=0.05,
)
parsed = ParseResult(students=students, issues=[])

result = solve(parsed, settings, travel, location_for)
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
    string (the student ID, in tier_firsts/tier_extras, now the combined fairness tier) made
    model-building -- and so the search path -- sensitive to Python's per-process hash-seed
    randomization (PYTHONHASHSEED), even though the model's data was identical across
    processes. Only externally visible when a tier is cut short (FEASIBLE, not OPTIMAL) -- same
    scenario as test_deterministic_when_cut_off_by_the_time_limit, but run as two real
    subprocesses with different hash seeds instead of twice in one process, which is what
    originally caught this."""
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
    return [(u.student_id, u.reason) for u in result.unscheduled]


def test_no_availability_when_student_has_no_compatible_option():
    student = _student("S1", [])  # no windows at all
    result = solve(_parsed(student), _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", "NO_AVAILABILITY")]


def test_window_too_short_reason():
    student = _student("S1", [Window(0, 480, 510, (HOME,))])  # 30 min, needs 60 (STANDARD)
    # ... and 80 (DOUBLE) -- too short for either type.
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "WINDOW_TOO_SHORT")]


def test_address_missing_or_failed_reason():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    result = solve(_parsed(student), _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", "ADDRESS_MISSING_OR_FAILED")]


def test_place_unresolved_reason_for_a_school():
    student = _student("S1", [Window(0, 480, 600, (SCHOOL,))])
    result = solve(_parsed(student), _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", "PLACE_UNRESOLVED")]
    assert result.unscheduled[0].detail == "school"


def test_place_unresolved_reason_for_the_mall():
    """A failed mall lookup is PLACE_UNRESOLVED too, never ADDRESS_MISSING_OR_FAILED -- that
    code is for a home address specifically (found during the first real-data run)."""
    student = _student("S1", [Window(0, 480, 600, (MALL,))])
    result = solve(_parsed(student), _settings(), _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", "PLACE_UNRESOLVED")]
    assert result.unscheduled[0].detail == "mall"


def test_location_unverified_reason():
    # The mall (DOUBLE's own drop from HOME) must also resolve+verify here, or its own,
    # unrelated PLACE_UNRESOLVED would legitimately take priority (SPEC §7's documented
    # order) -- this isolates the unverified-HOME failure on both types cleanly.
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({
        ("S1", HOME): Location(HOME, "HOME:S1", verified=False),
        ("S1", MALL): _verified(MALL),
    })
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "LOCATION_UNVERIFIED")]


def test_outside_working_hours_reason():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    settings = _settings(working_hours={0: DayHours(0, 100)})  # latest_start before the window
    result = solve(_parsed(student), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "OUTSIDE_WORKING_HOURS")]


def test_no_free_slot_reason():
    # Same single-slot window for both -- only one can ever be scheduled; the loser has a real
    # candidate that simply lost to the higher-value one.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)
    assert len(result.unscheduled) == 1
    assert result.unscheduled[0].reason == "NO_FREE_SLOT"


def test_no_free_slot_reason_when_best_option_has_positive_net_value():
    # SPEC §7, split 2026-11-17: both students want the exact same zero-travel slot, so the
    # loser's best candidate has a clearly positive net value (duration minus zero cost) -- this
    # is pure time-overlap scarcity, not a cost decision, so it gets legacy's own NO_FREE_SLOT.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    settings = _settings(objective_mode="cost_aware")
    result = solve(_parsed(student1, student2), settings, _fixed_travel(0), locations)
    assert len(result.unscheduled) == 1
    assert result.unscheduled[0].reason == "NO_FREE_SLOT"


def test_not_worth_the_cost_reason_when_best_option_has_non_positive_net_value():
    # SPEC §7, split 2026-11-17: the second student's only real candidate costs far more (a
    # 400-minute solo drive) than it's worth -- a genuine value-vs-cost call, so it keeps
    # NOT_WORTH_THE_COST.
    s1 = _student("S1", [Window(0, 0, 1440, (HOME,))])
    s2 = _student("S2", [Window(0, 0, 1440, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{HOME.value}:S2"): 400,
        (f"{HOME.value}:S2", f"{HOME.value}:S1"): 400,
    })
    settings = _settings(objective_mode="cost_aware")
    result = solve(_parsed(s1, s2), settings, travel, locations)
    assert len(result.unscheduled) == 1
    assert result.unscheduled[0].reason == "NOT_WORTH_THE_COST"


def test_drive_time_unknown_reason_when_only_day_is_blocked_by_a_missing_pair():
    """SPEC §7/§9 (2026-12-11, instructor report): a missing travel-time pair makes a real
    candidate unusable in exactly the same way a lost auction would -- `travel_minutes`
    returning `None` for the only transition that could ever connect these two same-day
    candidates (`_travel_table`'s own missing-pair semantics). S1 is forced in via
    must_schedule so S2 is reliably the one left over, not whichever the tie-break happens to
    prefer."""
    s1 = _student("S1", [Window(0, 480, 540, (HOME,))], must_schedule=True)  # 08:00-09:00
    s2 = _student("S2", [Window(0, 540, 600, (HOME,))])  # 09:00-10:00, right after S1's
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({})  # every pair missing, including HOME:S1 <-> HOME:S2
    result = solve(_parsed(s1, s2), _settings(), travel, locations)
    assert _reasons(result) == [("S2", "DRIVE_TIME_UNKNOWN")]


def test_no_free_slot_detail_names_congestion():
    # Same scenario as test_no_free_slot_reason, but checking the new instructor-facing detail
    # text (SPEC §7, 2026-12-11) rather than just the reason code.
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)
    assert len(result.unscheduled) == 1
    assert "תפוס" in result.unscheduled[0].detail


def test_outside_working_hours_detail_names_the_offered_window():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    settings = _settings(working_hours={0: DayHours(0, 100)})  # latest_start before the window
    result = solve(_parsed(student), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "OUTSIDE_WORKING_HOURS")]
    assert "08:00" in result.unscheduled[0].detail and "10:00" in result.unscheduled[0].detail


def test_day_blocked_or_off_reason_when_the_only_offered_day_is_not_worked_at_all():
    # SPEC §7 (added 2026-12-13, instructor report): the student's only window is on a day with
    # no working hours entry at all (e.g. Friday, not enabled this week) -- a specialisation of
    # OUTSIDE_WORKING_HOURS, told apart since the fix is different (confirm the day, not widen
    # hours that are already open).
    student = _student("S1", [Window(5, 480, 600, (HOME,))])  # Friday
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    settings = _settings(working_hours={0: DayHours(0, 24 * 60)})  # no entry for day 5
    result = solve(_parsed(student), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "DAY_BLOCKED_OR_OFF")]
    detail = result.unscheduled[0].detail
    assert "שישי" in detail and "אינו יום עבודה" in detail


def test_day_blocked_or_off_reason_when_the_only_offered_day_is_entirely_blocked():
    # Same specialisation, but the day is worked in general -- the instructor just blocked out
    # its entire span this week (§5.1's blocked ranges), not merely a narrower pair of hours.
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    blocked = (WorkingRange(0, 24 * 60),)
    settings = _settings(working_hours={0: DayHours(0, 24 * 60, blocked=blocked)})
    result = solve(_parsed(student), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "DAY_BLOCKED_OR_OFF")]
    detail = result.unscheduled[0].detail
    assert "ראשון" in detail and "חסום" in detail


def test_day_blocked_or_off_reason_names_an_explicitly_cancelled_day():
    # SPEC §2/§5.1/§7 (added 2026-12-16, instructor report): "לא עובד ביום הזה" -- structurally
    # just another day with no working-hours entry (settings.cancelled_days doesn't change
    # candidate generation at all), but with its own, more specific Hebrew detail.
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    settings = _settings(
        working_hours={1: DayHours(0, 24 * 60)},  # no entry for day 0 -- cancelled this week
        cancelled_days=frozenset({0}),
    )
    result = solve(_parsed(student), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "DAY_BLOCKED_OR_OFF")]
    detail = result.unscheduled[0].detail
    assert "ראשון" in detail and "בוטל" in detail


def test_outside_working_hours_reason_stays_generic_when_the_day_is_open_but_narrow():
    # Not DAY_BLOCKED_OR_OFF: the day itself is open and unblocked, the window just misses the
    # narrower hours that are actually offered -- the ordinary case stays untouched.
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    settings = _settings(working_hours={0: DayHours(0, 100)})
    result = solve(_parsed(student), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "OUTSIDE_WORKING_HOURS")]


def test_window_too_short_detail_names_the_lesson_type_and_stage():
    student = _student(
        "S1", [Window(0, 480, 530, (HOME,))],  # 50 min: fits STANDARD (60 is too long already,
        lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,  # so DOUBLE_ONLY is what actually matters
    )
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "WINDOW_TOO_SHORT")]
    detail = result.unscheduled[0].detail
    assert "כפול" in detail and "שלב" in detail


def test_extension_hint_names_a_student_a_real_trial_resolve_actually_adds():
    # S1 (08:00-09:00) fits the day's one hour of working hours; S2 only offers 10:00-11:00,
    # entirely outside them -- but would chain cleanly right after S1 at zero travel time.
    settings = _settings(working_hours={0: DayHours(8 * 60, 9 * 60)})
    s1 = _student("S1", [Window(0, 8 * 60, 9 * 60, (HOME,))])
    s2 = _student("S2", [Window(0, 10 * 60, 11 * 60, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(s1, s2), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S2", "OUTSIDE_WORKING_HOURS")]

    hints = scheduler.solver.extension_hints(
        result, _parsed(s1, s2), settings, _fixed_travel(0), locations,
    )
    assert len(hints) == 1
    assert hints[0].kind == "later_end"
    assert hints[0].day == 0
    assert hints[0].newly_scheduled == ("S2",)
    assert hints[0].latest_end >= 11 * 60
    assert hints[0].earliest_start == 8 * 60  # the start bound is untouched by this trial


def test_extension_hint_offers_an_earlier_start_as_its_own_separate_trial():
    # Symmetric case: S2 only offers 07:00-08:00, before the day's 08:00 start (and still within
    # the 07:00 floor) -- a separate "earlier_start" trial, never combined with "later_end".
    settings = _settings(working_hours={0: DayHours(8 * 60, 9 * 60)})
    s1 = _student("S1", [Window(0, 8 * 60, 9 * 60, (HOME,))])
    s2 = _student("S2", [Window(0, 7 * 60, 8 * 60, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(s1, s2), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S2", "OUTSIDE_WORKING_HOURS")]

    hints = scheduler.solver.extension_hints(
        result, _parsed(s1, s2), settings, _fixed_travel(0), locations,
    )
    assert len(hints) == 1
    assert hints[0].kind == "earlier_start"
    assert hints[0].day == 0
    assert hints[0].newly_scheduled == ("S2",)
    assert hints[0].earliest_start <= 7 * 60
    assert hints[0].latest_end == 9 * 60  # the end bound is untouched by this trial


def test_extension_hint_day_widening_never_goes_past_the_07_to_20_clamp():
    # S2 only offers 05:00-06:00 -- earlier than the 07:00 floor, so the trial clamps to 07:00
    # and S2 still isn't scheduled (the hint is dropped, not reported with a false promise).
    settings = _settings(working_hours={0: DayHours(8 * 60, 9 * 60)})
    s1 = _student("S1", [Window(0, 8 * 60, 9 * 60, (HOME,))])
    s2 = _student("S2", [Window(0, 5 * 60, 6 * 60, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(s1, s2), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S2", "OUTSIDE_WORKING_HOURS")]

    hints = scheduler.solver.extension_hints(
        result, _parsed(s1, s2), settings, _fixed_travel(0), locations,
    )
    assert hints == []


def test_extension_hint_switches_a_double_only_student_to_standard_for_this_week():
    # S1's only window is 70 minutes -- too short for DOUBLE (80 min) but enough for STANDARD
    # (60 min). DOUBLE_ONLY leaves them WINDOW_TOO_SHORT; the trial switches them to
    # STANDARD_ONLY for this resolve only and finds they fit.
    settings = _settings()
    s1 = _student(
        "S1", [Window(0, 480, 550, (HOME,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(s1), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S1", "WINDOW_TOO_SHORT")]

    hints = scheduler.solver.extension_hints(
        result, _parsed(s1), settings, _fixed_travel(0), locations,
    )
    assert len(hints) == 1
    assert hints[0].kind == "lesson_type_switch"
    assert hints[0].student_id == "S1"
    assert hints[0].newly_scheduled == ("S1",)


def test_fit_check_true_when_a_slot_exists_but_was_never_picked():
    # S1 is (fabricated as) the only locked lesson; S2's own window (10:00-11:00) is entirely
    # free and conflicts with nothing -- fit_check must find it, regardless of why the real
    # solve happened to leave S2 unscheduled.
    s1 = _student("S1", [Window(0, 8 * 60, 9 * 60, (HOME,))])
    s2 = _student("S2", [Window(0, 10 * 60, 11 * 60, (HOME,))])
    settings = _settings()
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    locked = Lesson(
        student_id="S1", day=0, start=8 * 60, end=9 * 60, lesson_type=LessonType.STANDARD,
        pickup=_verified(HOME, ":S1"), drop=_verified(HOME, ":S1"), locked=True,
    )
    result = SolveResult(
        schedule=Schedule(lessons=(locked,)), status="OPTIMAL", objective_gap=0.0,
        unscheduled=(Unscheduled(student_id="S2", reason="NO_FREE_SLOT"),),
    )

    fits = scheduler.solver.fit_check(
        result, _parsed(s1, s2), settings, _fixed_travel(0), locations, "S2",
    )
    assert fits is True


def test_fit_check_false_when_no_slot_exists_even_alone():
    # S1 (fabricated as locked) occupies the entire working day; S2's only window doesn't fit
    # anywhere in it, and nothing else is competing -- a genuine capacity dead end.
    settings = _settings(working_hours={0: DayHours(480, 540)})
    s1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    s2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    locked = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_verified(HOME, ":S1"), drop=_verified(HOME, ":S1"), locked=True,
    )
    result = SolveResult(
        schedule=Schedule(lessons=(locked,)), status="OPTIMAL", objective_gap=0.0,
        unscheduled=(Unscheduled(student_id="S2", reason="NO_FREE_SLOT"),),
    )

    fits = scheduler.solver.fit_check(
        result, _parsed(s1, s2), settings, _fixed_travel(0), locations, "S2",
    )
    assert fits is False


def test_extension_hint_empty_when_nothing_is_blocked_by_working_hours():
    student = _student("S1", [])  # NO_AVAILABILITY, not OUTSIDE_WORKING_HOURS
    settings = _settings()
    result = solve(_parsed(student), settings, _fixed_travel(0), _locations({}))
    assert _reasons(result) == [("S1", "NO_AVAILABILITY")]

    hints = scheduler.solver.extension_hints(
        result, _parsed(student), settings, _fixed_travel(0), _locations({}),
    )
    assert hints == []


def test_extension_hint_calls_on_hint_as_soon_as_each_one_is_found():
    # SPEC §9 (added 2026-12-13, real-week report): each trial is now a quick, hinted
    # stage-1-only re-solve (no more baseline-deterministic-time skip, since the cost no longer
    # scales with the real solve's own roster size) -- `on_hint` fires per hint, not only once
    # every trial has run, so a caller can show hints progressively.
    settings = _settings(working_hours={0: DayHours(8 * 60, 9 * 60)})
    s1 = _student("S1", [Window(0, 8 * 60, 9 * 60, (HOME,))])
    s2 = _student("S2", [Window(0, 10 * 60, 11 * 60, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    result = solve(_parsed(s1, s2), settings, _fixed_travel(0), locations)
    assert _reasons(result) == [("S2", "OUTSIDE_WORKING_HOURS")]

    seen = []
    hints = scheduler.solver.extension_hints(
        result, _parsed(s1, s2), settings, _fixed_travel(0), locations,
        on_hint=seen.append,
    )
    assert seen == list(hints)
    assert len(hints) == 1
    assert hints[0].newly_scheduled == ("S2",)


def test_fully_scheduled_student_has_no_unscheduled_entry():
    student = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert result.unscheduled == ()


# --- per-student lesson type (SPEC §5.1/§6.3, added 2026-11-10) --------------------------------


def test_standard_only_student_is_never_upgraded_even_when_double_would_fit():
    # 120-minute window, nothing else competing -- value-maximising stage 2 would normally
    # upgrade this on its own (strictly more value, nothing to lose).
    student = _student(
        "S1", [Window(0, 480, 600, (HOME,))], lesson_type_mode=LessonTypeMode.STANDARD_ONLY,
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1
    assert result.schedule.lessons[0].lesson_type == LessonType.STANDARD


def test_double_only_student_is_scheduled_as_double_directly_by_stage1():
    student = _student(
        "S1", [Window(0, 480, 600, (HOME,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1
    assert result.schedule.lessons[0].lesson_type == LessonType.DOUBLE


def test_double_only_student_with_no_fitting_double_slot_is_unscheduled_not_downgraded():
    # 70-minute window: long enough for STANDARD (60) but not DOUBLE (80).
    student = _student(
        "S1", [Window(0, 480, 550, (HOME,))], lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
    )
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert result.schedule.lessons == ()
    assert _reasons(result) == [("S1", "WINDOW_TOO_SHORT")]


# --- partial re-solve, beating the greedy baseline, final wrap-up -------------------------------


def test_partial_resolve_keeps_the_locked_lesson_and_adds_the_new_student():
    student1 = _student("S1", [Window(0, 480, 600, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    first_pass = solve(_parsed(student1), _settings(), _fixed_travel(0), locations)
    assert len(first_pass.schedule.lessons) == 1
    locked = first_pass.schedule.lessons

    # Re-solve: S1's lesson is locked, and a new student (S2) joins with a non-conflicting day.
    student2 = _student("S2", [Window(1, 480, 600, (HOME,))])
    locations2 = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    second_pass = solve(
        _parsed(student1, student2), _settings(), _fixed_travel(0), locations2,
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
    parsed_full = parse_workbook(FIXTURE)
    candidates_students = [
        s for s in parsed_full.students if any(o.place == HOME for o in s.options)
    ]
    parsed = _parsed(*candidates_students[:15])
    locations = _locations({(s.id, HOME): _verified(HOME, f":{s.id}") for s in parsed.students})

    cp_result = solve(parsed, _settings(), _fixed_travel(7), locations)
    greedy_result = greedy_solve(parsed, _settings(), _fixed_travel(7), locations)

    assert len(cp_result.schedule.lessons) >= len(greedy_result.schedule.lessons)


# --- graceful cutoff: hints, >= constraints, reserved tier-1 share ------------------------------


def test_forced_cutoff_returns_last_good_solution_not_a_crash(monkeypatch):
    """A later tier timing out (UNKNOWN) shouldn't lose the schedule the fairness tier already
    found -- and (2026-12-08, instructor decision: never break the chain on one hard tier)
    shouldn't stop every tier ranked below it from getting a real try either. Forces it
    deterministically via monkeypatch instead of needing a genuinely hard model -- the real
    hard-week scenario this mirrors takes minutes to reproduce organically."""
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])  # contested: same single slot
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })

    real_solve = cp_model.CpSolver.Solve
    calls = {"n": 0}

    def fake_solve(self, model):
        calls["n"] += 1
        # Call 1: unhinted fairness tier. Call 2: hinted fairness tier. Call 3: the winner's
        # first remaining tier (tier_A).
        if calls["n"] == 3:  # force tier_A to fail
            return cp_model.UNKNOWN
        return real_solve(self, model)

    monkeypatch.setattr(cp_model.CpSolver, "Solve", fake_solve)
    result = solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)

    # tier_A (1 of the 7 remaining legacy-mode tiers) is skipped, not fatal: fairness (1) plus
    # every other remaining tier (6) still completes -- 7 of 8 total.
    assert result.tiers_completed == 7
    assert result.tiers_total == 8
    assert len(result.schedule.lessons) == 1  # the contested slot's winner is unchanged
    assert len(result.unscheduled) == 1


def test_only_tier1_failure_falls_back_to_greedy(monkeypatch):
    """CP-SAT finding nothing at all is no longer fatal: the greedy floor (SPEC §6.2) gives
    stage 1 a schedule to fall back to whenever greedy itself can produce one."""
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    monkeypatch.setattr(cp_model.CpSolver, "Solve", lambda self, model: cp_model.UNKNOWN)

    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 1
    assert result.possibly_nonreproducible is True


def test_only_tier1_failure_raises_when_greedy_also_finds_nothing(monkeypatch):
    """There's genuinely no fallback left when not even greedy can schedule anyone (no student
    has any usable candidate at all)."""
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    locations = _locations({})  # the home never resolves: no candidate exists for anyone

    monkeypatch.setattr(cp_model.CpSolver, "Solve", lambda self, model: cp_model.UNKNOWN)

    with pytest.raises(RuntimeError):
        solve(_parsed(student), _settings(), _fixed_travel(0), locations)


def test_stage1_fairness_floor_matches_greedy_and_is_enforced():
    """`_build_stage1_model`'s hard floor (SPEC §6.2's fragility fix) is set to greedy's own
    fairness score, and the model genuinely enforces it: forcing the objective below that floor
    must make the model infeasible, proving the constraint -- not just a hint -- is what stands
    between stage 1 and a regression below the known-good baseline."""
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(1, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    settings = _settings()
    travel = _fixed_travel(0)
    parsed = _parsed(student1, student2)

    greedy_result = greedy_solve(parsed, settings, travel, locations)
    assert len(greedy_result.schedule.lessons) == 2

    candidates = build_candidates(
        parsed, settings, locations, lesson_types=(LessonType.STANDARD,),
    )
    model, _nodes, _tier_must_schedule, tier_fairness, *_rest, greedy_floor_value, \
        greedy_winning, _chain, _max_days_by_student, _max_k, _num_students = (
            scheduler.solver._build_stage1_model(
                candidates, settings, travel, (), greedy_result.schedule.lessons,
            )
        )
    assert greedy_floor_value > 0
    assert len(greedy_winning) == 2

    model.Add(tier_fairness < greedy_floor_value)
    solver = cp_model.CpSolver()
    status = solver.Solve(model)
    assert status == cp_model.INFEASIBLE


def test_stage1_never_regresses_below_greedy_floor():
    """End-to-end sanity check for the same fix: a normal solve() never schedules fewer lessons
    than greedy's own baseline would on its own."""
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(1, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })

    greedy_result = greedy_solve(
        _parsed(student1, student2), _settings(), _fixed_travel(0), locations,
    )
    assert len(greedy_result.schedule.lessons) == 2

    result = solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)
    assert len(result.schedule.lessons) == 2


def test_stage2_failure_falls_back_to_stage1_schedule_instead_of_raising(monkeypatch):
    """"Never upgrade anything" is always feasible for stage 2 (it's exactly stage 1's own
    solution) -- if its own search ever finds nothing anyway (an OR-Tools quirk, not a
    genuinely infeasible model), solve() must still return stage 1's schedule, not crash the
    whole run (found via a real production incident; the two-stage split must never lose a
    schedule it already had)."""
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(1, 480, 540, (HOME,))])  # a different day: no interaction
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    real_solve = cp_model.CpSolver.Solve
    calls = {"n": 0}

    def fake_solve(self, model):
        calls["n"] += 1
        # Stage 1 now makes 6 calls total: each variant's fairness tier (2), then the winner's
        # alone-driving/chain-overage/idle/tie-break tiers (4, SPEC §6.2's restructure). Every
        # later call is stage 2's.
        if calls["n"] > 6:
            return cp_model.UNKNOWN
        return real_solve(self, model)

    monkeypatch.setattr(cp_model.CpSolver, "Solve", fake_solve)
    result = solve(_parsed(student1, student2), _settings(), _fixed_travel(0), locations)

    assert len(result.schedule.lessons) == 2  # stage 1's own schedule, kept
    assert {lesson.lesson_type for lesson in result.schedule.lessons} == {LessonType.STANDARD}
    assert result.possibly_nonreproducible is True  # flagged: an unusual fallback happened
    issues = validate(
        result.schedule, _parsed(student1, student2), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert [i for i in issues if i.severity == Severity.ERROR] == []


def test_forced_cutoff_is_deterministic(monkeypatch):
    """The hint/relaxed-constraint machinery added for the graceful cutoff must not itself
    introduce nondeterminism."""
    student1 = _student("S1", [Window(0, 480, 700, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 700, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    real_solve = cp_model.CpSolver.Solve

    def make_fake_solve():
        calls = {"n": 0}

        def fake_solve(self, model):
            calls["n"] += 1
            # Call 1: unhinted fairness tier. Call 2: hinted fairness tier. Call 3: the
            # winner's tier_A. Call 4: the winner's tier_sessions.
            if calls["n"] == 4:  # force tier_sessions to fail
                return cp_model.UNKNOWN
            return real_solve(self, model)
        return fake_solve

    monkeypatch.setattr(cp_model.CpSolver, "Solve", make_fake_solve())
    first = solve(_parsed(student1, student2), _settings(), _fixed_travel(5), locations)
    monkeypatch.setattr(cp_model.CpSolver, "Solve", make_fake_solve())
    second = solve(_parsed(student1, student2), _settings(), _fixed_travel(5), locations)

    assert first.schedule == second.schedule
    # The exact count isn't the point (tier_sessions is skipped, not fatal, see
    # test_forced_cutoff_returns_last_good_solution_not_a_crash) -- determinism is: both runs
    # must count, and skip, exactly the same tiers.
    assert first.tiers_completed == second.tiers_completed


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


def test_hit_wall_clock_cap_uses_the_given_multiplier_not_the_generic_one():
    # 4.0x (the generic multiplier) of 1.0s is 4.0s -- 3.99s counts as "at the cap" there, but
    # not under a looser 6.0x multiplier (6.0s).
    class _Stub:
        wall_time = 3.99
        deterministic_time = 0.5

    assert _hit_wall_clock_cap(_Stub(), allocated_deterministic=1.0)
    assert not _hit_wall_clock_cap(_Stub(), allocated_deterministic=1.0, multiplier=6.0)


def test_configure_determinism_uses_the_given_multiplier_not_the_generic_one():
    solver = cp_model.CpSolver()
    scheduler.solver._configure_determinism(solver, 10.0, multiplier=6.0)
    assert solver.parameters.max_time_in_seconds == pytest.approx(60.0)


def test_run_tiers_applies_a_per_tier_wall_clock_multiplier():
    """tier_A's own looser multiplier (SPEC §11) must reach the solver that actually runs that
    tier, not just the generic one -- checked by capturing what `_configure_determinism` is
    called with for each tier index."""
    model = cp_model.CpModel()
    a = model.NewIntVar(0, 1, "a")
    b = model.NewIntVar(0, 1, "b")

    seen_multipliers = []
    real_configure = scheduler.solver._configure_determinism

    def spy(solver, max_deterministic_time, wall_clock_cap=None, multiplier=None):
        seen_multipliers.append(multiplier)
        real_configure(solver, max_deterministic_time, wall_clock_cap, multiplier)

    with mock.patch.object(scheduler.solver, "_configure_determinism", spy):
        scheduler.solver._run_tiers(
            model, ((a, False, None), (b, False, None)), total_budget=5.0,
            wall_clock_multipliers={0: 6.0},
        )
    assert seen_multipliers == [6.0, None]


def test_possibly_nonreproducible_flag_surfaces_from_a_tier_hitting_the_wall_clock_cap(
    monkeypatch,
):
    """solve() must forward whichever tier's wall-clock cap fired into the final result, not
    just detect it locally -- from either stage."""
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    monkeypatch.setattr(scheduler.solver, "_hit_wall_clock_cap", lambda *a, **k: True)
    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)

    assert result.possibly_nonreproducible is True


def test_possibly_nonreproducible_is_false_on_a_normal_solve():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    result = solve(_parsed(student), _settings(), _fixed_travel(0), locations)

    assert result.possibly_nonreproducible is False


def test_on_checkpoint_fires_only_after_the_fairness_split_plus_a_final_one(monkeypatch):
    """"Best of two" (SPEC §6.2's restructure) runs only the fairness tier for each variant --
    unhinted, then greedy-hinted -- before picking a winner, so no checkpoint can fire yet (it
    wouldn't yet be clear whose schedule to report). Once the winner is chosen, its remaining
    tiers (alone-driving, chain overage, idle, tie-break) run once, each firing its own
    checkpoint, strictly increasing from there -- plus one final call after stage 2."""
    student1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    student2 = _student("S2", [Window(0, 480, 540, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    checkpoints = []

    result = solve(
        _parsed(student1, student2), _settings(), _fixed_travel(5), locations,
        on_checkpoint=checkpoints.append,
    )

    assert checkpoints[-1] == result  # the last checkpoint matches solve()'s own return exactly
    stage1_checkpoints = [c.tiers_completed for c in checkpoints[:-1]]
    # No resets: unlike before the restructure, checkpoints only ever fire for the single
    # winner's own continuation run, which is one monotonic sequence.
    assert all(
        curr > prev
        for prev, curr in zip(stage1_checkpoints, stage1_checkpoints[1:], strict=False)
    )
    if stage1_checkpoints:
        assert stage1_checkpoints[0] >= 2  # tier 1 (fairness) already happened without a
                                            # checkpoint; the first one reports tier 2 or later


def test_on_checkpoint_none_is_the_default_and_changes_nothing():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})

    with_default = solve(_parsed(student), _settings(), _fixed_travel(0), locations)
    with_explicit_none = solve(
        _parsed(student), _settings(), _fixed_travel(0), locations, on_checkpoint=None,
    )

    assert with_default == with_explicit_none


def test_hard_week_no_longer_raises():
    """The scenario that originally crashed solve(): a real, varied roster, split working
    hours with a lunch gap, a short Friday -- hard enough that the fairness tier alone used to
    consume the whole shared budget and starve later tiers to UNKNOWN. Slow (genuinely hard on
    this instance), but this is the actual regression check."""
    parsed = parse_workbook(FIXTURE)
    locations = _locations({
        (s.id, place): _verified(place, f":{s.id}")
        for s in parsed.students for place in (HOME, MALL, SCHOOL)
    })
    working_hours = {
        d: DayHours(480, 1200, blocked=(WorkingRange(840, 960),)) for d in range(5)
    }
    working_hours[5] = DayHours(480, 780)
    settings = _settings(working_hours=working_hours)

    result = solve(parsed, settings, synthetic_travel_minutes(), locations)  # no raise

    assert len(result.schedule.lessons) > 0
    assert result.tiers_completed >= 1


# --- driving tests (SPEC §6.x, added 2026-11-11) --------------------------------------------


def test_two_student_test_excludes_both_from_the_schedule_and_flags_has_test():
    student1 = _student("S1", [Window(2, 0, 24 * 60, (MALL,))])
    student2 = _student("S2", [Window(2, 0, 24 * 60, (MALL,))])
    locations = _locations({
        ("S1", MALL): _verified(MALL), ("S2", MALL): _verified(MALL),
    })
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1", "S2"))

    result = solve(
        _parsed(student1, student2), _settings(), _fixed_travel(0), locations,
        driving_tests=(test,),
    )

    assert result.schedule.lessons == ()
    assert {u.student_id for u in result.unscheduled} == {"S1", "S2"}
    assert all(u.reason == "HAS_TEST" for u in result.unscheduled)
    assert not any(lesson.lesson_type == LessonType.TEST for lesson in result.schedule.lessons)


def test_one_student_test_excludes_that_student_only():
    tested = _student("S1", [Window(2, 0, 24 * 60, (MALL,))])
    other = _student("S2", [Window(2, 0, 24 * 60, (HOME,))])
    locations = _locations({
        ("S1", MALL): _verified(MALL), ("S2", HOME): _verified(HOME, ":S2"),
    })
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))

    result = solve(
        _parsed(tested, other), _settings(), _fixed_travel(0), locations,
        driving_tests=(test,),
    )

    assert [lesson.student_id for lesson in result.schedule.lessons] == ["S2"]
    assert [u.student_id for u in result.unscheduled] == ["S1"]
    assert result.unscheduled[0].reason == "HAS_TEST"


def test_a_lesson_on_an_earlier_day_than_the_test_is_still_scheduled():
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)),  # an earlier day: unaffected
        Window(2, 0, 24 * 60, (MALL,)),  # the test day itself
        Window(3, 480, 540, (HOME,)),  # a later day: excluded by the test
    ])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL),
    })
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))

    result = solve(
        _parsed(student), _settings(), _fixed_travel(0), locations, driving_tests=(test,),
    )

    days = {lesson.day for lesson in result.schedule.lessons}
    assert days == {0}  # day 0's lesson survives; day 3's candidate was never even built
    assert result.unscheduled == ()  # S1 got a lesson (day 0), so no HAS_TEST entry either


def test_a_regular_lesson_connects_to_the_test_block_unchained_with_the_handover_break():
    # A tight-fitting window: the lesson can only be scheduled if the gap before the test's
    # block is treated as exactly handover_break_minutes (both pickup and drop are at the mall,
    # SPEC §6.1, added 2026-11-25) -- proves the unchained connection enforces that floor, not
    # the old zero-drive assumption.
    settings = _settings()
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S2",))
    block_start = test.block_start(settings)
    gap = settings.handover_break_minutes
    before = _student("S1", [Window(2, block_start - 60 - gap, block_start - gap, (MALL,))])
    tested = _student("S2", [Window(2, 0, 24 * 60, (MALL,))])
    locations = _locations({
        ("S1", MALL): _verified(MALL), ("S2", MALL): _verified(MALL),
    })

    result = solve(
        _parsed(before, tested), settings, _fixed_travel(0), locations, driving_tests=(test,),
    )

    lessons = [lesson for lesson in result.schedule.lessons if lesson.student_id == "S1"]
    assert len(lessons) == 1
    assert lessons[0].end == block_start - gap
    assert lessons[0].chained is False


def test_a_regular_lesson_right_at_the_old_zero_drive_gap_before_a_test_is_now_infeasible():
    """Regression for the fix above: a window that only fits with exactly 0 gap before the
    test's block (the pre-2026-11-25 assumption) no longer works -- the student is unscheduled,
    not squeezed in under the new 5-minute handover floor."""
    settings = _settings()
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S2",))
    block_start = test.block_start(settings)
    before = _student("S1", [Window(2, block_start - 60, block_start, (MALL,))])
    tested = _student("S2", [Window(2, 0, 24 * 60, (MALL,))])
    locations = _locations({
        ("S1", MALL): _verified(MALL), ("S2", MALL): _verified(MALL),
    })

    result = solve(
        _parsed(before, tested), settings, _fixed_travel(0), locations, driving_tests=(test,),
    )

    lessons = [lesson for lesson in result.schedule.lessons if lesson.student_id == "S1"]
    assert lessons == []


def test_a_regular_lesson_connects_from_the_test_block_unchained_with_zero_drive():
    settings = _settings()
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S2",))
    block_end = test.block_end(settings)
    tested = _student("S2", [Window(2, 0, 24 * 60, (MALL,))])
    after = _student("S1", [Window(2, block_end, block_end + 60, (MALL,))])
    locations = _locations({
        ("S1", MALL): _verified(MALL), ("S2", MALL): _verified(MALL),
    })

    result = solve(
        _parsed(after, tested), settings, _fixed_travel(0), locations, driving_tests=(test,),
    )

    lessons = [lesson for lesson in result.schedule.lessons if lesson.student_id == "S1"]
    assert len(lessons) == 1
    assert lessons[0].start == block_end
    assert lessons[0].chained is False


def test_a_test_node_never_offers_a_chained_arc_even_when_chaining_would_otherwise_be_legal():
    """Direct check on `_build_stage1_model`'s own `pair_chain`: a pair touching the test node
    must record a literal `False` (the "only the gap is legal" branch), never a BoolVar (the
    "solver picks freely" branch) -- even with a generous transfer_max_minutes and 0 drive time,
    which would normally make chaining legal too."""
    settings = _settings(transfer_max_minutes=999)
    test = DrivingTest(day=0, test_start=600, student_ids=("S2",))
    mall = _verified(MALL)
    other = _student("S1", [Window(0, 0, 24 * 60, (MALL,))])
    candidates = scheduler.solver.build_candidates(
        _parsed(other), settings, _locations({("S1", MALL): mall}),
        lesson_types=(LessonType.STANDARD,),
    )
    test_lesson = scheduler.solver._test_lesson(test, settings, mall)

    (
        _model, nodes, _tier_must_schedule, _tier_fairness, _tier_A, _tier_sessions, _tier2,
        _tier3, _tier4, _tier_tiebreak, _tier_mall_end, _tier_early_mall, pair_chain,
        _greedy_floor_value, _greedy_winning, _greedy_chain_resolved, _max_days_by_student,
        _max_k, _num_students,
    ) = scheduler.solver._build_stage1_model(
        candidates, settings, _fixed_travel(0), (test_lesson,),
    )
    test_idx = next(
        i for i, n in enumerate(nodes) if n.candidate.lesson_type == LessonType.TEST
    )
    touching = {pair: value for pair, value in pair_chain.items() if test_idx in pair}
    assert touching  # the test node did get at least one arc built against it
    assert all(value is False for value in touching.values())


def test_test_lesson_always_picks_up_and_drops_at_the_mall():
    # Item 1 of the instructor's walkthrough feedback: a driving test's pickup and drop are
    # always the mall, for a 1- or 2-student test, never home or school.
    settings = _settings()
    mall = _verified(MALL)
    for student_ids in (("S1",), ("S1", "S2")):
        test = DrivingTest(day=0, test_start=600, student_ids=student_ids)
        test_lesson = scheduler.solver._test_lesson(test, settings, mall)
        assert test_lesson.pickup == mall
        assert test_lesson.drop == mall
        assert test_lesson.pickup.place == Place.MALL
        assert test_lesson.drop.place == Place.MALL


def test_test_node_is_excluded_from_fairness_and_h3_grouping():
    settings = _settings()
    test = DrivingTest(day=0, test_start=600, student_ids=("S1", "S2"))
    mall = _verified(MALL)
    candidates = scheduler.solver.build_candidates(
        _parsed(_student("S1", []), _student("S2", [])), settings, _locations({}),
    )
    test_lesson = scheduler.solver._test_lesson(test, settings, mall)

    _model, _nodes, _tf, *_rest, max_days_by_student, max_k, num_students = (
        scheduler.solver._build_stage1_model(
            candidates, settings, _fixed_travel(0), (test_lesson,),
        )
    )
    assert num_students == 0  # the sentinel is the only node; it must not count as "a student"
    assert max_days_by_student == {}
    assert max_k == 0


def test_a_test_lesson_is_never_upgraded_or_given_positive_value_in_stage_two():
    # Regression: stage 2's VALUE lookup must not KeyError on LessonType.TEST, and must not
    # treat it as worth upgrading or counting toward "maximise total lesson value".
    assert scheduler.solver.VALUE[LessonType.TEST] == 0


def test_driving_test_raises_clearly_when_the_mall_is_unresolved():
    student = _student("S1", [Window(0, 0, 24 * 60, (MALL,))])
    locations = _locations({})  # MALL never resolves for anyone
    test = DrivingTest(day=0, test_start=600, student_ids=("S1",))

    with pytest.raises(RuntimeError, match="mall"):
        solve(_parsed(student), _settings(), _fixed_travel(0), locations, driving_tests=(test,))


def test_parsed_without_test_followups_drops_only_the_test_day_and_later():
    student = _student("S1", [
        Window(0, 480, 540, (HOME,)), Window(2, 0, 60, (MALL,)), Window(3, 480, 540, (HOME,)),
    ])
    other = _student("S2", [Window(3, 480, 540, (HOME,))])
    test = DrivingTest(day=2, test_start=600, student_ids=("S1",))

    filtered = scheduler.solver._parsed_without_test_followups(_parsed(student, other), (test,))

    s1 = next(s for s in filtered.students if s.id == "S1")
    assert [w.day for w in s1.windows] == [0]
    s2 = next(s for s in filtered.students if s.id == "S2")
    assert [w.day for w in s2.windows] == [3]  # untouched: not a test participant


def test_parsed_without_test_followups_is_a_no_op_with_no_tests():
    student = _student("S1", [Window(0, 480, 540, (HOME,))])
    parsed = _parsed(student)
    assert scheduler.solver._parsed_without_test_followups(parsed, ()) is parsed


# --- Cost-aware objective (SPEC §6.2, added 2026-11-16) -------------------------------------


def test_cost_aware_drops_a_lesson_whose_solo_drive_outweighs_its_value():
    s1 = _student("S1", [Window(0, 0, 1440, (HOME,))])
    s2 = _student("S2", [Window(0, 0, 1440, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{HOME.value}:S2"): 400,
        (f"{HOME.value}:S2", f"{HOME.value}:S1"): 400,
    })
    settings = _settings(objective_mode="cost_aware")
    result = solve(_parsed(s1, s2), settings, travel, locations)
    assert len(result.schedule.lessons) == 1  # the 2nd student is only reachable via a 400-
                                               # minute solo drive, worth far less than one lesson


def test_cost_aware_keeps_a_lesson_whose_solo_drive_is_cheap():
    s1 = _student("S1", [Window(0, 0, 1440, (HOME,))])
    s2 = _student("S2", [Window(0, 0, 1440, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{HOME.value}:S2"): 5,
        (f"{HOME.value}:S2", f"{HOME.value}:S1"): 5,
    })
    settings = _settings(objective_mode="cost_aware")
    result = solve(_parsed(s1, s2), settings, travel, locations)
    assert len(result.schedule.lessons) == 2  # a 5-minute solo drive is cheap -- worth it


def test_legacy_mode_keeps_both_students_regardless_of_solo_drive_cost():
    # Contrast with the cost-aware test above: legacy's objective has no notion of cost at all,
    # so the same expensive-drive scenario still schedules everyone it can (unchanged
    # behaviour -- this is the regression check that legacy mode wasn't touched).
    s1 = _student("S1", [Window(0, 0, 1440, (HOME,))])
    s2 = _student("S2", [Window(0, 0, 1440, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{HOME.value}:S2"): 400,
        (f"{HOME.value}:S2", f"{HOME.value}:S1"): 400,
    })
    result = solve(_parsed(s1, s2), _settings(), travel, locations)
    assert len(result.schedule.lessons) == 2


def test_cost_aware_prefers_a_first_lesson_for_someone_over_a_second_for_someone_else():
    # SPEC §6.2: "everyone gets a first lesson before anyone gets a second". Day 0 has plenty
    # of working time and only S1 offers it (a trivial 1st lesson for S1, no competition). Day 1
    # has exactly 60 minutes of working time -- room for exactly one STANDARD lesson -- and
    # both S1 and S2 offer it: S1's as a 2nd lesson, S2's as a 1st. With equal, zero travel
    # everywhere, S2's 1st (full value) must outweigh S1's 2nd (decayed value), so S2 gets
    # day 1's only slot and S1 stays at one lesson total.
    s1 = _student("S1", [Window(0, 0, 1440, (HOME,)), Window(1, 0, 60, (HOME,))])
    s2 = _student("S2", [Window(1, 0, 60, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    settings = _settings(
        objective_mode="cost_aware",
        working_hours={0: DayHours(0, 1440), 1: DayHours(0, 60)},
    )
    result = solve(_parsed(s1, s2), settings, _fixed_travel(0), locations)
    counts = {}
    for lesson in result.schedule.lessons:
        counts[lesson.student_id] = counts.get(lesson.student_id, 0) + 1
    assert counts.get("S1") == 1
    assert counts.get("S2") == 1


def test_cost_aware_result_is_never_worse_than_legacy_under_its_own_formula():
    # SPEC §6.2 (2026-11-16 search-quality fix): best-of-three adds legacy's own schedule as a
    # hinted variant with a hard floor, so the cost-aware result can never score worse (under
    # its own formula) than legacy's own schedule would -- checked end to end (after stage 2),
    # not just at stage 1.
    from scheduler.solver import cost_aware_score_from_lessons

    s1 = _student("S1", [Window(0, 0, 1440, (HOME,))])
    s2 = _student("S2", [Window(0, 0, 1440, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{HOME.value}:S2"): 50,
        (f"{HOME.value}:S2", f"{HOME.value}:S1"): 50,
    })
    cost_aware_settings = _settings(objective_mode="cost_aware")
    legacy_result = solve(_parsed(s1, s2), _settings(), travel, locations)
    cost_aware_result = solve(_parsed(s1, s2), cost_aware_settings, travel, locations)

    legacy_score = cost_aware_score_from_lessons(
        tuple(legacy_result.schedule.lessons), cost_aware_settings, travel, None,
    )
    cost_aware_score = cost_aware_score_from_lessons(
        tuple(cost_aware_result.schedule.lessons), cost_aware_settings, travel, None,
    )
    assert cost_aware_score >= legacy_score


# --- Cost-aware repair pass (SPEC §6.2, added 2026-11-16) -----------------------------------


def test_repair_pass_is_a_no_op_for_legacy_mode():
    from scheduler.solver import repair_cost_aware_result

    s1 = _student("S1", [Window(0, 0, 1440, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    settings = _settings()  # legacy
    result = solve(_parsed(s1), settings, _fixed_travel(0), locations)

    repaired = repair_cost_aware_result(
        result, _parsed(s1), settings, _fixed_travel(0), locations,
    )
    assert repaired is result


def test_repair_pass_never_makes_the_result_worse():
    from scheduler.solver import cost_aware_score_from_lessons, repair_cost_aware_result

    s1 = _student("S1", [Window(0, 0, 1440, (HOME,))])
    s2 = _student("S2", [Window(0, 0, 1440, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S2", HOME): _verified(HOME, ":S2"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{HOME.value}:S2"): 400,
        (f"{HOME.value}:S2", f"{HOME.value}:S1"): 400,
    })
    settings = _settings(objective_mode="cost_aware")
    parsed = _parsed(s1, s2)
    result = solve(parsed, settings, travel, locations)
    before_score = cost_aware_score_from_lessons(
        tuple(result.schedule.lessons), settings, travel, None,
    )

    repaired = repair_cost_aware_result(result, parsed, settings, travel, locations)
    after_score = cost_aware_score_from_lessons(
        tuple(repaired.schedule.lessons), settings, travel, None,
    )
    assert after_score >= before_score


# --- internal tests (SPEC §6.7, added 2026-11-27) --------------------------------------------


def test_internal_test_pickup_drop_locations_basic():
    from scheduler.solver import internal_test_pickup_drop_locations

    student = _student("S1", [Window(0, 480, 1020, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL, ":drop"),
    })
    test = InternalTest("S1", (InternalTestOption(day=0, test_start=900),))

    pairs = internal_test_pickup_drop_locations((test,), _parsed(student), locations)

    assert pairs == [(locations(student, HOME), locations(student, MALL))]


def test_internal_test_pickup_drop_locations_skips_an_unresolved_location():
    from scheduler.solver import internal_test_pickup_drop_locations

    student = _student("S1", [Window(0, 480, 1020, (HOME,))])
    # MALL never resolves -- the DOUBLE-rule drop for a HOME pickup -- so the whole pair is
    # skipped, same as build_internal_test_candidates' own screening.
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    test = InternalTest("S1", (InternalTestOption(day=0, test_start=900),))

    pairs = internal_test_pickup_drop_locations((test,), _parsed(student), locations)

    assert pairs == []


def test_build_internal_test_candidates_basic_shape():
    student = _student("S1", [Window(0, 480, 1020, (HOME,))])
    meeting_point = _verified(MALL, ":meeting")
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL, ":drop"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{MALL.value}:meeting"): 10,
        (f"{MALL.value}:meeting", f"{MALL.value}:drop"): 8,
    })
    test = InternalTest("S1", (InternalTestOption(day=0, test_start=900),))

    candidates = build_internal_test_candidates(
        (test,), _parsed(student), _settings(), locations, meeting_point, travel,
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.student_id == "S1"
    assert c.lesson_type == LessonType.INTERNAL_TEST
    assert c.day == 0
    assert c.pickup.place == HOME
    assert c.drop.place == MALL  # DOUBLE's own table: home -> mall
    assert c.duration == 100
    assert c.latest_start == 900 - 10  # test_start - pre_minimum
    assert c.earliest_start == 835  # 900 - (75 - 8) = 833, rounded up to the 5-min grid


def test_build_internal_test_candidates_skips_an_option_that_cannot_fit():
    student = _student("S1", [Window(0, 480, 1020, (HOME,))])
    meeting_point = _verified(MALL, ":meeting")
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL, ":drop"),
    })
    # pre + post = 76 > the 75-minute teaching budget: infeasible, not clamped.
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{MALL.value}:meeting"): 40,
        (f"{MALL.value}:meeting", f"{MALL.value}:drop"): 36,
    })
    test = InternalTest("S1", (InternalTestOption(day=0, test_start=900),))

    candidates = build_internal_test_candidates(
        (test,), _parsed(student), _settings(), locations, meeting_point, travel,
    )
    assert candidates == []


def test_build_internal_test_candidates_empty_without_a_meeting_point():
    student = _student("S1", [Window(0, 480, 1020, (HOME,))])
    locations = _locations({("S1", HOME): _verified(HOME, ":S1")})
    test = InternalTest("S1", (InternalTestOption(day=0, test_start=900),))
    candidates = build_internal_test_candidates(
        (test,), _parsed(student), _settings(), locations, None, _fixed_travel(0),
    )
    assert candidates == []


def test_internal_test_is_scheduled_as_a_real_session_never_chained():
    student = _student("S1", [Window(0, 0, 1440, (HOME,))])
    meeting_point = _verified(MALL, ":meeting")
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL, ":drop"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{MALL.value}:meeting"): 10,
        (f"{MALL.value}:meeting", f"{MALL.value}:drop"): 10,
        (f"{HOME.value}:S1", f"{HOME.value}:S1"): 0,
    })
    test = InternalTest("S1", (InternalTestOption(day=0, test_start=900),))

    result = solve(
        _parsed(student), _settings(), travel, locations,
        internal_tests=(test,), internal_test_meeting_point=meeting_point,
    )

    test_lessons = [
        lesson for lesson in result.schedule.lessons
        if lesson.lesson_type == LessonType.INTERNAL_TEST
    ]
    assert len(test_lessons) == 1
    lesson = test_lessons[0]
    assert lesson.student_id == "S1"
    assert lesson.end - lesson.start == 100
    assert not lesson.chained
    assert result.unscheduled == ()


def test_internal_test_picks_at_most_one_offered_option():
    student = _student("S1", [Window(0, 0, 1440, (HOME,)), Window(1, 0, 1440, (HOME,))])
    meeting_point = _verified(MALL, ":meeting")
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL, ":drop"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{MALL.value}:meeting"): 10,
        (f"{MALL.value}:meeting", f"{MALL.value}:drop"): 10,
    })
    test = InternalTest("S1", (
        InternalTestOption(day=0, test_start=900), InternalTestOption(day=1, test_start=900),
    ))

    result = solve(
        _parsed(student), _settings(), travel, locations,
        internal_tests=(test,), internal_test_meeting_point=meeting_point,
    )

    test_lessons = [
        lesson for lesson in result.schedule.lessons
        if lesson.lesson_type == LessonType.INTERNAL_TEST
    ]
    assert len(test_lessons) == 1


# --- H9: at most 2 consecutive sessions without a break (added 2026-11-28) -------------------


def test_solver_never_produces_three_tight_sessions_in_a_row():
    """Three students whose windows are each exactly one lesson wide and line up back-to-back
    with zero slack (480-540, 540-600, 600-660) -- with zero travel time everywhere, chaining
    (or an unchained arc with no padding) all three is otherwise the obviously best fit. H9
    forbids it: at most 2 of the 3 can ever be scheduled that tightly packed, and whichever
    subset the solver does pick must itself be clean of any H9 violation."""
    s1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    s2 = _student("S2", [Window(0, 540, 600, (HOME,))])
    s3 = _student("S3", [Window(0, 600, 660, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"),
        ("S2", HOME): _verified(HOME, ":S2"),
        ("S3", HOME): _verified(HOME, ":S3"),
    })

    result = solve(_parsed(s1, s2, s3), _settings(), _fixed_travel(0), locations)

    scheduled_ids = {lesson.student_id for lesson in result.schedule.lessons}
    assert len(scheduled_ids) <= 2  # all 3, back-to-back with zero slack, is impossible under H9
    issues = validate(
        result.schedule, _parsed(s1, s2, s3), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK" not in {i.code for i in issues}


def test_solver_schedules_all_three_once_the_middle_window_has_slack():
    """Same three students, but S2's window is widened by 5 minutes on each side -- enough
    slack for the solver to land either neighbour's gap at exactly handover_break_minutes
    instead of 0, so all three fit without ever violating H9."""
    s1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    s2 = _student("S2", [Window(0, 535, 610, (HOME,))])
    s3 = _student("S3", [Window(0, 600, 670, (HOME,))])
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"),
        ("S2", HOME): _verified(HOME, ":S2"),
        ("S3", HOME): _verified(HOME, ":S3"),
    })

    result = solve(_parsed(s1, s2, s3), _settings(), _fixed_travel(0), locations)

    assert {lesson.student_id for lesson in result.schedule.lessons} == {"S1", "S2", "S3"}
    issues = validate(
        result.schedule, _parsed(s1, s2, s3), _settings(), travel_minutes=_fixed_travel(0),
    )
    assert "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK" not in {i.code for i in issues}


# --- Rule A: at most one day a week may have a gap over long_break_minutes (added 2026-11-28) --


def test_solver_closes_one_of_two_forced_long_gaps_with_a_flexible_student():
    """Day 0 (S1 480-540, S2 605-665) and day 1 (S4 480-540, S5 605-665) each have their own
    forced 65-minute gap, unavoidable no matter what (rule A can't undo a window-forced gap --
    it only tolerates up to max_days_with_long_break=1 for free). S3 is flexible across three
    options: close day 0's gap (541-601, home), close day 1's gap (same window shape), or sit
    alone on day 2 and close neither. Closing one gap leaves exactly 1 long-break day (allowed
    for free); closing neither leaves 2 (rule A's own excess tier, ranked above tier_sessions,
    must push the solver away from that) -- with zero travel cost everywhere, nothing else
    distinguishes the three options, so rule A alone must be what picks one of the first two."""
    # S3's own candidate on day 0/1 (545-605) leaves a 5-minute gap on each side of her --
    # exactly handover_break_minutes, so neither gap counts as "tight" under H9 (which would
    # otherwise forbid 3 back-to-back tight sessions) and neither is a long break either.
    s1 = _student("S1", [Window(0, 480, 540, (HOME,))])
    s2 = _student("S2", [Window(0, 610, 670, (HOME,))])
    s4 = _student("S4", [Window(1, 480, 540, (HOME,))])
    s5 = _student("S5", [Window(1, 610, 670, (HOME,))])
    s3 = _student("S3", [
        Window(0, 545, 605, (HOME,)), Window(1, 545, 605, (HOME,)), Window(2, 0, 1440, (HOME,)),
    ], max_sessions_per_week=1)  # one lesson only -- forces a choice of exactly one day
    locations = _locations({
        (sid, HOME): _verified(HOME, f":{sid}") for sid in ("S1", "S2", "S3", "S4", "S5")
    })

    result = solve(_parsed(s1, s2, s3, s4, s5), _settings(), _fixed_travel(0), locations)

    scheduled_ids = {lesson.student_id for lesson in result.schedule.lessons}
    assert scheduled_ids == {"S1", "S2", "S3", "S4", "S5"}
    by_day: dict[int, list] = defaultdict(list)
    for lesson in result.schedule.lessons:
        by_day[lesson.day].append(lesson)
    long_break_days = 0
    for lessons in by_day.values():
        lessons.sort(key=lambda lesson: lesson.start)
        for prev, nxt in zip(lessons, lessons[1:], strict=False):
            if nxt.start - prev.end > 30:
                long_break_days += 1
                break
    assert long_break_days == 1  # rule A tolerates exactly 1, but no more, given the choice
    s3_lesson = next(lesson for lesson in result.schedule.lessons if lesson.student_id == "S3")
    assert s3_lesson.day in (0, 1)  # must close one of the two gaps, not sit it out on day 2


# --- Stage 2 option re-pick (SPEC §6.1, added 2026-11-30) --------------------------------------


def test_stage2_repicks_an_earlier_same_day_window_to_close_a_long_break():
    """Mirrors the real-week bug (instructor report, 2026-11-30): stage 1 fixes the day and the
    lesson count per student, but may still leave a student in a *window* that creates an
    avoidable long break, when another same-day window of theirs would close it -- stage 1's
    own tier_A should already prefer this, but on a big real model it can run out of budget
    before finding it (SPEC §6.2's own diagnosis). Stage 2 gets a second, much cheaper chance:
    with the day's order and chain/unchain nature already fixed, re-picking B's window is a
    plain substitution, no circuit needed."""
    home_p = _verified(HOME, ":P")
    home_b = _verified(HOME, ":B")
    p_cand = Candidate(
        student_id="P", lesson_type=LessonType.STANDARD, day=0, pickup=home_p, drop=home_p,
        duration=60, earliest_start=480, latest_start=480,
    )
    # What "stage 1" chose: B's late window, 210 minutes after P ends -- a long break.
    b_late = Candidate(
        student_id="B", lesson_type=LessonType.STANDARD, day=0, pickup=home_b, drop=home_b,
        duration=60, earliest_start=750, latest_start=750,
    )
    # A same-day sibling stage 1 could have used instead: starts exactly when P ends, 0 gap.
    b_early = Candidate(
        student_id="B", lesson_type=LessonType.STANDARD, day=0, pickup=home_b, drop=home_b,
        duration=60, earliest_start=540, latest_start=540,
    )

    winning = [(0, p_cand, 480), (1, b_late, 750)]
    chain_resolved = {(0, 1): False}
    stage1_nodes = [
        _Node(candidate=p_cand, scheduled=None, start=None),
        _Node(candidate=b_late, scheduled=None, start=None),
        _Node(candidate=b_early, scheduled=None, start=None),  # idx 2: not in `winning`
    ]
    students_by_id = {
        "P": _student("P", [Window(0, 480, 540, (HOME,))]),
        "B": _student("B", [Window(0, 750, 810, (HOME,)), Window(0, 540, 600, (HOME,))]),
    }

    lessons, nonreproducible = _solve_stage2(
        winning, chain_resolved, stage1_nodes, _settings(), _fixed_travel(0),
        _locations({}), students_by_id,
    )

    assert not nonreproducible
    by_student = {lesson.student_id: lesson for lesson in lessons}
    assert by_student["B"].start == 540  # re-picked the early window, right after P
    assert by_student["B"].end == 600
    assert by_student["P"].end == by_student["B"].start  # the long break is gone entirely


def test_stage2_leaves_a_single_option_lesson_exactly_as_stage1_placed_it():
    """No sibling to re-pick (the common case): behaves exactly as before this feature --
    same single candidate, re-timed only within its own one window."""
    home_p = _verified(HOME, ":P")
    p_cand = Candidate(
        student_id="P", lesson_type=LessonType.STANDARD, day=0, pickup=home_p, drop=home_p,
        duration=60, earliest_start=480, latest_start=540,
    )
    winning = [(0, p_cand, 480)]
    stage1_nodes = [_Node(candidate=p_cand, scheduled=None, start=None)]
    students_by_id = {"P": _student("P", [Window(0, 480, 600, (HOME,))])}

    lessons, _ = _solve_stage2(
        winning, {}, stage1_nodes, _settings(), _fixed_travel(0), _locations({}), students_by_id,
    )

    assert len(lessons) == 1
    assert lessons[0].student_id == "P"
    assert lessons[0].pickup.key == home_p.key
    assert lessons[0].drop.key == home_p.key


# --- H10: an internal test's own session must contain its fixed test time (added 2026-11-29,
# instructor report -- critical bug: the solved session and the displayed/stored test time
# came from two different offered options when a student had several on the same day) -------


def test_internal_test_with_several_same_day_options_matches_its_own_chosen_one():
    """Several offered options on the same day -- whichever one solve() actually uses, its own
    test_start must fall inside the session it produced (internal_test_option_for_lesson,
    rules.py), and validate() must report no H10 violation."""
    student = _student("S1", [Window(1, 0, 1440, (HOME,))])
    meeting_point = _verified(MALL, ":meeting")
    locations = _locations({
        ("S1", HOME): _verified(HOME, ":S1"), ("S1", MALL): _verified(MALL, ":drop"),
    })
    travel = _travel_table({
        (f"{HOME.value}:S1", f"{MALL.value}:meeting"): 10,
        (f"{MALL.value}:meeting", f"{MALL.value}:drop"): 10,
    })
    test = InternalTest("S1", (
        InternalTestOption(day=1, test_start=900),
        InternalTestOption(day=1, test_start=980),
        InternalTestOption(day=1, test_start=1050),
    ))

    result = solve(
        _parsed(student), _settings(), travel, locations,
        internal_tests=(test,), internal_test_meeting_point=meeting_point,
    )

    test_lessons = [
        lesson for lesson in result.schedule.lessons
        if lesson.lesson_type == LessonType.INTERNAL_TEST
    ]
    assert len(test_lessons) == 1
    lesson = test_lessons[0]
    option = internal_test_option_for_lesson(test, lesson, _settings(), meeting_point, travel)
    assert option is not None  # the chosen session must match exactly one offered option
    assert lesson.start + 10 <= option.test_start  # start + drive(pickup, meeting) <= T
    assert option.test_start + 25 + 10 <= lesson.end  # T + 25 + drive(meeting, drop) <= end

    issues = validate(
        result.schedule, _parsed(student), _settings(), travel_minutes=travel,
        internal_tests=(test,), internal_test_meeting_point=meeting_point,
    )
    assert not any(i.code.startswith("H10_") for i in issues)


# --- end-of-day mall-avoidance (SPEC §6.x, added 2026-12-04) -----------------------------------


def test_mall_end_tier_is_a_literal_zero_when_no_candidate_is_on_an_avoid_day():
    """`tier_mall_end` is built purely from arcs on `mall_end_avoid_days` -- with every candidate
    on a day outside that set, no term is ever appended, so it stays the plain int 0 by
    construction (never merely 0-valued at the optimum)."""
    settings = _settings(mall_end_avoid_days=())
    student = _student("S1", [Window(1, 480, 600, (MALL,))])
    locations = _locations({("S1", MALL): _verified(MALL)})
    candidates = build_candidates(
        _parsed(student), settings, locations, lesson_types=(LessonType.STANDARD,),
    )
    _model, _nodes, _tms, _tf, _ta, _ts, _t2, _t3, _t4, _tb, tier_mall_end, *_rest = (
        scheduler.solver._build_stage1_model(candidates, settings, _fixed_travel(0), ())
    )
    assert tier_mall_end == 0


def test_solve_prefers_ending_an_avoid_day_away_from_the_mall():
    """Two students, one only reachable at the mall and one only reachable at a home far from
    it (SPEC: 'near' is within mall_end_near_minutes), on a day in mall_end_avoid_days (Sunday,
    day 0, by default). Travel is symmetric either way round, so alone-driving/idle/tie-break
    are indifferent to the order -- only the new rule prefers finishing with the home student,
    not the mall one."""
    mall = _verified(MALL)
    home = _verified(HOME, ":far")
    s_mall = _student("S1", [Window(0, 480, 1440, (MALL,))])
    s_home = _student("S2", [Window(0, 480, 1440, (HOME,))])
    locations = _locations({("S1", MALL): mall, ("S2", HOME): home})
    travel = _travel_table({
        (mall.key, mall.key): 0, (home.key, home.key): 0,
        (mall.key, home.key): 20, (home.key, mall.key): 20,
    })
    result = solve(_parsed(s_mall, s_home), _settings(), travel, locations)
    assert result.status == "OPTIMAL"
    lessons = sorted(result.schedule.lessons, key=lambda lesson: lesson.start)
    assert len(lessons) == 2
    assert lessons[-1].student_id == "S2"  # ends at the home far from the mall, not the mall


def test_mall_end_preference_never_blocks_scheduling_when_unavoidable():
    """Soft, never a hard rule (SPEC): when every feasible arrangement ends at the mall anyway
    (here, the only other student's own window doesn't even open until after the mall
    student's), the solve must still fully succeed, just with a non-zero tier_mall_end."""
    mall = _verified(MALL)
    home = _verified(HOME, ":far")
    s_mall = _student("S1", [Window(0, 480, 600, (MALL,))])
    s_home = _student("S2", [Window(0, 300, 420, (HOME,))])
    locations = _locations({("S1", MALL): mall, ("S2", HOME): home})
    travel = _travel_table({
        (mall.key, mall.key): 0, (home.key, home.key): 0,
        (mall.key, home.key): 20, (home.key, mall.key): 20,
    })
    result = solve(_parsed(s_mall, s_home), _settings(), travel, locations)
    assert result.status == "OPTIMAL"
    assert len(result.schedule.lessons) == 2  # still both scheduled -- the rule never drops one


def test_stage2_option_repick_can_change_which_student_ends_an_avoid_day():
    """Stage 2 reruns this same preference over its own option re-pick (SPEC: 'stage 2 can
    reorder the day and re-pick options') -- directly exercised via `_solve_stage2`, mirroring
    `test_stage2_repicks_an_earlier_same_day_window_to_close_a_long_break`'s own pattern: a
    sibling candidate stage 1 didn't pick (idx 1, not in `winning`) that stage 2 may substitute
    in instead. Only one student/lesson this day, so no alone-driving/idle term can possibly
    differ between the two options -- isolating the mall-avoidance tier as the only thing that
    can move the pick."""
    mall = _verified(MALL)
    home = _verified(HOME, ":far")
    # Stage 1's own pick: ends the day at the mall.
    mall_cand = Candidate(
        student_id="S2", lesson_type=LessonType.STANDARD, day=0, pickup=mall, drop=mall,
        duration=60, earliest_start=560, latest_start=600,
    )
    # A same-day sibling stage 1 could have used instead: a home far from the mall.
    home_cand = Candidate(
        student_id="S2", lesson_type=LessonType.STANDARD, day=0, pickup=home, drop=home,
        duration=60, earliest_start=560, latest_start=600,
    )
    winning = [(0, mall_cand, 560)]
    stage1_nodes = [
        _Node(candidate=mall_cand, scheduled=None, start=None),
        _Node(candidate=home_cand, scheduled=None, start=None),  # idx 1: not in `winning`
    ]
    students_by_id = {"S2": _student("S2", [Window(0, 560, 660, (MALL, HOME))])}
    travel = _travel_table({(mall.key, home.key): 20, (home.key, mall.key): 20})

    lessons, _ = _solve_stage2(
        winning, {}, stage1_nodes, _settings(), travel, _locations({}), students_by_id,
    )

    assert len(lessons) == 1
    assert lessons[0].drop.place == Place.HOME  # re-picked away from the mall-ending option
