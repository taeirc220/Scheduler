"""Compares a hand-filled manual schedule (templates/manual_schedule_template.xlsx, filled in
by the instructor from his own paper/phone schedule) against the system's own solve for the
same week, and reports every scheduling rule his schedule breaks.

A one-off analysis tool (SPEC's scripts/ dir), not part of the API: a plain CLI script, run from
a terminal, is simplest here -- there is no repeated instructor-facing workflow to build a
button for, just a single side-by-side investigation. It never writes anything to the repo or
to data/; it only reads the roster workbook and the filled template, both given as paths (e.g.
in C:\\SchedulerData\\, which is outside the repo and never committed, per CLAUDE.md).

Needs GOOGLE_MAPS_API_KEY (or ORS_API_KEY + GEO_PROVIDER=ors) in .env, like the other scripts/
tools -- it geocodes the same roster the real app would.

Usage:
    .venv/Scripts/python scripts/compare_manual_schedule.py \\
        --roster "C:\\SchedulerData\\availability.xlsx" \\
        --manual "C:\\SchedulerData\\manual_schedule.xlsx"

If --manual's schedule breaks no rule, also reruns the solver with it as a search hint (the
same "best of two" mechanism SPEC §6.2 already uses for the greedy baseline) and reports
whether that reaches more lessons than the system's own unhinted run.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import openpyxl  # noqa: E402

from scheduler.geo import GeoError  # noqa: E402
from scheduler.models import (  # noqa: E402
    DayHours,
    Lesson,
    LessonType,
    Place,
    Schedule,
    Settings,
    Student,
)
from scheduler.parser import parse_workbook  # noqa: E402
from scheduler.places import load_places  # noqa: E402
from scheduler.providers import make_provider  # noqa: E402
from scheduler.routing import (  # noqa: E402
    MALL_DISPLAY_NAME,
    build_location_for,
    build_travel_minutes,
)
from scheduler.rules import Issue, validate  # noqa: E402
from scheduler.session import PLACES_FILE  # noqa: E402
from scheduler.solver import LocationFor, build_candidates, solve  # noqa: E402

HEADER = ("תאריך", "שעת התחלה", "שעת סיום", "שם התלמיד", "סוג שיעור", "איסוף", "הורדה")

_LESSON_TYPE_LABELS = {
    "שיעור וחצי": LessonType.STANDARD, "שיעור כפול": LessonType.DOUBLE,
    "standard": LessonType.STANDARD, "double": LessonType.DOUBLE,
}

# Default working hours (SPEC §5.1, H6 redefined 2026-11-14): 07:00-20:00 Sunday-Thursday,
# Friday off. Override with --hours if the week being compared actually used different hours.
_DEFAULT_HOURS = {day: DayHours(7 * 60, 20 * 60) for day in range(5)}


@dataclass
class ManualRow:
    row: int
    day: int
    start: int
    end: int
    student_name: str
    lesson_type_text: str
    pickup_text: str
    drop_text: str


@dataclass
class ScheduleStats:
    total_lessons: int
    double_count: int
    standard_count: int
    teaching_minutes: int
    student_ids_with_lessons: set[str]


def _cell_text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _parse_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _cell_text(value)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unrecognised date {value!r}")


def _parse_clock(value: Any) -> int:
    if isinstance(value, datetime):
        value = value.time()
    if isinstance(value, time):
        return value.hour * 60 + value.minute
    text = _cell_text(value)
    hours, _, minutes = text.partition(":")
    return int(hours) * 60 + int(minutes)


def _weekday_index(day: date) -> int:
    """Sunday=0 ... Saturday=6 (this app's convention), from Python's Monday=0 weekday()."""
    return (day.weekday() + 1) % 7


def read_manual_schedule(path: Path) -> list[ManualRow]:
    workbook = openpyxl.load_workbook(path, data_only=True)
    sheet = workbook.worksheets[0]
    header_row = [_cell_text(cell.value) for cell in sheet[1]]
    columns = {name: index for index, name in enumerate(header_row) if name}
    missing = [h for h in HEADER if h not in columns]
    if missing:
        raise ValueError(f"missing column(s) in {path}: {', '.join(missing)}")

    rows: list[ManualRow] = []
    for row in sheet.iter_rows(min_row=2):
        values = [cell.value for cell in row]
        if all(v is None for v in values):
            continue
        name = _cell_text(values[columns["שם התלמיד"]])
        if not name:
            continue
        day_value = _parse_date(values[columns["תאריך"]])
        rows.append(ManualRow(
            row=row[0].row,
            day=_weekday_index(day_value),
            start=_parse_clock(values[columns["שעת התחלה"]]),
            end=_parse_clock(values[columns["שעת סיום"]]),
            student_name=name,
            lesson_type_text=_cell_text(values[columns["סוג שיעור"]]),
            pickup_text=_cell_text(values[columns["איסוף"]]),
            drop_text=_cell_text(values[columns["הורדה"]]),
        ))
    return rows


def _lesson_type(text: str) -> LessonType | None:
    return _LESSON_TYPE_LABELS.get(text.strip())


def _place_kind(text: str) -> Place:
    normalized = text.strip()
    if normalized == "בית":
        return Place.HOME
    if normalized in (MALL_DISPLAY_NAME, "קניון"):
        return Place.MALL
    return Place.SCHOOL  # anything else is treated as a school name


def _infer_chained(lessons_by_day: dict[int, list[Lesson]]) -> None:
    """Back-to-back same-day lessons (no gap) are inferred as chained -- the template has no
    chained/unchained column, so this is the only signal available. Documented as an
    assumption in the report, not a certainty."""
    for lessons in lessons_by_day.values():
        lessons.sort(key=lambda lesson: lesson.start)
        for previous, current in zip(lessons, lessons[1:], strict=False):
            if current.start == previous.end:
                lessons[lessons.index(current)] = Lesson(
                    student_id=current.student_id, day=current.day, start=current.start,
                    end=current.end, lesson_type=current.lesson_type, pickup=current.pickup,
                    drop=current.drop, chained=True, locked=current.locked,
                )


def _within_submitted_availability(row: ManualRow, student: Student) -> bool:
    """Whether this manual lesson falls inside a window the student actually submitted (SPEC
    item 5 of the instructor's walkthrough feedback): a late addition -- a student who added
    availability after the week started -- makes the raw lesson-count comparison unfair, since
    the system never had a chance to offer that slot either."""
    pickup_place = _place_kind(row.pickup_text)
    return any(
        window.day == row.day and pickup_place in window.places
        and window.start <= row.start and row.end <= window.end
        for window in student.windows
    )


@dataclass
class BuildResult:
    schedule: Schedule
    skipped: list[str]  # human-readable reasons a row was left out entirely
    late_additions: list[str]  # human-readable notes on lessons outside submitted availability
    # (student_id, day) keys of the late additions above -- H3 guarantees at most one lesson
    # per student per day, so this pair alone identifies the Lesson in `schedule.lessons`.
    late_addition_keys: set[tuple[str, int]]


def build_manual_schedule(
    rows: list[ManualRow], students_by_name: dict[str, Student], location_for: LocationFor,
) -> BuildResult:
    lessons_by_day: dict[int, list[Lesson]] = {}
    skipped: list[str] = []
    late_additions: list[str] = []
    late_addition_keys: set[tuple[str, int]] = set()
    for manual_row in rows:
        student = students_by_name.get(manual_row.student_name.strip())
        if student is None:
            skipped.append(
                f"row {manual_row.row}: student name {manual_row.student_name!r} not found "
                "in the roster (check spelling)",
            )
            continue
        lesson_type = _lesson_type(manual_row.lesson_type_text)
        if lesson_type is None:
            skipped.append(
                f"row {manual_row.row} ({manual_row.student_name}): unrecognised lesson type "
                f"{manual_row.lesson_type_text!r}",
            )
            continue
        pickup_loc = location_for(student, _place_kind(manual_row.pickup_text))
        drop_loc = location_for(student, _place_kind(manual_row.drop_text))
        if pickup_loc is None or drop_loc is None:
            which = "pickup" if pickup_loc is None else "drop"
            skipped.append(
                f"row {manual_row.row} ({manual_row.student_name}): {which} location could "
                "not be resolved -- skipped, not counted on either side",
            )
            continue
        if not _within_submitted_availability(manual_row, student):
            late_additions.append(
                f"row {manual_row.row} ({manual_row.student_name}): outside every window this "
                "student submitted -- treated as a late addition, excluded from the lesson-"
                "count comparison",
            )
            late_addition_keys.add((student.id, manual_row.day))
        lesson = Lesson(
            student_id=student.id, day=manual_row.day, start=manual_row.start,
            end=manual_row.end, lesson_type=lesson_type, pickup=pickup_loc, drop=drop_loc,
        )
        lessons_by_day.setdefault(manual_row.day, []).append(lesson)
    _infer_chained(lessons_by_day)
    all_lessons = tuple(lesson for lessons in lessons_by_day.values() for lesson in lessons)
    return BuildResult(
        schedule=Schedule(all_lessons), skipped=skipped, late_additions=late_additions,
        late_addition_keys=late_addition_keys,
    )


def _stats(schedule: Schedule, settings: Settings) -> ScheduleStats:
    double = [lesson for lesson in schedule.lessons if lesson.lesson_type == LessonType.DOUBLE]
    standard = [
        lesson for lesson in schedule.lessons if lesson.lesson_type == LessonType.STANDARD
    ]
    minutes = sum(settings.minutes_for(lesson.lesson_type) for lesson in schedule.lessons)
    return ScheduleStats(
        total_lessons=len(schedule.lessons), double_count=len(double),
        standard_count=len(standard), teaching_minutes=minutes,
        student_ids_with_lessons={lesson.student_id for lesson in schedule.lessons},
    )


def _print_issues(issues: list[Issue], id_to_name: dict[str, str]) -> None:
    if not issues:
        print("No rule violations -- his schedule is fully legal under validate().")
        return
    by_code: dict[str, list[Issue]] = {}
    for issue in issues:
        by_code.setdefault(issue.code, []).append(issue)
    print(f"{len(issues)} rule violation(s), by rule:")
    for code, group in sorted(by_code.items()):
        print(f"\n  {code} ({len(group)}):")
        for issue in group:
            who = id_to_name.get(issue.student_id, issue.student_id) if issue.student_id else ""
            print(f"    - {who}: {issue.detail}")


def _print_comparison(
    manual: ScheduleStats, system: ScheduleStats, id_to_name: dict[str, str],
) -> None:
    print("\n--- Comparison ---")
    print(f"{'':20}{'Manual':>10}{'System':>10}")
    print(f"{'Total lessons':20}{manual.total_lessons:>10}{system.total_lessons:>10}")
    print(f"{'DOUBLE':20}{manual.double_count:>10}{system.double_count:>10}")
    print(f"{'STANDARD':20}{manual.standard_count:>10}{system.standard_count:>10}")
    print(f"{'Teaching minutes':20}{manual.teaching_minutes:>10}{system.teaching_minutes:>10}")

    only_manual = manual.student_ids_with_lessons - system.student_ids_with_lessons
    only_system = system.student_ids_with_lessons - manual.student_ids_with_lessons
    only_manual_names = ", ".join(sorted(id_to_name.get(sid, sid) for sid in only_manual)) or "none"
    only_system_names = ", ".join(sorted(id_to_name.get(sid, sid) for sid in only_system)) or "none"
    print(
        f"\nStudents with a lesson in the manual schedule but not the system's "
        f"({len(only_manual)}): {only_manual_names}",
    )
    print(
        f"Students with a lesson in the system's schedule but not the manual one "
        f"({len(only_system)}): {only_system_names}",
    )


def main(argv: list[str] | None = None, *, provider=None, places=None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--roster", required=True, type=Path, help="the week's availability .xlsx",
    )
    parser.add_argument(
        "--manual", required=True, type=Path, help="the filled manual-schedule .xlsx",
    )
    parser.add_argument(
        "--hours", default=None,
        help="override working hours as DAY:START-END,DAY:START-END,... (24h, day 0=Sunday); "
             "defaults to 07:00-20:00 Sunday-Thursday",
    )
    parser.add_argument(
        "--time-limit", type=int, default=60,
        help="solver_time_limit_seconds for both the system's own solve and the hinted rerun",
    )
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
    hours = _DEFAULT_HOURS if args.hours is None else _parse_hours_arg(args.hours)
    settings = Settings(working_hours=hours, solver_time_limit_seconds=args.time_limit)

    candidates = build_candidates(parsed, settings, week.location_for)
    travel_minutes = build_travel_minutes(provider, week, candidates)

    students_by_name = {s.name.strip(): s for s in parsed.students}
    id_to_name = {s.id: s.name for s in parsed.students}

    manual_rows = read_manual_schedule(args.manual)
    built = build_manual_schedule(manual_rows, students_by_name, week.location_for)
    if built.skipped:
        print(f"{len(built.skipped)} row(s) skipped entirely (not counted on either side):")
        for reason in built.skipped:
            print(f"  - {reason}")
        print()
    if built.late_additions:
        print(f"{len(built.late_additions)} late addition(s) (outside submitted availability):")
        for note in built.late_additions:
            print(f"  - {note}")
        print(
            "These are excluded from the lesson-count comparison below (the system never had "
            "that availability to schedule against either) but still count toward the "
            "compactness/idle/driving-alone/day-end picture -- they really happened.",
        )
        print()

    issues = validate(built.schedule, parsed, settings, travel_minutes=travel_minutes)
    _print_issues(issues, id_to_name)

    print("\nSolving the system's own schedule for comparison...")
    system_result = solve(parsed, settings, travel_minutes, week.location_for)
    print(
        f"System: {system_result.status}, {len(system_result.schedule.lessons)} lessons, "
        f"{len(system_result.unscheduled)} unscheduled",
    )

    comparable_lessons = tuple(
        lesson for lesson in built.schedule.lessons
        if (lesson.student_id, lesson.day) not in built.late_addition_keys
    )
    manual_stats = _stats(Schedule(comparable_lessons), settings)
    system_stats = _stats(system_result.schedule, settings)
    _print_comparison(manual_stats, system_stats, id_to_name)

    hint_result = None
    if not issues:
        print("\nHis schedule breaks no rule -- rerunning the solver with it as a search hint...")
        import scheduler.greedy as greedy_module

        manual_schedule = built.schedule

        def _hint_instead_of_greedy(*_args, **_kwargs):
            from scheduler.models import SolveResult
            return SolveResult(
                schedule=manual_schedule, status="MANUAL_HINT", objective_gap=0.0,
                unscheduled=(),
            )

        original_greedy_solve = greedy_module.greedy_solve
        greedy_module.greedy_solve = _hint_instead_of_greedy
        try:
            hint_result = solve(parsed, settings, travel_minutes, week.location_for)
        finally:
            greedy_module.greedy_solve = original_greedy_solve
        hinted_stats = _stats(hint_result.schedule, settings)
        print(
            f"Hinted solve: {hint_result.status}, {hinted_stats.total_lessons} lessons "
            f"({hinted_stats.double_count} DOUBLE, {hinted_stats.standard_count} STANDARD) "
            f"vs. the system's unhinted {system_stats.total_lessons} lessons.",
        )
        if hinted_stats.total_lessons > system_stats.total_lessons:
            print(
                "-> The hinted solve found MORE lessons than the unhinted run: the gap looks "
                "like the solver's search, not an infeasible instance.",
            )
        else:
            print(
                "-> The hinted solve did not beat the unhinted run: the manual-hour gap likely "
                "isn't just a search-quality issue.",
            )

    return {
        "issues": issues, "manual_stats": manual_stats, "system_stats": system_stats,
        "hint_result": hint_result, "skipped": built.skipped,
        "late_additions": built.late_additions,
    }


def _parse_hours_arg(text: str) -> dict[int, DayHours]:
    hours: dict[int, DayHours] = {}
    for part in text.split(","):
        day_text, _, range_text = part.partition(":")
        start_text, _, end_text = range_text.partition("-")
        hours[int(day_text)] = DayHours(_parse_clock(start_text), _parse_clock(end_text))
    return hours


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
