"""Before/after measurement for the Routes matrix element count (SPEC §9, added 2026-12-20,
instructor report: billing showed 11,389 elements/month against a 10,000 free cap).

Builds one fully synthetic 34-student week in-process -- no real data, no network call, no
API cost -- and runs it through the exact production path (`build_location_for` ->
`build_candidates` -> `build_travel_minutes` -> `solve()`), then reports
`week.matrix_elements_used` plus a schedule fingerprint (lesson count, total teaching minutes,
objective-relevant totals) so a before/after run can prove a routing change left the schedule
itself unchanged (or, if it legitimately shouldn't, show exactly how it differs). The synthetic
roster deliberately includes:

- Students spread unevenly across the six days, some sharing no day at all with each other.
- Four pairs of students (siblings) who share the exact same home address text -- a
  textually-identical address collapses to one location, not one matrix row/column per student
  (SPEC §9's address-dedup fix, 2026-12-20).
- A handful of school-pickup and mall-pickup students, and one DOUBLE-only student, so the
  location set isn't homes alone.

A day-sharing filter (never matrix-request two locations unless they share a day) was tried and
reverted here: measured worse than the existing week-wide rectangle on the *real* anonymized
fixture (597 vs. 462 elements, via `tests/test_routing.py`'s own fixture-integration test) even
though this synthetic roster showed a large improvement -- real rosters don't have the clean
day-separation this synthetic one was built with. Kept as a cautionary, reusable tool for the
next routing-cost idea: a synthetic win here is not sufficient proof; always confirm against the
real anonymized fixture too before trusting a result like that.

A one-off analysis tool (scripts/ convention) -- not part of the API, no API key needed (uses a
deterministic in-process FakeProvider, never the real network).

Usage:
    .venv/Scripts/python scripts/measure_matrix_elements.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from scheduler import routing  # noqa: E402
from scheduler.geo import GeoResult, MatrixResult  # noqa: E402
from scheduler.geo_quality import Verdict  # noqa: E402
from scheduler.models import (  # noqa: E402
    DayHours,
    LessonTypeMode,
    Place,
    Settings,
    Student,
    Window,
)
from scheduler.parser import ParseResult  # noqa: E402
from scheduler.places import PlaceEntry  # noqa: E402
from scheduler.routing import (  # noqa: E402
    MALL_DISPLAY_NAME,
    build_location_for,
    build_travel_minutes,
)
from scheduler.solver import build_candidates, solve  # noqa: E402

# Always OK, never a real network/classification dependency -- same trick test_main.py/
# test_solver.py already use for a fake provider's results.
routing.classify_home = lambda address, results: Verdict("OK")

SCHOOL_TEXT = "בית ספר סינטטי"
MALL_KEY = "mall"
SCHOOL_KEY = "school:synthetic"


class _DeterministicProvider:
    """geocode()/place_details()/matrix_rect() stand-ins: no network, fully deterministic, and
    distinct addresses always get distinct coordinates *except* when the address text is
    literally identical (siblings) -- exercising fix #2 means the fake provider must behave
    the way a real one would: the same text always geocodes to the same point."""

    def __init__(self) -> None:
        self.geocode_calls = 0
        self.place_calls = 0

    @staticmethod
    def _stable_hash(*parts: object) -> int:
        # `hash()` on str/bytes is salted per-process (PYTHONHASHSEED) -- unusable for a
        # reproducible before/after comparison across separate runs. md5 over `repr()` is
        # stable across runs and processes.
        import hashlib
        digest = hashlib.md5(repr(parts).encode("utf-8")).hexdigest()
        return int(digest, 16)

    def geocode(self, text: str) -> list[GeoResult]:
        self.geocode_calls += 1
        # A stable pseudo-coordinate from the address text's own hash -- deterministic across
        # runs (no `random`), and identical text always reproduces the identical point.
        h = self._stable_hash(text)
        lat = 32.0 + (h % 1000) / 10000
        lng = 34.8 + ((h // 1000) % 1000) / 10000
        return [GeoResult(lat=lat, lng=lng)]

    def place_details(self, place_id: str) -> GeoResult:
        self.place_calls += 1
        h = self._stable_hash(place_id)
        lat = 32.0 + (h % 1000) / 10000
        lng = 34.8 + ((h // 1000) % 1000) / 10000
        return GeoResult(lat=lat, lng=lng, place_id=place_id)

    def matrix_rect(self, origins, destinations) -> MatrixResult:
        durations = [
            [1 + (self._stable_hash(o, d) % 20) for d in destinations]
            for o in origins
        ]
        return MatrixResult(
            durations_s=[[d * 60.0 for d in row] for row in durations],
            distances_m=None, snapped_m=[None] * len(origins), elapsed_s=0.0,
        )

    def matrix(self, points):
        raise NotImplementedError


def _synthetic_students() -> list[Student]:
    students: list[Student] = []
    # 4 sibling pairs (8 students) sharing one of 4 addresses -- fix #2's target.
    sibling_addresses = [f"רחוב סינטטי {i}, תל אביב" for i in range(4)]
    student_index = 0

    def add(windows: tuple[Window, ...], address: str | None, school_text: str | None = None,
            lesson_type_mode: LessonTypeMode = LessonTypeMode.STANDARD_ONLY) -> None:
        nonlocal student_index
        student_index += 1
        students.append(Student(
            id=f"S{student_index}", name=f"Student {student_index}", row=student_index + 1,
            windows=windows, home_address=address, school_text=school_text,
            lesson_type_mode=lesson_type_mode,
        ))

    for pair in range(4):
        address = sibling_addresses[pair]
        # Both twins on the *same* day (fix #2's own target: two students who geocode to the
        # same point and appear in the same day's rectangle must collapse to one row/column,
        # not price in a self-pair that's really zero distance).
        day = pair % 6
        for twin in range(2):
            start = 480 + twin * 90
            add((Window(day=day, start=start, end=start + 120, places=(Place.HOME,)),), address)

    # The rest: a spread of day/place combinations across students who otherwise never
    # geocode to the same point, including several who share no common day at all with
    # each other (e.g. a student with only day 0 vs. one with only day 5) -- fix #1's target.
    remaining = 34 - len(students)
    for i in range(remaining):
        address = f"רחוב {100 + i} סינטטי, רמת גן"
        if i % 7 == 0:
            # School-pickup students, clustered on one or two days only.
            day = i % 2
            add(
                (Window(day=day, start=480, end=780, places=(Place.SCHOOL,)),),
                address, school_text=SCHOOL_TEXT,
            )
        elif i % 11 == 0:
            add(
                (Window(day=4, start=600, end=900, places=(Place.MALL,)),),
                address, lesson_type_mode=LessonTypeMode.DOUBLE_ONLY,
            )
        else:
            # One or two windows, each a different day -- days spread 0..5 so some student
            # pairs never share a day at all.
            day_a = i % 6
            windows = [Window(day=day_a, start=480 + (i % 4) * 30, end=780, places=(Place.HOME,))]
            if i % 3 == 0:
                day_b = (i + 3) % 6
                if day_b != day_a:
                    windows.append(
                        Window(day=day_b, start=480, end=720, places=(Place.HOME,)),
                    )
            add(tuple(windows), address)

    return students[:34]


def _settings() -> Settings:
    hours = DayHours(earliest_start=480, latest_end=1080)
    return Settings(working_hours={d: hours for d in range(6)})


def _places() -> dict[str, PlaceEntry]:
    from scheduler.geo_quality import normalize
    return {
        normalize(MALL_DISPLAY_NAME): PlaceEntry(
            place_id=MALL_KEY, address=MALL_DISPLAY_NAME, aliases=(MALL_DISPLAY_NAME,),
        ),
        normalize(SCHOOL_TEXT): PlaceEntry(
            place_id=SCHOOL_KEY, address=SCHOOL_TEXT, aliases=(SCHOOL_TEXT,),
        ),
    }


def _fingerprint(result) -> dict:
    lessons = sorted(
        result.schedule.lessons,
        key=lambda lesson: (lesson.day, lesson.start, lesson.student_id),
    )
    return {
        "lesson_count": len(lessons),
        "total_minutes": sum(lesson.end - lesson.start for lesson in lessons),
        "unscheduled_count": len(result.unscheduled),
        "lesson_signature": [
            (lesson.student_id, lesson.day, lesson.start, lesson.end, lesson.lesson_type.value,
             lesson.pickup.place.value, lesson.drop.place.value, lesson.chained)
            for lesson in lessons
        ],
    }


def main() -> None:
    students = _synthetic_students()
    parsed = ParseResult(students=students, issues=[])
    settings = _settings()
    places = _places()

    provider = _DeterministicProvider()
    week = build_location_for(provider, parsed.students, places)
    candidates = build_candidates(parsed, settings, week.location_for)
    travel_minutes = build_travel_minutes(provider, week, candidates)

    result = solve(parsed, settings, travel_minutes, week.location_for)
    fingerprint = _fingerprint(result)

    print(f"students: {len(students)}")
    print(f"geocode calls: {provider.geocode_calls}")
    print(f"place_details calls: {provider.place_calls}")
    print(f"matrix elements used: {week.matrix_elements_used}")
    print(f"lesson count: {fingerprint['lesson_count']}")
    print(f"unscheduled count: {fingerprint['unscheduled_count']}")
    print(f"total teaching minutes: {fingerprint['total_minutes']}")
    print(f"schedule status: {result.status}")
    import hashlib
    sig = repr(fingerprint["lesson_signature"]).encode("utf-8")
    print(f"schedule fingerprint sha256: {hashlib.sha256(sig).hexdigest()}")


if __name__ == "__main__":
    main()
