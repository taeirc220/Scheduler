"""Domain data shared by the parser, rules, solver and export (SPEC §3, §4)."""

from dataclasses import dataclass
from enum import StrEnum

# Column headers of the six weekday columns; the index is the weekday (Sunday = 0).
DAY_HEADERS = ("יום ראשון", "יום שני", "יום שלישי", "יום רביעי", "יום חמישי", "יום שישי")


class Place(StrEnum):
    HOME = "HOME"
    MALL = "MALL"
    SCHOOL = "SCHOOL"


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class Window:
    """One availability window as written in the export; times are minutes after midnight."""

    day: int
    start: int
    end: int
    places: tuple[Place, ...]


@dataclass(frozen=True)
class Option:
    """A merged availability interval for a single pickup place."""

    day: int
    place: Place
    start: int
    end: int


def merge_windows(windows: tuple[Window, ...]) -> tuple[Option, ...]:
    """Merge overlapping or touching windows of the same day and place (SPEC §4)."""
    grouped: dict[tuple[int, Place], list[tuple[int, int]]] = {}
    for window in windows:
        for place in window.places:
            grouped.setdefault((window.day, place), []).append((window.start, window.end))

    options: list[Option] = []
    for (day, place), intervals in grouped.items():
        intervals.sort()
        start, end = intervals[0]
        for next_start, next_end in intervals[1:]:
            if next_start <= end:
                end = max(end, next_end)
            else:
                options.append(Option(day, place, start, end))
                start, end = next_start, next_end
        options.append(Option(day, place, start, end))
    return tuple(sorted(options, key=lambda o: (o.day, o.start, o.end, o.place)))


@dataclass(frozen=True)
class Student:
    id: str
    name: str
    row: int
    windows: tuple[Window, ...]
    special_requests: str | None = None
    email: str | None = None
    phone: str | None = None
    home_address: str | None = None
    school_text: str | None = None

    @property
    def options(self) -> tuple[Option, ...]:
        return merge_windows(self.windows)


@dataclass(frozen=True)
class Issue:
    """A validation problem. Carries location only, never personal details (CLAUDE.md).

    `dropped` names what the parser removed because of this issue: "student", "window",
    "tag", "text" or "column". The UI lists every such item and blocks Solve until the
    instructor acknowledges them (SPEC §4).
    """

    severity: Severity
    code: str
    row: int | None = None
    column: str | None = None
    student_id: str | None = None
    detail: str = ""
    dropped: str | None = None


@dataclass
class ParseResult:
    students: list[Student]
    issues: list[Issue]

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.ERROR]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.WARNING]

    @property
    def window_count(self) -> int:
        """Raw windows as parsed, before merging."""
        return sum(len(s.windows) for s in self.students)

    @property
    def option_count(self) -> int:
        """Raw (window, place) pairs as parsed, before merging."""
        return sum(len(w.places) for s in self.students for w in s.windows)
