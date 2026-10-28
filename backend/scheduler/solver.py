"""The solver (SPEC §7): CP-SAT is the production solver.

Built up across M3's steps. This step adds the CP-SAT core: per-day sequencing via `AddCircuit`,
H3/H4/H6 as direct constraints, H5 already guaranteed by candidate generation, and objective
tier 1 (maximise weighted lessons) only -- every transfer is still the plain H2 unchained gap;
chaining is step 5.
"""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from ortools.sat.python import cp_model

from scheduler.models import (
    Lesson,
    LessonType,
    Location,
    ParseResult,
    Place,
    Request,
    Schedule,
    Settings,
    SolveResult,
    Student,
    drop_place_for,
)
from scheduler.rules import TravelMinutes, drive_minutes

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


@dataclass
class _Node:
    """One candidate as wired into the CP-SAT model."""

    candidate: Candidate
    scheduled: cp_model.IntVar  # a BoolVar, or its negation -- both usable as literals/in sums
    start: cp_model.IntVar


def _allowed_domain(candidate: Candidate, settings: Settings) -> cp_model.Domain | None:
    """The candidate's own window intersected with the day's working hours (H1 + H6). `None` if
    no working-hours range accommodates it at all -- such a candidate is dropped from the model
    entirely (it can never be scheduled; step 7 turns this into OUTSIDE_WORKING_HOURS)."""
    intervals = []
    for working_range in settings.ranges_for(candidate.day):
        lo = max(candidate.earliest_start, working_range.start)
        hi = min(candidate.latest_start, working_range.end - candidate.duration)
        if lo <= hi:
            intervals.append([lo, hi])
    if not intervals:
        return None
    return cp_model.Domain.FromIntervals(intervals)


def _unchained_gap(
    first: Candidate, second: Candidate, settings: Settings, travel_minutes: TravelMinutes,
) -> int | None:
    """The minimum minutes between `first`'s end and `second`'s start when the instructor drives
    alone between them (H2's unchained case). `None` if no travel time is available."""
    drive = drive_minutes(first.drop, second.pickup, travel_minutes, settings)
    if drive is None:
        return None
    return drive + settings.pickup_buffer_minutes


