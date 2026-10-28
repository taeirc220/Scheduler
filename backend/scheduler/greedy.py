"""The greedy baseline (SPEC §12, M3): a simple, deterministic heuristic used only to show CP-SAT
beats it. Never called by the real API -- `solver.solve()` is the production path.

Deliberately simple: each day's lessons are only ever appended in chronological order, never
inserted earlier or reordered. This keeps it obviously correct against H1-H6 (there's nothing to
re-validate when something changes, because nothing already placed ever moves), at the cost of
being worse than an optimiser that can plan a whole day's order at once.
"""

from collections import Counter, defaultdict

from scheduler.models import (
    Lesson,
    LessonType,
    ParseResult,
    Request,
    Schedule,
    Settings,
    SolveResult,
    Unscheduled,
)
from scheduler.rules import TravelMinutes, drive_minutes
from scheduler.solver import Candidate, LocationFor, build_candidates


def _grid_aligned(value: int, time_step_minutes: int) -> bool:
    return value % time_step_minutes == 0


def _try_append(
    candidate: Candidate,
    day_lessons: list[Lesson],
    settings: Settings,
    travel_minutes: TravelMinutes,
) -> Lesson | None:
    """Try to add `candidate` after everything already scheduled that day, chained if that's
    legal and available, else unchained with enough of a gap (H2). Returns None if it doesn't
    fit -- the caller tries the next candidate or gives up on this request-unit."""
    last = day_lessons[-1] if day_lessons else None

    if last is None:
        start = candidate.earliest_start
        chained = False
    else:
        chain_start = last.end
        leg = drive_minutes(candidate.pickup, last.drop, travel_minutes, settings)
        can_chain = (
            leg is not None
            and leg <= settings.transfer_max_minutes
            and candidate.earliest_start <= chain_start <= candidate.latest_start
            and _grid_aligned(chain_start, settings.time_step_minutes)
        )
        if can_chain:
            start, chained = chain_start, True
        else:
            drive = drive_minutes(last.drop, candidate.pickup, travel_minutes, settings)
            if drive is None:
                return None
            required = last.end + drive + settings.pickup_buffer_minutes
            start = max(candidate.earliest_start, required)
            remainder = start % settings.time_step_minutes
            if remainder != 0:
                start += settings.time_step_minutes - remainder
            chained = False

    end = start + candidate.duration
    if start < candidate.earliest_start or end > candidate.latest_start + candidate.duration:
        return None

    fits_hours = any(
        r.start <= start and end <= r.end for r in settings.ranges_for(candidate.day)
    )
    if not fits_hours:
        return None

    return Lesson(
        student_id=candidate.student_id,
        day=candidate.day,
        start=start,
        end=end,
        lesson_type=candidate.lesson_type,
        pickup=candidate.pickup,
        drop=candidate.drop,
        chained=chained,
    )


def greedy_solve(
    parsed: ParseResult,
    requests: tuple[Request, ...],
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...] = (),
) -> SolveResult:
    """A deterministic, append-only greedy schedule. Processes each student's requests in a
    fixed pass order (SPEC §6.2's first-lesson-before-extra-lesson priority, approximated: pass
    0 is every student's 1st request, pass 1 their 2nd, ...), students in `student_id` order
    within a pass. Candidates are tried in (day, earliest_start) order; the first that fits
    wins."""
    day_lessons: dict[int, list[Lesson]] = defaultdict(list)
    scheduled_days: dict[str, set[int]] = defaultdict(set)
    locked_used: Counter[tuple[str, LessonType]] = Counter()
    lessons: list[Lesson] = list(locked_lessons)

    for locked in locked_lessons:
        day_lessons[locked.day].append(locked)
        day_lessons[locked.day].sort(key=lambda lesson: lesson.start)
        scheduled_days[locked.student_id].add(locked.day)
        locked_used[(locked.student_id, locked.lesson_type)] += 1

    # Remaining requests per student, in their given order, minus what locked lessons already
    # cover (a locked lesson of a given type consumes one of that student's requests of it).
    remaining: dict[str, list[Request]] = defaultdict(list)
    for request in requests:
        key = (request.student_id, request.lesson_type)
        if locked_used[key] > 0:
            locked_used[key] -= 1
            continue
        remaining[request.student_id].append(request)

    student_ids = sorted(remaining)
    max_rank = max((len(remaining[s]) for s in student_ids), default=0)

    candidates = build_candidates(parsed, requests, settings, location_for)
    by_student_type: dict[tuple[str, LessonType], list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        by_student_type[(candidate.student_id, candidate.lesson_type)].append(candidate)
    for group in by_student_type.values():
        group.sort(key=lambda c: (c.day, c.earliest_start))

    unscheduled: list[Unscheduled] = []
    for rank in range(max_rank):
        for student_id in student_ids:
            if rank >= len(remaining[student_id]):
                continue
            request = remaining[student_id][rank]
            placed = False
            for candidate in by_student_type.get((student_id, request.lesson_type), ()):
                if candidate.day in scheduled_days[student_id]:
                    continue
                lesson = _try_append(
                    candidate, day_lessons[candidate.day], settings, travel_minutes,
                )
                if lesson is None:
                    continue
                day_lessons[candidate.day].append(lesson)
                scheduled_days[student_id].add(candidate.day)
                lessons.append(lesson)
                placed = True
                break
            if not placed:
                unscheduled.append(Unscheduled(student_id, request.lesson_type, "NO_FREE_SLOT"))

    return SolveResult(
        schedule=Schedule(tuple(lessons)),
        status="FEASIBLE",
        objective_gap=float("nan"),  # a heuristic has no optimality gap
        unscheduled=tuple(unscheduled),
    )
