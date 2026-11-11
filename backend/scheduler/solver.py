"""The solver (SPEC §7): CP-SAT is the production solver.

Two stages (SPEC §6.3's redesign: the solver decides lesson count and type, not the
instructor). Stage 1 considers only `STANDARD` candidates -- up to one lesson per student per
distinct available day (H3), via a per-day `AddCircuit` for sequencing (H2, chained and
unchained), H4/H6 as direct constraints (H5 via candidate generation), staged lexicographically:
a combined fairness objective, then alone-driving, chain-overage, idle, and a tie-break. Stage 2
is a small, circuit-free model that decides which of stage 1's lessons upgrade to `DOUBLE` and
re-times each day accordingly, maximising total lesson value then minimising alone-driving and
chain overage. A reason code is produced for every student who ends up with zero lessons.
"""

import logging
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass

from ortools.sat.python import cp_model

from scheduler.models import (
    Lesson,
    LessonType,
    LessonTypeMode,
    Location,
    Option,
    ParseResult,
    Place,
    Schedule,
    Settings,
    SolveResult,
    Student,
    Unscheduled,
    drop_place_for,
)
from scheduler.rules import TravelMinutes, drive_minutes

LocationFor = Callable[[Student, Place], Location | None]

# SPEC §6.3: STANDARD = 1.5 billing units, DOUBLE = 2 (one unit is 40 minutes, SPEC §3),
# scaled x2 for integer CP-SAT coefficients -- maximising this is the same as maximising total
# teaching minutes.
VALUE = {LessonType.STANDARD: 3, LessonType.DOUBLE: 4}


@dataclass(frozen=True)
class Candidate:
    """One (student, option, lesson-type) combination the solver may schedule: legal under
    A1/A2 and H5, with the feasible start-time range on the settings grid."""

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


def _lesson_types_for_student(
    student: Student, requested: tuple[LessonType, ...],
) -> tuple[LessonType, ...]:
    """SPEC §5.1/§6.3's per-student `lesson_type_mode` overrides whatever a caller asked for,
    not just narrows it: `DOUBLE_ONLY` means stage 1's own `(STANDARD,)` request becomes
    `(DOUBLE,)` for this student (80-minute candidates built directly, not upgraded later), and
    `STANDARD_ONLY` means a caller asking for both types never gets DOUBLE for this student at
    all -- so stage 2 never even sees a DOUBLE drop-off location to consider upgrading into."""
    if student.lesson_type_mode == LessonTypeMode.STANDARD_ONLY:
        return (LessonType.STANDARD,)
    if student.lesson_type_mode == LessonTypeMode.DOUBLE_ONLY:
        return (LessonType.DOUBLE,)
    return requested


