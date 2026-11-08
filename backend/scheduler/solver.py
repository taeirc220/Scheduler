"""The solver (SPEC §7): CP-SAT is the production solver.

`solve()`: candidate generation, a per-day `AddCircuit` for sequencing (H2, chained and
unchained), H3/H4/H6 as direct constraints (H5 via candidate generation), all six objective
tiers (§6.2) staged lexicographically, and a reason code for every unscheduled request.
"""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from ortools.sat.python import cp_model

from scheduler.models import (
    Lesson,
    LessonType,
    Location,
    Option,
    ParseResult,
    Place,
    Request,
    Schedule,
    Settings,
    SolveResult,
    Student,
    Unscheduled,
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
                result = _classify_option(option, lesson_type, settings, location_for, student)
                if isinstance(result, Candidate):
                    candidates.append(result)

    return candidates


# Reasons _classify_option can fail with, in SPEC §7's checked order (the two success-adjacent
# cases -- OUTSIDE_WORKING_HOURS and NO_FREE_SLOT -- aren't decided per-option, so aren't here).
_NO_LEGAL_PLACE = "NO_LEGAL_PLACE"  # internal only: folds into NO_AVAILABILITY
_PLACE_UNRESOLVED = "PLACE_UNRESOLVED"  # a Places-list place (mall or school) didn't resolve


def _place_unresolved(place: Place) -> str:
    """Encodes which place kind failed (SPEC §7's `detail`) into the classification string --
    `_unscheduled_reason` below splits it back out. Only `PLACE_UNRESOLVED` itself (not
    `ADDRESS_MISSING_OR_FAILED`, home's own code) ever carries a kind, since a home failure
    needs no further detail."""
    return f"{_PLACE_UNRESOLVED}:{place.value.lower()}"


def _classify_option(
    option: Option, lesson_type: LessonType, settings: Settings, location_for: LocationFor,
    student: Student,
) -> "Candidate | str":
    """Build a candidate from one option, or say why not. Used both to build the real candidate
    list and, in `solve()`, to explain an unscheduled request (SPEC §7)."""
    required_drop = drop_place_for(lesson_type, option.place)
    if required_drop is None:
        return _NO_LEGAL_PLACE  # not a legal pickup place for this type (A1/A2)

    duration = settings.minutes_for(lesson_type)
    earliest = _grid_earliest(option.start, settings.time_step_minutes)
    latest = option.end - duration
    if earliest > latest:
        return "WINDOW_TOO_SHORT"  # too short for this lesson type, even on the grid

    # ADDRESS_MISSING_OR_FAILED is for a home address specifically; a failed mall or school
    # lookup (the Places list, §5.2) is PLACE_UNRESOLVED instead -- different problems with
    # different fixes (geocode a home vs. add/alias a place), so they must not share a code.
    pickup_location = location_for(student, option.place)
    if pickup_location is None:
        if option.place == Place.HOME:
            return "ADDRESS_MISSING_OR_FAILED"
        return _place_unresolved(option.place)
    drop_location = location_for(student, required_drop)
    if drop_location is None:
        if required_drop == Place.HOME:
            return "ADDRESS_MISSING_OR_FAILED"
        return _place_unresolved(required_drop)
    if not pickup_location.verified or not drop_location.verified:
        return "LOCATION_UNVERIFIED"  # H5: flagged and neither fixed nor overridden

    return Candidate(
        student_id=student.id,
        lesson_type=lesson_type,
        day=option.day,
        pickup=pickup_location,
        drop=drop_location,
        duration=duration,
        earliest_start=earliest,
        latest_start=latest,
    )


def _unscheduled_reason(
    student: Student,
    lesson_type: LessonType,
    settings: Settings,
    location_for: LocationFor,
    has_model_candidate: bool,
) -> tuple[str, str]:
    """The most specific SPEC §7 (reason, detail) for one unscheduled (student, type) unit,
    checked in the documented order. `detail` is only ever non-empty for `PLACE_UNRESOLVED`
    (which place kind -- "mall" or "school")."""
    if has_model_candidate:
        return "NO_FREE_SLOT", ""  # a schedulable candidate existed; it lost to higher-value ones

    results = [
        _classify_option(option, lesson_type, settings, location_for, student)
        for option in student.options
    ]
    if not results or all(r == _NO_LEGAL_PLACE for r in results):
        return "NO_AVAILABILITY", ""
    results = [r for r in results if r != _NO_LEGAL_PLACE]
    if all(r == "WINDOW_TOO_SHORT" for r in results):
        return "WINDOW_TOO_SHORT", ""
    results = [r for r in results if r != "WINDOW_TOO_SHORT"]

    real_candidates = [r for r in results if isinstance(r, Candidate)]
    if not real_candidates:
        for code in ("ADDRESS_MISSING_OR_FAILED", _PLACE_UNRESOLVED, "LOCATION_UNVERIFIED"):
            for r in results:
                if r == code:
                    return code, ""
                if r.startswith(f"{code}:"):
                    return code, r.split(":", 1)[1]
    # Every remaining option produced a real candidate (legal, long enough, verified), but none
    # reached the model (`has_model_candidate` is False): every one failed on working hours.
    return "OUTSIDE_WORKING_HOURS", ""


@dataclass
class _Node:
    """One candidate as wired into the CP-SAT model."""

    candidate: Candidate
    scheduled: cp_model.IntVar  # a BoolVar, or its negation -- both usable as literals/in sums
    start: cp_model.IntVar
    # 1 if this candidate's active incoming arc (if any) is chained, else 0. Set once the day's
    # arcs are built; None for a candidate whose day has no other candidates, where it's always 0.
    chained_incoming: cp_model.IntVar | None = None


def _allowed_domain(candidate: Candidate, settings: Settings) -> cp_model.Domain | None:
    """The candidate's own window intersected with the day's working hours (H1 + H6), restricted
    to the time_step_minutes grid. `None` if no working-hours range accommodates it at all --
    such a candidate is dropped from the model entirely (it can never be scheduled; step 7 turns
    this into OUTSIDE_WORKING_HOURS).

    A plain `[lo, hi]` interval isn't enough: `candidate.earliest_start` is grid-aligned, but a
    working-hours boundary (instructor-entered, not grid-snapped) might not be, so intersecting
    with it can shift the allowed range off the grid. Each sub-range is enumerated explicitly on
    the grid instead -- cheap at this scale (at most a few hundred points per candidate)."""
    step = settings.time_step_minutes
    values: list[int] = []
    for working_range in settings.ranges_for(candidate.day):
        lo = max(candidate.earliest_start, working_range.start)
        hi = min(candidate.latest_start, working_range.end - candidate.duration)
        if lo > hi:
            continue
        lo = _grid_earliest(lo, step)
        if lo > hi:
            continue
        values.extend(range(lo, hi + 1, step))
    if not values:
        return None
    return cp_model.Domain.FromValues(values)


def _unchained_gap(
    first: Candidate, second: Candidate, settings: Settings, travel_minutes: TravelMinutes,
) -> int | None:
    """The minimum minutes between `first`'s end and `second`'s start when the instructor drives
    alone between them (H2's unchained case). `None` if no travel time is available."""
    drive = drive_minutes(first.drop, second.pickup, travel_minutes, settings)
    if drive is None:
        return None
    return drive + settings.pickup_buffer_minutes


def _chain_leg(
    first: Candidate, second: Candidate, settings: Settings, travel_minutes: TravelMinutes,
) -> int | None:
    """The chain leg's minutes if `second` is chained onto `first` (H2's chained case): the
    drive from `second`'s pickup to `first`'s drop, which `second`'s own student makes."""
    return drive_minutes(second.pickup, first.drop, travel_minutes, settings)


def _build_model(
    candidates: list[Candidate],
    requests: tuple[Request, ...],
    settings: Settings,
    travel_minutes: TravelMinutes,
    locked_lessons: tuple[Lesson, ...],
) -> tuple[
    cp_model.CpModel, list[_Node],
    cp_model.LinearExpr, cp_model.LinearExpr, cp_model.LinearExpr,
    cp_model.LinearExpr, cp_model.LinearExpr, cp_model.LinearExpr,
]:
    """The full CP-SAT model for one solve: variables, H3/H4/H6 (H5 is already guaranteed by
    candidate generation), per-day sequencing (chained and unchained, H2), and all six objective
    tiers' expressions (§6.2 now splits "maximise lessons" into firsts strictly before extras).
    Returns `(model, nodes, tier_firsts, tier_extras, tier2, tier3, tier4, tier_tiebreak)`."""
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

    # Objective tier 6 (SPEC §6.2): an explicit, fixed tie-break, so "same input and settings
    # give the same schedule" doesn't rely on CP-SAT's own internal tie-breaking. `nodes` is
    # built in a fixed order (from `candidates`, itself built in a fixed order from `parsed` and
    # `requests`), so weighting each node's start by its index is an arbitrary but reproducible
    # preference -- its only job is to make an otherwise-tied optimum unique.
    tier_tiebreak = sum((idx + 1) * node.start for idx, node in enumerate(nodes))

    # Per-day sequencing (H2), via one circuit per day: START -> a sequence of scheduled
    # candidates, in order -> END -> (closing arc back to) START. A candidate not on the path
    # that day uses its self-loop instead. Each arc between two real candidates is either
    # chained or unchained (H2); which one, if either, is available is data (precomputed drive
    # times), not a free choice -- only an arc where at least one is available can be used.
    tier2_terms = []  # total minutes driving alone (unchained)
    tier3_terms = []  # total minutes each chained leg exceeds transfer_target_minutes
    tier4_terms = []  # total idle minutes beyond the minimum needed gap (unchained only)
    chained_in_sum: dict[int, list] = defaultdict(list)
    max_idle = 24 * 60  # a day's worth of minutes -- idle can never exceed that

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
                node_i, node_j = nodes[global_i], nodes[global_j]
                ci, cj = node_i.candidate, node_j.candidate

                # Prune on time-window arithmetic alone: even in the best case (i starts at its
                # earliest, j at its latest, zero transfer time), j must still be able to start
                # no earlier than i ends. If even that's impossible, no travel time -- however
                # small -- could ever make this arc feasible, so skip it instead of adding a
                # variable AddCircuit has to search over.
                if cj.latest_start < ci.earliest_start + ci.duration:
                    continue

                gap = _unchained_gap(ci, cj, settings, travel_minutes)
                leg = _chain_leg(ci, cj, settings, travel_minutes)
                chain_ok = leg is not None and leg <= settings.transfer_max_minutes

                adjacent = model.NewBoolVar(f"arc_d{day}_{local_i}_{local_j}")
                arcs.append((local_i, local_j, adjacent))

                if not chain_ok and gap is None:
                    model.Add(adjacent == 0)  # neither timing is possible: never adjacent
                    continue

                if chain_ok and gap is None:
                    # Only chaining works for this pair: being adjacent means being chained.
                    model.Add(node_j.start == node_i.start + node_i.candidate.duration).\
                        OnlyEnforceIf(adjacent)
                    chained_in_sum[global_j].append(adjacent)
                    overage = max(0, leg - settings.transfer_target_minutes)
                    if overage:
                        tier3_terms.append(overage * adjacent)
                elif gap is not None and not chain_ok:
                    # Only the unchained gap works: being adjacent means driving alone.
                    model.Add(
                        node_j.start >= node_i.start + node_i.candidate.duration + gap,
                    ).OnlyEnforceIf(adjacent)
                    tier2_terms.append((gap - settings.pickup_buffer_minutes) * adjacent)
                    idle = model.NewIntVar(0, max_idle, f"idle_d{day}_{local_i}_{local_j}")
                    model.Add(
                        idle == node_j.start - node_i.start - node_i.candidate.duration - gap,
                    ).OnlyEnforceIf(adjacent)
                    model.Add(idle == 0).OnlyEnforceIf(adjacent.Not())
                    tier4_terms.append(idle)
                else:
                    # Both are legal: the solver picks freely per pair (H2).
                    chained = model.NewBoolVar(f"chained_d{day}_{local_i}_{local_j}")
                    model.Add(node_j.start == node_i.start + node_i.candidate.duration).\
                        OnlyEnforceIf([adjacent, chained])
                    model.Add(
                        node_j.start >= node_i.start + node_i.candidate.duration + gap,
                    ).OnlyEnforceIf([adjacent, chained.Not()])
                    # both = adjacent AND chained, linearized (propagates better than
                    # AddMultiplicationEquality for a 0/1-by-0/1 product).
                    both = model.NewBoolVar(f"both_d{day}_{local_i}_{local_j}")
                    model.Add(both <= adjacent)
                    model.Add(both <= chained)
                    model.Add(both >= adjacent + chained - 1)
                    chained_in_sum[global_j].append(both)
                    overage = max(0, leg - settings.transfer_target_minutes)
                    if overage:
                        tier3_terms.append(overage * both)
                    unchained_adjacent = model.NewIntVar(
                        0, 1, f"unchained_d{day}_{local_i}_{local_j}",
                    )
                    model.Add(unchained_adjacent == adjacent - both)
                    tier2_terms.append(
                        (gap - settings.pickup_buffer_minutes) * unchained_adjacent,
                    )
                    idle = model.NewIntVar(0, max_idle, f"idle_d{day}_{local_i}_{local_j}")
                    model.Add(
                        idle == node_j.start - node_i.start - node_i.candidate.duration - gap,
                    ).OnlyEnforceIf(unchained_adjacent)
                    model.Add(idle == 0).OnlyEnforceIf(unchained_adjacent.Not())
                    tier4_terms.append(idle)
        model.AddCircuit(arcs)

    for idx, node in enumerate(nodes):
        terms = chained_in_sum.get(idx, [])
        if terms:
            chained_var = model.NewIntVar(0, 1, f"chained_in_{idx}")
            model.Add(chained_var == sum(terms))
            node.chained_incoming = chained_var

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

    # Objective tiers 1-2 (SPEC §6.2): Q7's fairness strictly, not as a weighted blend --
    # maximise the number of students with at least one lesson (tier 1) before maximising any
    # extra lessons at all (tier 2), so no student's 2nd/3rd can outweigh another's 1st no
    # matter how large a gap `first_lesson_weight`/`extra_lesson_weight` used to encode (those
    # settings are no longer read here: tier order now enforces the priority exactly, where a
    # single blended objective could only approximate it). An optional per-student priority
    # multiplier still applies within each tier (currently must be a whole number -- the CP-SAT
    # objective needs integer coefficients, and no UI sets a fractional one yet).
    by_student: dict[str, list[int]] = defaultdict(list)
    for idx, node in enumerate(nodes):
        by_student[node.candidate.student_id].append(idx)
    multiplier_by_student: dict[str, float] = {}
    for request in requests:
        multiplier_by_student.setdefault(request.student_id, request.priority_multiplier)

    tier_firsts_terms = []
    tier_extras_terms = []
    # Variable names use the loop index, never the student-ID string: naming a CP-SAT variable
    # from raw string data makes model-building (and so the search) sensitive to Python's
    # per-process hash-seed randomization (PYTHONHASHSEED), even when the model's data is
    # identical -- see test_solver.py's cross-process determinism test.
    for student_num, (student_id, indices) in enumerate(by_student.items()):
        multiplier = multiplier_by_student.get(student_id, 1.0)
        if multiplier != int(multiplier):
            raise ValueError(
                f"priority_multiplier must be a whole number for {student_id} (got {multiplier})"
            )
        multiplier = int(multiplier)
        total = sum(nodes[i].scheduled for i in indices)
        has_any = model.NewBoolVar(f"has_any_{student_num}")
        model.Add(total >= 1).OnlyEnforceIf(has_any)
        model.Add(total == 0).OnlyEnforceIf(has_any.Not())
        tier_firsts_terms.append(multiplier * has_any)
        tier_extras_terms.append(multiplier * (total - has_any))

    return (
        model, nodes,
        sum(tier_firsts_terms), sum(tier_extras_terms),
        sum(tier2_terms), sum(tier3_terms), sum(tier4_terms), tier_tiebreak,
    )


_MIN_TIER_BUDGET = 1.0  # deterministic-time floor per tier, so a nearly-exhausted budget can't
                        # starve a later tier down to zero and risk UNKNOWN (SPEC §7's own
                        # time limit is a whole-solve budget, not a per-tier one)

_TIEBREAK_MAX_BUDGET = 3.0  # the final tie-break tier only breaks ties among already-tied
                            # optima; determinism itself comes from the fixed seed, one worker
                            # and deterministic time (SPEC §11), not from that tier proving its
                            # own optimum, so it never needs more than a few seconds even when a
                            # lot of budget is still unused

_TIER1_BUDGET_SHARE = 0.8  # tier 1 may use at most this share of the total budget, reserving
                           # the rest for tiers 2-5 -- otherwise a hard instance can let tier 1
                           # consume the whole budget and starve every later tier to UNKNOWN

_WALL_CLOCK_SAFETY_MULTIPLIER = 10.0  # layer 2 of SPEC §11's time budget: a secondary,
                                      # wall-clock cap set alongside the deterministic one, at
                                      # this many times the tier's deterministic allocation.
                                      # Measured wall/deterministic ratio was 2.5-7.8x under
                                      # normal machine load (one outlier near 300x, almost
                                      # certainly the machine sleeping, not load) -- 10x is
                                      # generous enough not to fire under ordinary contention,
                                      # but still bounds the instructor's real wait when a tier
                                      # is, for whatever reason, far slower in wall-clock terms
                                      # than its deterministic budget suggests.


def _configure_determinism(solver: cp_model.CpSolver, max_deterministic_time: float) -> None:
    """Fixed seed and a single worker, plus a deterministic time limit (SPEC §11): CP-SAT's
    `max_deterministic_time` counts internal work, not wall-clock seconds, so a time-limited
    solve gives the same result on any machine -- `max_time_in_seconds` would not. A wall-clock
    cap is set too, as a safety net only (see `_WALL_CLOCK_SAFETY_MULTIPLIER`): CP-SAT stops at
    whichever of the two limits is hit first."""
    solver.parameters.random_seed = 0
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = max_deterministic_time
    solver.parameters.max_time_in_seconds = max_deterministic_time * _WALL_CLOCK_SAFETY_MULTIPLIER


def _tier_gap(solver: cp_model.CpSolver, status) -> float:
    if status == cp_model.OPTIMAL:
        return 0.0
    objective = solver.ObjectiveValue()
    bound = solver.BestObjectiveBound()
    return abs(objective - bound) / max(1.0, abs(objective))


def _hit_wall_clock_cap(solver: cp_model.CpSolver, allocated_deterministic: float) -> bool:
    """True if this tier's wall-clock safety net, not its deterministic budget, was what
    actually stopped it (SPEC §11) -- a sign the result may not reproduce on a re-run."""
    try:
        wall_time = solver.wall_time
        deterministic_time = solver.deterministic_time
    except RuntimeError:
        return False  # no response to read from (e.g. Solve() itself was never really called)
    wall_cap = allocated_deterministic * _WALL_CLOCK_SAFETY_MULTIPLIER
    return wall_time >= wall_cap * 0.99 and deterministic_time < allocated_deterministic * 0.99


def solve(
    parsed: ParseResult,
    requests: tuple[Request, ...],
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...] = (),
    on_checkpoint: Callable[[SolveResult], None] | None = None,
) -> SolveResult:
    """The production solver (SPEC §7): exact CP-SAT optimisation, staged lexicographically by
    objective tier (§6.2) -- solve the firsts tier, fix its achieved value, solve the extras
    tier, fix it, and so on through the tie-break tier. A single combined weighted objective
    was considered and rejected: the coefficients needed to guarantee tier priority span about
    14 orders of magnitude, which
    risks both overflow and a much slower solve, so each tier gets its own small, well-scaled
    solve instead.

    `solver_time_limit_seconds` (SPEC §5.1) is a budget for the *whole* solve, not each tier:
    tier 1 may use at most `_TIER1_BUDGET_SHARE` of it (so a hard instance can't starve every
    later tier to nothing), and each later tier gets only what the earlier ones didn't actually
    use, down to `_MIN_TIER_BUDGET`. Each tier is hinted with the previous tier's solution (the
    same model, now more constrained, so re-solving from a known-good point is usually fast),
    and constrains that earlier tier to be *at least as good as* what it achieved (not pinned to
    exactly that value), leaving room for a later tier's search to improve on it too if it can.

    If a later tier is cut short without even reaching FEASIBLE, the schedule from the last tier
    that *did* succeed is returned as-is (`tiers_completed` says how many ran); the tiers after
    it simply never got a say. Only tier 1 finding nothing at all is a hard failure.

    `on_checkpoint`, if given, is called with the result-so-far after every tier that completes
    (SPEC §12 M4 scope note, layer 3) -- so a caller running this in a background job can
    publish progress, or recover the last good schedule if the job itself is killed before
    `solve()` returns. It never changes what `solve()` itself returns."""
    candidates = build_candidates(parsed, requests, settings, location_for)
    model, nodes, tier_firsts, tier_extras, tier2, tier3, tier4, tier_tiebreak = _build_model(
        candidates, requests, settings, travel_minutes, locked_lessons,
    )

    all_optimal = True
    worst_gap = 0.0
    deterministic_time_used = 0.0
    possibly_nonreproducible = False
    last_good_solver: cp_model.CpSolver | None = None
    tiers_completed = 0
    total_budget = settings.solver_time_limit_seconds
    tiers = (
        (tier_firsts, False, total_budget * _TIER1_BUDGET_SHARE),
        (tier_extras, False, None),
        (tier2, True, None), (tier3, True, None), (tier4, True, None),
        (tier_tiebreak, True, _TIEBREAK_MAX_BUDGET),
    )
    for tier_index, (objective, minimize, cap) in enumerate(tiers):
        remaining = max(_MIN_TIER_BUDGET, total_budget - deterministic_time_used)
        if cap is not None:
            remaining = min(remaining, cap)

        solver = cp_model.CpSolver()
        _configure_determinism(solver, remaining)
        if minimize:
            model.Minimize(objective)
        else:
            model.Maximize(objective)
        status = solver.Solve(model)
        if _hit_wall_clock_cap(solver, remaining):
            possibly_nonreproducible = True

        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            if last_good_solver is None:
                raise RuntimeError(
                    f"solver returned {solver.StatusName(status)} on tier 1: no schedule found"
                )
            break  # keep the last tier that succeeded; the rest never ran

        all_optimal = all_optimal and status == cp_model.OPTIMAL
        worst_gap = max(worst_gap, _tier_gap(solver, status))
        deterministic_time_used += solver.deterministic_time
        tiers_completed = tier_index + 1
        last_good_solver = solver

        if on_checkpoint is not None:
            on_checkpoint(_build_result(
                last_good_solver, nodes, requests, parsed, settings, location_for,
                locked_lessons, all_optimal, worst_gap, tiers_completed,
                deterministic_time_used, possibly_nonreproducible,
            ))

        model.ClearHints()
        for node in nodes:
            model.AddHint(node.scheduled, solver.Value(node.scheduled))
            model.AddHint(node.start, solver.Value(node.start))
        if minimize:
            model.Add(objective <= solver.Value(objective))
        else:
            model.Add(objective >= solver.Value(objective))

    return _build_result(
        last_good_solver, nodes, requests, parsed, settings, location_for, locked_lessons,
        all_optimal, worst_gap, tiers_completed, deterministic_time_used,
        possibly_nonreproducible,
    )


