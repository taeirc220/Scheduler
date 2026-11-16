"""Before/after measurement for the cost-aware objective (SPEC §6.2, added 2026-11-16).

Runs the solver on one roster workbook under the legacy objective and three cost-aware
profiles (mild/medium/strong), and reports, for each: lesson count, teaching minutes,
zero-lesson students (with reasons), a histogram of students by lesson count, total minutes
driving alone, total idle minutes, the sum of each used day's own end time across the week, and
solve time per stage. Also prints one sample day side by side across all four runs.

A one-off analysis tool (scripts/ convention), not part of the API. Needs GOOGLE_MAPS_API_KEY
(or ORS_API_KEY + GEO_PROVIDER=ors) in .env, like the other scripts/ tools.

Usage:
    .venv/Scripts/python scripts/measure_cost_aware_objective.py --roster PATH [--time-limit 60]
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from scheduler.geo import GeoError  # noqa: E402
from scheduler.models import DayHours, LessonType, Schedule, Settings  # noqa: E402
from scheduler.parser import parse_workbook  # noqa: E402
from scheduler.places import load_places  # noqa: E402
from scheduler.providers import make_provider  # noqa: E402
from scheduler.routing import build_location_for, build_travel_minutes  # noqa: E402
from scheduler.rules import drive_minutes  # noqa: E402
from scheduler.session import PLACES_FILE  # noqa: E402
from scheduler.solver import build_candidates, solve  # noqa: E402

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
    total_lessons: int
    double_count: int
    standard_count: int
    teaching_minutes: int
    zero_lesson: list[tuple[str, str]]  # (student_id, reason)
    students_by_lesson_count: Counter
    solo_drive_minutes: float
    idle_minutes: float
    day_end_sum: int
    status: str
    tiers_completed: int
    deterministic_time_used: float
    largest_coefficient: int
    sample_day_number: int
    sample_day: list[str]


def _largest_coefficient(settings: Settings) -> int:
    if settings.objective_mode != "cost_aware":
        return 0
    from scheduler.solver import _OBJECTIVE_SCALE
    return round(_OBJECTIVE_SCALE * max(
        settings.solo_drive_cost_per_minute, settings.idle_cost_per_minute,
        settings.day_end_cost_per_minute,
    ))


def _measure(
    profile: str, schedule: Schedule, settings: Settings, travel_minutes, status: str,
    tiers_completed: int, deterministic_time_used: float,
    zero_lesson: list[tuple[str, str]], sample_day: int,
) -> Measurement:
    by_day: dict[int, list] = defaultdict(list)
    for lesson in schedule.lessons:
        by_day[lesson.day].append(lesson)
    for lessons in by_day.values():
        lessons.sort(key=lambda lesson: lesson.start)

    solo_minutes = 0.0
    idle_minutes = 0.0
    day_end_sum = 0
    for lessons in by_day.values():
        day_end_sum += lessons[-1].end
        for previous, current in zip(lessons, lessons[1:], strict=False):
            if current.chained:
                continue
            drive = drive_minutes(previous.drop, current.pickup, travel_minutes, settings)
            if drive is None:
                continue
            solo_minutes += drive
            idle_minutes += max(0, current.start - previous.end - drive)

    counts: Counter = Counter()
    for lesson in schedule.lessons:
        counts[lesson.student_id] += 1
    students_by_lesson_count: Counter = Counter(counts.values())

    double = [
        lesson for lesson in schedule.lessons if lesson.lesson_type == LessonType.DOUBLE
    ]
    standard = [
        lesson for lesson in schedule.lessons if lesson.lesson_type == LessonType.STANDARD
    ]
    teaching_minutes = sum(settings.minutes_for(lesson.lesson_type) for lesson in schedule.lessons)

    sample = [
        f"  {lesson.student_id}: {lesson.start}-{lesson.end} {lesson.lesson_type.value} "
        f"{'chained' if lesson.chained else 'unchained'}"
        for lesson in by_day.get(sample_day, [])
    ]

    return Measurement(
        profile=profile, total_lessons=len(schedule.lessons), double_count=len(double),
        standard_count=len(standard), teaching_minutes=teaching_minutes, zero_lesson=zero_lesson,
        students_by_lesson_count=students_by_lesson_count, solo_drive_minutes=solo_minutes,
        idle_minutes=idle_minutes, day_end_sum=day_end_sum, status=status,
        tiers_completed=tiers_completed,
        deterministic_time_used=deterministic_time_used,
        largest_coefficient=_largest_coefficient(settings), sample_day_number=sample_day,
        sample_day=sample,
    )


def _print(measurement: Measurement) -> None:
    m = measurement
    zero_lesson_text = ", ".join(f"{sid}({reason})" for sid, reason in m.zero_lesson) or "none"
    counts_text = ", ".join(
        f"{k} lesson(s): {v}" for k, v in sorted(m.students_by_lesson_count.items())
    )
    print(f"\n=== {m.profile} ===")
    print(f"status={m.status} tiers_completed={m.tiers_completed} "
          f"det_time={m.deterministic_time_used:.1f}s largest_coef={m.largest_coefficient}")
    print(f"lessons={m.total_lessons} (DOUBLE={m.double_count}, STANDARD={m.standard_count}) "
          f"teaching_minutes={m.teaching_minutes}")
    print(f"solo_drive_minutes={m.solo_drive_minutes:.0f} idle_minutes={m.idle_minutes:.0f} "
          f"day_end_sum={m.day_end_sum}")
    print(f"zero_lesson_students={len(m.zero_lesson)}: {zero_lesson_text}")
    print(f"students_by_lesson_count: {counts_text}")
    print(f"sample day {m.sample_day_number}:")
    for line in m.sample_day:
        print(line)


def main(argv: list[str] | None = None, *, provider=None, places=None) -> dict[str, Measurement]:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", required=True, type=Path)
    parser.add_argument("--time-limit", type=int, default=60)
    parser.add_argument("--sample-day", type=int, default=0)
    args = parser.parse_args(argv)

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
    candidates = build_candidates(parsed, Settings(working_hours=_DEFAULT_HOURS), week.location_for)
    travel_minutes = build_travel_minutes(provider, week, candidates)

    results: dict[str, Measurement] = {}
    for profile, overrides in PROFILES.items():
        settings = Settings(
            working_hours=_DEFAULT_HOURS, solver_time_limit_seconds=args.time_limit, **overrides,
        )
        result = solve(parsed, settings, travel_minutes, week.location_for)
        zero_lesson = [(u.student_id, u.reason) for u in result.unscheduled]
        measurement = _measure(
            profile, result.schedule, settings, travel_minutes, result.status,
            result.tiers_completed, result.deterministic_time_used, zero_lesson,
            args.sample_day,
        )
        results[profile] = measurement
        _print(measurement)

    return results


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
