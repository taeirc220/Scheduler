"""Before/after measurement for the cost-aware objective (SPEC §6.2, added 2026-11-16).

Runs the solver on one roster workbook under the legacy objective and three cost-aware
profiles (mild/medium/strong), and reports, for each: lesson count, teaching minutes, a
histogram of students by lesson count (0/1/2/3+), zero-lesson students with reasons, total
minutes driving alone, total idle minutes, each used day's own first start/last end, the
cost-aware net score, status, and solve time per stage. Also:

- A search-quality check (point 2 of the instructor's feedback): scores the legacy schedule
  under each cost-aware profile's own formula and compares it with that profile's own result --
  if legacy scores higher, the cost-aware search underperformed.
- For each student dropped as NOT_WORTH_THE_COST in any cost-aware profile: an estimate of
  what their cheapest candidate would have cost (solo minutes, idle minutes, added day span)
  against its value (student IDs only), and a repair-pass check (point 2) that forces their
  cheapest candidate in and re-solves briefly, distinguishing a genuine search gap from a real
  capacity conflict.
- One sample day, side by side across every profile run.

A one-off analysis tool (scripts/ convention), not part of the API. Needs GOOGLE_MAPS_API_KEY
(or ORS_API_KEY + GEO_PROVIDER=ors) in .env, like the other scripts/ tools.

Usage:
    .venv/Scripts/python scripts/measure_cost_aware_objective.py --roster PATH [--time-limit 60]
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from scheduler.geo import GeoError  # noqa: E402
from scheduler.models import (  # noqa: E402
    DayHours,
    Lesson,
    LessonType,
    Schedule,
    Settings,
    SolveResult,
    Unscheduled,
)
from scheduler.parser import parse_workbook  # noqa: E402
from scheduler.places import load_places  # noqa: E402
from scheduler.providers import make_provider  # noqa: E402
from scheduler.routing import build_location_for, build_travel_minutes  # noqa: E402
from scheduler.rules import drive_minutes  # noqa: E402
from scheduler.session import PLACES_FILE  # noqa: E402
from scheduler.solver import (  # noqa: E402
    _OBJECTIVE_SCALE,
    _build_result,
    _solve_stage1,
    _solve_stage2,
    build_candidates,
    cost_aware_score_from_lessons,
    repair_cost_aware_result,
)

_DEFAULT_HOURS = {day: DayHours(7 * 60, 20 * 60) for day in range(5)}

# Three cost-weight profiles (SPEC §6.2's calibration-by-example): the solo-driving/idle weights
# scale with aggressiveness; day_end stays inside the user-specified 0.05-0.1 band at every
# level (a lesson appended with zero added dead time must always be worth scheduling: duration
# * (1 - day_end_cost_per_minute) > 0 for any value below 1.0, comfortably true here).
# Fairness decay/boost are fixed across profiles -- only the cost weights vary.
PROFILES: dict[str, dict] = {
    "legacy": {"objective_mode": "legacy"},
    "mild": {
        "objective_mode": "cost_aware", "solo_drive_cost_per_minute": 1.0,
        "idle_cost_per_minute": 0.15, "day_end_cost_per_minute": 0.05,
    },
    "medium": {
        "objective_mode": "cost_aware", "solo_drive_cost_per_minute": 2.0,
        "idle_cost_per_minute": 0.3, "day_end_cost_per_minute": 0.08,
    },
    "strong": {
        "objective_mode": "cost_aware", "solo_drive_cost_per_minute": 3.5,
        "idle_cost_per_minute": 0.5, "day_end_cost_per_minute": 0.1,
    },
}


@dataclass
class Measurement:
    profile: str
    settings: Settings
    lessons: list[Lesson]
    total_lessons: int
    double_count: int
    standard_count: int
    teaching_minutes: int
    zero_lesson: list[tuple[str, str]]  # (student_id, reason)
    students_by_lesson_count: dict[int, int]  # 0/1/2/3+ -> count
    solo_drive_minutes: float
    idle_minutes: float
    day_bounds: dict[int, tuple[int, int]]  # day -> (first_start, last_end)
    net_score: int
    status: str
    tiers_completed: int
    stage1_time: float
    stage2_time: float
    deterministic_time_used: float
    largest_coefficient: int


def _largest_coefficient(settings: Settings) -> int:
    if settings.objective_mode != "cost_aware":
        return 0
    return round(_OBJECTIVE_SCALE * max(
        settings.solo_drive_cost_per_minute, settings.idle_cost_per_minute,
        settings.day_end_cost_per_minute,
    ))


def _day_metrics(lessons: list[Lesson], settings: Settings, travel_minutes) -> tuple[
    float, float, dict[int, tuple[int, int]],
]:
    by_day: dict[int, list[Lesson]] = defaultdict(list)
    for lesson in lessons:
        by_day[lesson.day].append(lesson)
    for day_lessons in by_day.values():
        day_lessons.sort(key=lambda lesson: lesson.start)

    solo_minutes = 0.0
    idle_minutes = 0.0
    day_bounds: dict[int, tuple[int, int]] = {}
    for day, day_lessons in by_day.items():
        day_bounds[day] = (day_lessons[0].start, day_lessons[-1].end)
        for previous, current in zip(day_lessons, day_lessons[1:], strict=False):
            if current.chained:
                continue
            drive = drive_minutes(previous.drop, current.pickup, travel_minutes, settings)
            if drive is None:
                continue
            solo_minutes += drive
            idle_minutes += max(0, current.start - previous.end - drive)
    return solo_minutes, idle_minutes, day_bounds


def _lesson_count_histogram(lessons: list[Lesson], all_student_ids: set[str]) -> dict[int, int]:
    counts: Counter = Counter()
    for lesson in lessons:
        counts[lesson.student_id] += 1
    histogram: Counter = Counter()
    for student_id in all_student_ids:
        n = counts.get(student_id, 0)
        histogram[min(n, 3)] += 1
    return dict(histogram)


def _measure(
    profile: str, settings: Settings, lessons: list[Lesson], travel_minutes, status: str,
    tiers_completed: int, deterministic_time_used: float, stage1_time: float, stage2_time: float,
    zero_lesson: list[tuple[str, str]], all_student_ids: set[str],
    fairness_boost_by_student: dict[str, float] | None,
) -> Measurement:
    solo_minutes, idle_minutes, day_bounds = _day_metrics(lessons, settings, travel_minutes)
    double = [lesson for lesson in lessons if lesson.lesson_type == LessonType.DOUBLE]
    standard = [lesson for lesson in lessons if lesson.lesson_type == LessonType.STANDARD]
    teaching_minutes = sum(settings.minutes_for(lesson.lesson_type) for lesson in lessons)
    net_score = cost_aware_score_from_lessons(
        tuple(lessons), settings, travel_minutes, fairness_boost_by_student,
    )
    return Measurement(
        profile=profile, settings=settings, lessons=lessons, total_lessons=len(lessons),
        double_count=len(double), standard_count=len(standard), teaching_minutes=teaching_minutes,
        zero_lesson=zero_lesson,
        students_by_lesson_count=_lesson_count_histogram(lessons, all_student_ids),
        solo_drive_minutes=solo_minutes, idle_minutes=idle_minutes, day_bounds=day_bounds,
        net_score=net_score, status=status, tiers_completed=tiers_completed,
        stage1_time=stage1_time, stage2_time=stage2_time,
        deterministic_time_used=deterministic_time_used,
        largest_coefficient=_largest_coefficient(settings),
    )


def _print(measurement: Measurement) -> None:
    m = measurement
    zero_lesson_text = ", ".join(f"{sid}({reason})" for sid, reason in m.zero_lesson) or "none"
    counts_text = ", ".join(
        f"{'3+' if k == 3 else k} lesson(s): {v}"
        for k, v in sorted(m.students_by_lesson_count.items())
    )
    day_bounds_text = ", ".join(
        f"day {day}: {start}-{end}" for day, (start, end) in sorted(m.day_bounds.items())
    )
    print(f"\n=== {m.profile} ===")
    print(f"status={m.status} tiers_completed={m.tiers_completed} net_score={m.net_score} "
          f"largest_coef={m.largest_coefficient}")
    print(f"stage1_time={m.stage1_time:.1f}s stage2_time={m.stage2_time:.1f}s "
          f"det_time={m.deterministic_time_used:.1f}s")
    print(f"lessons={m.total_lessons} (DOUBLE={m.double_count}, STANDARD={m.standard_count}) "
          f"teaching_minutes={m.teaching_minutes}")
    print(f"solo_drive_minutes={m.solo_drive_minutes:.0f} idle_minutes={m.idle_minutes:.0f}")
    print(f"day first-start/last-end: {day_bounds_text}")
    print(f"zero_lesson_students={len(m.zero_lesson)}: {zero_lesson_text}")
    print(f"students_by_lesson_count: {counts_text}")


def _print_search_quality_check(measurements: dict[str, Measurement], travel_minutes) -> None:
    legacy = measurements.get("legacy")
    print("\n=== Search-quality check (point 2) ===")
    if legacy is None:
        print("(skipped -- legacy not in --profiles)")
        return
    for profile, m in measurements.items():
        if profile == "legacy":
            continue
        legacy_score_here = cost_aware_score_from_lessons(
            tuple(legacy.lessons), m.settings, travel_minutes, None,
        )
        verdict = "OK (cost-aware >= legacy)" if m.net_score >= legacy_score_here else \
            "FAILING (legacy scores higher -- search underperformed)"
        print(
            f"{profile}: own net_score={m.net_score}, legacy schedule scored under {profile}'s "
            f"formula={legacy_score_here} -> {verdict}",
        )


def _not_worth_the_cost_breakdown(
    measurement: Measurement, parsed, settings_template: Settings, travel_minutes,
    location_for,
) -> None:
    dropped_ids = [
        sid for sid, reason in measurement.zero_lesson if reason == "NOT_WORTH_THE_COST"
    ]
    print(f"\n=== NOT_WORTH_THE_COST breakdown, {measurement.profile} profile (point 5) ===")
    if not dropped_ids:
        print("none")
        return
    settings = measurement.settings
    by_day: dict[int, list[Lesson]] = defaultdict(list)
    for lesson in measurement.lessons:
        by_day[lesson.day].append(lesson)
    for day_lessons in by_day.values():
        day_lessons.sort(key=lambda lesson: lesson.start)

    candidates = build_candidates(
        parsed, settings_template, location_for, lesson_types=(LessonType.STANDARD,),
    )
    by_student_candidates: dict[str, list] = defaultdict(list)
    for candidate in candidates:
        by_student_candidates[candidate.student_id].append(candidate)

    for student_id in dropped_ids:
        best = None  # (net_benefit, solo, idle, span_added, value)
        for candidate in by_student_candidates.get(student_id, ()):
            day_lessons = by_day.get(candidate.day, [])
            value = candidate.duration
            if not day_lessons:
                solo, idle, span_added = 0.0, 0.0, candidate.duration
            else:
                last = day_lessons[-1]
                drive = drive_minutes(last.drop, candidate.pickup, travel_minutes, settings)
                solo = drive or 0.0
                idle = 0.0  # best case: appended immediately after the required drive
                span_added = candidate.duration + solo
            cost = (
                settings.solo_drive_cost_per_minute * solo
                + settings.idle_cost_per_minute * idle
                + settings.day_end_cost_per_minute * span_added
            )
            net = value - cost
            if best is None or net > best[0]:
                best = (net, solo, idle, span_added, value)
        if best is None:
            print(f"{student_id}: no STANDARD candidate at all")
            continue
        _net, solo, idle, span_added, value = best
        print(
            f"{student_id}: best-case estimate -- value={value:.0f}min, "
            f"solo={solo:.0f}min, idle={idle:.0f}min, added_span={span_added:.0f}min "
            f"(net={_net:.0f})",
        )


def _run_repair_pass(
    measurement: Measurement, parsed, travel_minutes, location_for,
) -> None:
    """Point 2: for each NOT_WORTH_THE_COST student, force their cheapest candidate in and
    re-solve briefly, keeping the repair only if the net score actually improves. Distinguishes
    a genuine search gap (the repair recovers the student with a better net score) from a real
    capacity conflict (the repair can't improve on the original -- the student's own value
    really doesn't cover what scheduling them would cost elsewhere)."""
    dropped_ids = {
        sid for sid, reason in measurement.zero_lesson if reason == "NOT_WORTH_THE_COST"
    }
    print(f"\n=== Repair pass, {measurement.profile} profile (point 2) ===")
    if not dropped_ids:
        print("none to repair")
        return

    settings = measurement.settings
    before_score = cost_aware_score_from_lessons(
        tuple(measurement.lessons), settings, travel_minutes, None,
    )
    fake_result = SolveResult(
        schedule=Schedule(tuple(measurement.lessons)), status=measurement.status,
        objective_gap=0.0,
        unscheduled=tuple(
            Unscheduled(sid, reason, "") for sid, reason in measurement.zero_lesson
        ),
        tiers_completed=measurement.tiers_completed,
        deterministic_time_used=measurement.deterministic_time_used,
        possibly_nonreproducible=False,
    )
    t0 = time.monotonic()
    repaired = repair_cost_aware_result(
        fake_result, parsed, settings, travel_minutes, location_for,
        repair_time_limit_seconds=20,
    )
    repair_time = time.monotonic() - t0
    after_score = cost_aware_score_from_lessons(
        tuple(repaired.schedule.lessons), settings, travel_minutes, None,
    )
    recovered = dropped_ids - {u.student_id for u in repaired.unscheduled}
    print(f"repair_time={repair_time:.1f}s before_score={before_score} after_score={after_score}")
    if recovered:
        print(f"recovered ({len(recovered)}): {', '.join(sorted(recovered))} "
              "-- this was a search gap, not a hard conflict")
    else:
        print("none recovered -- consistent with a real capacity conflict, not a search gap")


def _print_sample_day(measurements: dict[str, Measurement], sample_day: int) -> None:
    print(f"\n=== Sample day {sample_day}, side by side (point 6) ===")
    for profile, m in measurements.items():
        print(f"\n-- {profile} --")
        day_lessons = sorted(
            (lesson for lesson in m.lessons if lesson.day == sample_day),
            key=lambda lesson: lesson.start,
        )
        if not day_lessons:
            print("  (no lessons this day)")
            continue
        previous = None
        for lesson in day_lessons:
            gap = f", gap={lesson.start - previous.end}min" if previous else ""
            print(
                f"  {lesson.student_id}: {lesson.start}-{lesson.end} {lesson.lesson_type.value} "
                f"{lesson.pickup.place.value}->{lesson.drop.place.value} "
                f"{'chained' if lesson.chained else 'unchained'}{gap}",
            )
            previous = lesson


def _run_one(
    profile: str, parsed, settings: Settings, travel_minutes, location_for,
    all_student_ids: set[str], legacy_measurement: Measurement | None = None,
) -> Measurement:
    t0 = time.monotonic()
    stage1_result, winning, chain_resolved, stage1_nodes, used_greedy_floor = _solve_stage1(
        parsed, settings, travel_minutes, location_for, (),
    )
    t1 = time.monotonic()
    students_by_id = {student.id: student for student in parsed.students}
    lessons, stage2_nonreproducible = _solve_stage2(
        winning, chain_resolved, stage1_nodes, settings, travel_minutes, location_for,
        students_by_id, None,
    )
    t2 = time.monotonic()
    lessons = [lesson for lesson in lessons if lesson.lesson_type != LessonType.TEST]
    result = _build_result(
        lessons, parsed, settings, location_for, stage1_nodes,
        stage1_result.tiers_completed, stage1_result.deterministic_time_used,
        stage1_result.possibly_nonreproducible or stage2_nonreproducible or used_greedy_floor,
        status="OPTIMAL" if stage1_result.all_optimal and not used_greedy_floor else "FEASIBLE",
        objective_gap=stage1_result.worst_gap,
    )
    result_lessons = list(result.schedule.lessons)
    zero_lesson = [(u.student_id, u.reason) for u in result.unscheduled]

    # Top-level safety net (SPEC §6.2, same as solve()'s own): this script calls
    # _solve_stage1/_solve_stage2 directly (for per-stage timing solve() doesn't expose), so it
    # must apply solve()'s own "never worse than legacy" comparison itself, or it would silently
    # report a result solve() would actually have replaced with legacy's.
    if legacy_measurement is not None:
        own_score = cost_aware_score_from_lessons(
            tuple(result_lessons), settings, travel_minutes, None,
        )
        legacy_score = cost_aware_score_from_lessons(
            tuple(legacy_measurement.lessons), settings, travel_minutes, None,
        )
        if legacy_score > own_score:
            result_lessons = legacy_measurement.lessons
            zero_lesson = legacy_measurement.zero_lesson
    return _measure(
        profile, settings, result_lessons, travel_minutes, result.status,
        result.tiers_completed, stage1_result.deterministic_time_used, t1 - t0, t2 - t1,
        zero_lesson, all_student_ids, None,
    )


def main(argv: list[str] | None = None, *, provider=None, places=None) -> dict[str, Measurement]:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", required=True, type=Path)
    parser.add_argument("--time-limit", type=int, default=60)
    parser.add_argument("--sample-day", type=int, default=0)
    parser.add_argument(
        "--profiles", nargs="+", default=list(PROFILES),
        help="which profiles to run, e.g. --profiles legacy medium strong",
    )
    parser.add_argument(
        "--legacy-hinted-only", action="store_true",
        help="skip the unhinted/greedy-hinted stage-1 variants, keeping only the "
             "legacy-hinted one -- an ablation to check whether best-of-three is needed",
    )
    args = parser.parse_args(argv)

    if args.legacy_hinted_only:
        import scheduler.solver as solver_module
        solver_module._LEGACY_HINTED_ONLY = True

    if provider is None:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        try:
            provider = make_provider()
        except GeoError as exc:
            raise SystemExit(f"Cannot start: {exc.category}. Check the key in .env") from None

    parsed = parse_workbook(args.roster)
    if places is None:
        places = load_places(PLACES_FILE)
    week = build_location_for(provider, parsed.students, places)
    base_settings = Settings(working_hours=_DEFAULT_HOURS)
    candidates = build_candidates(parsed, base_settings, week.location_for)
    travel_minutes = build_travel_minutes(provider, week, candidates)
    all_student_ids = {student.id for student in parsed.students}

    results: dict[str, Measurement] = {}
    for profile in args.profiles:
        overrides = PROFILES[profile]
        settings = Settings(
            working_hours=_DEFAULT_HOURS, solver_time_limit_seconds=args.time_limit, **overrides,
        )
        measurement = _run_one(
            profile, parsed, settings, travel_minutes, week.location_for, all_student_ids,
            legacy_measurement=results.get("legacy"),
        )
        results[profile] = measurement
        _print(measurement)

    _print_search_quality_check(results, travel_minutes)
    for profile, measurement in results.items():
        if profile == "legacy":
            continue
        _not_worth_the_cost_breakdown(
            measurement, parsed, base_settings, travel_minutes, week.location_for,
        )
        _run_repair_pass(measurement, parsed, travel_minutes, week.location_for)
    _print_sample_day(results, args.sample_day)

    return results


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