def _build_result(
    last_good_solver: cp_model.CpSolver,
    nodes: list[_Node],
    requests: tuple[Request, ...],
    parsed: ParseResult,
    settings: Settings,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...],
    all_optimal: bool,
    worst_gap: float,
    tiers_completed: int,
    deterministic_time_used: float,
    possibly_nonreproducible: bool,
) -> SolveResult:
    """The schedule and unscheduled report for whichever tier's solver is passed in -- shared
    by `solve()`'s own return and by every `on_checkpoint` call, so a checkpoint is built
    exactly the same way as the final result, never a cheaper approximation of it."""
    lessons = []
    for node in nodes:
        if last_good_solver.Value(node.scheduled):
            c = node.candidate
            start = last_good_solver.Value(node.start)
            chained = bool(
                node.chained_incoming is not None
                and last_good_solver.Value(node.chained_incoming)
            )
            is_locked = any(
                lk.student_id == c.student_id and lk.day == c.day and lk.start == start
                for lk in locked_lessons
            )
            lessons.append(Lesson(
                student_id=c.student_id, day=c.day, start=start, end=start + c.duration,
                lesson_type=c.lesson_type, pickup=c.pickup, drop=c.drop,
                chained=chained, locked=is_locked,
            ))

    # Unscheduled report (SPEC §7): one entry per request-unit still short of its requested
    # count, with the most specific reason. MORE_REQUESTS_THAN_DAYS is checked before the
    # NO_FREE_SLOT catch-all: H3 allows at most one lesson per day regardless of type, so a
    # student who requested more lessons (any type combined) than they offered distinct days
    # has some number of units that are mathematically unschedulable no matter how well the
    # solver converges -- not genuine contention with other students.
    students_by_id = {s.id: s for s in parsed.students}
    scheduled_counts = Counter((lesson.student_id, lesson.lesson_type) for lesson in lessons)
    requested_counts = Counter((r.student_id, r.lesson_type) for r in requests)
    node_types = {(n.candidate.student_id, n.candidate.lesson_type) for n in nodes}

    total_requested_by_student = Counter(r.student_id for r in requests)
    structural_remaining: dict[str, int] = {}
    for student_id, total in total_requested_by_student.items():
        student = students_by_id.get(student_id)
        distinct_days = len({option.day for option in student.options}) if student else 0
        # A student with zero days offered gets NO_AVAILABILITY from the normal cascade below,
        # not MORE_REQUESTS_THAN_DAYS -- that code is for "some days, just not enough of them",
        # a more specific condition than "nothing at all".
        structural_remaining[student_id] = max(0, total - distinct_days) if distinct_days else 0

    unscheduled: list[Unscheduled] = []
    for (student_id, lesson_type), requested in sorted(
        requested_counts.items(), key=lambda item: (item[0][0], item[0][1].value),
    ):
        missing = requested - scheduled_counts.get((student_id, lesson_type), 0)
        if missing <= 0:
            continue

        structural_here = min(missing, structural_remaining.get(student_id, 0))
        structural_remaining[student_id] -= structural_here
        unscheduled.extend(
            Unscheduled(student_id, lesson_type, "MORE_REQUESTS_THAN_DAYS")
            for _ in range(structural_here)
        )

        contention_here = missing - structural_here
        if contention_here <= 0:
            continue
        student = students_by_id.get(student_id)
        if student is None:
            reason, detail = "NO_AVAILABILITY", ""
        else:
            has_model_candidate = (student_id, lesson_type) in node_types
            reason, detail = _unscheduled_reason(
                student, lesson_type, settings, location_for, has_model_candidate,
            )
        unscheduled.extend(
            Unscheduled(student_id, lesson_type, reason, detail) for _ in range(contention_here)
        )

    return SolveResult(
        schedule=Schedule(tuple(lessons)),
        status="OPTIMAL" if all_optimal else "FEASIBLE",
        objective_gap=worst_gap,
        unscheduled=tuple(unscheduled),
        tiers_completed=tiers_completed,
        deterministic_time_used=deterministic_time_used,
        possibly_nonreproducible=possibly_nonreproducible,
    )
