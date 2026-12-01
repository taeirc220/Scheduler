"""Per-day and weekly schedule metrics (SPEC §6.2 item 3, added 2026-11-16): first lesson
start, last lesson end, teaching minutes, idle minutes, minutes driving alone, and the share of
the day spent teaching -- shown on the Review screen and in the export so the instructor can
judge a schedule's compactness directly, under either objective mode.
"""

from collections import defaultdict
from dataclasses import dataclass

from scheduler.models import Lesson, LessonType, Schedule, Settings
from scheduler.rules import TravelMinutes, drive_minutes


@dataclass(frozen=True)
class DayMetrics:
    day: int
    first_start: int
    last_end: int
    teaching_minutes: int
    idle_minutes: int
    solo_drive_minutes: int

    @property
    def teaching_share(self) -> float | None:
        """None if the day's span is 0 (a single zero-length edge case, never a real lesson --
        kept as a guard, not expected in practice)."""
        span = self.last_end - self.first_start
        return self.teaching_minutes / span if span > 0 else None


@dataclass(frozen=True)
class WeekMetrics:
    days: tuple[DayMetrics, ...]  # sorted by day, only days with >=1 lesson

    @property
    def total_teaching_minutes(self) -> int:
        return sum(day.teaching_minutes for day in self.days)

    @property
    def total_idle_minutes(self) -> int:
        return sum(day.idle_minutes for day in self.days)

    @property
    def total_solo_drive_minutes(self) -> int:
        return sum(day.solo_drive_minutes for day in self.days)


def compute_week_metrics(
    schedule: Schedule, settings: Settings, travel_minutes: TravelMinutes | None,
) -> WeekMetrics:
    """Driving-test blocks (SPEC §6.5) count toward a day's own span/teaching time like any
    other lesson -- they occupy real time and bound the day just as much -- but a test's
    "teaching minutes" is its own block length, not a billable lesson; this is a display
    metric, not SPEC §6.2's cost-aware objective, so no distinction is drawn here."""
    by_day: dict[int, list[Lesson]] = defaultdict(list)
    for lesson in schedule.lessons:
        by_day[lesson.day].append(lesson)

    days: list[DayMetrics] = []
    for day, lessons in sorted(by_day.items()):
        lessons = sorted(lessons, key=lambda lesson: lesson.start)
        teaching_minutes = sum(
            lesson.end - lesson.start for lesson in lessons if lesson.lesson_type != LessonType.TEST
        )
        idle_minutes = 0
        solo_drive_minutes = 0
        for previous, current in zip(lessons, lessons[1:], strict=False):
            if current.chained:
                continue
            drive = (
                drive_minutes(previous.drop, current.pickup, travel_minutes, settings)
                if travel_minutes is not None else None
            )
            drive_amount = drive or 0
            solo_drive_minutes += round(drive_amount)
            idle_minutes += max(0, current.start - previous.end - round(drive_amount))
        days.append(DayMetrics(
            day=day, first_start=lessons[0].start, last_end=lessons[-1].end,
            teaching_minutes=teaching_minutes, idle_minutes=idle_minutes,
            solo_drive_minutes=solo_drive_minutes,
        ))
    return WeekMetrics(days=tuple(days))


@dataclass(frozen=True)
class BreakSuggestion:
    """One lesson whose removal -- followed by a real stage-2 reflow of its day, not a bare
    deletion -- either closes a long break (SPEC §6.1's `long_break_minutes` threshold) or saves
    at least `_MIN_IDLE_SAVED_MINUTES` of idle time that day, a plain, display-only analysis
    (not a rule, nothing `validate()` enforces) offered on the Review screen as a one-click
    suggestion (SPEC §8, added 2026-11-30; reworked 2026-12-01 to use a real reflow instead of
    bare removal, and to drop the old "exactly one long break" restriction -- see
    `main._compute_break_suggestions`, which builds these; the reflow itself needs stage 1's
    internal state, which this module deliberately knows nothing about).

    `old_first_start`/`new_first_start` and `old_last_end`/`new_last_end` differ only when the
    removed lesson was the day's first or last (including a driving-test block) -- the Review
    screen uses that to say the day will now start later or end earlier, instead of a generic
    "saves N minutes" that wouldn't explain why for an edge lesson."""

    day: int
    lesson_index: int  # into Schedule.lessons, for the accept action
    student_id: str
    lesson_start: int
    idle_saved_minutes: int
    closes_long_break: bool
    old_first_start: int
    new_first_start: int
    old_last_end: int
    new_last_end: int