def _build_model(
    candidates: list[Candidate],
    requests: tuple[Request, ...],
    settings: Settings,
    travel_minutes: TravelMinutes,
    locked_lessons: tuple[Lesson, ...],
) -> tuple[cp_model.CpModel, list[_Node], cp_model.LinearExpr]:
    """The full CP-SAT model for one solve: variables, H3/H4/H6 (H5 is already guaranteed by
    candidate generation), per-day sequencing, and tier 1's objective expression."""
    model = cp_model.CpModel()
    nodes: list[_Node] = []
    by_day: dict[int, list[int]] = defaultdict(list)

    for candidate in candidates:
        domain = _allowed_domain(candidate, settings)
        if domain is None:
            continue
        idx = len(nodes)
        start_var = model.NewIntVarFromDomain(domain, f"start_{idx}")
        not_scheduled = model.NewBoolVar(f"skip_{idx}")
        nodes.append(_Node(candidate=candidate, scheduled=not_scheduled.Not(), start=start_var))
        by_day[candidate.day].append(idx)

    # Per-day sequencing (H2 overlap + unchained gap), via one circuit per day: START -> a
    # sequence of scheduled candidates, in order -> END -> (closing arc back to) START. A
    # candidate not on the path that day uses its self-loop instead.
    for day, indices in by_day.items():
        n = len(indices)
        start_node, end_node = n, n + 1
        arcs = []

        close = model.NewBoolVar(f"close_d{day}")
        model.Add(close == 1)
        arcs.append((end_node, start_node, close))
        arcs.append((start_node, end_node, model.NewBoolVar(f"empty_d{day}")))

        for local_i, global_i in enumerate(indices):
            arcs.append((local_i, local_i, nodes[global_i].scheduled.Not()))
            arcs.append((start_node, local_i, model.NewBoolVar(f"start_d{day}_{local_i}")))
            arcs.append((local_i, end_node, model.NewBoolVar(f"end_d{day}_{local_i}")))
            for local_j, global_j in enumerate(indices):
                if local_i == local_j:
                    continue
                gap = _unchained_gap(
                    nodes[global_i].candidate, nodes[global_j].candidate,
                    settings, travel_minutes,
                )
                lit = model.NewBoolVar(f"arc_d{day}_{local_i}_{local_j}")
                arcs.append((local_i, local_j, lit))
                if gap is None:
                    model.Add(lit == 0)  # no known travel time for this pair: never adjacent
                else:
                    model.Add(
                        nodes[global_j].start
                        >= nodes[global_i].start + nodes[global_i].candidate.duration + gap,
                    ).OnlyEnforceIf(lit)
        model.AddCircuit(arcs)

    # H3 Per student: at most one lesson a day, and no more than requested per (student, type).
    by_student_day: dict[tuple[str, int], list[int]] = defaultdict(list)
    by_student_type: dict[tuple[str, LessonType], list[int]] = defaultdict(list)
    for idx, node in enumerate(nodes):
        by_student_day[(node.candidate.student_id, node.candidate.day)].append(idx)
        by_student_type[(node.candidate.student_id, node.candidate.lesson_type)].append(idx)
    for indices in by_student_day.values():
        model.Add(sum(nodes[i].scheduled for i in indices) <= 1)
    requested_counts = Counter((r.student_id, r.lesson_type) for r in requests)
    for key, indices in by_student_type.items():
        model.Add(sum(nodes[i].scheduled for i in indices) <= requested_counts.get(key, 0))

    # H4 Locked lessons: force them scheduled at their exact start; they still occupy a circuit
    # node, so their neighbours are constrained correctly around them.
    for locked in locked_lessons:
        match = next(
            (
                node for node in nodes
                if node.candidate.student_id == locked.student_id
                and node.candidate.lesson_type == locked.lesson_type
                and node.candidate.day == locked.day
                and node.candidate.pickup.place == locked.pickup.place
                and node.candidate.drop.place == locked.drop.place
            ),
            None,
        )
        if match is None:
            raise RuntimeError(
                f"locked lesson for {locked.student_id} on day {locked.day} has no matching "
                "candidate in this solve (availability or settings changed incompatibly) -- "
                "H4 cannot be honoured silently"
            )
        model.AddBoolOr([match.scheduled])
        model.Add(match.start == locked.start)

    # Objective tier 1 (SPEC §6.2): weighted scheduled-lesson count, first lesson of each
    # student worth more than their extra ones, times an optional per-student priority
    # multiplier (currently must be a whole number -- the CP-SAT objective needs integer
    # coefficients, and no UI sets a fractional one yet).
    by_student: dict[str, list[int]] = defaultdict(list)
    for idx, node in enumerate(nodes):
        by_student[node.candidate.student_id].append(idx)
    multiplier_by_student: dict[str, float] = {}
    for request in requests:
        multiplier_by_student.setdefault(request.student_id, request.priority_multiplier)

    tier1_terms = []
    for student_id, indices in by_student.items():
        multiplier = multiplier_by_student.get(student_id, 1.0)
        if multiplier != int(multiplier):
            raise ValueError(
                f"priority_multiplier must be a whole number for {student_id} (got {multiplier})"
            )
        multiplier = int(multiplier)
        total = sum(nodes[i].scheduled for i in indices)
        has_any = model.NewBoolVar(f"has_any_{student_id}")
        model.Add(total >= 1).OnlyEnforceIf(has_any)
        model.Add(total == 0).OnlyEnforceIf(has_any.Not())
        tier1_terms.append(multiplier * settings.extra_lesson_weight * total)
        tier1_terms.append(
            multiplier * (settings.first_lesson_weight - settings.extra_lesson_weight) * has_any
        )

    return model, nodes, sum(tier1_terms)


def _configure_determinism(solver: cp_model.CpSolver, settings: Settings) -> None:
    """Fixed seed and a single worker, plus a deterministic time limit (SPEC §11): CP-SAT's
    `max_deterministic_time` counts internal work, not wall-clock seconds, so a time-limited
    solve gives the same result on any machine -- `max_time_in_seconds` would not."""
    solver.parameters.random_seed = 0
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = settings.solver_time_limit_seconds


def solve(
    parsed: ParseResult,
    requests: tuple[Request, ...],
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...] = (),
) -> SolveResult:
    """The production solver (SPEC §7): exact CP-SAT optimisation. This step: tier 1 only
    (maximise weighted lessons); every lesson is unchained. Later steps add the remaining
    objective tiers and the unscheduled report."""
    candidates = build_candidates(parsed, requests, settings, location_for)
    model, nodes, tier1 = _build_model(
        candidates, requests, settings, travel_minutes, locked_lessons,
    )

    solver = cp_model.CpSolver()
    _configure_determinism(solver, settings)
    model.Maximize(tier1)
    status = solver.Solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError(f"solver returned {solver.StatusName(status)}: no schedule found")

    lessons = []
    for node in nodes:
        if solver.Value(node.scheduled):
            c = node.candidate
            start = solver.Value(node.start)
            is_locked = any(
                lk.student_id == c.student_id and lk.day == c.day and lk.start == start
                for lk in locked_lessons
            )
            lessons.append(Lesson(
                student_id=c.student_id, day=c.day, start=start, end=start + c.duration,
                lesson_type=c.lesson_type, pickup=c.pickup, drop=c.drop,
                chained=False, locked=is_locked,
            ))

    if status == cp_model.OPTIMAL:
        gap = 0.0
    else:
        objective = solver.ObjectiveValue()
        bound = solver.BestObjectiveBound()
        gap = abs(objective - bound) / max(1.0, abs(objective))

    status_name = "OPTIMAL" if status == cp_model.OPTIMAL else "FEASIBLE"
    return SolveResult(
        schedule=Schedule(tuple(lessons)), status=status_name, objective_gap=gap, unscheduled=(),
    )
