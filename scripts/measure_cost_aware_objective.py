"""Before/after measurement for the cost-aware objective (SPEC §6.2, added 2026-11-16).

Runs the solver on one roster workbook under the legacy objective and the "light" cost-aware
profile (medium/strong are kept as optional, non-default settings -- SPEC §6.2: solve time on
the real week was measured to grow steeply with the cost weights), and reports, for each: lesson
count, teaching minutes, a histogram of students by lesson count (0/1/2/3+), zero-lesson students
with reasons, total minutes driving alone, total idle minutes, teaching share, each used day's
own first start/last end, the cost-aware net score, status, and solve time per step. Also:

- A search-quality check: scores the legacy schedule under each cost-aware profile's own
  formula and compares it with that profile's own result -- if legacy scores higher, the
  cost-aware search underperformed.
- For each student dropped as NOT_WORTH_THE_COST in any cost-aware profile: an estimate of
  what their cheapest candidate would have cost (solo minutes, idle minutes, added day span)
  against its value (student IDs only), and a repair-pass check that forces their cheapest
  candidate in and re-solves briefly, distinguishing a genuine search gap from a real capacity
  conflict.
- One sample day, side by side across every profile run.

Every profile is solved through the production `solve()` function itself (never
`_solve_stage1`/`_solve_stage2` directly) -- the first version of this script called those
directly for per-stage timing, which drifted from what `solve()` actually does and silently
stopped exercising its own cost-aware pipeline once that pipeline was simplified. Per-step timing
now comes from `solve()`'s own structured logging (`extra={"metric": ..., "value": ...}`).

When more than one profile is requested, each one runs in its own OS subprocess with a hard
~12-minute timeout (2026-11-17), checked by an independent watchdog loop that re-evaluates
elapsed wall time every few seconds rather than trusting one long-blocking wait call -- a real
backstop against a repeat of the multi-hour runs the previous (best-of-three) design produced,
independent of anything inside solver.py, and a second, differently-shaped check after a single
900s `subprocess.run(timeout=...)` call was once measured not to fire at all (most likely the
machine sleeping mid-run). A single-profile invocation (`--profiles light` alone) runs
in-process, no subprocess.

A one-off analysis tool (scripts/ convention), not part of the API. Needs GOOGLE_MAPS_API_KEY
(or ORS_API_KEY + GEO_PROVIDER=ors) in .env, like the other scripts/ tools.

Usage:
    .venv/Scripts/python scripts/measure_cost_aware_objective.py --roster PATH [--time-limit 60]
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from scheduler.geo import GeoError  # noqa: E402
from scheduler.lesson_type_prefs import load_lesson_type_modes  # noqa: E402
from scheduler.models import DayHours, Lesson, LessonType, Place, Settings  # noqa: E402
from scheduler.parser import parse_workbook  # noqa: E402
from scheduler.places import load_places  # noqa: E402
from scheduler.providers import make_provider  # noqa: E402
from scheduler.routing import build_location_for, build_travel_minutes  # noqa: E402
from scheduler.rules import drive_minutes  # noqa: E402
from scheduler.session import LESSON_TYPE_MODES_FILE, PLACES_FILE  # noqa: E402
from scheduler.solver import (  # noqa: E402
    _OBJECTIVE_SCALE,
    build_candidates,
    cost_aware_score_from_lessons,
    repair_cost_aware_result,
    solve,
)

_DEFAULT_HOURS = {day: DayHours(7 * 60, 20 * 60) for day in range(5)}
_WORKER_TIMEOUT_SECONDS = 720  # ~12 minutes -- the overall per-profile ceiling (2026-11-17):
                                # legacy (up to ~310s observed) + the cost-aware pass (60s det,
                                # 180s wall cap) + stage 2 (trivial) + the capped repair (<=90s)
_WATCHDOG_POLL_SECONDS = 5  # the independent watchdog re-checks elapsed wall time this often,
                            # rather than trusting a single long-blocking wait call for the
                            # whole timeout -- added 2026-11-17 after one real-file run was
                            # measured to blow past the then-900s subprocess timeout entirely
                            # (to 6905s) without it ever firing, most likely the machine
                            # sleeping mid-run; a short, independently re-evaluated poll is a
                            # second, differently-shaped check against the same failure mode.

# Cost-weight profiles (SPEC §6.2's calibration-by-example). "light" is the one actually run by
# default; medium/strong are kept here as optional settings (pass --profiles medium strong to
# use them) since solve time on the real week was measured to grow steeply with the weights
# (light 383s, medium 1181s, strong 7561s for the cost-aware pass alone) -- not investigated
# further per the instructor's decision, just recorded as a known limit.
PROFILES: dict[str, dict] = {
    "legacy": {"objective_mode": "legacy"},
    "light": {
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


class _TimingCapture(logging.Handler):
    """Captures solve()'s own per-step timing via the structured `extra={"metric": ...,
    "value": ...}` fields on its logging calls -- reading the production path's actual
    instrumentation instead of running a parallel measurement of this script's own that could
    silently drift from what solve() really does."""

    def __init__(self) -> None:
        super().__init__()
        self.metrics: dict[str, object] = {}

    def emit(self, record: logging.LogRecord) -> None:
        metric = getattr(record, "metric", None)
        if metric is not None:
            self.metrics[metric] = getattr(record, "value", None)


def _resolve_cache_dir(roster_path: Path) -> Path:
    """Real student data's cache must live outside the repo (CLAUDE.md); fixtures (anonymised,
    under the repo's tests/ dir) can keep using the repo's own git-ignored .cache like the other
    scripts/ tools do."""
    resolved = roster_path.resolve()
    real_data_root = Path("C:/SchedulerData")
    try:
        resolved.relative_to(real_data_root)
        return real_data_root / ".cache"
    except ValueError:
        return ROOT / ".cache" / "google"


def _settings_summary(
    all_student_ids: set[str], places: dict, working_hours: dict[int, DayHours],
) -> dict:
    """What this run actually used, so results stay comparable across time (point 2 of the
    instructor's feedback, 2026-11-17): the working-hours window, how many driving tests were
    in play (this script never enters any, so always 0), how many Places-list entries were
    available, and the roster's own lesson_type_mode split. The split is read straight from
    `data/lesson_type_modes.json` (ID-only, SPEC §5.1) -- counted against *this run's* roster
    (`all_student_ids`), since the file persists across weeks and may hold other weeks'
    students too. This script calls `parse_workbook` directly and never applies main.py's own
    `_effective_parsed()` overlay, so every student here is actually solved as `AUTO`
    regardless of what this file says -- `applies_to_this_run` is always `False` until/unless
    that overlay is added here too."""
    day = next(iter(working_hours.values()))
    hours_text = f"{day.earliest_start // 60:02d}:{day.earliest_start % 60:02d}" \
        f"-{day.latest_end // 60:02d}:{day.latest_end % 60:02d}"
    saved_modes = load_lesson_type_modes(LESSON_TYPE_MODES_FILE)
    in_roster = {sid: mode for sid, mode in saved_modes.items() if sid in all_student_ids}
    counts = Counter(mode.value for mode in in_roster.values())
    return {
        "working_hours": hours_text,
        "driving_tests": 0,
        "places_count": len(places),
        "lesson_type_modes": {
            "AUTO": len(all_student_ids) - len(in_roster),
            "STANDARD_ONLY": counts.get("STANDARD_ONLY", 0),
            "DOUBLE_ONLY": counts.get("DOUBLE_ONLY", 0),
            "saved_entries_outside_this_roster": len(saved_modes) - len(in_roster),
        },
        "applies_to_this_run": False,
    }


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


def _not_worth_the_cost_breakdown(
    dropped_ids: list[str], lessons: list[Lesson], parsed, settings: Settings, travel_minutes,
    location_for,
) -> list[dict]:
    by_day: dict[int, list[Lesson]] = defaultdict(list)
    for lesson in lessons:
        by_day[lesson.day].append(lesson)
    for day_lessons in by_day.values():
        day_lessons.sort(key=lambda lesson: lesson.start)

    candidates = build_candidates(
        parsed, settings, location_for, lesson_types=(LessonType.STANDARD,),
    )
    by_student_candidates: dict[str, list] = defaultdict(list)
    for candidate in candidates:
        by_student_candidates[candidate.student_id].append(candidate)

    out = []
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
            out.append({"student_id": student_id, "no_standard_candidate": True})
            continue
        net, solo, idle, span_added, value = best
        out.append({
            "student_id": student_id, "value": value, "solo": solo, "idle": idle,
            "added_span": span_added, "net": net,
        })
    return out


def _lesson_to_row(lesson: Lesson) -> list:
    return [
        lesson.student_id, lesson.day, lesson.start, lesson.end, lesson.lesson_type.value,
        lesson.pickup.place.value, lesson.drop.place.value, lesson.chained,
    ]


def _reconstruct_lesson(row: list, students_by_id: dict, location_for) -> Lesson:
    """The inverse of `_lesson_to_row`: rebuilds a full `Lesson` (with real `Location` objects
    for pickup/drop, needed by `cost_aware_score_from_lessons`) from another profile's
    lightweight JSON row, using *this* worker's own `location_for` -- avoids needing to
    serialize/deserialize `Location` objects across the subprocess boundary."""
    student_id, day, start, end, lesson_type, pickup_place, drop_place, chained = row
    student = students_by_id[student_id]
    return Lesson(
        student_id=student_id, day=day, start=start, end=end,
        lesson_type=LessonType(lesson_type), pickup=location_for(student, Place(pickup_place)),
        drop=location_for(student, Place(drop_place)), chained=chained,
    )


def _solve_single_profile(
    roster: Path, time_limit: int, profile: str, legacy_rows: list[list] | None,
    provider=None, places=None,
) -> dict:
    """Runs exactly one profile end to end (parse, geocode, travel matrix, the production
    solve(), and the repair pass for cost-aware profiles) and returns a JSON-safe dict. This is
    the one function that actually calls the solver -- both the in-process single-profile path
    and the per-profile subprocess worker (spawned by `main()` below) go through it."""
    t_start = time.monotonic()

    def progress(label: str) -> None:
        print(f"[{profile} {time.monotonic() - t_start:7.1f}s] {label}", flush=True)

    if provider is None:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        cache_dir = _resolve_cache_dir(roster)
        try:
            provider = make_provider(cache_dir=cache_dir)
        except GeoError as exc:
            raise SystemExit(f"Cannot start: {exc.category}. Check the key in .env") from None
        progress(f"provider ready, cache_dir={cache_dir}")

    parsed = parse_workbook(roster)
    progress(f"parsed roster: {len(parsed.students)} students")
    if places is None:
        places = load_places(PLACES_FILE)
    week = build_location_for(provider, parsed.students, places)
    progress("geocoding done")
    base_settings = Settings(working_hours=_DEFAULT_HOURS)
    candidates = build_candidates(parsed, base_settings, week.location_for)
    travel_minutes = build_travel_minutes(provider, week, candidates)
    progress("travel-time matrix done")
    if hasattr(provider, "quota"):
        used = {kind: provider.quota.used(kind) for kind in ("geocode", "places", "matrix")}
        progress(f"today's Google usage so far: {used}")
    all_student_ids = {student.id for student in parsed.students}
    students_by_id = {student.id: student for student in parsed.students}

    overrides = PROFILES[profile]
    settings = Settings(
        working_hours=_DEFAULT_HOURS, solver_time_limit_seconds=time_limit, **overrides,
    )
    settings_summary = _settings_summary(all_student_ids, places, _DEFAULT_HOURS)
    progress(f"settings used: {settings_summary}")

    handler = _TimingCapture()
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)
    progress("solving (production solve())")
    try:
        result = solve(parsed, settings, travel_minutes, week.location_for)
    finally:
        root_logger.removeHandler(handler)
        root_logger.setLevel(previous_level)
    progress(f"solve() done: {handler.metrics}")

    repair_info = None
    if settings.objective_mode == "cost_aware":
        before_score = cost_aware_score_from_lessons(
            tuple(result.schedule.lessons), settings, travel_minutes, None,
        )
        dropped = [u for u in result.unscheduled if u.reason == "NOT_WORTH_THE_COST"]
        if dropped:
            progress(f"repair pass: {len(dropped)} NOT_WORTH_THE_COST student(s)")
            t_repair = time.monotonic()
            repaired = repair_cost_aware_result(
                result, parsed, settings, travel_minutes, week.location_for,
            )
            repair_time = time.monotonic() - t_repair
            after_score = cost_aware_score_from_lessons(
                tuple(repaired.schedule.lessons), settings, travel_minutes, None,
            )
            recovered = (
                {u.student_id for u in dropped} - {u.student_id for u in repaired.unscheduled}
            )
            repair_info = {
                "repair_time": repair_time, "before_score": before_score,
                "after_score": after_score, "recovered": sorted(recovered),
            }
            if after_score > before_score:
                result = repaired
            progress(f"repair pass done in {repair_time:.1f}s")
        else:
            repair_info = {
                "repair_time": 0.0, "before_score": before_score, "after_score": before_score,
                "recovered": [],
            }

    lessons = list(result.schedule.lessons)
    zero_lesson = [(u.student_id, u.reason) for u in result.unscheduled]
    solo_minutes, idle_minutes, day_bounds = _day_metrics(lessons, settings, travel_minutes)
    double = [lesson for lesson in lessons if lesson.lesson_type == LessonType.DOUBLE]
    standard = [lesson for lesson in lessons if lesson.lesson_type == LessonType.STANDARD]
    teaching_minutes = sum(settings.minutes_for(lesson.lesson_type) for lesson in lessons)
    working_total = teaching_minutes + solo_minutes + idle_minutes
    teaching_share = teaching_minutes / working_total if working_total else 0.0
    net_score = cost_aware_score_from_lessons(tuple(lessons), settings, travel_minutes, None)

    breakdown = None
    if settings.objective_mode == "cost_aware":
        dropped_ids = [sid for sid, reason in zero_lesson if reason == "NOT_WORTH_THE_COST"]
        if dropped_ids:
            breakdown = _not_worth_the_cost_breakdown(
                dropped_ids, lessons, parsed, settings, travel_minutes, week.location_for,
            )

    legacy_score_under_own_formula = None
    if settings.objective_mode == "cost_aware" and legacy_rows:
        legacy_lessons = tuple(
            _reconstruct_lesson(row, students_by_id, week.location_for) for row in legacy_rows
        )
        legacy_score_under_own_formula = cost_aware_score_from_lessons(
            legacy_lessons, settings, travel_minutes, None,
        )

    progress("done")
    return {
        "profile": profile, "settings_used": settings_summary,
        "status": result.status, "tiers_completed": result.tiers_completed,
        "deterministic_time_used": result.deterministic_time_used, "net_score": net_score,
        "largest_coefficient": _largest_coefficient(settings), "timings": handler.metrics,
        "total_lessons": len(lessons), "double_count": len(double),
        "standard_count": len(standard), "teaching_minutes": teaching_minutes,
        "solo_drive_minutes": solo_minutes, "idle_minutes": idle_minutes,
        "teaching_share": teaching_share,
        "day_bounds": {str(day): list(bounds) for day, bounds in day_bounds.items()},
        "zero_lesson": zero_lesson,
        "students_by_lesson_count": {
            str(k): v for k, v in _lesson_count_histogram(lessons, all_student_ids).items()
        },
        "not_worth_the_cost_breakdown": breakdown, "repair": repair_info,
        "legacy_score_under_own_formula": legacy_score_under_own_formula,
        "lessons": [_lesson_to_row(lesson) for lesson in sorted(
            lessons, key=lambda lesson: (lesson.day, lesson.start),
        )],
    }


def _print_one(data: dict) -> None:
    zero_lesson_text = ", ".join(f"{sid}({reason})" for sid, reason in data["zero_lesson"]) \
        or "none"
    counts_text = ", ".join(
        f"{'3+' if int(k) == 3 else k} lesson(s): {v}"
        for k, v in sorted(data["students_by_lesson_count"].items(), key=lambda kv: int(kv[0]))
    )
    day_bounds_text = ", ".join(
        f"day {day}: {start}-{end}"
        for day, (start, end) in sorted(data["day_bounds"].items(), key=lambda kv: int(kv[0]))
    )
    print(f"\n=== {data['profile']} ===")
    print(f"settings_used={data['settings_used']}")
    print(f"status={data['status']} tiers_completed={data['tiers_completed']} "
          f"net_score={data['net_score']} largest_coef={data['largest_coefficient']}")
    print(f"timings={data['timings']} det_time={data['deterministic_time_used']:.1f}s")
    print(f"lessons={data['total_lessons']} (DOUBLE={data['double_count']}, "
          f"STANDARD={data['standard_count']}) teaching_minutes={data['teaching_minutes']}")
    print(f"solo_drive_minutes={data['solo_drive_minutes']:.0f} "
          f"idle_minutes={data['idle_minutes']:.0f}")
    print(f"teaching_share={data['teaching_share']:.1%} (teaching / (teaching + solo + idle))")
    print(f"day first-start/last-end: {day_bounds_text}")
    print(f"zero_lesson_students={len(data['zero_lesson'])}: {zero_lesson_text}")
    print(f"students_by_lesson_count: {counts_text}")

    legacy_score = data["legacy_score_under_own_formula"]
    if legacy_score is not None:
        verdict = (
            "OK (cost-aware >= legacy)" if data["net_score"] >= legacy_score
            else "FAILING (legacy scores higher -- search underperformed)"
        )
        print(
            f"search-quality check: own net_score={data['net_score']}, legacy schedule scored "
            f"under this profile's formula={data['legacy_score_under_own_formula']} -> {verdict}",
        )

    breakdown = data["not_worth_the_cost_breakdown"]
    if breakdown is not None:
        print("NOT_WORTH_THE_COST breakdown:")
        if not breakdown:
            print("  none")
        for row in breakdown:
            if row.get("no_standard_candidate"):
                print(f"  {row['student_id']}: no STANDARD candidate at all")
            else:
                print(
                    f"  {row['student_id']}: best-case estimate -- value={row['value']:.0f}min, "
                    f"solo={row['solo']:.0f}min, idle={row['idle']:.0f}min, "
                    f"added_span={row['added_span']:.0f}min (net={row['net']:.0f})",
                )

    repair = data["repair"]
    if repair is not None:
        print(
            f"repair pass: repair_time={repair['repair_time']:.1f}s "
            f"before_score={repair['before_score']} after_score={repair['after_score']}",
        )
        if repair["recovered"]:
            print(f"  recovered ({len(repair['recovered'])}): {', '.join(repair['recovered'])} "
                  "-- this was a search gap, not a hard conflict")
        elif repair["before_score"] != repair["after_score"] or repair["repair_time"] > 0:
            print("  none recovered -- consistent with a real capacity conflict, not a search gap")


def _print_sample_day(results: dict[str, dict], sample_day: int) -> None:
    print(f"\n=== Sample day {sample_day}, side by side ===")
    for profile, data in results.items():
        print(f"\n-- {profile} --")
        day_rows = sorted(
            (row for row in data["lessons"] if row[1] == sample_day), key=lambda row: row[2],
        )
        if not day_rows:
            print("  (no lessons this day)")
            continue
        previous_end = None
        for student_id, _day, start, end, lesson_type, pickup, drop, chained in day_rows:
            gap = f", gap={start - previous_end}min" if previous_end is not None else ""
            print(
                f"  {student_id}: {start}-{end} {lesson_type} {pickup}->{drop} "
                f"{'chained' if chained else 'unchained'}{gap}",
            )
            previous_end = end


def main(argv: list[str] | None = None, *, provider=None, places=None) -> dict[str, dict]:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", required=True, type=Path)
    parser.add_argument("--time-limit", type=int, default=60)
    parser.add_argument("--sample-day", type=int, default=0)
    parser.add_argument(
        "--profiles", nargs="+", default=["legacy", "light"],
        help="which profiles to run (legacy/light/medium/strong -- medium and strong are kept "
             "as optional settings, not run by default: SPEC §6.2 records solve time growing "
             "steeply with the cost weights on the real week)",
    )
    parser.add_argument(
        "--json-out", type=Path, default=None,
        help=argparse.SUPPRESS,  # internal: the orchestrator's own subprocess worker flag
    )
    args = parser.parse_args(argv)

    if args.json_out is not None or len(args.profiles) == 1:
        if len(args.profiles) != 1:
            raise SystemExit("--json-out requires exactly one --profiles value")
        legacy_rows = None
        if args.json_out is not None:
            legacy_json_path = args.json_out.with_name(args.json_out.stem + "__legacy_input.json")
            if legacy_json_path.exists():
                legacy_rows = json.loads(legacy_json_path.read_text(encoding="utf-8"))["lessons"]
        data = _solve_single_profile(
            args.roster, args.time_limit, args.profiles[0], legacy_rows, provider, places,
        )
        if args.json_out is not None:
            args.json_out.write_text(json.dumps(data), encoding="utf-8")
        _print_one(data)
        return {args.profiles[0]: data}

    # Orchestrator: one OS-level subprocess per profile, each with a hard ~12-minute timeout --
    # the real backstop, independent of anything inside solver.py (see module docstring).
    results: dict[str, dict] = {}
    tmp_dir = Path(tempfile.mkdtemp(prefix="measure_cost_aware_"))
    script_path = str(Path(__file__).resolve())
    for profile in args.profiles:
        json_path = tmp_dir / f"{profile}.json"
        if "legacy" in results:
            legacy_input_path = json_path.with_name(json_path.stem + "__legacy_input.json")
            legacy_input_path.write_text(json.dumps(results["legacy"]), encoding="utf-8")
        cmd = [
            sys.executable, script_path, "--roster", str(args.roster),
            "--time-limit", str(args.time_limit), "--profiles", profile,
            "--json-out", str(json_path),
        ]
        print(
            f"[orchestrator] {profile}: starting (subprocess, {_WORKER_TIMEOUT_SECONDS}s cap)",
            flush=True,
        )
        t0 = time.monotonic()
        process = subprocess.Popen(cmd)
        timed_out = False
        while True:
            try:
                process.wait(timeout=_WATCHDOG_POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() - t0 >= _WORKER_TIMEOUT_SECONDS:
                    timed_out = True
                    process.kill()
                    process.wait()
                    break
        if timed_out:
            print(
                f"[orchestrator] {profile}: EXCEEDED {_WORKER_TIMEOUT_SECONDS}s (~12 minutes) -- "
                "killed. Stopping; nothing further will run.", flush=True,
            )
            break
        elapsed = time.monotonic() - t0
        if not json_path.exists():
            print(
                f"[orchestrator] {profile}: worker exited without a result (see its output "
                "above) -- stopping.", flush=True,
            )
            break
        results[profile] = json.loads(json_path.read_text(encoding="utf-8"))
        print(f"[orchestrator] {profile}: done in {elapsed:.1f}s", flush=True)

    _print_sample_day(results, args.sample_day)
    print("\n[orchestrator] all done", flush=True)
    return results


if __name__ == "__main__":
    # line_buffering=True: stdout is redirected to a file for these runs, which Python otherwise
    # block-buffers -- without this, progress lines sit unflushed and a real stall looks
    # identical to normal progress until the process exits.
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    main()