def build_candidates(
    parsed: ParseResult,
    settings: Settings,
    location_for: LocationFor,
    lesson_types: tuple[LessonType, ...] = (LessonType.STANDARD, LessonType.DOUBLE),
) -> list[Candidate]:
    """Every legal, verified, long-enough candidate of the given type(s), for every student
    (SPEC §6.1 A1/A2, H1, H5, §6.3: the instructor no longer requests specific lessons -- every
    student is always considered, subject to their own `lesson_type_mode`). Stage 1 calls this
    with `lesson_types=(STANDARD,)` only; the default (both types) is for callers that need
    every location a lesson could ever use (e.g. the routing matrix), not just what stage 1's
    own model schedules."""
    candidates: list[Candidate] = []
    for student in parsed.students:
        types_for_student = _lesson_types_for_student(student, lesson_types)
        for option in student.options:
            for lesson_type in types_for_student:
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
    `_unscheduled_reason_for_student` below splits it back out. Only `PLACE_UNRESOLVED` itself
    (not `ADDRESS_MISSING_OR_FAILED`, home's own code) ever carries a kind, since a home failure
    needs no further detail."""
    return f"{_PLACE_UNRESOLVED}:{place.value.lower()}"


def _classify_option(
    option: Option, lesson_type: LessonType, settings: Settings, location_for: LocationFor,
    student: Student,
) -> "Candidate | str":
    """Build a candidate from one option, or say why not. Used both to build the real candidate
    list and, in `solve()`, to explain an unscheduled student (SPEC §7)."""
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


def _unscheduled_reason_for_student(
    student: Student,
    settings: Settings,
    location_for: LocationFor,
    has_model_candidate: bool,
) -> tuple[str, str]:
    """The most specific SPEC §7 (reason, detail) for a student with zero scheduled lessons,
    checked in the documented order, across both lesson types (the solver picks the type now,
    so a student is only truly stuck if *neither* type could ever work). `detail` is only ever
    non-empty for `PLACE_UNRESOLVED` (which place kind -- "mall" or "school")."""
    if has_model_candidate:
        return "NO_FREE_SLOT", ""  # a schedulable candidate existed; it lost to higher-value ones

    results = [
        _classify_option(option, lesson_type, settings, location_for, student)
        for option in student.options
        for lesson_type in _lesson_types_for_student(
            student, (LessonType.STANDARD, LessonType.DOUBLE),
        )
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
    """One candidate as wired into the CP-SAT model. `scheduled`/`start` are `None` for a node
    built outside any model (SPEC §6.2's parallel "best of two," 2026-11-11: `_solve_stage1`'s
    own return value only needs `.candidate`/`.locked`, which downstream callers -- stage 2's
    H4 lookups, `_build_result`'s unscheduled-reason pass -- are the only things that ever read
    off it; the live IntVars themselves never leave the OS process that built that model)."""

    candidate: Candidate
    scheduled: cp_model.IntVar | None  # a BoolVar, or its negation -- usable as a literal/in sums
    start: cp_model.IntVar | None
    locked: bool = False
    # 1 if this candidate's active incoming arc (if any) is chained, else 0. Set once the day's
    # arcs are built; None for a candidate whose day has no other candidates, where it's always 0.
    chained_incoming: cp_model.IntVar | None = None


def _allowed_domain(candidate: Candidate, settings: Settings) -> cp_model.Domain | None:
    """The candidate's own window intersected with the day's working hours (H1 + H6), restricted
    to the time_step_minutes grid. `None` if working hours can't accommodate it at all -- such a
    candidate is dropped from the model entirely (it can never be scheduled; it turns into
    OUTSIDE_WORKING_HOURS).

    H6 (redefined 2026-11-10) only bounds the lesson's START (`[earliest_start, latest_start]`
    for that day) -- it may END later; a separate `blocked` list still excludes any start whose
    full `[start, start+duration)` interval would overlap one of those gaps. A plain `[lo, hi]`
    interval isn't enough on its own: `candidate.earliest_start` is grid-aligned, but a working-
    hours boundary (instructor-entered, not grid-snapped) might not be, so intersecting with it
    can shift the allowed range off the grid. Each grid point is checked explicitly instead --
    cheap at this scale (at most a few hundred points per candidate)."""
    step = settings.time_step_minutes
    hours = settings.hours_for(candidate.day)
    if hours is None:
        return None
    lo = max(candidate.earliest_start, hours.earliest_start)
    hi = min(candidate.latest_start, hours.latest_start)
    if lo > hi:
        return None
    lo = _grid_earliest(lo, step)
    if lo > hi:
        return None
    values = [
        v for v in range(lo, hi + 1, step)
        if not any(b.start < v + candidate.duration and v < b.end for b in hours.blocked)
    ]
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


def _locked_candidate(locked: Lesson) -> Candidate:
    """A locked lesson, as a pinned single-point candidate (H4): its own exact place/type/time,
    not recomputed from the student's current options -- a previously valid, locked lesson is
    held exactly, never re-derived (and may legally be DOUBLE, which stage 1's own STANDARD-only
    candidate generation would never produce on its own)."""
    return Candidate(
        student_id=locked.student_id,
        lesson_type=locked.lesson_type,
        day=locked.day,
        pickup=locked.pickup,
        drop=locked.drop,
        duration=locked.end - locked.start,
        earliest_start=locked.start,
        latest_start=locked.start,
    )


def _schedule_from_greedy(
    greedy_lessons: tuple[Lesson, ...],
    nodes: list[_Node],
) -> tuple[list[tuple[int, Candidate, int]], dict[tuple[int, int], bool]]:
    """Builds a stage-1-shaped (winning, chain_resolved) pair directly from a greedy schedule,
    for the rare case stage 1's own CP-SAT search can't reach greedy's fairness value even with
    the hard floor constraint below (e.g. the floor made the model infeasible). Matched by
    (student, day, pickup, drop) rather than just (student, day), since a student can have more
    than one same-day candidate (distinct windows); a lesson with no matching node is dropped
    rather than crashing -- it shouldn't happen since greedy uses the same candidate pool, but
    this fallback only exists for "for any reason" cases to begin with. Greedy's own `chained`
    flag is kept verbatim (already correct per H2) rather than re-derived."""
    node_lookup: dict[tuple[str, int, str, str], int] = {}
    for idx, node in enumerate(nodes):
        c = node.candidate
        node_lookup.setdefault((c.student_id, c.day, c.pickup.key, c.drop.key), idx)

    by_day: dict[int, list[Lesson]] = defaultdict(list)
    for lesson in greedy_lessons:
        by_day[lesson.day].append(lesson)
    for lessons in by_day.values():
        lessons.sort(key=lambda lesson: lesson.start)

    winning: list[tuple[int, Candidate, int]] = []
    chain_resolved: dict[tuple[int, int], bool] = {}
    for lessons in by_day.values():
        prev_idx: int | None = None
        for lesson in lessons:
            idx = node_lookup.get(
                (lesson.student_id, lesson.day, lesson.pickup.key, lesson.drop.key),
            )
            if idx is None:
                continue
            winning.append((idx, nodes[idx].candidate, lesson.start))
            if prev_idx is not None:
                chain_resolved[(prev_idx, idx)] = lesson.chained
            prev_idx = idx
    return winning, chain_resolved


def _stage1_candidate_order(
    candidates: list[Candidate], settings: Settings, locked_lessons: tuple[Lesson, ...],
) -> list[tuple[Candidate, bool, cp_model.Domain]]:
    """Every (candidate, is_locked, allowed start-time domain) stage 1 would ever give a node
    to, in a fixed order -- shared by `_build_stage1_model` (which wires these into a live
    CP-SAT model) and `_solve_stage1` (which, since SPEC §6.2's "best of two" now runs each
    variant's own model in a separate OS process, needs this same plain candidate/locked data
    on the parent side too -- e.g. for stage 2's H4 lock lookups -- without building a model of
    its own)."""
    locked_by_key = {(lk.student_id, lk.day): lk for lk in locked_lessons}
    # A regular candidate sharing a (student, day) with a lock is dropped -- the locked
    # candidate below stands in for that slot instead, so the two never both get a node (which
    # would let H3's "<=1/day" cap make the model infeasible against a lock it doesn't know
    # about).
    unlocked_candidates = [
        c for c in candidates if (c.student_id, c.day) not in locked_by_key
    ]
    all_candidates = unlocked_candidates + [_locked_candidate(lk) for lk in locked_lessons]
    result: list[tuple[Candidate, bool, cp_model.Domain]] = []
    for candidate in all_candidates:
        is_locked = (candidate.student_id, candidate.day) in locked_by_key
        domain = (
            cp_model.Domain.FromValues([candidate.earliest_start]) if is_locked
            else _allowed_domain(candidate, settings)
        )
        if domain is None:
            continue
        result.append((candidate, is_locked, domain))
    return result


def _build_stage1_model(
    candidates: list[Candidate],
    settings: Settings,
    travel_minutes: TravelMinutes,
    locked_lessons: tuple[Lesson, ...],
    greedy_lessons: tuple[Lesson, ...] = (),
) -> tuple[
    cp_model.CpModel, list[_Node], cp_model.LinearExpr, cp_model.LinearExpr,
    cp_model.LinearExpr, cp_model.LinearExpr, cp_model.LinearExpr,
    dict[tuple[int, int], object], int, list[tuple[int, Candidate, int]],
    dict[tuple[int, int], bool], dict[str, int], int, int,
]:
    """Stage 1's model: per-day circuit (H2, H4, H6; H5 via candidate generation), H3 (at most
    one lesson a day, no other cap -- SPEC §6.3), and the combined fairness tier plus
    alone-driving/chain-overage/idle/tie-break expressions. Returns `(model, nodes,
    tier_fairness, tier2, tier3, tier4, tier_tiebreak, pair_chain, greedy_floor_value,
    greedy_winning, greedy_chain_resolved, max_days_by_student, max_k, num_students)` --
    `pair_chain` records, for every (i, j) pair an adjacency arc was built for, whether being
    adjacent means chained (`True`/`False` if only one mode was structurally possible, else the
    `chained`/`both` BoolVar to read after solving) -- stage 2 keeps this fixed rather than
    re-deciding it. If `greedy_lessons` is given (non-empty), the model also gets a hard
    constraint that `tier_fairness` can never fall below its own score (`greedy_floor_value`),
    plus a hint from it to help CP-SAT find at least that good a point quickly; an empty
    `greedy_lessons` (the default) builds the model with no greedy involvement at all -- SPEC
    §6.2's fragility fix runs this twice, once each way, and keeps the better result (see
    `_solve_stage1`), since the greedy hint was measured to pull CP-SAT's own time-limited
    search toward a worse point on some inputs even as it rescues others."""
    model = cp_model.CpModel()
    nodes: list[_Node] = []
    by_day: dict[int, list[int]] = defaultdict(list)

    for idx, (candidate, is_locked, domain) in enumerate(
        _stage1_candidate_order(candidates, settings, locked_lessons),
    ):
        start_var = model.NewIntVarFromDomain(domain, f"start_{idx}")
        not_scheduled = model.NewBoolVar(f"skip_{idx}")
        scheduled = not_scheduled.Not()
        nodes.append(_Node(candidate=candidate, scheduled=scheduled, start=start_var,
                            locked=is_locked))
        by_day[candidate.day].append(idx)
        if is_locked:
            model.AddBoolOr([scheduled])  # H4: always scheduled, never traded away

    # Tie-break tier (SPEC §6.2): an explicit, fixed preference, so "same input and settings
    # give the same schedule" doesn't rely on CP-SAT's own internal tie-breaking. `nodes` is
    # built in a fixed order (from `candidates`, itself built in a fixed order from `parsed`),
    # so weighting each node's start by its index is an arbitrary but reproducible preference --
    # its only job is to make an otherwise-tied optimum unique.
    tier_tiebreak = sum((idx + 1) * node.start for idx, node in enumerate(nodes))

    # SPEC §6.2's fragility fix: which (global_i, global_j) arcs and which `chained` nature
    # greedy's own schedule used, so the day loop below can hint AddCircuit's own arc/chained
    # variables too -- a node-only hint (scheduled + start) isn't enough on its own to make the
    # hard floor constraint's feasibility obvious to the search (measured: the excluded-student
    # scenario couldn't even reach FEASIBLE within budget on a node-only hint).
    node_by_key: dict[tuple[str, int, str, str], int] = {
        (node.candidate.student_id, node.candidate.day, node.candidate.pickup.key,
         node.candidate.drop.key): idx
        for idx, node in enumerate(nodes)
    }
    greedy_order_by_day: dict[int, list[int]] = defaultdict(list)
    for lesson in sorted(greedy_lessons, key=lambda lesson: (lesson.day, lesson.start)):
        idx = node_by_key.get(
            (lesson.student_id, lesson.day, lesson.pickup.key, lesson.drop.key),
        )
        if idx is not None:
            greedy_order_by_day[lesson.day].append(idx)
    greedy_chained_by_idx: dict[int, bool] = {}
    for lesson in greedy_lessons:
        idx = node_by_key.get(
            (lesson.student_id, lesson.day, lesson.pickup.key, lesson.drop.key),
        )
        if idx is not None:
            greedy_chained_by_idx[idx] = lesson.chained
    greedy_adjacent_pairs: set[tuple[int, int]] = {
        (a, b)
        for order in greedy_order_by_day.values()
        for a, b in zip(order, order[1:], strict=False)
    }

    # Per-day sequencing (H2), via one circuit per day: START -> a sequence of scheduled
    # candidates, in order -> END -> (closing arc back to) START. A candidate not on the path
    # that day uses its self-loop instead. Each arc between two real candidates is either
    # chained or unchained (H2); which one, if either, is available is data (precomputed drive
    # times), not a free choice -- only an arc where at least one is available can be used.
    tier2_terms = []  # total minutes driving alone (unchained)
    tier3_terms = []  # total minutes each chained leg exceeds transfer_target_minutes
    tier4_terms = []  # total idle minutes beyond the minimum needed gap (unchained only)
    chained_in_sum: dict[int, list] = defaultdict(list)
    pair_chain: dict[tuple[int, int], object] = {}
    max_idle = 24 * 60  # a day's worth of minutes -- idle can never exceed that

    for day, indices in by_day.items():
        n = len(indices)
        start_node, end_node = n, n + 1
        arcs = []

        close = model.NewBoolVar(f"close_d{day}")
        model.Add(close == 1)
        arcs.append((end_node, start_node, close))
        empty_arc = model.NewBoolVar(f"empty_d{day}")
        arcs.append((start_node, end_node, empty_arc))

        day_order = greedy_order_by_day.get(day, [])
        greedy_first = day_order[0] if day_order else None
        greedy_last = day_order[-1] if day_order else None
        if greedy_lessons:
            model.AddHint(empty_arc, 0 if day_order else 1)

        for local_i, global_i in enumerate(indices):
            arcs.append((local_i, local_i, nodes[global_i].scheduled.Not()))
            start_arc = model.NewBoolVar(f"start_d{day}_{local_i}")
            end_arc = model.NewBoolVar(f"end_d{day}_{local_i}")
            arcs.append((start_node, local_i, start_arc))
            arcs.append((local_i, end_node, end_arc))
            if global_i == greedy_first:
                model.AddHint(start_arc, 1)
            if global_i == greedy_last:
                model.AddHint(end_arc, 1)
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
                greedy_arc = (global_i, global_j) in greedy_adjacent_pairs
                if greedy_arc:
                    model.AddHint(adjacent, 1)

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
                    pair_chain[(global_i, global_j)] = True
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
                    pair_chain[(global_i, global_j)] = False
                else:
                    # Both are legal: the solver picks freely per pair (H2).
                    chained = model.NewBoolVar(f"chained_d{day}_{local_i}_{local_j}")
                    if greedy_arc:
                        model.AddHint(chained, 1 if greedy_chained_by_idx.get(global_j) else 0)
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
                    pair_chain[(global_i, global_j)] = chained
        model.AddCircuit(arcs)

    for idx, node in enumerate(nodes):
        terms = chained_in_sum.get(idx, [])
        if terms:
            chained_var = model.NewIntVar(0, 1, f"chained_in_{idx}")
            model.Add(chained_var == sum(terms))
            node.chained_incoming = chained_var

    # H3: at most one lesson a day. No other cap (SPEC §6.3: the solver decides the count).
    by_student_day: dict[tuple[str, int], list[int]] = defaultdict(list)
    by_student: dict[str, list[int]] = defaultdict(list)
    for idx, node in enumerate(nodes):
        by_student_day[(node.candidate.student_id, node.candidate.day)].append(idx)
        by_student[node.candidate.student_id].append(idx)
    for indices in by_student_day.values():
        model.Add(sum(nodes[i].scheduled for i in indices) <= 1)

    # Combined fairness tier (no per-k reification): y[s,k] <= y[s,k-1] (a monotonic
    # "staircase" per student) and sum_k y[s,k] <= n_s (that student's own scheduled count).
    # Maximizing with strictly decreasing weights w_k = (N+1)^(K-k) always fills a student's
    # staircase from k=1 upward (monotonicity + positive weights), so sum_k w_k*y[s,k] equals
    # sum_{k=1}^{n_s} w_k at the optimum -- and w_k is steep enough that every student reaching
    # level k-1 outweighs all N students reaching level k (N*w_k < w_{k-1} since N < N+1),
    # reproducing a strict per-k lexicographic order (maximise students with >=1 lesson, then
    # >=2, then >=3, ...) in one linear objective instead of one tier per k. Variable names use
    # the loop index, never the student-ID string (see test_solver.py's cross-process
    # determinism test for why).
    max_days_by_student = {
        sid: len({nodes[i].candidate.day for i in indices}) for sid, indices in by_student.items()
    }
    max_k = max(max_days_by_student.values()) if max_days_by_student else 0
    num_students = len(by_student)

    greedy_days_by_student: dict[str, set[int]] = defaultdict(set)
    for lesson in greedy_lessons:
        greedy_days_by_student[lesson.student_id].add(lesson.day)

    # A *complete* hint (every node's scheduled bool, plus the start time for the ones greedy
    # used) -- not just "scheduled=1" for a few nodes -- so CP-SAT can verify the hard floor
    # below is satisfiable almost immediately from a known-good point, instead of having to
    # search for feasibility of a global sum constraint with very large coefficients from
    # scratch (measured: a partial hint left the excluded-student scenario unable to even reach
    # FEASIBLE on tier 1 within budget, the opposite of what this fix is for).
    greedy_lesson_by_key: dict[tuple[str, int, str, str], Lesson] = {
        (lesson.student_id, lesson.day, lesson.pickup.key, lesson.drop.key): lesson
        for lesson in greedy_lessons
    }
    if greedy_lessons:
        for node in nodes:
            c = node.candidate
            lesson = greedy_lesson_by_key.get((c.student_id, c.day, c.pickup.key, c.drop.key))
            if lesson is not None:
                model.AddHint(node.scheduled, 1)
                model.AddHint(node.start, lesson.start)
            else:
                model.AddHint(node.scheduled, 0)

    fairness_terms = []
    for student_num, (sid, indices) in enumerate(by_student.items()):
        n_s = sum(nodes[i].scheduled for i in indices)
        ys = []
        prev_y = None
        for k in range(1, max_days_by_student[sid] + 1):
            y = model.NewBoolVar(f"y_{student_num}_{k}")
            if prev_y is not None:
                model.Add(y <= prev_y)
            fairness_terms.append((num_students + 1) ** (max_k - k) * y)
            ys.append(y)
            prev_y = y
        model.Add(sum(ys) <= n_s)
    tier_fairness = sum(fairness_terms) if fairness_terms else 0

    # SPEC §6.2's fragility fix: one extra candidate-complete student must never make the
    # result *worse* than what the cheap, deterministic greedy baseline already guarantees
    # (`greedy.greedy_solve` -- never the real API's own path, but a known-good lower bound on
    # fairness). The hard floor below is the primary mechanism; `_solve_stage1` falls back to
    # `greedy_winning`/`greedy_chain_resolved` directly if stage 1 still can't reach it (e.g.
    # the floor makes the model infeasible for some reason this audit didn't anticipate).
    greedy_floor_value = sum(
        (num_students + 1) ** (max_k - k)
        for sid in by_student
        for k in range(
            1, min(len(greedy_days_by_student.get(sid, ())), max_days_by_student[sid]) + 1,
        )
    )
    if greedy_floor_value:
        model.Add(tier_fairness >= greedy_floor_value)
    greedy_winning, greedy_chain_resolved = _schedule_from_greedy(greedy_lessons, nodes)

    return (
        model, nodes, tier_fairness,
        sum(tier2_terms), sum(tier3_terms), sum(tier4_terms), tier_tiebreak, pair_chain,
        greedy_floor_value, greedy_winning, greedy_chain_resolved,
        max_days_by_student, max_k, num_students,
    )


_PARALLEL_STAGE1 = True  # test-only escape hatch (SPEC §6.2, 2026-11-11): flip to False via
                         # monkeypatch to run both "best of two" variants sequentially in this
                         # process instead of two spawned ones, e.g. to let a test force CP-SAT
                         # itself to fail in a controlled way. Never a real runtime setting.

_MIN_TIER_BUDGET = 1.0  # deterministic-time floor per tier, so a nearly-exhausted budget can't
                        # starve a later tier down to zero and risk UNKNOWN (SPEC §7's own
                        # time limit is a whole-solve budget, not a per-tier one)

_TIEBREAK_MAX_BUDGET = 3.0  # the final tie-break tier only breaks ties among already-tied
                            # optima; determinism itself comes from the fixed seed, one worker
                            # and deterministic time (SPEC §11), not from that tier proving its
                            # own optimum, so it never needs more than a few seconds even when a
                            # lot of budget is still unused

_FAIRNESS_BUDGET_SHARE = 0.6  # the fairness tier may use at most this share of stage 1's total
                              # budget. There's nothing before it, so this also guarantees
                              # alone-driving (the next tier) at least 1 - 0.6 = 40% -- above
                              # the instructor's 25% floor -- without needing its own cap.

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


@dataclass
class _TierRunResult:
    tiers_completed: int
    tiers_total: int
    deterministic_time_used: float
    possibly_nonreproducible: bool
    all_optimal: bool
    worst_gap: float
    last_good_solver: cp_model.CpSolver | None


def _run_tiers(
    model: cp_model.CpModel,
    nodes: list[_Node],
    tiers: tuple[tuple[cp_model.LinearExpr, bool, float | None], ...],
    total_budget: float,
    on_tier_done: Callable[[cp_model.CpSolver, int], None] | None = None,
) -> _TierRunResult:
    """Lexicographic tier staging shared by stage 1 and stage 2: solve a tier, pin it to be at
    least as good as what it achieved, hint the next tier with this tier's solution, repeat.
    `tiers` is `(objective, minimize, cap)`; `cap`, if given, additionally bounds that tier's
    own budget share. If a tier is cut short without even reaching FEASIBLE, the last tier that
    *did* succeed is kept (`tiers_completed` says how many ran, 0 if even the first tier found
    nothing) -- never raises itself: whether "0 tiers completed" is fatal or has a fallback is
    the caller's call, not this shared loop's (stage 1 has none; stage 2 falls back to stage
    1's own schedule)."""
    deterministic_time_used = 0.0
    tiers_completed = 0
    possibly_nonreproducible = False
    all_optimal = True
    worst_gap = 0.0
    last_good_solver: cp_model.CpSolver | None = None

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
            break  # keep the last tier that succeeded (if any); the rest never ran

        all_optimal = all_optimal and status == cp_model.OPTIMAL
        worst_gap = max(worst_gap, _tier_gap(solver, status))
        deterministic_time_used += solver.deterministic_time
        tiers_completed = tier_index + 1
        last_good_solver = solver

        if on_tier_done is not None:
            on_tier_done(solver, tier_index)

        model.ClearHints()
        for node in nodes:
            model.AddHint(node.scheduled, solver.Value(node.scheduled))
            model.AddHint(node.start, solver.Value(node.start))
        if minimize:
            model.Add(objective <= solver.Value(objective))
        else:
            model.Add(objective >= solver.Value(objective))

    return _TierRunResult(
        tiers_completed=tiers_completed, tiers_total=len(tiers),
        deterministic_time_used=deterministic_time_used,
        possibly_nonreproducible=possibly_nonreproducible,
        all_optimal=all_optimal, worst_gap=worst_gap, last_good_solver=last_good_solver,
    )


@dataclass
class _Stage1VariantResult:
    """One stage-1 variant's result, as plain, picklable data only -- the CP-SAT model and
    solver objects stay inside whichever OS process ran that variant (SPEC §6.2, "best of two
    in parallel", 2026-11-11) and never cross back to the parent."""

    tiers_completed: int
    deterministic_time_used: float
    possibly_nonreproducible: bool
    all_optimal: bool
    worst_gap: float
    winning: list[tuple[int, Candidate, int]]
    chain_resolved: dict[tuple[int, int], bool]
    used_greedy_floor: bool
    max_days_by_student: dict[str, int]
    max_k: int
    num_students: int


def _snapshot_drive_times(
    candidates: list[Candidate], travel_minutes: TravelMinutes,
) -> dict[tuple[str, str], float | None]:
    """Every (drop, pickup) pair stage 1's own per-day arcs could ever query, resolved once
    through the real `travel_minutes` (itself often an arbitrary closure over already-fetched
    data, SPEC §9 -- not picklable in general) into a plain dict, so each parallel OS process
    can rebuild a trivial dict-lookup `travel_minutes` of its own instead. Only same-day pairs
    are captured, mirroring `routing.candidate_location_pairs`' own H2 adjacency restriction."""
    by_day: dict[int, list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        by_day[candidate.day].append(candidate)
    drive_times: dict[tuple[str, str], float | None] = {}
    for day_candidates in by_day.values():
        for a in day_candidates:
            for b in day_candidates:
                if a is b:
                    continue
                key = (a.drop.key, b.pickup.key)
                if key not in drive_times:
                    drive_times[key] = travel_minutes(a.drop, b.pickup)
    return drive_times


def _run_stage1_variant(
    candidates: list[Candidate],
    settings: Settings,
    drive_times: dict[tuple[str, str], float | None],
    locked_lessons: tuple[Lesson, ...],
    greedy_lessons: tuple[Lesson, ...],
) -> _Stage1VariantResult:
    """Runs one stage-1 variant (unhinted if `greedy_lessons` is empty, else greedy-hinted) to
    completion, designed to run inside its own OS process: every argument and the return value
    are plain, picklable data, since Windows' only multiprocessing start method ('spawn')
    pickles everything crossing the boundary -- an arbitrary `travel_minutes` closure generally
    can't, so it's reconstructed here from the plain `drive_times` snapshot instead."""
    def travel_minutes(origin: Location, destination: Location) -> float | None:
        return drive_times.get((origin.key, destination.key))

    model, nodes, tier_fairness, tier2, tier3, tier4, tier_tiebreak, pair_chain, \
        greedy_floor_value, greedy_winning, greedy_chain_resolved, max_days_by_student, \
        max_k, num_students = _build_stage1_model(
            candidates, settings, travel_minutes, locked_lessons, greedy_lessons,
        )

    total_budget = settings.solver_time_limit_seconds
    tiers = (
        (tier_fairness, False, total_budget * _FAIRNESS_BUDGET_SHARE),
        (tier2, True, None), (tier3, True, None), (tier4, True, None),
        (tier_tiebreak, True, _TIEBREAK_MAX_BUDGET),
    )
    result = _run_tiers(model, nodes, tiers, total_budget)

    winning: list[tuple[int, Candidate, int]] = []
    chain_resolved: dict[tuple[int, int], bool] = {}
    achieved_fairness: int | None = None
    if result.last_good_solver is not None:
        solver = result.last_good_solver
        achieved_fairness = solver.Value(tier_fairness)
        for idx, node in enumerate(nodes):
            if solver.Value(node.scheduled):
                winning.append((idx, node.candidate, solver.Value(node.start)))
        for (i, j), value in pair_chain.items():
            if solver.Value(nodes[i].scheduled) and solver.Value(nodes[j].scheduled):
                chain_resolved[(i, j)] = value if isinstance(value, bool) else bool(
                    solver.Value(value)
                )

    # Safety net (only meaningful for the greedy-hinted variant): the hard floor should make
    # this unreachable, but if it still ends up worse than greedy for any reason (including
    # finding no schedule at all), use greedy's own schedule verbatim.
    used_greedy_floor = bool(greedy_lessons) and (
        achieved_fairness is None or achieved_fairness < greedy_floor_value
    )
    if used_greedy_floor:
        winning, chain_resolved = greedy_winning, greedy_chain_resolved

    return _Stage1VariantResult(
        tiers_completed=result.tiers_completed,
        deterministic_time_used=result.deterministic_time_used,
        possibly_nonreproducible=result.possibly_nonreproducible,
        all_optimal=result.all_optimal, worst_gap=result.worst_gap,
        winning=winning, chain_resolved=chain_resolved, used_greedy_floor=used_greedy_floor,
        max_days_by_student=max_days_by_student, max_k=max_k, num_students=num_students,
    )


def _score_stage1_variant(
    variant: _Stage1VariantResult, travel_minutes: TravelMinutes, settings: Settings,
) -> tuple[int, int, float]:
    """Fairness, then lesson count, then less alone-driving (SPEC §6.2) -- recomputed directly
    from each variant's own `winning`/`chain_resolved`, not read off either variant's own solver
    internals, so the two are compared on exactly the same terms."""
    by_day: dict[int, list[tuple[int, Candidate, int]]] = defaultdict(list)
    for idx, cand, start in variant.winning:
        by_day[cand.day].append((idx, cand, start))
    for items in by_day.values():
        items.sort(key=lambda item: item[2])
    counts: dict[str, int] = defaultdict(int)
    alone_minutes = 0.0
    for items in by_day.values():
        for pos, (idx, cand, _start) in enumerate(items):
            counts[cand.student_id] += 1
            if pos == 0:
                continue
            prev_idx, prev_cand, _ = items[pos - 1]
            if variant.chain_resolved.get((prev_idx, idx), False):
                continue
            drive = drive_minutes(prev_cand.drop, cand.pickup, travel_minutes, settings)
            if drive is not None:
                alone_minutes += drive
    fairness = sum(
        (variant.num_students + 1) ** (variant.max_k - k)
        for sid in variant.max_days_by_student
        for k in range(1, min(counts.get(sid, 0), variant.max_days_by_student[sid]) + 1)
    )
    return (fairness, len(variant.winning), -alone_minutes)


def _solve_stage1(
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...],
) -> tuple[
    _TierRunResult, list[tuple[int, Candidate, int]], dict[tuple[int, int], object], list[_Node],
    bool,
]:
    """SPEC §6.2's fragility fix, "best of two": the unhinted model (CP-SAT's own unaided
    search -- what ran before this fix) and the greedy-hinted model (hard floor + hint, SPEC
    §6.2's first fragility fix) are each run to completion, and whichever actually scores better
    on the fairness tier wins (ties: more lessons, then less alone-driving) -- never averaged or
    split-budgeted, since either variant alone was measured to be the *worse* choice on some
    real input (unhinted collapsed on the real week's repaired-home scenario; hinted stuck well
    below the unhinted baseline on the fixture).

    Run in two separate OS processes, genuinely in parallel (SPEC §6.2, 2026-11-11): isolated
    re-measurement on the fixture found wall-clock-vs-deterministic-time blowup just as bad (in
    fact worse: ~25-49x per variant) with nothing else running as under the earlier, contended
    measurement -- so sequential "best of two" was paying that unpredictable multiplier twice,
    one after the other, no matter what else was or wasn't running. Running both at once can't
    fix an individual variant's own bad multiplier, but it stops the two from simply adding up:
    total wall time becomes roughly the *slower* of the two, not their sum. Each process is
    still single-worker and deterministic on its own -- parallelism is only across the two
    variants, never within one. Trade-off: unlike the old sequential version, no per-tier
    progress checkpoint can fire *during* either variant's own search (a checkpoint can't cross
    a process boundary mid-run) -- `solve()` compensates with one checkpoint right after this
    function returns, instead of up to ten during it."""
    # Local import: greedy.py imports from this module (build_candidates etc.), so importing it
    # back at module level would be circular -- deferred here instead.
    from scheduler.greedy import greedy_solve

    _t0 = time.monotonic()
    standard_candidates = build_candidates(
        parsed, settings, location_for, lesson_types=(LessonType.STANDARD,),
    )
    _t1 = time.monotonic()
    greedy_result = greedy_solve(parsed, settings, travel_minutes, location_for, locked_lessons)
    _t2 = time.monotonic()
    drive_times = _snapshot_drive_times(standard_candidates, travel_minutes)
    _t3 = time.monotonic()
    logging.info(
        "stage 1 setup: %.1fs building %d candidates, %.1fs greedy baseline, "
        "%.1fs drive-time snapshot (%d pairs)",
        _t1 - _t0, len(standard_candidates), _t2 - _t1, _t3 - _t2, len(drive_times),
    )

    if _PARALLEL_STAGE1:
        with ProcessPoolExecutor(max_workers=2) as pool:
            unhinted_future = pool.submit(
                _run_stage1_variant, standard_candidates, settings, drive_times,
                locked_lessons, (),
            )
            hinted_future = pool.submit(
                _run_stage1_variant, standard_candidates, settings, drive_times,
                locked_lessons, greedy_result.schedule.lessons,
            )
            unhinted = unhinted_future.result()
            hinted = hinted_future.result()
    else:
        # Test-only escape hatch (module global, flipped via monkeypatch): a test that forces
        # CP-SAT itself to fail in a specific, controlled way (e.g. monkeypatching
        # cp_model.CpSolver.Solve) needs both variants to run in *this* process -- a patch made
        # here never reaches a spawned child, which re-imports a fresh, unpatched `cp_model` of
        # its own. Production always leaves this on; never a real configuration knob.
        unhinted = _run_stage1_variant(
            standard_candidates, settings, drive_times, locked_lessons, (),
        )
        hinted = _run_stage1_variant(
            standard_candidates, settings, drive_times, locked_lessons,
            greedy_result.schedule.lessons,
        )
    _t4 = time.monotonic()
    logging.info(
        "stage 1 best-of-two (parallel): %.1fs wall for both, %d+%d tiers (unhinted+hinted)",
        _t4 - _t3, unhinted.tiers_completed, hinted.tiers_completed,
    )

    chosen = hinted if (
        _score_stage1_variant(hinted, travel_minutes, settings)
        > _score_stage1_variant(unhinted, travel_minutes, settings)
    ) else unhinted

    nodes = [
        _Node(candidate=candidate, scheduled=None, start=None, locked=is_locked)
        for candidate, is_locked, _domain in _stage1_candidate_order(
            standard_candidates, settings, locked_lessons,
        )
    ]

    # Report the total work across both variants, not just the winner's -- that's the real cost
    # of this fix, and the caller (solve()'s `deterministic_time_used`) should reflect it.
    result = _TierRunResult(
        tiers_completed=chosen.tiers_completed, tiers_total=5,
        deterministic_time_used=unhinted.deterministic_time_used + hinted.deterministic_time_used,
        possibly_nonreproducible=chosen.possibly_nonreproducible,
        all_optimal=chosen.all_optimal, worst_gap=chosen.worst_gap, last_good_solver=None,
    )

    return result, chosen.winning, chosen.chain_resolved, nodes, chosen.used_greedy_floor


def _lessons_from_stage1(
    winning: list[tuple[int, Candidate, int]],
    chain_resolved: dict[tuple[int, int], bool],
    locked_indices: set[int],
) -> list[Lesson]:
    """Stage 1's own schedule, verbatim (no upgrades, no re-timing) -- stage 2's fallback if
    its own search ever finds nothing."""
    by_day: dict[int, list[tuple[int, Candidate, int]]] = defaultdict(list)
    for idx, cand, start in winning:
        by_day[cand.day].append((idx, cand, start))
    for items in by_day.values():
        items.sort(key=lambda item: item[2])

    lessons: list[Lesson] = []
    for items in by_day.values():
        for pos, (idx, cand, start) in enumerate(items):
            chained = pos > 0 and chain_resolved[(items[pos - 1][0], idx)]
            lessons.append(Lesson(
                student_id=cand.student_id, day=cand.day, start=start, end=start + cand.duration,
                lesson_type=cand.lesson_type, pickup=cand.pickup, drop=cand.drop,
                chained=chained, locked=idx in locked_indices,
            ))
    return lessons


def _solve_stage2(
    winning: list[tuple[int, Candidate, int]],
    chain_resolved: dict[tuple[int, int], bool],
    stage1_nodes: list[_Node],
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    students_by_id: dict[str, Student],
) -> tuple[list[Lesson], bool]:
    """Stage 2: with each day's order and each pair's chained/unchained nature fixed from stage
    1, a small model (no circuit) decides which lessons upgrade to DOUBLE and re-times the day.
    A lesson's own window bound and a chained pair's leg time are both linear in its own upgrade
    bool (an upgrade only changes its duration and drop location), so no per-pair boolean-driven
    branching is needed for the timing -- only the objective's alone-driving/chain-overage terms
    use that linear leg expression. A locked lesson (SPEC H4) never upgrades or re-times."""
    locked_indices = {idx for idx, node in enumerate(stage1_nodes) if node.locked}

    by_day: dict[int, list[tuple[int, Candidate, int]]] = defaultdict(list)
    for idx, cand, start in winning:
        by_day[cand.day].append((idx, cand, start))
    for items in by_day.values():
        items.sort(key=lambda item: item[2])  # order recovered from solved start times

    model = cp_model.CpModel()
    delta = settings.double_minutes - settings.standard_minutes  # 20

    upgrade_vars: dict[int, object] = {}  # idx -> BoolVar, or python 0 if upgrade is impossible
    start_vars: dict[int, object] = {}
    dbl_drop: dict[int, Location | None] = {}

    for day, items in by_day.items():
        hours = settings.hours_for(day)
        for idx, cand, _stage1_start in items:
            if idx in locked_indices:
                upgrade_vars[idx] = 0
                start_var = model.NewIntVar(cand.earliest_start, cand.earliest_start, f"s_{idx}")
                start_vars[idx] = start_var
                dbl_drop[idx] = None
                continue

            student = students_by_id[cand.student_id]
            # E (SPEC §5.1/§6.3): a candidate that's already DOUBLE (a DOUBLE_ONLY student,
            # given straight to stage 1) can't be "upgraded" further -- and a STANDARD_ONLY
            # student must never be upgraded even though their STANDARD candidate otherwise
            # looks upgradable. Either way, no dbl_drop/upgrade var is built at all.
            can_upgrade = (
                cand.lesson_type == LessonType.STANDARD
                and student.lesson_type_mode != LessonTypeMode.STANDARD_ONLY
            )
            dbl_place = drop_place_for(LessonType.DOUBLE, cand.pickup.place) if can_upgrade \
                else None
            drop_loc = location_for(student, dbl_place) if dbl_place else None
            if drop_loc is not None and not drop_loc.verified:
                drop_loc = None
            dbl_drop[idx] = drop_loc

            # H6 (redefined 2026-11-10): only the START is bounded by the day's working hours;
            # an upgrade's extra `delta` minutes can run past `latest_start` freely -- it's the
            # student's own window (H1, already proven by stage 1 for the un-upgraded duration,
            # and re-proven for the upgraded one by H1's own clip below) that still bounds how
            # far the END can go.
            earliest = max(cand.earliest_start, hours.earliest_start)
            latest_base = min(cand.latest_start, hours.latest_start)

            start_var = model.NewIntVar(0, 24 * 60, f"start_{idx}")
            model.AddModuloEquality(0, start_var, settings.time_step_minutes)
            start_vars[idx] = start_var
            model.Add(start_var >= earliest)

            if drop_loc is None:
                upgrade_vars[idx] = 0
                model.Add(start_var <= latest_base)
            else:
                upgrade = model.NewBoolVar(f"upgrade_{idx}")
                upgrade_vars[idx] = upgrade
                model.Add(start_var <= latest_base - delta * upgrade)

            # H6's blocked ranges still fully exclude the lesson's interval, independent of the
            # start/end bounds above -- a disjunctive "before or after" constraint per block,
            # since the lesson's own duration (and so its end) depends on the upgrade bool.
            duration_expr = cand.duration + delta * upgrade_vars[idx]
            for block_index, block in enumerate(hours.blocked):
                avoids_block = model.NewBoolVar(f"avoid_{idx}_{block_index}")
                model.Add(start_var + duration_expr <= block.start).OnlyEnforceIf(avoids_block)
                model.Add(start_var >= block.end).OnlyEnforceIf(avoids_block.Not())

    value_terms, tier2_terms, tier3_terms = [], [], []

    for items in by_day.values():
        for pos, (idx, cand, _) in enumerate(items):
            upgrade = upgrade_vars[idx]
            value_terms.append(
                VALUE[cand.lesson_type] + (upgrade if cand.lesson_type == LessonType.STANDARD
                                            else 0)
            )

            if pos == 0:
                continue
            prev_idx, prev_cand, _ = items[pos - 1]
            prev_upgrade = upgrade_vars[prev_idx]

            leg_base = _chain_leg(prev_cand, cand, settings, travel_minutes)
            gap_base = _unchained_gap(prev_cand, cand, settings, travel_minutes)
            chained = chain_resolved[(prev_idx, idx)]

            leg_dbl, gap_dbl = leg_base, gap_base
            if dbl_drop[prev_idx] is not None:
                dbl_variant = Candidate(
                    student_id=prev_cand.student_id, lesson_type=LessonType.DOUBLE,
                    day=prev_cand.day, pickup=prev_cand.pickup, drop=dbl_drop[prev_idx],
                    duration=settings.double_minutes, earliest_start=prev_cand.earliest_start,
                    latest_start=prev_cand.latest_start - delta,
                )
                if chained:
                    leg_dbl = _chain_leg(dbl_variant, cand, settings, travel_minutes)
                    if leg_dbl is None:
                        leg_dbl = settings.transfer_max_minutes + 1  # forces upgrade off below
                else:
                    gap_dbl = _unchained_gap(dbl_variant, cand, settings, travel_minutes)
                    if gap_dbl is None:
                        gap_dbl = gap_base

            duration_expr = prev_cand.duration + delta * prev_upgrade

            if chained:
                leg_expr = leg_base + (leg_dbl - leg_base) * prev_upgrade
                # Chained: next starts exactly when prev ends, no gap (production semantics --
                # the leg happens inside next's own nominal time, not added to the timing); the
                # leg only gates feasibility via the hard cap below and the overage objective.
                model.Add(start_vars[idx] == start_vars[prev_idx] + duration_expr)
                model.Add(leg_expr <= settings.transfer_max_minutes)
                overage = model.NewIntVar(0, 120, f"overage_{prev_idx}_{idx}")
                model.AddMaxEquality(overage, [leg_expr - settings.transfer_target_minutes, 0])
                tier3_terms.append(overage)
            else:
                gap_expr = gap_base + (gap_dbl - gap_base) * prev_upgrade
                model.Add(start_vars[idx] >= start_vars[prev_idx] + duration_expr + gap_expr)
                tier2_terms.append(gap_expr)

    tier_value = sum(value_terms)
    tier2 = sum(tier2_terms) if tier2_terms else 0
    tier3 = sum(tier3_terms) if tier3_terms else 0
    tiers = ((tier_value, False, None), (tier2, True, None), (tier3, True, None))

    # Stage 2 is cheap by construction (no circuit); giving it the same total budget as stage 1
    # is a generous ceiling, not an expectation it'll ever be needed. "Never upgrade anything"
    # is always a feasible point (it's exactly stage 1's own solution), so stage 2's own search
    # finding nothing should not happen -- but if it ever does (a solver quirk, not a model
    # that's actually infeasible), fail safe to stage 1's schedule verbatim rather than losing
    # the whole solve to it (the job must never vanish a user's run without a usable result).
    result = _run_tiers(model, [], tiers, settings.solver_time_limit_seconds)
    if result.last_good_solver is None:
        return _lessons_from_stage1(winning, chain_resolved, locked_indices), True
    solver = result.last_good_solver

    lessons: list[Lesson] = []
    for day, items in by_day.items():
        for pos, (idx, cand, _) in enumerate(items):
            var = upgrade_vars[idx]
            upgraded = False if isinstance(var, int) else bool(solver.Value(var))
            lesson_type = LessonType.DOUBLE if upgraded else cand.lesson_type
            start = solver.Value(start_vars[idx])
            duration = settings.minutes_for(lesson_type) if upgraded else cand.duration
            drop = dbl_drop[idx] if upgraded else cand.drop
            chained = pos > 0 and chain_resolved[(items[pos - 1][0], idx)]
            lessons.append(Lesson(
                student_id=cand.student_id, day=day, start=start, end=start + duration,
                lesson_type=lesson_type, pickup=cand.pickup, drop=drop, chained=chained,
                locked=idx in locked_indices,
            ))
    return lessons, result.possibly_nonreproducible


def solve(
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...] = (),
    on_checkpoint: Callable[[SolveResult], None] | None = None,
) -> SolveResult:
    """The production solver (SPEC §7): stage 1 (STANDARD-only circuit, fairness then
    alone-driving/chain-overage/idle/tie-break, lexicographically) followed by stage 2 (DOUBLE
    upgrade and re-timing, SPEC §6.3). `locked_lessons` (H4) are held exactly through both
    stages. `on_checkpoint`, if given, is called once with stage 1's own result (before stage
    2's upgrades) and once more after stage 2 completes -- so a caller running this as a
    background job can publish progress. Coarser than before 2026-11-11: stage 1's two "best of
    two" variants (SPEC §6.2) now run in two separate OS processes, genuinely in parallel, so
    neither can report progress mid-run the way a single in-process search could."""
    students_by_id = {s.id: s for s in parsed.students}
    _solve_start = time.monotonic()

    stage1_result, winning, chain_resolved, stage1_nodes, used_greedy_floor = _solve_stage1(
        parsed, settings, travel_minutes, location_for, locked_lessons,
    )
    if stage1_result.tiers_completed == 0 and not winning:
        # Unlike stage 2, there is no earlier result to fall back to here -- and this means
        # even the greedy floor found nothing, i.e. truly no student has any schedulable
        # candidate at all.
        raise RuntimeError("stage 1 (fairness tier) found no schedule at all")

    if on_checkpoint is not None:
        locked_indices = {idx for idx, node in enumerate(stage1_nodes) if node.locked}
        on_checkpoint(_build_result(
            _lessons_from_stage1(winning, chain_resolved, locked_indices),
            parsed, settings, location_for, stage1_nodes,
            stage1_result.tiers_completed, stage1_result.deterministic_time_used,
            stage1_result.possibly_nonreproducible or used_greedy_floor,
        ))

    _stage1_done = time.monotonic()
    lessons, stage2_nonreproducible = _solve_stage2(
        winning, chain_resolved, stage1_nodes, settings, travel_minutes, location_for,
        students_by_id,
    )
    _stage2_done = time.monotonic()
    logging.info(
        "solve() total: %.1fs stage 1 (incl. setup), %.1fs stage 2, %.1fs overall",
        _stage1_done - _solve_start, _stage2_done - _stage1_done, _stage2_done - _solve_start,
    )

    result = _build_result(
        lessons, parsed, settings, location_for, stage1_nodes,
        stage1_result.tiers_completed, stage1_result.deterministic_time_used,
        stage1_result.possibly_nonreproducible or stage2_nonreproducible or used_greedy_floor,
        status="OPTIMAL" if stage1_result.all_optimal and not used_greedy_floor else "FEASIBLE",
        objective_gap=stage1_result.worst_gap,
    )
    if on_checkpoint is not None:
        on_checkpoint(result)
    return result


