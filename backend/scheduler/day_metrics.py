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
    """A day whose one long break (SPEC §6.1's Rule A threshold, `long_break_minutes`) is
    cleanly attributable to a single lesson -- removing it (and no other) closes every long
    break that day, a plain, display-only analysis (not a rule, nothing `validate()` enforces),
    offered on the Review screen as a one-click suggestion (SPEC §8, added 2026-11-30)."""

    day: int
    lesson_index: int  # into Schedule.lessons, for the accept action
    student_id: str
    lesson_start: int
    gap_minutes: int


def break_suggestions(schedule: Schedule, settings: Settings) -> tuple[BreakSuggestion, ...]:
    """Only a day with *exactly one* long-break gap is considered: with two or more, no single
    removal can be credited with "the" long break, so nothing is suggested for that day. A
    driving-test block is never the suggested lesson -- it isn't a regular lesson the
    instructor can pull from the schedule this way."""
    by_day: dict[int, list[tuple[int, Lesson]]] = defaultdict(list)
    for index, lesson in enumerate(schedule.lessons):
        by_day[lesson.day].append((index, lesson))

    suggestions: list[BreakSuggestion] = []
    for day, indexed in sorted(by_day.items()):
        items = sorted(indexed, key=lambda item: item[1].start)
        long_gap_positions = [
            pos for pos in range(1, len(items))
            if items[pos][1].start - items[pos - 1][1].end > settings.long_break_minutes
        ]
        if len(long_gap_positions) != 1:
            continue
        pos = long_gap_positions[0]
        gap_minutes = items[pos][1].start - items[pos - 1][1].end

        def closes_every_long_break(removed_pos: int, items=items) -> bool:
            remaining = [item for p, item in enumerate(items) if p != removed_pos]
            return all(
                b[1].start - a[1].end <= settings.long_break_minutes
                for a, b in zip(remaining, remaining[1:], strict=False)
            )

        # Prefer the later side of the gap (matches how the instructor themselves would frame
        # it -- "this lesson shows up after a gap" -- falling back to the earlier side only
        # when that's the one that actually closes it).
        for candidate_pos in (pos, pos - 1):
            index, lesson = items[candidate_pos]
            if lesson.lesson_type == LessonType.TEST or lesson.locked:
                continue
            if closes_every_long_break(candidate_pos):
                suggestions.append(BreakSuggestion(
                    day=day, lesson_index=index, student_id=lesson.student_id,
                    lesson_start=lesson.start, gap_minutes=gap_minutes,
                ))
                break
    return tuple(suggestions)
