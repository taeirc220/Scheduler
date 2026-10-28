"""The solver (SPEC §7): CP-SAT is the production solver; see `solve()` once later steps add it.

This step covers candidate generation: turning a student's offered options into the specific
(day, place, lesson-type) combinations that could legally host one of their requests, before any
optimisation happens.
"""

from collections.abc import Callable
from dataclasses import dataclass

from scheduler.models import (
    LessonType,
    Location,
    ParseResult,
    Place,
    Request,
    Settings,
    Student,
    drop_place_for,
)

LocationFor = Callable[[Student, Place], Location | None]


@dataclass(frozen=True)
class Candidate:
    """One (student, option, lesson-type) combination the solver may schedule: legal under
    A1/A2 and H5, with the feasible start-time range on the settings grid. Not yet assigned to
    a specific request -- any of a student's same-type requests can use it (SPEC §6.3)."""

    student_id: str
    lesson_type: LessonType
    day: int
    pickup: Location
    drop: Location
    duration: int
    earliest_start: int
    latest_start: int  # inclusive: latest_start + duration <= the option's own end


def _grid_earliest(start: int, time_step_minutes: int) -> int:
    """The first start on the grid that is >= `start` (SPEC §5.1 `time_step_minutes`)."""
    remainder = start % time_step_minutes
    return start if remainder == 0 else start + (time_step_minutes - remainder)


def build_candidates(
    parsed: ParseResult,
    requests: tuple[Request, ...],
    settings: Settings,
    location_for: LocationFor,
) -> list[Candidate]:
    """Every legal, verified, long-enough candidate for the given requests (SPEC §6.1 A1/A2,
    H1, H5). A request type a student never asked for produces no candidates for that student,
    even if they offer a compatible option -- only requested types are considered."""
    requested_types: dict[str, set[LessonType]] = {}
    for request in requests:
        requested_types.setdefault(request.student_id, set()).add(request.lesson_type)

    students_by_id: dict[str, Student] = {s.id: s for s in parsed.students}
    candidates: list[Candidate] = []

    for student_id, types in requested_types.items():
        student = students_by_id.get(student_id)
        if student is None:
            continue
        for option in student.options:
            for lesson_type in types:
                required_drop = drop_place_for(lesson_type, option.place)
                if required_drop is None:
                    continue  # not a legal pickup place for this type (A1/A2)

                pickup_location = location_for(student, option.place)
                if pickup_location is None or not pickup_location.verified:
                    continue  # missing/unresolved (upstream) or unverified (H5)
                drop_location = location_for(student, required_drop)
                if drop_location is None or not drop_location.verified:
                    continue

                duration = settings.minutes_for(lesson_type)
                earliest = _grid_earliest(option.start, settings.time_step_minutes)
                latest = option.end - duration
                if earliest > latest:
                    continue  # window too short for this lesson type, even on the grid

                candidates.append(Candidate(
                    student_id=student.id,
                    lesson_type=lesson_type,
                    day=option.day,
                    pickup=pickup_location,
                    drop=drop_location,
                    duration=duration,
                    earliest_start=earliest,
                    latest_start=latest,
                ))

    return candidates