def _build_result(
    lessons: list[Lesson],
    parsed: ParseResult,
    settings: Settings,
    location_for: LocationFor,
    stage1_nodes: list[_Node],
    tiers_completed: int,
    deterministic_time_used: float,
    possibly_nonreproducible: bool,
    status: str = "FEASIBLE",
    objective_gap: float = 0.0,
) -> SolveResult:
    """The schedule and unscheduled report (SPEC §7: a student is unscheduled only if they end
    up with zero lessons, across either type)."""
    scheduled_student_ids = {lesson.student_id for lesson in lessons}
    node_student_ids = {n.candidate.student_id for n in stage1_nodes}

    unscheduled: list[Unscheduled] = []
    for student in sorted(parsed.students, key=lambda s: s.id):
        if student.id in scheduled_student_ids:
            continue
        has_model_candidate = student.id in node_student_ids
        reason, detail = _unscheduled_reason_for_student(
            student, settings, location_for, has_model_candidate,
        )
        unscheduled.append(Unscheduled(student.id, reason, detail))

    return SolveResult(
        schedule=Schedule(tuple(lessons)),
        status=status,
        objective_gap=objective_gap,
        unscheduled=tuple(unscheduled),
        tiers_completed=tiers_completed,
        deterministic_time_used=deterministic_time_used,
        possibly_nonreproducible=possibly_nonreproducible,
    )
