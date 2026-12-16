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
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace

from ortools.sat.python import cp_model

from scheduler.formatting import DAY_NAMES, LESSON_TYPE_LABELS, format_time
from scheduler.models import (
    HAS_TEST_REASON,
    DrivingTest,
    InternalTest,
    InternalTestOption,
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
# teaching minutes. TEST (SPEC §6.x) is 0: a driving-test block is never a billable lesson, so
# it must never pull stage 2's "maximise value" objective toward keeping it (it's locked, and
# so always scheduled, regardless). INTERNAL_TEST (SPEC §6.7, added 2026-11-27) is a real
# session (2.5 units for its 100 minutes, scaled x2 = 5) -- though since stage 2 never upgrades
# anything any more (2026-11-26), this whole per-lesson-type VALUE sum is now a fixed constant
# at stage 2, not an actual decision; only here so every lesson type has an entry.
VALUE = {
    LessonType.STANDARD: 3, LessonType.DOUBLE: 4, LessonType.TEST: 0, LessonType.INTERNAL_TEST: 5,
}

# Cost-aware objective (SPEC §6.2, added 2026-11-16). Every Settings cost/decay/boost field is
# a plain float (e.g. 2.0, 0.55); CP-SAT needs integer coefficients, so every term is multiplied
# by this scale and rounded before entering the model. 100 gives two decimal digits of
# precision on every setting here (2.0 -> 200, 0.08 -> 8, 0.55 -> 55) with plenty of headroom
# before int64 overflow at this problem's scale (at most a few hundred candidates).
_OBJECTIVE_SCALE = 100

# Chain-leg overage beyond transfer_target_minutes (H2) folded into the combined objective at a
# low, fixed weight -- SPEC §6.2's redesign names three priorities (solo-driving, day-end,
# idle); this one wasn't named, so it stays a minor tie-breaker-ish cost, not a new setting.
_CHAIN_OVERAGE_COST_PER_MINUTE = 0.1

# End-of-day mall-avoidance (SPEC §6.x, added 2026-12-04): ranked below fairness, compact days,
# alone-driving and idle (SPEC's own ordering) -- a fixed, deliberately small per-occurrence
# cost (not per-minute: there's nothing to scale it by) so it only ever decides between options
# that are already tied, or nearly so, on everything ranked above it.
_MALL_END_COST_PER_OCCURRENCE = 0.05

# Early-start mall-pickup preference (SPEC §6.x, added 2026-12-06): ranked at the bottom
# alongside the end-of-day preference above, same reasoning -- a small per-occurrence cost so
# it only ever decides between otherwise-tied options.
_EARLY_MALL_COST_PER_OCCURRENCE = 0.05

# The cost-aware pass's own wall-clock safety net (SPEC §6.2, re-tuned 2026-11-17): tighter than
# the generic 10x deterministic-time multiplier (`_WALL_CLOCK_SAFETY_MULTIPLIER`), so this one
# pass can't itself run away, independent of how long the mandatory legacy solve before it took.
# The pass always runs -- an earlier design skipped it once legacy alone had used too much of a
# shared ceiling, which meant legacy's own ordinary wall-clock variance could silently skip the
# cost-aware pass entirely on the real roster (measured: legacy took ~304s there, just under the
# 300s ceiling then in use, leaving nothing for the pass that was supposed to always run).
_COST_AWARE_PASS_WALL_CLOCK_CAP_SECONDS = 180.0


def _scaled(value: float) -> int:
    return round(value * _OBJECTIVE_SCALE)


def _fairness_weight(settings: Settings, k: int, boost: float) -> int:
    """The k-th lesson this week is worth `fairness_decay_per_lesson^(k-1)` of a student's own
    first (SPEC §6.2), boosted by `boost` (their cross-week fairness state, already clamped to
    [0, fairness_boost_max] by the caller), scaled to a CP-SAT integer. Uses
    `standard_minutes` as the base unit: stage 1 only ever schedules STANDARD candidates, so
    every candidate's own value is the same constant."""
    decayed = settings.fairness_decay_per_lesson ** (k - 1)
    return _scaled(settings.standard_minutes * decayed * (1 + boost))


def cost_aware_score_from_lessons(
    lessons: tuple[Lesson, ...], settings: Settings, travel_minutes: TravelMinutes,
    fairness_boost_by_student: dict[str, float] | None = None,
) -> int:
    """The cost-aware net-value score (SPEC §6.2) for an already-finalized `Lesson` tuple --
    each lesson's own duration (end - start) is its value, so this works for a STANDARD-only
    stage-1 schedule just as well as a full, possibly-DOUBLE-upgraded one. Used for: the
    legacy-schedule hard floor cost_aware's single stage-1 pass warm-starts from (`solve()`),
    and any script scoring an arbitrary schedule under a given profile (e.g. a search-quality
    check comparing two objective modes' results against the same formula). Not underscored,
    unlike this module's other internals: scripts/ tools are meant to import this directly.

    Must match `_build_stage1_model`'s in-model `tier_fairness` expression exactly, term for
    term (2026-11-18 bugfix): when this score becomes `cost_floor_value`, it's wired into a hard
    `tier_fairness >= cost_floor_value` constraint that the warm-start hint itself must satisfy.
    An earlier version approximated chain-leg overage as 0 here (the lowest-weighted cost term,
    saving a second full leg-time recomputation outside the model) -- but that makes the floor
    systematically *higher* than what the in-model expression can ever assign to that same
    schedule whenever it has any chained leg over `transfer_target_minutes`, which the real
    roster's legacy schedule always does: the floor became unreachable, CP-SAT's warm-started
    search could never even validate the hint as FEASIBLE, and the pass silently fell back to
    the floor's own (lower-valued) schedule every time. Confirmed on the real file: the same
    21-lesson schedule scored 86795 in-model vs. 92825 by this function pre-fix."""
    boost_by_student = fairness_boost_by_student or {}
    by_day: dict[int, list[Lesson]] = defaultdict(list)
    real_lessons = [lesson for lesson in lessons if lesson.lesson_type != LessonType.TEST]
    for lesson in real_lessons:
        by_day[lesson.day].append(lesson)
    for day_lessons in by_day.values():
        day_lessons.sort(key=lambda lesson: lesson.start)

    solo_minutes = 0.0
    idle_minutes = 0.0
    chain_overage_minutes = 0.0
    span_minutes = 0
    for day_lessons in by_day.values():
        span_minutes += day_lessons[-1].end - day_lessons[0].start
        for previous, current in zip(day_lessons, day_lessons[1:], strict=False):
            if current.chained:
                leg = drive_minutes(current.pickup, previous.drop, travel_minutes, settings)
                if leg is not None:
                    chain_overage_minutes += max(0, leg - settings.transfer_target_minutes)
                continue
            drive = drive_minutes(previous.drop, current.pickup, travel_minutes, settings)
            if drive is None:
                continue
            solo_minutes += drive
            idle_minutes += max(0, current.start - previous.end - drive)

    rank_seen: dict[str, int] = defaultdict(int)
    value = 0
    for lesson in sorted(real_lessons, key=lambda lesson: (lesson.student_id, lesson.day)):
        rank_seen[lesson.student_id] += 1
        boost = min(boost_by_student.get(lesson.student_id, 0.0), settings.fairness_boost_max)
        decayed = settings.fairness_decay_per_lesson ** (rank_seen[lesson.student_id] - 1)
        value += _scaled((lesson.end - lesson.start) * decayed * (1 + boost))

    cost = (
        _scaled(settings.solo_drive_cost_per_minute) * solo_minutes
        + _scaled(settings.idle_cost_per_minute) * idle_minutes
        + _scaled(_CHAIN_OVERAGE_COST_PER_MINUTE) * chain_overage_minutes
        + _scaled(settings.day_end_cost_per_minute) * span_minutes
    )
    return round(value - cost)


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
    `(DOUBLE,)` for this student (80-minute candidates built directly, never upgraded -- stage 2
    no longer has any upgrade logic at all, 2026-11-26), `STANDARD_ONLY` means a caller asking
    for both types never gets DOUBLE for this student at all, and `TRANSITIONING` means both
    types are built (the day-ordering restriction is a stage-1 model constraint, not a
    candidate-generation one)."""
    if student.lesson_type_mode == LessonTypeMode.STANDARD_ONLY:
        return (LessonType.STANDARD,)
    if student.lesson_type_mode == LessonTypeMode.DOUBLE_ONLY:
        return (LessonType.DOUBLE,)
    # TRANSITIONING ("מעבר לכפול", SPEC §6.3, added 2026-11-26): both types are built as real
    # candidates -- `_build_stage1_model`'s own TRANSITIONING block is what actually restricts
    # DOUBLE to a day after this student's own STANDARD day (their chronologically first
    # scheduled day), not this function.
    return (LessonType.STANDARD, LessonType.DOUBLE)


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


def internal_test_pickup_place(student: Student, day: int) -> Place | None:
    """SPEC §6.7 (added 2026-11-27): the pickup place (DOUBLE's own table) for an internal
    test. H1 is exempt for the *time* (the other instructor's own fixed schedule decides that,
    not this student's submitted hours) -- but the *place* still comes from what this student
    actually offered: preferring a place they offered on the test's own day, falling back to
    any day's if they offered none that day, home over school over mall either way."""
    for places in (
        {o.place for o in student.options if o.day == day},
        {o.place for o in student.options},
    ):
        for preferred in (Place.HOME, Place.SCHOOL, Place.MALL):
            if preferred in places:
                return preferred
    return None


def internal_test_pickup_drop_locations(
    internal_tests: tuple["InternalTest", ...],
    parsed: ParseResult,
    location_for: LocationFor,
) -> list[tuple[Location, Location]]:
    """SPEC §6.7/§8 (split out 2026-11-28, instructor report): every offered option's own
    (pickup, drop) pair, resolved and verified -- the location half of
    `build_internal_test_candidates`, with no travel-time dependency, so a caller building the
    travel matrix can use this to guarantee these exact locations (which H1 being exempt here
    means may never otherwise appear in any of this student's *regular* candidates -- the
    offered day/time comes from the other instructor's own schedule, not this student's
    submitted windows) are actually requested and cached before the real candidates are built.
    Found as a real bug: the meeting point's own matrix-coverage sentinel (main.py) covered the
    meeting point itself, but not a specific student's home/school/mall if no regular candidate
    of theirs happened to need it that day -- `drive_minutes` then saw a missing pair and
    `build_internal_test_candidates` read that, indistinguishably from a genuinely long drive,
    as "infeasible"."""
    if not internal_tests:
        return []
    students_by_id = {s.id: s for s in parsed.students}
    pairs: list[tuple[Location, Location]] = []
    for test in internal_tests:
        student = students_by_id.get(test.student_id)
        if student is None:
            continue
        for option in test.options:
            pickup_place = internal_test_pickup_place(student, option.day)
            if pickup_place is None:
                continue
            drop_place = drop_place_for(LessonType.INTERNAL_TEST, pickup_place)
            pickup_location = location_for(student, pickup_place)
            drop_location = (
                location_for(student, drop_place) if drop_place is not None else None
            )
            if pickup_location is None or drop_location is None:
                continue
            if not pickup_location.verified or not drop_location.verified:
                continue
            pairs.append((pickup_location, drop_location))
    return pairs


def _internal_test_option_place_and_bounds(
    option: InternalTestOption,
    student: Student,
    settings: Settings,
    location_for: LocationFor,
    meeting_point: Location | None,
    travel_minutes: TravelMinutes,
) -> tuple[Location, Location, int, int] | None:
    """One offered option's own pickup/drop locations and session [earliest_start,
    latest_start] window (SPEC §6.7) -- the per-option core shared by
    `build_internal_test_candidates` (building real candidates) and
    `internal_test_option_for_lesson` (added 2026-11-29: recovering, after the fact, which
    offered option a *solved* lesson actually came from). `None` for any reason that option
    simply isn't feasible (no legal pickup place that day, an unresolved/unverified location,
    no travel data, or the two drive legs not fitting in the 75-minute teaching portion) --
    counted as this option failing, not a crash."""
    if meeting_point is None:
        return None
    pickup_place = internal_test_pickup_place(student, option.day)
    if pickup_place is None:
        return None
    drop_place = drop_place_for(LessonType.INTERNAL_TEST, pickup_place)
    pickup_location = location_for(student, pickup_place)
    drop_location = location_for(student, drop_place) if drop_place is not None else None
    if pickup_location is None or drop_location is None:
        return None
    if not pickup_location.verified or not drop_location.verified:
        return None
    lesson_minutes = settings.internal_test_lesson_minutes
    pre_minimum = drive_minutes(pickup_location, meeting_point, travel_minutes, settings)
    post_minimum = drive_minutes(meeting_point, drop_location, travel_minutes, settings)
    if pre_minimum is None or post_minimum is None:
        return None
    if pre_minimum + post_minimum > lesson_minutes:
        return None  # not enough time budget for both legs around the test
    earliest_start = _grid_earliest(
        option.test_start - (lesson_minutes - post_minimum), settings.time_step_minutes,
    )
    latest_start = option.test_start - pre_minimum
    if earliest_start > latest_start:
        return None
    return pickup_location, drop_location, earliest_start, latest_start


def build_internal_test_candidates(
    internal_tests: tuple["InternalTest", ...],
    parsed: ParseResult,
    settings: Settings,
    location_for: LocationFor,
    meeting_point: Location | None,
    travel_minutes: TravelMinutes,
) -> list[Candidate]:
    """SPEC §6.7 (added 2026-11-27): one candidate per offered (day, test_start) option, for
    the student's own ID (a real session, unlike the external driving test's sentinel node).
    The session is 100 minutes total: a 75-minute teaching portion split around a fixed
    25-minute test at `meeting_point`, with at least `drive(pickup, meeting_point)` minutes
    before it and `drive(meeting_point, drop)` after -- so the *session's* own start has a
    flexible range even though the test's own start is fixed by the option. The caller is
    responsible for making sure `travel_minutes` actually covers every (pickup/drop,
    meeting_point) pair these options need (`internal_test_pickup_drop_locations`, used by
    main.py's own matrix-coverage step) -- a missing pair here and an infeasible drive look
    identical, by design (`drive_minutes` returns `None` either way), which is exactly the bug
    this split was found fixing: never silently treat a missing pair as "too far"."""
    if not internal_tests or meeting_point is None:
        return []
    students_by_id = {s.id: s for s in parsed.students}
    candidates: list[Candidate] = []
    for test in internal_tests:
        student = students_by_id.get(test.student_id)
        if student is None:
            continue
        for option in test.options:
            bounds = _internal_test_option_place_and_bounds(
                option, student, settings, location_for, meeting_point, travel_minutes,
            )
            if bounds is None:
                continue
            pickup_location, drop_location, earliest_start, latest_start = bounds
            candidates.append(Candidate(
                student_id=student.id, lesson_type=LessonType.INTERNAL_TEST,
                day=option.day, pickup=pickup_location, drop=drop_location,
                duration=settings.internal_test_total_minutes,
                earliest_start=earliest_start, latest_start=latest_start,
            ))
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


def _best_candidate_net_value(
    student_id: str, stage1_nodes: list["_Node"], lessons: list[Lesson], settings: Settings,
    travel_minutes: TravelMinutes, fairness_boost_by_student: dict[str, float] | None,
) -> float:
    """The highest net value (SPEC §6.2's formula: value minus solo-drive/idle/day-span cost)
    among this zero-lesson student's own STANDARD candidates, each costed as if appended right
    after the last already-scheduled lesson on its day (SPEC §7's NOT_WORTH_THE_COST vs
    NO_FREE_SLOT split, 2026-11-17) -- the best realistic case for that student, not a full
    re-optimisation of the day. `value` is the candidate's own duration, uninflated by fairness
    decay/boost: as this student's first lesson (k=1), decay never applies, and the boost term
    only ever scales value up, so omitting it is the conservative (harder-to-call-positive)
    direction."""
    by_day: dict[int, list[Lesson]] = defaultdict(list)
    for lesson in lessons:
        by_day[lesson.day].append(lesson)
    for day_lessons in by_day.values():
        day_lessons.sort(key=lambda lesson: lesson.start)

    best_net = float("-inf")
    for node in stage1_nodes:
        if node.candidate.student_id != student_id:
            continue
        candidate = node.candidate
        day_lessons = by_day.get(candidate.day, [])
        value = candidate.duration
        if not day_lessons:
            solo, idle, span_added = 0.0, 0.0, float(candidate.duration)
        else:
            last = day_lessons[-1]
            drive = drive_minutes(last.drop, candidate.pickup, travel_minutes, settings)
            solo = drive or 0.0
            idle = 0.0  # best case: appended immediately after the required drive
            span_added = candidate.duration + solo
        cost = (
            settings.solo_drive_cost_per_minute * solo
            + settings.idle_cost_per_minute * idle
            + settings.day_end_cost_per_minute * span_added
        )
        best_net = max(best_net, value - cost)
    return best_net


# Mirrors frontend/src/screens/RequestsScreen.tsx's own labels exactly (same duplication
# pattern as export.py's _REASON_LABELS) -- used only in the `detail` text below, not shown
# anywhere else in this module.
_LESSON_TYPE_MODE_LABELS = {
    LessonTypeMode.STANDARD_ONLY: "רק שיעור וחצי",
    LessonTypeMode.TRANSITIONING: "מעבר לכפול",
    LessonTypeMode.DOUBLE_ONLY: "רק שיעור כפול",
}


def _options_summary(options: "list[Option] | tuple[Option, ...]") -> str:
    """Plain-Hebrew day+time list of a student's own merged availability (SPEC §7, added
    2026-12-11, instructor report) -- purely descriptive formatting of data `Option`/
    `merge_windows` already computed, no new scheduling logic. Used as the `detail` for
    `OUTSIDE_WORKING_HOURS`/`WINDOW_TOO_SHORT` so the instructor sees exactly what the student
    offered instead of just the generic reason label."""
    return ", ".join(
        f"{DAY_NAMES[o.day]} {format_time(o.start)}-{format_time(o.end)}"
        for o in sorted(options, key=lambda o: (o.day, o.start))
    )


def _candidates_window_summary(candidates: list["Candidate"]) -> str:
    """Same display as `_options_summary`, but from the real `Candidate`s that made it past
    legality/duration/location checks and still failed only on working hours -- their own
    `earliest_start`/`latest_start` + `duration` is the achievable window, grid-rounded, not the
    raw submitted one. Deduplicated, since the same window can produce one candidate per lesson
    type tried."""
    seen: dict[tuple[int, int, int], None] = {}
    for c in candidates:
        seen.setdefault((c.day, c.earliest_start, c.latest_start + c.duration), None)
    return ", ".join(
        f"{DAY_NAMES[day]} {format_time(start)}-{format_time(end)}"
        for day, start, end in sorted(seen)
    )


def _blocked_by_unknown_drive_time(
    student_id: str, stage1_nodes: list["_Node"], lessons: list[Lesson], settings: Settings,
    travel_minutes: TravelMinutes | None,
) -> bool:
    """SPEC §7 (added 2026-12-11, instructor report): true only if *every* one of this
    student's own candidates is blocked by a missing travel-time pair (`drive_minutes`
    returning `None` for the drive from that day's actual last scheduled lesson), and *none* of
    them could instead stand alone on a day with nothing scheduled yet (which needs no drive
    time at all, so can never be drive-time-blocked). Reuses the exact same per-day/last-lesson
    pattern as `_best_candidate_net_value` above -- no new rule, just asking the existing data
    a different question: NO_FREE_SLOT ("lost to a higher-value option") and DRIVE_TIME_UNKNOWN
    ("blocked by missing data") are read identically by the solver itself; this is what tells
    the instructor apart which one actually happened."""
    if travel_minutes is None:
        return False
    by_day: dict[int, list[Lesson]] = defaultdict(list)
    for lesson in lessons:
        by_day[lesson.day].append(lesson)
    for day_lessons in by_day.values():
        day_lessons.sort(key=lambda lesson: lesson.start)

    any_candidate = False
    any_clear_option = False
    any_blocked_option = False
    for node in stage1_nodes:
        if node.candidate.student_id != student_id:
            continue
        any_candidate = True
        candidate = node.candidate
        day_lessons = by_day.get(candidate.day, [])
        if not day_lessons:
            any_clear_option = True
            continue
        last = day_lessons[-1]
        drive = drive_minutes(last.drop, candidate.pickup, travel_minutes, settings)
        if drive is None:
            any_blocked_option = True
        else:
            any_clear_option = True
    return any_candidate and any_blocked_option and not any_clear_option


def _day_closure_note(day: int, settings: Settings) -> str | None:
    """SPEC §7 (added 2026-12-13, instructor report): why `day` has no usable working hours at
    all this week, for `DAY_BLOCKED_OR_OFF`'s detail -- `None` if the day is open at all (even
    narrowly; that's the ordinary OUTSIDE_WORKING_HOURS case, not this one). Two distinct
    causes, since the fix differs: the day simply isn't worked this week at all (Saturday
    always, or Friday when not enabled) vs. a worked day whose entire span the instructor
    blocked out for this run (§5.1's blocked ranges) -- told apart by probing every grid point
    in the day's own span, same probe style as `_allowed_domain`. A third cause (added
    2026-12-16, instructor report): the instructor explicitly cancelled this otherwise-worked
    day for this week (`settings.cancelled_days`) -- structurally identical to the first cause
    (the day is simply absent from `working_hours`), checked first only so its own, more
    specific Hebrew phrase wins over the generic "not worked by default" one."""
    if day in settings.cancelled_days:
        return "היום בוטל"
    hours = settings.hours_for(day)
    if hours is None:
        return "שאינו יום עבודה השבוע"
    step = settings.time_step_minutes
    if all(
        any(b.start < v + step and v < b.end for b in hours.blocked)
        for v in range(hours.earliest_start, hours.latest_end, step)
    ):
        return "שחסום השבוע"
    return None


def _unscheduled_reason_for_student(
    student: Student,
    settings: Settings,
    location_for: LocationFor,
    has_model_candidate: bool,
    stage1_nodes: list["_Node"] | None = None,
    lessons: list[Lesson] | None = None,
    travel_minutes: TravelMinutes | None = None,
    fairness_boost_by_student: dict[str, float] | None = None,
) -> tuple[str, str]:
    """The most specific SPEC §7 (reason, detail) for a student with zero scheduled lessons,
    checked in the documented order, across both lesson types (the solver picks the type now,
    so a student is only truly stuck if *neither* type could ever work). `detail` is a plain-
    Hebrew elaboration built from data already computed for candidate generation (offered
    windows, lesson-type mode) -- never a new scheduling decision (added 2026-12-11, instructor
    report; previously only ever set for `PLACE_UNRESOLVED`)."""
    if has_model_candidate:
        blocked_by_drive_time = _blocked_by_unknown_drive_time(
            student.id, stage1_nodes or [], lessons or [], settings, travel_minutes,
        )
        congestion_detail = "החלון תפוס ע\"י שיעורים אחרים"
        if settings.objective_mode == "cost_aware":
            # SPEC §6.2, split 2026-11-17: NOT_WORTH_THE_COST only when even this student's own
            # best candidate's net value is non-positive -- a genuine value-vs-cost call. If the
            # best candidate's net value is positive but it still couldn't fit alongside the
            # others, that's capacity congestion, not a cost decision, so it gets legacy's own
            # NO_FREE_SLOT instead (plain Hebrew, no cost framing).
            net_value = _best_candidate_net_value(
                student.id, stage1_nodes or [], lessons or [], settings, travel_minutes,
                fairness_boost_by_student,
            )
            if net_value > 0:
                if blocked_by_drive_time:
                    return "DRIVE_TIME_UNKNOWN", ""
                return "NO_FREE_SLOT", congestion_detail
            return "NOT_WORTH_THE_COST", ""
        # A schedulable candidate existed; it lost to higher-value ones (real congestion) -- or,
        # SPEC §7/§9 (2026-12-11), every one of this student's candidates was blocked by a
        # travel-time pair the matrix call never resolved, which looks identical to the solver
        # itself but is a data gap, not a capacity decision.
        if blocked_by_drive_time:
            return "DRIVE_TIME_UNKNOWN", ""
        return "NO_FREE_SLOT", congestion_detail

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
        lesson_types_tried = _lesson_types_for_student(
            student, (LessonType.STANDARD, LessonType.DOUBLE),
        )
        type_label = (
            "שני סוגי השיעור" if len(lesson_types_tried) > 1
            else LESSON_TYPE_LABELS[lesson_types_tried[0].value]
        )
        mode_note = (
            f" (שלב: {_LESSON_TYPE_MODE_LABELS[student.lesson_type_mode]})"
            if student.lesson_type_mode != LessonTypeMode.STANDARD_ONLY else ""
        )
        return "WINDOW_TOO_SHORT", f"החלון קצר מדי ל{type_label}{mode_note}"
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
    # DAY_BLOCKED_OR_OFF (added 2026-12-13): a specialisation of the above, only when every one
    # of this student's own candidate days has no usable hours at all this week (not merely a
    # window narrower than the hours that are open) -- told apart since the fix is different.
    days = {c.day for c in real_candidates}
    closure_notes = {day: note for day in days if (note := _day_closure_note(day, settings))}
    if days and len(closure_notes) == len(days):
        if len(closure_notes) == 1:
            (day, note), = closure_notes.items()
            return "DAY_BLOCKED_OR_OFF", f"זמין רק ביום {DAY_NAMES[day]}, {note}"
        joined = " וגם ".join(
            f"יום {DAY_NAMES[day]} ({closure_notes[day]})" for day in sorted(closure_notes)
        )
        return "DAY_BLOCKED_OR_OFF", f"זמין רק ב{joined}"
    return "OUTSIDE_WORKING_HOURS", f"זמין רק ב{_candidates_window_summary(real_candidates)}"


@dataclass
class _Node:
    """One candidate as wired into the CP-SAT model."""

    candidate: Candidate
    scheduled: cp_model.IntVar  # a BoolVar, or its negation -- both usable as literals/in sums
    start: cp_model.IntVar
    locked: bool = False
    # 1 if this candidate's active incoming arc (if any) is chained, else 0. Set once the day's
    # arcs are built; None for a candidate whose day has no other candidates, where it's always 0.
    chained_incoming: cp_model.IntVar | None = None


def _allowed_domain(candidate: Candidate, settings: Settings) -> cp_model.Domain | None:
    """The candidate's own window intersected with the day's working hours (H1 + H6), restricted
    to the time_step_minutes grid. `None` if working hours can't accommodate it at all -- such a
    candidate is dropped from the model entirely (it can never be scheduled; it turns into
    OUTSIDE_WORKING_HOURS).

    H6 (redefined 2026-11-14) bounds both ends: the lesson must START at or after
    `hours.earliest_start` AND END at or before `hours.latest_end` -- so the latest allowed
    start is also capped by `hours.latest_end - candidate.duration`, not just by the candidate's
    own window. A separate `blocked` list still excludes any start whose full
    `[start, start+duration)` interval would overlap one of those gaps. A plain `[lo, hi]`
    interval isn't enough on its own: `candidate.earliest_start` is grid-aligned, but a working-
    hours boundary (instructor-entered, not grid-snapped) might not be, so intersecting with it
    can shift the allowed range off the grid. Each grid point is checked explicitly instead --
    cheap at this scale (at most a few hundred points per candidate)."""
    step = settings.time_step_minutes
    hours = settings.hours_for(candidate.day)
    if hours is None:
        return None
    lo = max(candidate.earliest_start, hours.earliest_start)
    hi = min(candidate.latest_start, hours.latest_end - candidate.duration)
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
    alone between them (H2's unchained case). `None` if no travel time is available. When
    `first`'s drop and `second`'s pickup are the exact same place (SPEC §6.1, added 2026-11-25
    -- typically two consecutive mall lessons, or a lesson next to a mall-anchored driving-test
    block), there's nothing to drive, but the minimum is floored at `handover_break_minutes`
    instead -- `rules.py`'s `_check_transfers` enforces the same floor."""
    drive = drive_minutes(first.drop, second.pickup, travel_minutes, settings)
    if drive is None:
        return None
    if first.drop.key == second.pickup.key:
        return max(drive + settings.pickup_buffer_minutes, settings.handover_break_minutes)
    return drive + settings.pickup_buffer_minutes


def _chain_leg(
    first: Candidate, second: Candidate, settings: Settings, travel_minutes: TravelMinutes,
) -> int | None:
    """The chain leg's minutes if `second` is chained onto `first` (H2's chained case): the
    drive from `second`'s pickup to `first`'s drop, which `second`'s own student makes."""
    return drive_minutes(second.pickup, first.drop, travel_minutes, settings)


def _test_sentinel_id(test: DrivingTest) -> str:
    """A student_id that can never collide with a real one (SPEC §6.x): one driving test's
    synthetic circuit node is shared by its 1-2 real students, so it must use an ID belonging
    to neither -- deterministic from the test's own day/start/students, not random, so the
    same input always builds the same model."""
    return f"__test__{test.day}_{test.test_start}_{'_'.join(test.student_ids)}"


def _test_lesson(test: DrivingTest, settings: Settings, mall: Location) -> Lesson:
    """A driving test's block, as a locked, mall-anchored `Lesson` (SPEC §6.x) -- fed into the
    same `locked_lessons` machinery H4 already uses, so it becomes one always-scheduled circuit
    node other lessons can chain into/out of (mall pickup/drop, 0 drive when they match) without
    any new solver machinery. `LessonType.TEST` keeps it out of stage 2's upgrades and H3/
    fairness (see `_build_stage1_model`), and `chain_ok` is forced off on both sides in the arc-
    building loop below, so "connects at 0 drive" only ever happens via the unchained gap, never
    by actually chaining a student into the test."""
    return Lesson(
        student_id=_test_sentinel_id(test), day=test.day, start=test.block_start(settings),
        end=test.block_end(settings), lesson_type=LessonType.TEST, pickup=mall, drop=mall,
        chained=False, locked=True, test_session_count=len(test.student_ids),
    )


def _parsed_without_test_followups(
    parsed: ParseResult, driving_tests: tuple[DrivingTest, ...],
) -> ParseResult:
    """SPEC §6.x: a test student gets no regular lesson on the test day itself or any later day
    that week (earlier days are unaffected) -- enforced here, before stage 1 ever builds a
    candidate, by dropping those windows outright, rather than as a solver constraint."""
    if not driving_tests:
        return parsed
    earliest_test_day: dict[str, int] = {}
    for test in driving_tests:
        for student_id in test.student_ids:
            earliest_test_day[student_id] = min(
                earliest_test_day.get(student_id, test.day), test.day,
            )
    if not earliest_test_day:
        return parsed
    students = [
        student if student.id not in earliest_test_day else dataclass_replace(
            student,
            windows=tuple(
                w for w in student.windows if w.day < earliest_test_day[student.id]
            ),
        )
        for student in parsed.students
    ]
    return dataclass_replace(parsed, students=students)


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


def _build_stage1_model(
    candidates: list[Candidate],
    settings: Settings,
    travel_minutes: TravelMinutes,
    locked_lessons: tuple[Lesson, ...],
    greedy_lessons: tuple[Lesson, ...] = (),
    fairness_boost_by_student: dict[str, float] | None = None,
    cost_floor_value: int | None = None,
    must_schedule_student_ids: frozenset[str] = frozenset(),
    test_session_counts: dict[str, int] | None = None,
    max_sessions_by_student: dict[str, int] | None = None,
    transitioning_student_ids: frozenset[str] = frozenset(),
    must_schedule_hard_ids: frozenset[str] = frozenset(),
) -> tuple[
    cp_model.CpModel, list[_Node], cp_model.LinearExpr, cp_model.LinearExpr,
    cp_model.LinearExpr, cp_model.LinearExpr, cp_model.LinearExpr, cp_model.LinearExpr,
    cp_model.LinearExpr, cp_model.LinearExpr, cp_model.LinearExpr, cp_model.LinearExpr,
    dict[tuple[int, int], object], int, list[tuple[int, Candidate, int]],
    dict[tuple[int, int], bool], dict[str, int], int, int,
]:
    """Stage 1's model: per-day circuit (H2, H4, H6; H5 via candidate generation), H3 (at most
    one lesson a day, no other cap -- SPEC §6.3), H7 (daily session cap, added 2026-11-25: hard
    max/exception-day limits plus a soft tier_sessions minimising sessions beyond the daily
    ideal), H8 (max sessions per student per week, added 2026-11-26: a hard `n_s <=
    max_sessions_by_student.get(sid, 1)` per student, folded into the same per-student loop that
    builds the fairness staircase), and the combined fairness tier plus alone-driving/chain-
    overage/idle/tie-break, and rule A (soft tier_A, added 2026-11-28: minimise days beyond
    max_days_with_long_break that contain any gap over long_break_minutes, ranked right after
    fairness and above tier_sessions)
    expressions, plus the end-of-day mall-avoidance soft rule (SPEC §6.x, added 2026-12-04:
    minimise `tier_mall_end`, a day-in-`mall_end_avoid_days`'s own end_arc landing on a "bad"
    drop -- the mall itself, or a home within `mall_end_near_minutes` of it -- ranked at the
    bottom) and the early-start mall-pickup soft rule (SPEC §6.x, added 2026-12-06: minimise
    `tier_early_mall`, a day's own start_arc landing on an early (before
    `early_start_mall_pickup_before`), non-mall pickup -- ranked at the bottom alongside
    `tier_mall_end`). Returns `(model, nodes, tier_must_schedule, tier_fairness, tier_A,
    tier_sessions, tier2, tier3, tier4, tier_tiebreak, tier_mall_end, tier_early_mall,
    pair_chain, greedy_floor_value, greedy_winning, greedy_chain_resolved, max_days_by_student,
    max_k, num_students)` -- `pair_chain` records,
    for every (i, j) pair an adjacency arc was built for, whether being adjacent means chained
    (`True`/`False` if only one mode was structurally
    possible, else the `chained`/`both` BoolVar to read after solving) -- stage 2 keeps this
    fixed rather than re-deciding it. If `greedy_lessons` is given (non-empty), the model also
    gets a hard constraint that `tier_fairness` can never fall below its own score
    (`greedy_floor_value`), plus a hint from it to help CP-SAT find at least that good a point
    quickly; an empty `greedy_lessons` (the default) builds the model with no greedy involvement
    at all -- SPEC §6.2's fragility fix runs this twice, once each way, and keeps the better
    result (see `_solve_stage1`), since the greedy hint was measured to pull CP-SAT's own
    time-limited search toward a worse point on some inputs even as it rescues others.

    `tier_must_schedule` ("חובה לשבץ", SPEC §6.2, added 2026-11-18, made cheap 2026-12-06): the
    sum, over `must_schedule_student_ids`, of each such student's own first-lesson staircase
    boolean (`y[s,1]` from the fairness/cost-aware staircase below -- reused directly, not a
    separate variable, since it already means exactly "this student has >=1 lesson this week"
    at any optimum). This is now the *fallback* path only (option b, SPEC §6.2): the caller
    uses it, with its own small capped budget, only for students `must_schedule_hard_ids`
    couldn't cover because hard-constraining the whole must-schedule set together turned out
    infeasible. A student with no candidate at all just stays unscheduled with the ordinary §7
    reason either way -- never makes the whole solve infeasible.

    `must_schedule_hard_ids` (added 2026-12-06, instructor report: marking more students
    "חובה לשבץ" was degrading the whole week, because the old soft tier ran as its own extra
    `Solve()` call sharing the same budget pool as `tier_fairness`, and a worse fairness result
    under a shrunk budget cascaded through every downstream tier): each such student's
    `first_lesson_y[sid] == 1` is added as a genuine hard constraint at model-build time instead
    -- no separate tier, no extra `Solve()` call, so it costs nothing beyond what satisfying it
    actually requires. The caller (`_solve_stage1`) only puts a student in this set after
    confirming they have at least one candidate node at all (so the constraint is never added
    against a nonexistent variable) and after a quick feasibility probe on the combined hard
    constraints passes; if that probe finds them jointly infeasible, the caller rebuilds the
    model with this set empty and falls back to the soft `must_schedule_student_ids` tier above
    instead, for every must-schedule student -- the solve itself must never fail because of
    this feature."""
    test_session_counts = test_session_counts or {}
    max_sessions_by_student = max_sessions_by_student or {}
    model = cp_model.CpModel()
    nodes: list[_Node] = []
    by_day: dict[int, list[int]] = defaultdict(list)
    locked_by_key = {
        (lk.student_id, lk.day): lk for lk in locked_lessons
    }

    # A regular candidate sharing a (student, day) with a lock is dropped -- the locked
    # candidate below stands in for that slot instead, so the two never both get a node (which
    # would let H3's "<=1/day" cap make the model infeasible against a lock it doesn't know
    # about).
    unlocked_candidates = [
        c for c in candidates if (c.student_id, c.day) not in locked_by_key
    ]
    all_candidates = unlocked_candidates + [_locked_candidate(lk) for lk in locked_lessons]
    for candidate in all_candidates:
        is_locked = (candidate.student_id, candidate.day) in locked_by_key
        domain = (
            cp_model.Domain.FromValues([candidate.earliest_start]) if is_locked
            else _allowed_domain(candidate, settings)
        )
        if domain is None:
            continue
        idx = len(nodes)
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
    day_span_terms = []  # cost_aware only: each used day's own span (last end - first start)
    chained_in_sum: dict[int, list] = defaultdict(list)
    pair_chain: dict[tuple[int, int], object] = {}
    max_idle = 24 * 60  # a day's worth of minutes -- idle can never exceed that
    cost_aware = settings.objective_mode == "cost_aware"
    long_break_day_vars = []  # rule A: one bool per day, OR of that day's own long-break arcs

    # End-of-day traffic preference (SPEC §6.x, added 2026-12-04): resolve the mall's own
    # Location by scanning candidates (this function isn't given `location_for` -- only
    # `candidates`/`travel_minutes` -- so there's no other way to find it) rather than a fresh
    # lookup; `None` if no candidate ever touches the mall (e.g. a tiny fixture), in which case
    # the rule is simply a no-op everywhere below.
    mall_location: Location | None = None
    for _candidate in candidates:
        if _candidate.pickup.place == Place.MALL:
            mall_location = _candidate.pickup
            break
        if _candidate.drop.place == Place.MALL:
            mall_location = _candidate.drop
            break
    _bad_mall_end_cache: dict[str, bool] = {}

    def _bad_mall_end(drop: Location) -> bool:
        """True if ending a day at `drop` is the thing this soft rule avoids: the mall itself,
        or a home within `mall_end_near_minutes` of it."""
        if drop.place == Place.MALL:
            return True
        if mall_location is None:
            return False
        cached = _bad_mall_end_cache.get(drop.key)
        if cached is not None:
            return cached
        minutes = travel_minutes(mall_location, drop)
        result = minutes is not None and minutes <= settings.mall_end_near_minutes
        _bad_mall_end_cache[drop.key] = result
        return result

    mall_end_terms = []  # end_arc booleans landing on a "bad" (mall/near-mall) drop, avoid days
    early_mall_terms = []  # start_arc booleans for an early first lesson not picked up at the
                           # mall (SPEC §6.x, added 2026-12-06)

    for day, indices in by_day.items():
        n = len(indices)
        start_node, end_node = n, n + 1
        arcs = []
        # H9 (added 2026-11-28): at most 2 consecutive sessions without a real break -- i.e.
        # at most one "tight" arc (actual gap under handover_break_minutes) touching any one
        # node, on either side. tight_into[j]/tight_outof[j] collect every candidate arc's own
        # "is this specific arc, if used, tight" boolean; summed per node below, after the
        # pairwise loop, into `sum(tight_into[j]) + sum(tight_outof[j]) <= 1`.
        tight_into: dict[int, list] = defaultdict(list)
        tight_outof: dict[int, list] = defaultdict(list)
        long_break_terms: list = []  # rule A: this day's own long-break arc booleans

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

        # Cost-aware day span (SPEC §6.2): the day's own first start and last end, read off the
        # same start_arc/end_arc booleans AddCircuit already needs for sequencing -- 0 for both
        # (so span is 0) when the day is empty. Charged as a *span*, not absolute clock time, so
        # a lesson's own availability-driven lateness never counts against it by itself -- only
        # how much the schedule stretches that day does.
        day_start_var = day_end_var = None
        if cost_aware:
            day_start_var = model.NewIntVar(0, 24 * 60, f"day_start_{day}")
            day_end_var = model.NewIntVar(0, 24 * 60, f"day_end_{day}")
            model.Add(day_start_var == 0).OnlyEnforceIf(empty_arc)
            model.Add(day_end_var == 0).OnlyEnforceIf(empty_arc)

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
            if day in settings.mall_end_avoid_days and _bad_mall_end(
                nodes[global_i].candidate.drop,
            ):
                mall_end_terms.append(end_arc)
            # Early-start mall-pickup preference (SPEC §6.x, added 2026-12-06): this node's own
            # actual start is a decision variable (not a fixed candidate field), so "early" is
            # reified against it directly, then AND-ed with start_arc (this node IS the day's
            # first) via the standard two-boolean linearization -- skipped entirely for a
            # candidate whose own window can never start before the threshold, to avoid
            # building dead variables for the common case.
            if (
                nodes[global_i].candidate.pickup.place != Place.MALL
                and nodes[global_i].candidate.earliest_start
                < settings.early_start_mall_pickup_before
            ):
                is_early = model.NewBoolVar(f"is_early_d{day}_{local_i}")
                model.Add(
                    nodes[global_i].start < settings.early_start_mall_pickup_before,
                ).OnlyEnforceIf(is_early)
                model.Add(
                    nodes[global_i].start >= settings.early_start_mall_pickup_before,
                ).OnlyEnforceIf(is_early.Not())
                early_penalty = model.NewBoolVar(f"early_mall_d{day}_{local_i}")
                model.Add(early_penalty <= start_arc)
                model.Add(early_penalty <= is_early)
                model.Add(early_penalty >= start_arc + is_early - 1)
                early_mall_terms.append(early_penalty)
            if cost_aware:
                model.Add(day_start_var == nodes[global_i].start).OnlyEnforceIf(start_arc)
                model.Add(
                    day_end_var == nodes[global_i].start + nodes[global_i].candidate.duration,
                ).OnlyEnforceIf(end_arc)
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
                # SPEC §6.1 (added 2026-11-25): a same-place handover's gap floor
                # (handover_break_minutes) is not driving time -- excluded from tier2's "total
                # minutes driving alone" below, unlike a genuine (even zero-distance) solo drive.
                handover = ci.drop.key == cj.pickup.key
                if (
                    handover
                    or ci.lesson_type in (LessonType.TEST, LessonType.INTERNAL_TEST)
                    or cj.lesson_type in (LessonType.TEST, LessonType.INTERNAL_TEST)
                ):
                    # SPEC §6.x / §6.7: a driving test is never chained on either side -- chaining
                    # means the previous student rides along until dropped, which would put an
                    # unrelated student in the car during the test student(s)' pre-test lessons
                    # and the test itself. An internal test (SPEC §6.7, added 2026-11-27) is the
                    # same, for the same underlying reason: our min_pre/min_post drive-time
                    # bounds around the meeting point assume a plain solo drive on each side, not
                    # a chained leg carrying a different student -- so it's never chained either,
                    # even though (unlike the external test) it's a real session the solver could
                    # otherwise have chained like any other. A lesson ending (or the next one
                    # starting) at the mall still connects with 0 drive -- just via the unchained
                    # gap, which is already 0 when the locations match, not via chaining.
                    #
                    # Same-place handover (fixed bug, 2026-11-30): `_chain_leg` drives from
                    # `cj.pickup` to `ci.drop`, which is 0 when they're the same place, so
                    # `chain_ok` used to pass for free -- letting the solver "chain" with 0 gap
                    # exactly where a real handover needs `handover_break_minutes` to actually
                    # swap the students. Forcing `chain_ok = False` here routes the pair through
                    # the unchained branch below instead, where `_unchained_gap` already floors
                    # it at `handover_break_minutes` (see that function's own docstring).
                    chain_ok = False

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
                    # H9: chained means gap 0, always under the break threshold.
                    tight_outof[local_i].append(adjacent)
                    tight_into[local_j].append(adjacent)
                elif gap is not None and not chain_ok:
                    # Only the unchained gap works: being adjacent means driving alone.
                    model.Add(
                        node_j.start >= node_i.start + node_i.candidate.duration + gap,
                    ).OnlyEnforceIf(adjacent)
                    drive_component = 0 if handover else gap - settings.pickup_buffer_minutes
                    tier2_terms.append(drive_component * adjacent)
                    idle = model.NewIntVar(0, max_idle, f"idle_d{day}_{local_i}_{local_j}")
                    model.Add(
                        idle == node_j.start - node_i.start - node_i.candidate.duration - gap,
                    ).OnlyEnforceIf(adjacent)
                    model.Add(idle == 0).OnlyEnforceIf(adjacent.Not())
                    tier4_terms.append(idle)
                    pair_chain[(global_i, global_j)] = False
                    # H9: the minimum gap alone already clears the break floor (true for any
                    # real drive, or a handover's own exact handover_break_minutes) -- tight
                    # only if that minimum is itself under the threshold *and* the solver added
                    # no padding on top of it.
                    if gap < settings.handover_break_minutes:
                        tight = model.NewBoolVar(f"tight_d{day}_{local_i}_{local_j}")
                        slack = settings.handover_break_minutes - gap
                        model.Add(idle <= slack - 1).OnlyEnforceIf([adjacent, tight])
                        model.Add(idle >= slack).OnlyEnforceIf([adjacent, tight.Not()])
                        model.Add(tight == 0).OnlyEnforceIf(adjacent.Not())
                        tight_outof[local_i].append(tight)
                        tight_into[local_j].append(tight)
                    # Rule A (added 2026-11-28): this arc's actual gap is gap (fixed) + idle (the
                    # objective's own padding on top). If the fixed minimum alone already
                    # exceeds the threshold, the arc is long whenever used, full stop; otherwise
                    # it's long only if idle padding pushes the total past the threshold -- the
                    # same idle-vs-slack reification `tight` above uses, just the opposite side.
                    if gap > settings.long_break_minutes:
                        long_break_terms.append(adjacent)
                    else:
                        slack_a = settings.long_break_minutes - gap
                        is_long = model.NewBoolVar(f"longbreak_d{day}_{local_i}_{local_j}")
                        model.Add(idle <= slack_a).OnlyEnforceIf([adjacent, is_long.Not()])
                        model.Add(idle >= slack_a + 1).OnlyEnforceIf([adjacent, is_long])
                        model.Add(is_long == 0).OnlyEnforceIf(adjacent.Not())
                        long_break_terms.append(is_long)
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
                    drive_component = 0 if handover else gap - settings.pickup_buffer_minutes
                    tier2_terms.append(drive_component * unchained_adjacent)
                    idle = model.NewIntVar(0, max_idle, f"idle_d{day}_{local_i}_{local_j}")
                    model.Add(
                        idle == node_j.start - node_i.start - node_i.candidate.duration - gap,
                    ).OnlyEnforceIf(unchained_adjacent)
                    model.Add(idle == 0).OnlyEnforceIf(unchained_adjacent.Not())
                    tier4_terms.append(idle)
                    pair_chain[(global_i, global_j)] = chained
                    # H9: tight whenever chained (`both`), or unchained with the minimum gap
                    # itself under the threshold and no padding added on top (same reasoning
                    # as the gap-only branch above).
                    tight_outof[local_i].append(both)
                    tight_into[local_j].append(both)
                    if gap < settings.handover_break_minutes:
                        tight = model.NewBoolVar(f"tight_d{day}_{local_i}_{local_j}")
                        slack = settings.handover_break_minutes - gap
                        model.Add(idle <= slack - 1).OnlyEnforceIf(
                            [adjacent, both.Not(), tight],
                        )
                        model.Add(idle >= slack).OnlyEnforceIf(
                            [adjacent, both.Not(), tight.Not()],
                        )
                        model.Add(tight == 0).OnlyEnforceIf(adjacent.Not())
                        model.Add(tight == 0).OnlyEnforceIf(both)
                        tight_outof[local_i].append(tight)
                        tight_into[local_j].append(tight)
                    # Rule A: same reification as the gap-only branch above, but gated on
                    # unchained_adjacent (adjacent AND NOT chained) instead of adjacent alone --
                    # expressed via [adjacent, both.Not()] rather than negating unchained_adjacent
                    # itself (an IntVar, not a genuine BoolVar, so it has no .Not()).
                    if gap > settings.long_break_minutes:
                        long_break_terms.append(unchained_adjacent)
                    else:
                        slack_a = settings.long_break_minutes - gap
                        is_long = model.NewBoolVar(f"longbreak_d{day}_{local_i}_{local_j}")
                        model.Add(idle <= slack_a).OnlyEnforceIf(
                            [adjacent, both.Not(), is_long.Not()],
                        )
                        model.Add(idle >= slack_a + 1).OnlyEnforceIf(
                            [adjacent, both.Not(), is_long],
                        )
                        model.Add(is_long == 0).OnlyEnforceIf(adjacent.Not())
                        model.Add(is_long == 0).OnlyEnforceIf(both)
                        long_break_terms.append(is_long)
        # H9: a node can be the shared middle of at most one tight connection -- the arc into
        # it and the arc out of it can't *both* be tight, since AddCircuit guarantees each used
        # node has exactly one of each, so this sum is naturally 0 or 1 per side already.
        for local_j in range(n):
            terms = tight_into[local_j] + tight_outof[local_j]
            if terms:
                model.Add(sum(terms) <= 1)
        # Rule A: this day has a long break iff any of its own long-break arcs is actually used.
        day_has_long_break = model.NewBoolVar(f"long_break_day_{day}")
        if long_break_terms:
            model.AddMaxEquality(day_has_long_break, long_break_terms)
        else:
            model.Add(day_has_long_break == 0)
        long_break_day_vars.append(day_has_long_break)
        model.AddCircuit(arcs)
        if cost_aware:
            day_span = model.NewIntVar(0, 24 * 60, f"day_span_{day}")
            model.Add(day_span == day_end_var - day_start_var)
            day_span_terms.append(day_span)

    tier_mall_end = sum(mall_end_terms) if mall_end_terms else 0
    tier_early_mall = sum(early_mall_terms) if early_mall_terms else 0

    for idx, node in enumerate(nodes):
        terms = chained_in_sum.get(idx, [])
        if terms:
            chained_var = model.NewIntVar(0, 1, f"chained_in_{idx}")
            model.Add(chained_var == sum(terms))
            node.chained_incoming = chained_var

    # H3: at most one lesson a day. No other cap (SPEC §6.3: the solver decides the count).
    # A driving-test block (SPEC §6.x) is excluded from both: it's a fixed event under a
    # sentinel student_id, never a real student's own lesson, and never counts toward fairness.
    by_student_day: dict[tuple[str, int], list[int]] = defaultdict(list)
    by_student: dict[str, list[int]] = defaultdict(list)
    for idx, node in enumerate(nodes):
        if node.candidate.lesson_type == LessonType.TEST:
            continue
        by_student_day[(node.candidate.student_id, node.candidate.day)].append(idx)
        by_student[node.candidate.student_id].append(idx)
    for indices in by_student_day.values():
        model.Add(sum(nodes[i].scheduled for i in indices) <= 1)

    # Internal tests (SPEC §6.7, added 2026-11-27): one candidate per offered option, possibly
    # on different days -- at most one is ever chosen per student (it's really one decision,
    # "which offered time, if any"). `internal_test_placed[sid]` (0 or 1) feeds into
    # tier_must_schedule below, the same top-priority tier as "חובה לשבץ".
    internal_test_indices_by_student: dict[str, list[int]] = defaultdict(list)
    for idx, node in enumerate(nodes):
        if node.candidate.lesson_type == LessonType.INTERNAL_TEST:
            internal_test_indices_by_student[node.candidate.student_id].append(idx)
    internal_test_placed: dict[str, object] = {}
    for sid, indices in internal_test_indices_by_student.items():
        placed = sum(nodes[i].scheduled for i in indices)
        model.Add(placed <= 1)
        internal_test_placed[sid] = placed

    # TRANSITIONING ("מעבר לכפול", SPEC §6.3, added 2026-11-26): this student's chronologically
    # *first* scheduled day is STANDARD, every later scheduled day is DOUBLE (a single lesson is
    # always STANDARD). Tracked via a running "scheduled days so far" count per student, built
    # up day by day in order -- a day's STANDARD node may only be scheduled while that count is
    # still 0, and a day's DOUBLE node only once it's >= 1.
    for sid in transitioning_student_ids:
        days_for_student = sorted(day for (s, day) in by_student_day if s == sid)
        scheduled_so_far: object = 0  # LinearExpr; 0 (a plain int) until the first real day
        for position, day in enumerate(days_for_student):
            indices = by_student_day[(sid, day)]
            std_indices = [
                i for i in indices if nodes[i].candidate.lesson_type == LessonType.STANDARD
            ]
            dbl_indices = [
                i for i in indices if nodes[i].candidate.lesson_type == LessonType.DOUBLE
            ]
            std_today = sum(nodes[i].scheduled for i in std_indices) if std_indices else 0
            dbl_today = sum(nodes[i].scheduled for i in dbl_indices) if dbl_indices else 0
            if position == 0:
                # Nothing can have been scheduled before this student's own first candidate
                # day -- DOUBLE is never legal here, with no reification needed at all.
                if dbl_indices:
                    model.Add(dbl_today == 0)
            else:
                had_earlier_day = model.NewBoolVar(f"transitioning_had_earlier_{sid}_{day}")
                model.Add(scheduled_so_far >= 1).OnlyEnforceIf(had_earlier_day)
                model.Add(scheduled_so_far == 0).OnlyEnforceIf(had_earlier_day.Not())
                if dbl_indices:
                    model.Add(dbl_today <= had_earlier_day)
                if std_indices:
                    model.Add(std_today <= 1 - had_earlier_day)
            scheduled_so_far = scheduled_so_far + std_today + dbl_today

    # H7 Daily session cap (SPEC §6.1, added 2026-11-25): hard -- at most
    # max_sessions_per_day_exception (8) sessions on any day, and at most max_days_at_exception
    # (1) day in the week may reach that level; soft -- minimise sessions beyond
    # ideal_sessions_per_day (6) on any day (tier_sessions below, ranked right after fairness by
    # the caller). A driving-test node's own session count (1 or 2 real students) comes from
    # `test_session_counts`; every other node counts as exactly 1.
    excess_terms = []
    exception_day_vars = []
    max_possible_sessions = sum(
        test_session_counts.get(node.candidate.student_id, 1) for node in nodes
    ) or 1
    for day, indices in by_day.items():
        day_sessions = model.NewIntVar(0, max_possible_sessions, f"day_sessions_{day}")
        model.Add(day_sessions == sum(
            test_session_counts.get(nodes[i].candidate.student_id, 1) * nodes[i].scheduled
            for i in indices
        ))
        model.Add(day_sessions <= settings.max_sessions_per_day_exception)

        at_exception_level = model.NewBoolVar(f"at_exception_level_d{day}")
        model.Add(day_sessions > settings.max_sessions_per_day).OnlyEnforceIf(at_exception_level)
        model.Add(day_sessions <= settings.max_sessions_per_day).OnlyEnforceIf(
            at_exception_level.Not(),
        )
        exception_day_vars.append(at_exception_level)

        excess = model.NewIntVar(0, max_possible_sessions, f"session_excess_d{day}")
        model.AddMaxEquality(excess, [day_sessions - settings.ideal_sessions_per_day, 0])
        excess_terms.append(excess)
    if exception_day_vars:
        model.Add(sum(exception_day_vars) <= settings.max_days_at_exception)
    tier_sessions = sum(excess_terms) if excess_terms else 0

    # Rule A (SPEC §6.1, added 2026-11-28): minimise days-with-a-long-break beyond
    # max_days_with_long_break (1), ranked right after fairness/must-schedule, above
    # tier_sessions (see Settings.long_break_minutes docstring).
    tier_A = 0
    if long_break_day_vars:
        long_break_day_count = sum(long_break_day_vars)
        long_break_excess = model.NewIntVar(0, len(long_break_day_vars), "long_break_excess")
        model.AddMaxEquality(
            long_break_excess, [long_break_day_count - settings.max_days_with_long_break, 0],
        )
        tier_A = long_break_excess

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

    if cost_aware:
        # Cost-aware objective (SPEC §6.2): the same per-student staircase construction as the
        # legacy fairness tier below, but weighted by diminishing per-lesson value (plus each
        # student's cross-week fairness boost) instead of the huge priority-only weights --
        # this *is* the real objective now, not a separate strict-priority tier, so it's
        # combined with the dead-time costs in one linear expression. No in-model hard floor
        # against greedy here (unlike legacy): best-of-two still compares the unhinted/hinted
        # variants after solving (`_solve_stage1`'s own cost-aware scorer), which gives the same
        # robustness without needing an exact-matching floor formula -- except when
        # `cost_floor_value` is explicitly given (the legacy-hinted variant, SPEC §6.2's
        # best-of-three search-quality fix): then a real hard floor applies, the same
        # mechanism as legacy's own greedy floor below, just against a cost-aware score
        # instead of the fairness-staircase one.
        boost_by_student = fairness_boost_by_student or {}
        value_terms = []
        first_lesson_y: dict[str, cp_model.IntVar] = {}
        for student_num, (sid, indices) in enumerate(by_student.items()):
            n_s = sum(nodes[i].scheduled for i in indices)
            # H8 (SPEC §6.1, added 2026-11-26): a hard per-student weekly cap, default 1 --
            # never affects a driving test, which is excluded from `by_student` entirely.
            model.Add(n_s <= max_sessions_by_student.get(sid, 1))
            boost = min(boost_by_student.get(sid, 0.0), settings.fairness_boost_max)
            ys = []
            prev_y = None
            for k in range(1, max_days_by_student[sid] + 1):
                y = model.NewBoolVar(f"y_{student_num}_{k}")
                if prev_y is not None:
                    model.Add(y <= prev_y)
                value_terms.append(_fairness_weight(settings, k, boost) * y)
                ys.append(y)
                prev_y = y
            model.Add(sum(ys) <= n_s)
            first_lesson_y[sid] = ys[0]
        cost_terms = (
            [_scaled(settings.solo_drive_cost_per_minute) * term for term in tier2_terms]
            + [_scaled(settings.idle_cost_per_minute) * term for term in tier4_terms]
            + [_scaled(_CHAIN_OVERAGE_COST_PER_MINUTE) * term for term in tier3_terms]
            + [_scaled(settings.day_end_cost_per_minute) * term for term in day_span_terms]
            + [_scaled(_MALL_END_COST_PER_OCCURRENCE) * term for term in mall_end_terms]
            + [_scaled(_EARLY_MALL_COST_PER_OCCURRENCE) * term for term in early_mall_terms]
        )
        tier_fairness = sum(value_terms) - (sum(cost_terms) if cost_terms else 0)
        greedy_floor_value = cost_floor_value if cost_floor_value is not None else 0
        if cost_floor_value is not None:
            model.Add(tier_fairness >= cost_floor_value)
    else:
        fairness_terms = []
        first_lesson_y: dict[str, cp_model.IntVar] = {}
        for student_num, (sid, indices) in enumerate(by_student.items()):
            n_s = sum(nodes[i].scheduled for i in indices)
            # H8 (SPEC §6.1, added 2026-11-26): a hard per-student weekly cap, default 1 --
            # never affects a driving test, which is excluded from `by_student` entirely.
            model.Add(n_s <= max_sessions_by_student.get(sid, 1))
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
            first_lesson_y[sid] = ys[0]
        tier_fairness = sum(fairness_terms) if fairness_terms else 0

        # SPEC §6.2's fragility fix: one extra candidate-complete student must never make the
        # result *worse* than what the cheap, deterministic greedy baseline already guarantees
        # (`greedy.greedy_solve` -- never the real API's own path, but a known-good lower bound
        # on fairness). The hard floor below is the primary mechanism; `_solve_stage1` falls
        # back to `greedy_winning`/`greedy_chain_resolved` directly if stage 1 still can't reach
        # it (e.g. the floor makes the model infeasible for some reason this audit didn't
        # anticipate).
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

    # "חובה לשבץ" as a genuine hard constraint (SPEC §6.2, made cheap 2026-12-06): see this
    # function's own docstring above. Iterates `first_lesson_y` (built in `by_student`'s own
    # fixed insertion order, itself derived from `nodes`' fixed order) rather than the
    # `must_schedule_hard_ids` frozenset directly -- a previously-shipped bug (SPEC §11,
    # `test_deterministic_across_processes_with_different_hash_seeds`) showed that iterating a
    # set of raw student-ID strings adds constraints to the model in a PYTHONHASHSEED-dependent
    # order, which can change which of several equally-optimal solutions CP-SAT's search finds
    # whenever a tier is cut short (FEASIBLE, not OPTIMAL) -- exactly SPEC §11's determinism
    # requirement.
    for sid in first_lesson_y:
        if sid in must_schedule_hard_ids:
            model.Add(first_lesson_y[sid] == 1)

    # Internal tests (SPEC §6.7, added 2026-11-27) share this same top-priority tier with
    # "חובה לשבץ" -- never a hard constraint, so a student with no feasible offered option just
    # stays unscheduled for it, with a dedicated Hebrew alert (main.py's own concern, not this
    # tier's).
    tier_must_schedule = (
        sum(first_lesson_y[sid] for sid in must_schedule_student_ids if sid in first_lesson_y)
        + sum(internal_test_placed.values())
    )

    return (
        model, nodes, tier_must_schedule, tier_fairness, tier_A, tier_sessions,
        sum(tier2_terms), sum(tier3_terms), sum(tier4_terms), tier_tiebreak, tier_mall_end,
        tier_early_mall, pair_chain, greedy_floor_value, greedy_winning, greedy_chain_resolved,
        max_days_by_student, max_k, num_students,
    )


_MIN_TIER_BUDGET = 1.0  # deterministic-time floor per tier, so a nearly-exhausted budget can't
                        # starve a later tier down to zero and risk UNKNOWN (SPEC §7's own
                        # time limit is a whole-solve budget, not a per-tier one)

_TIEBREAK_MAX_BUDGET = 3.0  # the final tie-break tier only breaks ties among already-tied
                            # optima; determinism itself comes from the fixed seed, one worker
                            # and deterministic time (SPEC §11), not from that tier proving its
                            # own optimum, so it never needs more than a few seconds even when a
                            # lot of budget is still unused

_TIER2_MAX_BUDGET_SHARE = 0.35  # legacy mode only (option A, instructor decision 2026-12-08):
                                 # a ceiling on alone-driving's own share of the remaining-tiers
                                 # pool, so it can claim a lot but never nearly all of it -- see
                                 # the real-week measurement at this tier's own use site.
_TIER3_MAX_BUDGET_SHARE = 0.20  # same, for chain-overage -- ranked right after alone-driving,
                                 # so it gets a smaller guaranteed slice, not an equal one.

_FAIRNESS_VARIANT_BUDGET_SHARE = 0.45  # each stage-1 variant's fairness-only run may use at
                              # most this share of stage 1's total budget (SPEC §6.2's
                              # restructure, 2026-11-11; shrunk from 0.6 on 2026-12-06,
                              # instructor report: real-week solves routinely took 9-10 minutes
                              # and only completed 5/8 and 4/8 tiers). 0.6 predates both rule
                              # A/H9's extra per-arc booleans and the must-schedule hard
                              # constraint (now free of its own extra `Solve()` call, see
                              # `must_schedule_hard_ids`) -- `_MIN_REMAINING_TIERS_BUDGET_SHARE`
                              # below already floors a separate share for the tiers after
                              # fairness regardless of what the variants spend, so the two
                              # variants combined using up to 2 * 0.45 = 0.9x the total budget
                              # (down from 1.2x) leaves more realistic room for that floor to
                              # matter instead of being a theoretical guarantee the variants
                              # never left any room for in practice.

_MIN_PER_TIER_RESERVE_SECONDS = 4.0  # fixed bug, 2026-11-30: `_MIN_REMAINING_TIERS_BUDGET_SHARE`
    # below floors the *total* pool for every tier after fairness, but nothing stopped the
    # first one in line (tier_A) from spending that whole pool itself and still only reaching
    # FEASIBLE on a big real model -- starving every tier after it down to `_MIN_TIER_BUDGET`
    # (1 second, not even enough to re-validate an already-feasible hint, SPEC §6.2's own
    # diagnosis). `_reserve_caps` below gives each tier its own floor instead, by capping every
    # earlier tier so it can never eat into what the tiers still to come are guaranteed.


def _reserve_caps(
    pool: float, fixed_caps: tuple[float | None, ...], reserve: float,
) -> tuple[float, ...]:
    """One cap per tier sharing `pool` sequentially (`_run_tiers`' own `remaining = total_budget
    - deterministic_time_used` already recomputes what's actually left before each tier; this
    only bounds how much of that any one tier may claim), so no earlier tier can starve a later
    one: each cap reserves at least `reserve` minutes -- or that tier's own fixed cap, if
    smaller, e.g. the tie-break tier's `_TIEBREAK_MAX_BUDGET` -- for every tier still to come.
    An earlier tier that ends up using less than its cap only grows the room left for the rest,
    recomputed the same way `_run_tiers` already does it; this never shrinks a later tier's own
    floor, only stops an earlier one from claiming more than its share up front."""
    caps = []
    for i, fixed in enumerate(fixed_caps):
        tail_reserve = sum(fc if fc is not None else reserve for fc in fixed_caps[i + 1:])
        cap = max(_MIN_TIER_BUDGET, pool - tail_reserve)
        caps.append(cap if fixed is None else min(cap, fixed))
    return tuple(caps)


_MIN_REMAINING_TIERS_BUDGET_SHARE = 0.55  # fixed bug, 2026-11-30, raised again 2026-12-08
    # (instructor report): the tiers after fairness (tier_A, sessions, alone-driving/
    # chain-overage/idle/mall-end/early-mall or cost-aware's combined objective, tie-break) used
    # to be floored only by the flat `_MIN_TIER_BUDGET` (1 second, shared across ALL of them)
    # whenever both fairness variants spent their full `_FAIRNESS_VARIANT_BUDGET_SHARE`. Measured
    # on the real week: once rule A's and H9's extra per-arc booleans made the fairness search
    # slower, both variants started hitting that cap on every run (72s combined against a 60s
    # total budget), and 1 second was not enough for even the first remaining tier to reach
    # FEASIBLE -- `tiers_completed` stuck at 1 of 5 no matter the input. This floor is a share of
    # the *whole* stage-1 budget rather than a fixed second count, so it scales with
    # `solver_time_limit_seconds` instead of shrinking proportionally as the instructor raises
    # that setting, and it is independent of how much the fairness variants actually spent --
    # those can still run up to their own 0.9x combined ceiling, but the remaining tiers are
    # never left with less than this share to work with.
    #
    # Raised from 0.4 to 0.55 (2026-12-08, instructor report): adding `tier_early_mall` (item 4,
    # 2026-12-06) brought the legacy-mode remaining-tier count from 6 to 7, and nobody re-checked
    # `_reserve_caps`' own arithmetic against the new count -- with 7 tiers, `_reserve_caps`
    # reserves `(n-1) * _MIN_PER_TIER_RESERVE_SECONDS` (minus the tie-break tier's own smaller
    # fixed cap) for whatever comes after the first tier, i.e. 5*4.0 + 3.0 = 23.0s, against a
    # pool of only 0.4*60 = 24.0s -- leaving tier_A exactly `_MIN_TIER_BUDGET` (1 second), not
    # enough to even reach FEASIBLE on the real week's model (13,703 variables), and since
    # `_run_tiers` cannot pin an unproven tier, the whole remaining-tier cascade stayed stuck at
    # 0 completed no matter how much real time was available -- measured directly: a real-week
    # solve finished in 177.8s (well under the ~5-minute target) with only 1 of 8 tiers
    # completed, the fairness tier alone. 0.55 (pool 33.0s against the same 23.0s tail reserve)
    # gives tier_A a real 10s floor instead; re-measure once a few more real weeks have run
    # through this.

_WALL_CLOCK_SAFETY_MULTIPLIER = 4.0  # layer 2 of SPEC §11's time budget: a secondary,
                                      # wall-clock cap set alongside the deterministic one, at
                                      # this many times the tier's deterministic allocation.
                                      # Tightened from 10x on 2026-12-06 (instructor report:
                                      # 9-10 minute real-week solves) -- measured wall/
                                      # deterministic ratio was 2.5-7.8x under normal machine
                                      # load (one outlier near 300x, almost certainly the
                                      # machine sleeping, not load). Tried 3.5x first, but that
                                      # sits inside the measured normal range itself and was
                                      # observed firing mid-search on an otherwise-ordinary tier
                                      # (test_deterministic_when_cut_off_by_the_time_limit
                                      # started failing: the wall-clock net, not the
                                      # deterministic budget, became the actual bottleneck,
                                      # which is non-deterministic by construction). 4.0x is the
                                      # top of the instructor-approved 3-4x range and still a
                                      # real cut from 10x, but leaves enough margin over the
                                      # common case to keep ordinary tiers bounded by
                                      # deterministic time, not wall clock.

_FAIRNESS_TIER_WALL_CLOCK_MULTIPLIER = 2.5  # added 2026-12-08 (instructor report): the
    # fairness tier's own "best of two" comparison (`run_fairness_tier`'s unhinted and
    # hinted variants) gets a tighter wall-clock cap than the generic
    # `_WALL_CLOCK_SAFETY_MULTIPLIER`, computed off `fairness_budget` the same way -- on the
    # real week, the unhinted variant hit the *generic* 4.0x cap (27s deterministic budget ->
    # 108.03s wall, exactly 4x, status FEASIBLE not OPTIMAL) and the hinted variant took another
    # 62.87s wall even though it reached OPTIMAL on its own -- together 171s of a 177.8s total
    # solve, leaving only 4.1s for every tier after fairness. Capping this one tier's own wall
    # time regardless of roster size stops it from ever eating the whole budget by itself. 2.5x
    # (67.5s at the measured 27s budget) comfortably covers the hinted variant's own natural
    # 62.87s-to-OPTIMAL completion time -- unaffected -- while cutting the unhinted variant's
    # worst case by about a third; accepted cost: the unhinted variant may settle for FEASIBLE
    # instead of OPTIMAL slightly more often, same trade-off already accepted for every other
    # tier's own wall-clock safety net.

_TIER_A_WALL_CLOCK_MULTIPLIER = 6.0  # added 2026-12-11 (instructor report, real-week
    # investigation): tier_A (minimise days with a long break beyond the target, stage 1's own
    # "remaining tiers" phase) hit the generic `_WALL_CLOCK_SAFETY_MULTIPLIER` (4.0x) on a real
    # week and settled for FEASIBLE rather than OPTIMAL -- but tier_A only ever affects
    # day-placement/chaining quality (never who gets scheduled: the fairness tier ahead of it
    # already proved OPTIMAL in that same run), so a looser cap for this one tier is low-risk.
    # Deliberately *not* a change to the generic multiplier itself, which stays 4.0x for every
    # other tier (tier_sessions, tier2, tier3, tier_mall_end, tier_early_mall, tier_tiebreak):
    # raising that global cap would let *any* of them run up to 6x its own budget, which the
    # same investigation flagged as risky given the real week already exceeded the ~5-minute
    # wall-clock target even with 4x active.

_MUST_SCHEDULE_PROBE_SECONDS = 3.0  # a quick feasibility-only check (SPEC §6.2, 2026-12-06):
                                     # before relying on `must_schedule_hard_ids`'s hard
                                     # constraints for the real tiered solve, probe whether the
                                     # model is even feasible with them in place. A few seconds
                                     # is enough for CP-SAT to prove infeasibility on a
                                     # genuinely conflicting handful of hard constraints; if it
                                     # can't decide within this budget the probe is treated as
                                     # feasible (status != INFEASIBLE) and the hard-constraint
                                     # path is used -- any real infeasibility would almost
                                     # always be provable this fast given how few students are
                                     # ever marked must-schedule at once.

_MUST_SCHEDULE_MAX_BUDGET = 8.0  # option (b)'s own capped budget (SPEC §6.2, 2026-12-06): used
                                  # only when the hard-constraint probe above finds the
                                  # must-schedule set jointly infeasible. Keeps the fallback
                                  # soft tier cheap and bounded regardless of how many students
                                  # are marked, instead of sharing `_FAIRNESS_VARIANT_BUDGET_
                                  # SHARE`'s pool the way the old unconditional soft tier did --
                                  # that sharing was the root cause of marking more students
                                  # must-schedule degrading the whole week's schedule.


def _configure_determinism(
    solver: cp_model.CpSolver, max_deterministic_time: float, wall_clock_cap: float | None = None,
    multiplier: float | None = None,
) -> None:
    """Fixed seed and a single worker, plus a deterministic time limit (SPEC §11): CP-SAT's
    `max_deterministic_time` counts internal work, not wall-clock seconds, so a time-limited
    solve gives the same result on any machine -- `max_time_in_seconds` would not. A wall-clock
    cap is set too, as a safety net only (see `_WALL_CLOCK_SAFETY_MULTIPLIER`): CP-SAT stops at
    whichever of the two limits is hit first. `wall_clock_cap`, if given, additionally lowers
    that wall-clock limit below the multiplier's own result -- the deterministic budget itself
    is untouched, so this only ever makes the wall-clock safety net tighter, never the real
    (reproducible) search shorter. `multiplier`, if given, replaces `_WALL_CLOCK_SAFETY_
    MULTIPLIER` for this call only (SPEC §11, 2026-12-11: one specific tier -- e.g. tier_A --
    can be given a looser multiplier than every other tier without touching the generic one)."""
    solver.parameters.random_seed = 0
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = max_deterministic_time
    wall_time = max_deterministic_time * (
        multiplier if multiplier is not None else _WALL_CLOCK_SAFETY_MULTIPLIER
    )
    if wall_clock_cap is not None:
        wall_time = min(wall_time, wall_clock_cap)
    solver.parameters.max_time_in_seconds = wall_time


_EXTENSION_HINT_PROBE_SECONDS = 3.0  # same quick-feasibility budget as `_MUST_SCHEDULE_PROBE_
                                      # SECONDS`, for the same reason: a handful of students
                                      # against an already-locked schedule is a small model,
                                      # cheap to prove feasible or infeasible this fast.


_EXTENSION_HINT_DAY_FLOOR = 7 * 60  # 07:00 -- instructor decision (2026-12-13, real-week
                                     # report): a widening hint never proposes starting the day
                                     # earlier than this, however early an unscheduled student's
                                     # own window reaches.
_EXTENSION_HINT_DAY_CEILING = 20 * 60  # 20:00 -- same decision, for the end of the day.
_MAX_EXTENSION_HINTS = 3  # "show the best few" (2026-12-13, real-week report) -- ranked by how
                           # many students a trial resolve actually added, most first.
_EXTENSION_HINT_TRIAL_WALL_CLOCK_CAP_SECONDS = 8.0  # Redone 2026-12-13 (real-week report): the
    # first version ran each trial as a full, unshortened `solve()` call, gated behind a
    # baseline-deterministic-time safety net -- harmless on the small real week this feature was
    # designed around, but a real Sun-Thu week's own solve routinely takes 3-8 minutes, so that
    # gate ended up skipping hints almost every time they'd actually matter. Each trial is now a
    # single, *hinted* stage-1-only re-solve, warm-started from the real schedule already shown
    # (`single_variant_hint`) and capped at this many wall-clock seconds per CP-SAT call
    # (`single_variant_wall_clock_cap`) regardless of roster size -- the warm start means most
    # tiers converge near-instantly anyway, this is just the ceiling. No baseline-time gate is
    # needed any more: the cost no longer scales with the real solve's own roster size, only with
    # how many trials there are, which `_MAX_EXTENSION_HINTS`-many widened-hours/type-switch
    # candidates already bounds on its own.


@dataclass(frozen=True)
class ExtensionHint:
    """A "what if" hint (SPEC §7/§9, added 2026-12-11, redone 2026-12-13 after the first real
    multi-day week showed the original version far too narrow -- see `extension_hints`).
    `kind` is `"earlier_start"`/`"later_end"` (that one day's own hours widened to `earliest_
    start`/`latest_end`) or `"lesson_type_switch"` (`student_id`'s stage switched to STANDARD
    for this week only). `newly_scheduled` is who the trial resolve actually added versus the
    real schedule -- never a theoretical "might fit", since this hint *is* a real resolve.
    Never auto-applied: the instructor decides, one click, via the Review screen."""

    kind: str
    newly_scheduled: tuple[str, ...]
    day: int | None = None
    earliest_start: int | None = None
    latest_end: int | None = None
    student_id: str | None = None


def extension_hints(
    result: SolveResult,
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
    fairness_boost_by_student: dict[str, float] | None = None,
    on_hint: Callable[[ExtensionHint], None] | None = None,
) -> list[ExtensionHint]:
    """"What if" hints (SPEC §7/§9, redone 2026-12-13, real-week report): the first version only
    ever considered `OUTSIDE_WORKING_HOURS` students and only ever widened a day's hours exactly
    to their own window, checked by a cheap probe -- on a real multi-day week it found nothing,
    because most of that week's unscheduled students were classified under other reasons (the
    probe approach can't tell whether widening hours frees up room *indirectly*, only whether a
    student's own candidate directly needs it) and the probe never considered the lesson-type
    switch at all. This version tries a handful of concrete changes -- each day's hours widened
    just enough for that day's unscheduled students (clamped to `_EXTENSION_HINT_DAY_FLOOR`/
    `_EXTENSION_HINT_DAY_CEILING`), and each DOUBLE_ONLY/TRANSITIONING unscheduled student
    switched to STANDARD for this week only -- and evaluates each with a real, but quick and
    hinted, stage-1-only re-solve against the actual input (warm-started from `result`'s own
    schedule, capped at `_EXTENSION_HINT_TRIAL_WALL_CLOCK_CAP_SECONDS` -- see that constant),
    keeping only the ones that actually schedule at least one more student than today's real
    result. Never a new rule: every trial is a real resolve, just a short, hinted one, with one
    input changed. `on_hint`, if given, fires as soon as each hint is found (not just once at
    the end) -- the caller (`main._run_solve`) uses this to let the Review screen show hints
    progressively while the rest keep computing in the background, instead of an all-or-nothing
    wait for every trial to finish."""
    unscheduled_ids = frozenset(u.student_id for u in result.unscheduled)
    if not unscheduled_ids:
        return []
    baseline_ids = frozenset(lesson.student_id for lesson in result.schedule.lessons)
    students_by_id = {s.id: s for s in parsed.students}

    trials: list[tuple[str, int | None, int | None, int | None, str | None, ParseResult,
                       Settings]] = []
    for day, hours in sorted(settings.working_hours.items()):
        earlier_wanted = [
            w.start for sid in unscheduled_ids for w in students_by_id[sid].windows
            if w.day == day and w.start < hours.earliest_start
        ]
        later_wanted = [
            w.end for sid in unscheduled_ids for w in students_by_id[sid].windows
            if w.day == day and w.end > hours.latest_end
        ]
        if earlier_wanted:
            new_start = max(_EXTENSION_HINT_DAY_FLOOR, min(earlier_wanted))
            if new_start < hours.earliest_start:
                widened = dict(settings.working_hours)
                widened[day] = dataclass_replace(hours, earliest_start=new_start)
                trials.append((
                    "earlier_start", day, new_start, hours.latest_end, None, parsed,
                    dataclass_replace(settings, working_hours=widened),
                ))
        if later_wanted:
            new_end = min(_EXTENSION_HINT_DAY_CEILING, max(later_wanted))
            if new_end > hours.latest_end:
                widened = dict(settings.working_hours)
                widened[day] = dataclass_replace(hours, latest_end=new_end)
                trials.append((
                    "later_end", day, hours.earliest_start, new_end, None, parsed,
                    dataclass_replace(settings, working_hours=widened),
                ))

    for sid in sorted(unscheduled_ids):
        student = students_by_id.get(sid)
        if student is None or student.lesson_type_mode == LessonTypeMode.STANDARD_ONLY:
            continue
        switched_students = [
            dataclass_replace(s, lesson_type_mode=LessonTypeMode.STANDARD_ONLY) if s.id == sid
            else s for s in parsed.students
        ]
        trials.append((
            "lesson_type_switch", None, None, None, sid,
            dataclass_replace(parsed, students=switched_students), settings,
        ))

    hints: list[ExtensionHint] = []
    for kind, day, earliest_start, latest_end, student_id, trial_parsed, trial_settings in trials:
        trial_result = solve(
            trial_parsed, trial_settings, travel_minutes, location_for,
            driving_tests=driving_tests, fairness_boost_by_student=fairness_boost_by_student,
            internal_tests=internal_tests, internal_test_meeting_point=internal_test_meeting_point,
            single_variant_hint=tuple(result.schedule.lessons),
            single_variant_wall_clock_cap=_EXTENSION_HINT_TRIAL_WALL_CLOCK_CAP_SECONDS,
            stage1_only=True,
        )
        newly_scheduled = tuple(sorted(
            {lesson.student_id for lesson in trial_result.schedule.lessons} - baseline_ids
        ))
        if newly_scheduled:
            hint = ExtensionHint(
                kind=kind, day=day, earliest_start=earliest_start, latest_end=latest_end,
                student_id=student_id, newly_scheduled=newly_scheduled,
            )
            hints.append(hint)
            if on_hint is not None:
                on_hint(hint)

    hints.sort(key=lambda h: len(h.newly_scheduled), reverse=True)
    return hints[:_MAX_EXTENSION_HINTS]


def fit_check(
    result: SolveResult,
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    student_id: str,
    driving_tests: tuple[DrivingTest, ...] = (),
) -> bool:
    """The real-week investigation's "fit-check" idea (SPEC §7, added 2026-12-11, instructor
    report), for one unscheduled student: a probe solve, everything already scheduled locked
    exactly as solved (H4) and this one student alone hard-constrained to be scheduled, every
    other rule in §6 still enforced. True means a slot genuinely exists for them and the
    schedule just didn't pick them (a competitive loss, not real congestion); False means no
    slot exists even when nothing else competes for it."""
    candidates = build_candidates(parsed, settings, location_for)
    max_sessions_by_student = {s.id: s.max_sessions_per_week for s in parsed.students}
    transitioning_ids = frozenset(
        s.id for s in parsed.students if s.lesson_type_mode == LessonTypeMode.TRANSITIONING
    )
    test_session_counts = {
        _test_sentinel_id(test): len(test.student_ids) for test in driving_tests
    }
    model, *_ = _build_stage1_model(
        candidates, settings, travel_minutes, result.schedule.lessons,
        must_schedule_hard_ids=frozenset({student_id}),
        test_session_counts=test_session_counts,
        max_sessions_by_student=max_sessions_by_student,
        transitioning_student_ids=transitioning_ids,
    )
    probe_solver = cp_model.CpSolver()
    _configure_determinism(probe_solver, _EXTENSION_HINT_PROBE_SECONDS)
    status = probe_solver.Solve(model)
    return status != cp_model.INFEASIBLE


def _tier_gap(solver: cp_model.CpSolver, status) -> float:
    if status == cp_model.OPTIMAL:
        return 0.0
    objective = solver.ObjectiveValue()
    bound = solver.BestObjectiveBound()
    return abs(objective - bound) / max(1.0, abs(objective))


def _hit_wall_clock_cap(
    solver: cp_model.CpSolver, allocated_deterministic: float, wall_clock_cap: float | None = None,
    multiplier: float | None = None,
) -> bool:
    """True if this tier's wall-clock safety net, not its deterministic budget, was what
    actually stopped it (SPEC §11) -- a sign the result may not reproduce on a re-run.
    `multiplier` must match whatever `_configure_determinism` call actually configured this
    solver, or this would misjudge a tier given a non-default multiplier (e.g. tier_A)."""
    try:
        wall_time = solver.wall_time
        deterministic_time = solver.deterministic_time
    except RuntimeError:
        return False  # no response to read from (e.g. Solve() itself was never really called)
    wall_cap = allocated_deterministic * (
        multiplier if multiplier is not None else _WALL_CLOCK_SAFETY_MULTIPLIER
    )
    if wall_clock_cap is not None:
        wall_cap = min(wall_cap, wall_clock_cap)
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
    skipped_tier_indices: tuple[int, ...] = ()


def _run_tiers(
    model: cp_model.CpModel,
    tiers: tuple[tuple[cp_model.LinearExpr, bool, float | None], ...],
    total_budget: float,
    on_tier_done: Callable[[cp_model.CpSolver, int], None] | None = None,
    wall_clock_cap: float | None = None,
    wall_clock_multipliers: dict[int, float] | None = None,
) -> _TierRunResult:
    """Lexicographic tier staging shared by stage 1 and stage 2: solve a tier, pin it to be at
    least as good as what it achieved, hint the next tier with this tier's *complete* solution
    (every variable the model has -- not just each node's scheduled/start -- via the solver's
    own response proto, SPEC §6.2, 2026-11-11 bugfix), repeat. A partial hint (just
    scheduled/start) leaves every AddCircuit arc literal, chained/idle/overage helper variable,
    and fairness y[s,k] bool unhinted, so CP-SAT has to re-derive the whole combinatorial
    structure of an already-known-feasible point from scratch on the next tier -- measured: this
    was why a later tier could fail to reach even FEASIBLE within a generous budget. `tiers` is
    `(objective, minimize, cap)`; `cap`, if given, additionally bounds that tier's own budget
    share. `wall_clock_multipliers`, if given, maps a tier's own index in `tiers` to a
    `_configure_determinism` multiplier override for that tier only (SPEC §11, added 2026-12-11:
    tier_A gets its own looser multiplier in stage 1's "remaining tiers" phase) -- every other
    tier keeps the generic `_WALL_CLOCK_SAFETY_MULTIPLIER`.

    A tier that doesn't even reach FEASIBLE within its own budget is *skipped*, not fatal to the
    rest (instructor decision, 2026-12-08: a single hard tier -- e.g. alone-driving on a big real
    week -- used to silently take every tier ranked below it down with it, since the old rule
    kept only the last *contiguous* run of successes and stopped there). Skipping means: no hard
    `objective <= / >=` constraint is added for it (there's nothing proven to pin), its hint is
    left exactly as the last successful tier's own hint, and the next tier in line gets a real
    try anyway, against every constraint the tiers that *did* succeed (whether before or after
    this one) already locked in. `tiers_completed` counts every tier that produced a usable
    result, in any order (not just a leading run); `skipped_tier_indices` names the rest, for
    logging. `last_good_solver` is always the most recently *succeeded* tier, which is what the
    caller extracts the final schedule from -- never raises itself: whether "0 tiers completed"
    is fatal or has a fallback is the caller's call, not this shared loop's (stage 1 has none;
    stage 2 falls back to stage 1's own schedule)."""
    deterministic_time_used = 0.0
    tiers_completed = 0
    possibly_nonreproducible = False
    all_optimal = True
    worst_gap = 0.0
    last_good_solver: cp_model.CpSolver | None = None
    skipped_tier_indices: list[int] = []

    for tier_index, (objective, minimize, cap) in enumerate(tiers):
        remaining = max(_MIN_TIER_BUDGET, total_budget - deterministic_time_used)
        if cap is not None:
            remaining = min(remaining, cap)
        tier_multiplier = (
            wall_clock_multipliers.get(tier_index) if wall_clock_multipliers else None
        )

        solver = cp_model.CpSolver()
        _configure_determinism(
            solver, remaining, wall_clock_cap=wall_clock_cap, multiplier=tier_multiplier,
        )
        if minimize:
            model.Minimize(objective)
        else:
            model.Maximize(objective)
        logging.info(
            "tier %d: budget=%.2fs total_vars=%d hint_vars=%d",
            tier_index, remaining, len(model.Proto().variables),
            len(model.Proto().solution_hint.vars),
        )
        _tier_t0 = time.monotonic()
        status = solver.Solve(model)
        # `solver.deterministic_time`/`wall_time` raise RuntimeError if Solve() never actually
        # produced a response (e.g. a test double that returns a status directly, SPEC §11's
        # own tests) -- same guard `_hit_wall_clock_cap` below already needs, for the same
        # reason.
        try:
            det_time, wall_time = solver.deterministic_time, solver.wall_time
        except RuntimeError:
            det_time, wall_time = -1.0, -1.0
        logging.info(
            "tier %d done: status=%s det_time=%.2fs wall_time=%.2fs wall_clock=%.2fs",
            tier_index, solver.StatusName(status), det_time, wall_time,
            time.monotonic() - _tier_t0,
        )
        if _hit_wall_clock_cap(
            solver, remaining, wall_clock_cap=wall_clock_cap, multiplier=tier_multiplier,
        ):
            possibly_nonreproducible = True
        # Charged against the shared pool whether or not the tier actually succeeded: a tier
        # that fails to even reach FEASIBLE still spent real deterministic work getting there
        # (up to `remaining`), so the next tier must see a correspondingly smaller pool, not an
        # inflated one that pretends this attempt was free.
        deterministic_time_used += max(0.0, det_time)

        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            skipped_tier_indices.append(tier_index)
            all_optimal = False  # no proven bound for this tier -- the overall ranking is
                                  # missing a link, even if every tier that did run was OPTIMAL
            logging.info(
                "tier %d skipped: no feasible solution within its budget", tier_index,
            )
            continue  # keep the last good solution; try the rest anyway

        all_optimal = all_optimal and status == cp_model.OPTIMAL
        worst_gap = max(worst_gap, _tier_gap(solver, status))
        tiers_completed += 1
        last_good_solver = solver

        if on_tier_done is not None:
            on_tier_done(solver, tier_index)

        model.ClearHints()
        full_solution = solver.ResponseProto().solution
        if full_solution:  # empty when the response carries no solution at all (shouldn't
                            # happen here, since status is already known to be OPTIMAL/FEASIBLE)
            hint = model.Proto().solution_hint
            hint.vars.extend(range(len(full_solution)))
            hint.values.extend(full_solution)
        if minimize:
            model.Add(objective <= solver.Value(objective))
        else:
            model.Add(objective >= solver.Value(objective))

    return _TierRunResult(
        tiers_completed=tiers_completed, tiers_total=len(tiers),
        deterministic_time_used=deterministic_time_used,
        possibly_nonreproducible=possibly_nonreproducible,
        all_optimal=all_optimal, worst_gap=worst_gap, last_good_solver=last_good_solver,
        skipped_tier_indices=tuple(skipped_tier_indices),
    )


@dataclass
class _Stage1FairnessResult:
    """One variant's fairness-tier-only run (SPEC §6.2's restructure, 2026-11-11): tiers 2-4 and
    the tie-break no longer run per variant -- only the fairness tier does, so the loser's share
    of stage 1's budget is never spent on tiers whose result gets thrown away. `model`/`nodes`/
    `pair_chain` are the winner's own, continued (not rebuilt) by the single post-selection run
    of the remaining tiers."""

    result: _TierRunResult
    winning: list[tuple[int, Candidate, int]]
    chain_resolved: dict[tuple[int, int], bool]
    model: cp_model.CpModel
    nodes: list[_Node]
    pair_chain: dict[tuple[int, int], object]
    used_greedy_floor: bool
    max_days_by_student: dict[str, int]
    max_k: int
    num_students: int
    tier_A: cp_model.LinearExpr
    tier_sessions: cp_model.LinearExpr
    tier2: cp_model.LinearExpr
    tier3: cp_model.LinearExpr
    tier4: cp_model.LinearExpr
    tier_tiebreak: cp_model.LinearExpr
    tier_mall_end: cp_model.LinearExpr
    tier_early_mall: cp_model.LinearExpr


def _extract_schedule(
    solver: cp_model.CpSolver, nodes: list[_Node], pair_chain: dict[tuple[int, int], object],
) -> tuple[list[tuple[int, Candidate, int]], dict[tuple[int, int], bool]]:
    winning: list[tuple[int, Candidate, int]] = []
    for idx, node in enumerate(nodes):
        if solver.Value(node.scheduled):
            winning.append((idx, node.candidate, solver.Value(node.start)))
    chain_resolved: dict[tuple[int, int], bool] = {}
    for (i, j), value in pair_chain.items():
        if solver.Value(nodes[i].scheduled) and solver.Value(nodes[j].scheduled):
            chain_resolved[(i, j)] = value if isinstance(value, bool) else bool(
                solver.Value(value)
            )
    return winning, chain_resolved


def _solve_stage1(
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...],
    on_tier_done: Callable[[cp_model.CpSolver, list[_Node], int], None] | None = None,
    fairness_boost_by_student: dict[str, float] | None = None,
    single_variant_hint: tuple[Lesson, ...] | None = None,
    single_variant_floor: int | None = None,
    single_variant_wall_clock_cap: float | None = None,
    skip_remaining_tiers: bool = False,
    driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
) -> tuple[
    _TierRunResult, list[tuple[int, Candidate, int]], dict[tuple[int, int], object], list[_Node],
    bool,
]:
    """SPEC §6.2's fragility fix, "best of two": the unhinted model (CP-SAT's own unaided
    search -- what ran before this fix) and the greedy-hinted model (hard floor + hint, SPEC
    §6.2's first fragility fix) each run *only the fairness tier*, and whichever scores better on
    it (ties: more lessons, then less alone-driving, all read straight off that tier's own
    solution) wins -- never averaged or split-budgeted, since either variant alone was measured
    to be the *worse* choice on some real input (unhinted collapsed on the real week's
    repaired-home scenario; hinted stuck well below the unhinted baseline on the fixture). The
    remaining tiers (alone-driving, chain overage, idle, tie-break) then run once, on the
    winner's own model only, with the rest of stage 1's budget: previously every variant ran all
    five tiers, so the loser's tiers 2-4 were pure waste that starved the winner's own tiers 2-4
    of budget (measured: neither variant ever got past tier 1 within a 60s-per-variant budget).
    `on_tier_done` only fires for tiers after the fairness split, since a mid-fairness-tier
    checkpoint can't yet say which variant will win. `skip_remaining_tiers` (added 2026-12-13,
    for `solve()`'s `stage1_only`) stops right after the fairness tier -- only meaningful
    together with `single_variant_hint`, since otherwise there's no single winner yet to stop
    on."""
    # Local import: greedy.py imports from this module (build_candidates etc.), so importing it
    # back at module level would be circular -- deferred here instead.
    from scheduler.greedy import greedy_solve

    # `single_variant_hint` (SPEC §6.2, re-simplified 2026-11-16): warm-start a single
    # fairness-tier run from the given schedule instead of the unhinted/greedy-hinted pair
    # below -- used by `solve()`'s one cost-aware pass (hinted by the one legacy solve it
    # already did, with `single_variant_floor` as that solve's own hard floor) and by the
    # repair pass's short re-solves (no floor there -- it already checks its own before/after
    # score).
    fast_single_variant = single_variant_hint is not None

    _t0 = time.monotonic()
    standard_candidates = build_candidates(
        parsed, settings, location_for, lesson_types=(LessonType.STANDARD,),
    )
    standard_candidates = standard_candidates + build_internal_test_candidates(
        internal_tests, parsed, settings, location_for, internal_test_meeting_point,
        travel_minutes,
    )
    _t1 = time.monotonic()
    greedy_result = None if fast_single_variant else greedy_solve(
        parsed, settings, travel_minutes, location_for, locked_lessons,
        driving_tests=driving_tests,
    )
    _t2 = time.monotonic()
    logging.info(
        "stage 1 setup: %.1fs building %d candidates, %.1fs greedy baseline",
        _t1 - _t0, len(standard_candidates), _t2 - _t1,
    )

    must_schedule_ids = frozenset(s.id for s in parsed.students if s.must_schedule)
    # Internal tests (SPEC §6.7, added 2026-11-27) share "חובה לשבץ"'s own top-priority tier --
    # gates whether that extra tier is even built, same reason as must_schedule_ids below.
    internal_test_ids = frozenset(test.student_id for test in internal_tests)
    # H7 daily session cap (SPEC §6.1, added 2026-11-25): a driving-test node's sentinel
    # student_id counts as its real student count (1 or 2), every other node as 1 (the model's
    # own default).
    test_session_counts = {
        _test_sentinel_id(test): len(test.student_ids) for test in driving_tests
    }
    # H8 max sessions per student per week (SPEC §6.1, added 2026-11-26).
    max_sessions_by_student = {s.id: s.max_sessions_per_week for s in parsed.students}
    # TRANSITIONING (SPEC §6.3, added 2026-11-26).
    transitioning_ids = frozenset(
        s.id for s in parsed.students if s.lesson_type_mode == LessonTypeMode.TRANSITIONING
    )

    # "חובה לשבץ" as a hard constraint, made cheap (SPEC §6.2, 2026-12-06, instructor report):
    # split out, up front, the must-schedule students who have no candidate at all -- hard-
    # constraining a nonexistent variable isn't meaningful, and they'll surface in the ordinary
    # §7 unscheduled reasons regardless, same as before this fix. For the rest, probe whether
    # hard-constraining all of them together is even feasible; if it is (or the probe can't
    # decide within its small budget), use the hard-constraint path for the whole set -- no
    # extra tier, no extra `Solve()` call sharing the fairness budget. If the probe proves the
    # combination infeasible, fall back to the old soft tier for all of them, but with its own
    # small capped budget so it can never again eat into the rest of the week's quality.
    candidate_student_ids = {c.student_id for c in standard_candidates}
    must_schedule_feasible_ids = frozenset(
        sid for sid in must_schedule_ids if sid in candidate_student_ids
    )
    must_schedule_hard_ids = must_schedule_feasible_ids
    must_schedule_soft_ids: frozenset[str] = frozenset()
    if must_schedule_feasible_ids:
        probe_model, *_ = _build_stage1_model(
            standard_candidates, settings, travel_minutes, locked_lessons,
            must_schedule_student_ids=frozenset(),
            test_session_counts=test_session_counts,
            max_sessions_by_student=max_sessions_by_student,
            transitioning_student_ids=transitioning_ids,
            must_schedule_hard_ids=must_schedule_feasible_ids,
        )
        probe_solver = cp_model.CpSolver()
        _configure_determinism(probe_solver, _MUST_SCHEDULE_PROBE_SECONDS)
        probe_status = probe_solver.Solve(probe_model)
        if probe_status == cp_model.INFEASIBLE:
            logging.info(
                "must-schedule hard constraints infeasible together (%d students) -- "
                "falling back to the capped soft tier",
                len(must_schedule_feasible_ids),
            )
            must_schedule_hard_ids = frozenset()
            must_schedule_soft_ids = must_schedule_feasible_ids

    def run_fairness_tier(
        greedy_lessons: tuple[Lesson, ...], cost_floor_value: int | None = None,
    ) -> _Stage1FairnessResult:
        model, nodes, tier_must_schedule, tier_fairness, tier_A, tier_sessions, tier2, tier3, \
            tier4, tier_tiebreak, tier_mall_end, tier_early_mall, pair_chain, \
            greedy_floor_value, greedy_winning, greedy_chain_resolved, max_days_by_student, \
            max_k, num_students = (
                _build_stage1_model(
                    standard_candidates, settings, travel_minutes, locked_lessons,
                    greedy_lessons, fairness_boost_by_student, cost_floor_value,
                    must_schedule_soft_ids, test_session_counts, max_sessions_by_student,
                    transitioning_ids, must_schedule_hard_ids,
                )
            )

        fairness_budget = settings.solver_time_limit_seconds * _FAIRNESS_VARIANT_BUDGET_SHARE
        # "חובה לשבץ" (SPEC §6.2, made cheap 2026-12-06) is now a hard constraint baked into
        # the model above for whichever students `must_schedule_hard_ids` covers -- no separate
        # tier, no extra `Solve()` call. Only `must_schedule_soft_ids` (the fallback used when
        # the hard constraints were jointly infeasible) and internal tests still need their own
        # tier ahead of tier_fairness, and only that fallback tier gets its own small capped
        # budget (`_MUST_SCHEDULE_MAX_BUDGET`) so it can never again eat into fairness's share
        # the way the old unconditional soft tier did.
        fairness_tiers = (
            (
                (tier_must_schedule, False, _MUST_SCHEDULE_MAX_BUDGET),
                (tier_fairness, False, None),
            )
            if must_schedule_soft_ids or internal_test_ids else ((tier_fairness, False, None),)
        )
        result = _run_tiers(
            model, fairness_tiers, fairness_budget,
            wall_clock_cap=(
                single_variant_wall_clock_cap if fast_single_variant
                else fairness_budget * _FAIRNESS_TIER_WALL_CLOCK_MULTIPLIER
            ),
        )

        winning: list[tuple[int, Candidate, int]] = []
        chain_resolved: dict[tuple[int, int], bool] = {}
        achieved_fairness: int | None = None
        if result.last_good_solver is not None:
            achieved_fairness = result.last_good_solver.Value(tier_fairness)
            winning, chain_resolved = _extract_schedule(
                result.last_good_solver, nodes, pair_chain,
            )

        # Safety net (only meaningful for the greedy-hinted variant): the hard floor should make
        # this unreachable, but if it still ends up worse than greedy for any reason (including
        # finding no schedule at all), use greedy's own schedule verbatim.
        used_greedy_floor = bool(greedy_lessons) and (
            achieved_fairness is None or achieved_fairness < greedy_floor_value
        )
        if used_greedy_floor:
            winning, chain_resolved = greedy_winning, greedy_chain_resolved

        return _Stage1FairnessResult(
            result=result, winning=winning, chain_resolved=chain_resolved, model=model,
            nodes=nodes, pair_chain=pair_chain, used_greedy_floor=used_greedy_floor,
            max_days_by_student=max_days_by_student, max_k=max_k, num_students=num_students,
            tier_A=tier_A, tier_sessions=tier_sessions, tier2=tier2, tier3=tier3, tier4=tier4,
            tier_tiebreak=tier_tiebreak, tier_mall_end=tier_mall_end,
            tier_early_mall=tier_early_mall,
        )

    unhinted: _Stage1FairnessResult | None = None
    hinted: _Stage1FairnessResult | None = None
    if not fast_single_variant:
        _t3 = time.monotonic()
        unhinted = run_fairness_tier(())
        _t4 = time.monotonic()
        hinted = run_fairness_tier(greedy_result.schedule.lessons)
        _t5 = time.monotonic()
        logging.info(
            "stage 1 fairness tier: %.1fs unhinted (%d tiers), %.1fs hinted (%d tiers)",
            _t4 - _t3, unhinted.result.tiers_completed, _t5 - _t4, hinted.result.tiers_completed,
        )

    def score(variant: _Stage1FairnessResult) -> tuple[int, int, float]:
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

    if fast_single_variant:
        chosen = run_fairness_tier(single_variant_hint, cost_floor_value=single_variant_floor)
    else:
        unhinted_score, hinted_score = score(unhinted), score(hinted)
        # Logged so a real run can show whether the hinted variant (greedy's own schedule as a
        # warm start) is actually earning its own ~0.6x budget share, or just duplicating the
        # unhinted one -- SPEC §6.2's open question on whether both variants still pay for
        # themselves now that most students are capped at one lesson a week.
        logging.info(
            "stage 1 fairness tier scores: unhinted=%s hinted=%s -> %s wins",
            unhinted_score, hinted_score,
            "hinted" if hinted_score > unhinted_score else "unhinted",
        )
        chosen = hinted if hinted_score > unhinted_score else unhinted

    _t6 = time.monotonic()
    if skip_remaining_tiers or chosen.used_greedy_floor or chosen.result.tiers_completed == 0:
        # Either the caller only wants the fairness tier's own result (extension_hints' quick
        # trials, SPEC §9, added 2026-12-13: one capped CP-SAT call is enough to know who a
        # change would newly schedule, without spending six more tiers refining a result that
        # gets thrown away either way), greedy's own schedule stands as-is (no CP-SAT fairness
        # solution to continue from), or the fairness tier itself found nothing at all -- either
        # way, there is no winner's model worth spending the rest of the budget on.
        final_result = chosen.result
        if chosen.result.tiers_completed == 0:
            # Bug found 2026-12-08 (surfaced by tightening the fairness tier's own wall-clock
            # cap, SPEC §11): when the fairness tier's CP-SAT call never reaches even FEASIBLE,
            # `_run_tiers`' loop breaks before ever updating `worst_gap` off its initial 0.0 --
            # so solve()'s final status ("FEASIBLE", since greedy's own schedule stands in)
            # paired with a reported gap of exactly 0.0 claimed a proven result that was never
            # proven at all. There's no real CP-SAT bound to report here, so the gap is reported
            # as fully open (1.0) instead of a misleadingly precise 0.0.
            final_result = dataclass_replace(final_result, worst_gap=1.0)
        winning, chain_resolved, nodes = chosen.winning, chosen.chain_resolved, chosen.nodes
    else:
        greedy_variants_time = (
            0.0 if fast_single_variant
            else unhinted.result.deterministic_time_used + hinted.result.deterministic_time_used
        )
        remaining_budget = max(
            _MIN_TIER_BUDGET,
            settings.solver_time_limit_seconds * _MIN_REMAINING_TIERS_BUDGET_SHARE,
            settings.solver_time_limit_seconds - greedy_variants_time,
        )
        # rest's own tier index is 0-based within its own tuple; the main tier already took
        # slot 0 in the overall numbering, so shift by one.
        wrapped = (
            (lambda solver, idx: on_tier_done(solver, chosen.nodes, idx + 1)) if on_tier_done
            else None
        )
        # Cost-aware mode (SPEC §6.2): solo-driving/chain-overage/idle are already folded into
        # the main combined objective above, not separate tiers to minimise further -- doing so
        # here would re-litigate the exact trade-offs that objective already settled. Only the
        # deterministic tie-break tier still runs on its own.
        # H7's soft tier (SPEC §6.1, added 2026-11-25): sessions beyond the daily ideal, ranked
        # right after fairness/must-schedule -- before alone-driving/chain-overage/idle, which
        # stay legacy-only (cost_aware already folds those into its own combined objective).
        #
        # Fixed bug, 2026-11-30: each tier below gets its own reserved floor out of
        # `remaining_budget` (`_reserve_caps`), so tier_A can no longer spend the whole pool and
        # starve tier_sessions onward down to `_MIN_TIER_BUDGET` -- the tie-break tier keeps its
        # own existing fixed cap as its reservation, since it already never needs more.
        remaining_objectives = (
            (chosen.tier_A, chosen.tier_sessions, chosen.tier_tiebreak)
            if settings.objective_mode == "cost_aware"
            # tier4 (idle minutes) dropped from stage 1's own cascade (2026-12-01, instructor
            # report): stage 2's `idle_total` tier now minimises idle unconditionally on every
            # solve regardless of which stage-1 tiers completed (SPEC §6.1), and on the real
            # week tier4 never even reached FEASIBLE here to begin with -- it was contributing
            # nothing but eating a `_MIN_PER_TIER_RESERVE_SECONDS` floor that tier3 (chain-leg
            # overage, which stage 2 only partially covers) badly needed instead. tier4 itself
            # is left computed above (harmless, cost_aware still never uses it) in case a future
            # measurement shows stage 1's own idle objective -- which can steer the day/order
            # choice itself, unlike stage 2 -- still earns its keep.
            else (
                chosen.tier_A, chosen.tier_sessions, chosen.tier2, chosen.tier3,
                chosen.tier_mall_end, chosen.tier_early_mall, chosen.tier_tiebreak,
            )
        )
        # The tie-break tier is always last in `remaining_objectives` above -- identified by
        # position, not identity, since a degenerate (empty-sum) tier's value can just as well
        # be the plain int 0 as the real tie-break objective's own value could.
        #
        # tier2/tier3 own ceilings (option A, instructor decision 2026-12-08, legacy mode only):
        # measured on a real week, tier2 (alone-driving) spent its *entire* dynamically-available
        # share of the pool (22.56s of a 38.79s pool, ~58%) without even reaching OPTIMAL -- not a
        # wall-clock overshoot, a genuinely hard sub-problem at that roster size. `_reserve_caps`
        # only ever floors what's left for later tiers, it never ceilings an earlier one, so
        # mall_end/early_mall/tiebreak were left with nothing (and, pre-skip-fix above, tier3
        # never even got to try at all). Capping tier2 and tier3 themselves -- as a share of this
        # same pool, so it scales with `solver_time_limit_seconds` like every other share here --
        # stops either one from crowding out the rest, at the accepted cost of settling for
        # FEASIBLE on them more often.
        fixed_caps = (
            (None,) * (len(remaining_objectives) - 1) + (_TIEBREAK_MAX_BUDGET,)
            if settings.objective_mode == "cost_aware"
            else (
                None, None,
                remaining_budget * _TIER2_MAX_BUDGET_SHARE,
                remaining_budget * _TIER3_MAX_BUDGET_SHARE,
                None, None, _TIEBREAK_MAX_BUDGET,
            )
        )
        caps = _reserve_caps(remaining_budget, fixed_caps, _MIN_PER_TIER_RESERVE_SECONDS)
        remaining_tiers = tuple(
            (objective, True, cap)
            for objective, cap in zip(remaining_objectives, caps, strict=True)
        )
        rest = _run_tiers(
            chosen.model, remaining_tiers, remaining_budget, wrapped,
            wall_clock_cap=single_variant_wall_clock_cap if fast_single_variant else None,
            # tier_A is always `remaining_objectives`' own first entry, in both objective modes
            # (SPEC §11, 2026-12-11) -- see `_TIER_A_WALL_CLOCK_MULTIPLIER`.
            wall_clock_multipliers={0: _TIER_A_WALL_CLOCK_MULTIPLIER},
        )
        if rest.skipped_tier_indices:
            logging.info(
                "stage 1 remaining tiers skipped (no feasible solution within budget): %s",
                list(rest.skipped_tier_indices),
            )
        if rest.tiers_completed > 0:
            winning, chain_resolved = _extract_schedule(
                rest.last_good_solver, chosen.nodes, chosen.pair_chain,
            )
        else:
            # The fairness tier's own solution stands -- the same "keep the last good tier"
            # rule `_run_tiers` itself uses when a later tier fails to even reach FEASIBLE.
            winning, chain_resolved = chosen.winning, chosen.chain_resolved
        nodes = chosen.nodes
        final_result = _TierRunResult(
            # Bug fixed 2026-11-30: this used to hardcode the fairness phase as exactly 1 tier,
            # but it's `chosen.result.tiers_completed`/`tiers_total` (1 tier normally, 2 when
            # "חובה לשבץ"/internal tests add their own tier ahead of fairness) -- the hardcoded
            # "1" is why the instructor's own export once showed "6 of 5" and once "1 of 5".
            tiers_completed=chosen.result.tiers_completed + rest.tiers_completed,
            tiers_total=chosen.result.tiers_total + rest.tiers_total,
            deterministic_time_used=rest.deterministic_time_used,  # combined with both
                                                                    # variants' below
            possibly_nonreproducible=(
                chosen.result.possibly_nonreproducible or rest.possibly_nonreproducible
            ),
            all_optimal=chosen.result.all_optimal and rest.all_optimal,
            worst_gap=max(chosen.result.worst_gap, rest.worst_gap),
            last_good_solver=rest.last_good_solver if rest.tiers_completed > 0 else None,
        )
    skipped_rest = (
        skip_remaining_tiers or chosen.used_greedy_floor or chosen.result.tiers_completed == 0
    )
    _t7 = time.monotonic()
    logging.info(
        "stage 1 remaining tiers (winner only): %.1fs, %d tiers",
        _t7 - _t6, 0 if skipped_rest else rest.tiers_completed,
    )

    # Report the total work across both fairness runs plus the winner's continuation -- that's
    # the real cost of this fix, and the caller (solve()'s `deterministic_time_used`) should
    # reflect it.
    greedy_variants_time = (
        0.0 if fast_single_variant
        else unhinted.result.deterministic_time_used + hinted.result.deterministic_time_used
    )
    final_result = dataclass_replace(
        final_result,
        deterministic_time_used=(
            greedy_variants_time
            + (0.0 if skipped_rest else final_result.deterministic_time_used)
        ),
    )

    return final_result, winning, chain_resolved, nodes, chosen.used_greedy_floor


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
    fairness_boost_by_student: dict[str, float] | None = None,
    time_budget_seconds: float | None = None,
) -> tuple[list[Lesson], bool]:
    """Stage 2: with each day's order and each pair's chained/unchained nature fixed from stage
    1, a small model (no circuit) decides which lessons upgrade to DOUBLE and re-times the day.
    A lesson's own window bound and a chained pair's leg time are both linear in its own upgrade
    bool (an upgrade only changes its duration and drop location), so no per-pair boolean-driven
    branching is needed for the timing -- only the objective's alone-driving/chain-overage terms
    use that linear leg expression. A locked lesson (SPEC H4) never upgrades or re-times.

    Option re-pick (SPEC §6.1, added 2026-11-30): stage 1 only fixed which day a student lands
    on and how many lessons they get -- the specific window/pickup-place within that day is a
    retiming decision just as much as the start time is, so stage 2 may substitute any other
    same-day, same-type candidate this student offered (another window, or another place in the
    same window) for the one stage 1 happened to pick, with travel to/from neighbours
    recomputed for whichever is chosen. Day order and each pair's chained/unchained nature stay
    fixed either way -- only *which* option fills this slot changes."""
    cost_aware = settings.objective_mode == "cost_aware"
    boost_by_student = fairness_boost_by_student or {}
    locked_indices = {idx for idx, node in enumerate(stage1_nodes) if node.locked}

    # Every other same-day, same-type candidate this student offered -- the pool `option_vars`
    # below picks from. Keyed by the winning idx itself (not just student/day) so a locked or
    # TEST/INTERNAL_TEST slot, which is never in this map, falls straight through to the
    # single-option fast path below.
    siblings_by_day_student: dict[tuple[str, int, LessonType], list[tuple[int, Candidate]]] = (
        defaultdict(list)
    )
    for i, node in enumerate(stage1_nodes):
        if node.locked or node.candidate.lesson_type in (
            LessonType.TEST, LessonType.INTERNAL_TEST,
        ):
            continue
        key = (node.candidate.student_id, node.candidate.day, node.candidate.lesson_type)
        siblings_by_day_student[key].append((i, node.candidate))

    # Cost-aware mode (SPEC §6.2): each lesson's within-week rank among that student's own
    # lessons this week (1st, 2nd, ...), fixed by stage 1's schedule -- a label for the
    # diminishing-value weight below, not a decision stage 2 makes. TEST lessons (never a real
    # student's own lesson) never get a rank and are weighted 0.
    rank_by_idx: dict[int, int] = {}
    if cost_aware:
        counts: dict[str, int] = defaultdict(int)
        for idx, cand, _start in sorted(
            winning, key=lambda item: (item[1].student_id, item[1].day),
        ):
            if cand.lesson_type == LessonType.TEST:
                continue
            counts[cand.student_id] += 1
            rank_by_idx[idx] = counts[cand.student_id]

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
    # idx -> [(option Candidate, BoolVar-or-literal-1), ...], exactly one "active" per idx --
    # trivially a single (cand, 1) entry when there's nothing to re-pick (locked, a test, or no
    # same-day sibling), so every lookup below works the same way regardless.
    option_vars: dict[int, list[tuple[Candidate, object]]] = {}

    for day, items in by_day.items():
        hours = settings.hours_for(day)
        for idx, cand, _stage1_start in items:
            if idx in locked_indices:
                upgrade_vars[idx] = 0
                start_var = model.NewIntVar(cand.earliest_start, cand.earliest_start, f"s_{idx}")
                start_vars[idx] = start_var
                dbl_drop[idx] = None
                option_vars[idx] = [(cand, 1)]
                continue

            student = students_by_id[cand.student_id]
            # SPEC §6.3 (redefined 2026-11-26): every student's lesson type is now fully fixed
            # by their own stage before stage 2 ever runs -- STANDARD_ONLY and DOUBLE_ONLY are
            # already each the one type stage 1 built; TRANSITIONING's STANDARD-then-DOUBLE
            # split is itself a stage 1 ordering constraint (`_build_stage1_model`'s own
            # TRANSITIONING block), never a stage-2 value decision. So stage 2 never upgrades
            # anything any more -- it only re-times each day's already-fixed sequence (the
            # `upgrade_vars[idx] = 0` branch below then applies to every lesson, collapsing
            # every `delta * upgrade` term elsewhere in this function to a plain 0).
            can_upgrade = False
            dbl_place = drop_place_for(LessonType.DOUBLE, cand.pickup.place) if can_upgrade \
                else None
            drop_loc = location_for(student, dbl_place) if dbl_place else None
            if drop_loc is not None and not drop_loc.verified:
                drop_loc = None
            dbl_drop[idx] = drop_loc

            # H6 (redefined 2026-11-14): both ends are bounded by the day's working hours --
            # the un-upgraded END must fall at or before `latest_end`, i.e. the START must fall
            # at or before `latest_end - cand.duration`; an upgrade's extra `delta` minutes
            # tighten that further by `delta` (handled below via `latest_base - delta*upgrade`),
            # since the upgraded lesson's own END must still respect the same `latest_end`.
            #
            # Option re-pick: every usable same-day sibling (its own H1 window intersected with
            # today's H6 hours is non-empty -- `cand`'s own always is, since stage 1 already
            # scheduled it there) gets one boolean, exactly one active; `earliest`/`latest_base`
            # below become that pick's own bound, weighted by its (0/1) variable -- a plain
            # number again, unchanged, whenever there's nothing to pick from but `cand` itself.
            siblings = siblings_by_day_student.get(
                (cand.student_id, day, cand.lesson_type), [(idx, cand)],
            )
            usable = [
                (sib_i, sib_cand, max(sib_cand.earliest_start, hours.earliest_start),
                 min(sib_cand.latest_start, hours.latest_end - sib_cand.duration))
                for sib_i, sib_cand in siblings
            ]
            usable = [u for u in usable if u[2] <= u[3]]
            if len(usable) > 1:
                opt_vars = [model.NewBoolVar(f"opt_{idx}_{k}") for k in range(len(usable))]
                model.AddExactlyOne(opt_vars)
                for k, (sib_i, _sib_cand, _lo, _hi) in enumerate(usable):
                    model.AddHint(opt_vars[k], 1 if sib_i == idx else 0)
                option_vars[idx] = [(u[1], v) for u, v in zip(usable, opt_vars, strict=True)]
                earliest = sum(v * u[2] for u, v in zip(usable, opt_vars, strict=True))
                latest_base = sum(v * u[3] for u, v in zip(usable, opt_vars, strict=True))
            else:
                option_vars[idx] = [(cand, 1)]
                earliest = max(cand.earliest_start, hours.earliest_start)
                latest_base = min(cand.latest_start, hours.latest_end - cand.duration)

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

    value_terms, tier2_terms, tier3_terms, idle_terms = [], [], [], []
    day_long_break_terms: dict[int, list[object]] = defaultdict(list)

    def _combo(p_var: object, c_var: object, prev_idx: int, idx: int, k: int, m: int) -> object:
        """AND of two option-selection literals, linearized (propagates better than
        AddMultiplicationEquality for a 0/1-by-0/1 product, same pattern stage 1 uses for its
        own `both = adjacent AND chained`). Either side may be the trivial literal `1` (nothing
        to pick from), in which case the AND collapses to just the other side -- no new
        variable, same as before this feature existed."""
        if isinstance(p_var, int) and isinstance(c_var, int):
            return p_var * c_var
        if isinstance(p_var, int):
            return c_var if p_var else 0
        if isinstance(c_var, int):
            return p_var if c_var else 0
        combo = model.NewBoolVar(f"combo_{prev_idx}_{idx}_{k}_{m}")
        model.Add(combo <= p_var)
        model.Add(combo <= c_var)
        model.Add(combo >= p_var + c_var - 1)
        return combo

    for day, items in by_day.items():
        # H9 (added 2026-11-28): tight_by_pos[pos] is the arc *into* items[pos] (from
        # items[pos-1]) -- 1/0/a bool for whether its realized gap is itself under the break
        # threshold. Order and chain/unchain nature are fixed here (stage 1 already decided
        # them), so this is simpler than stage 1's own circuit version: a chained pair is
        # always tight (gap 0 by construction); an unchained one's realized gap is now always
        # reified (option re-pick means even its *minimum* gap can be a decision, not just how
        # much idle padding sits on top of it, so the old "gap_base is a plain number" shortcut
        # no longer applies uniformly).
        tight_by_pos: dict[int, object] = {}
        for pos, (idx, cand, _) in enumerate(items):
            upgrade = upgrade_vars[idx]
            if cost_aware:
                extra_minutes = delta * upgrade if cand.lesson_type == LessonType.STANDARD else 0
                if cand.lesson_type == LessonType.TEST:
                    weight = 0
                else:
                    boost = min(
                        boost_by_student.get(cand.student_id, 0.0), settings.fairness_boost_max,
                    )
                    decayed = settings.fairness_decay_per_lesson ** (rank_by_idx[idx] - 1)
                    weight = _scaled(decayed * (1 + boost))
                value_terms.append(weight * (cand.duration + extra_minutes))
            else:
                value_terms.append(
                    VALUE[cand.lesson_type] + (upgrade if cand.lesson_type == LessonType.STANDARD
                                                else 0)
                )

            if pos == 0:
                continue
            prev_idx, prev_cand, _ = items[pos - 1]
            prev_upgrade = upgrade_vars[prev_idx]
            chained = chain_resolved[(prev_idx, idx)]
            duration_expr = prev_cand.duration + delta * prev_upgrade

            # Option re-pick: every (prev option, curr option) combination gets its own
            # chain-leg/gap value -- small in practice (each side offers at most a handful of
            # windows/places), and collapses to the single `(prev_cand, cand)` pair exactly as
            # before whenever neither side has anything to re-pick.
            combos = [
                (_combo(p_var, c_var, prev_idx, idx, k, m), p_option, c_option)
                for k, (p_option, p_var) in enumerate(option_vars[prev_idx])
                for m, (c_option, c_var) in enumerate(option_vars[idx])
            ]

            if chained:
                leg_terms = []
                for combo, p_option, c_option in combos:
                    # Same-place handover, re-found 2026-12-13 (the test fixture's own flaky
                    # H2_CHAIN_AT_SAME_PLACE, intermittent only because option re-pick is a
                    # genuine CP-SAT decision): stage 1's `chain_ok = False` guard (2026-11-30)
                    # only ever ruled this out for the exact candidate pair it fixed the chain
                    # on -- option re-pick can still swap either side to a sibling whose place
                    # happens to coincide with the other's, and nothing here stopped the model
                    # from picking that free (0-minute) combo for an already-chained pair, which
                    # is exactly the handover `_is_handover`/H2_CHAIN_AT_SAME_PLACE forbids.
                    # Forced off here the same way stage 1 forces `chain_ok = False`.
                    if p_option.drop.key == c_option.pickup.key:
                        if not isinstance(combo, int):
                            model.Add(combo == 0)
                        continue
                    leg = _chain_leg(p_option, c_option, settings, travel_minutes)
                    if leg is None:
                        leg = settings.transfer_max_minutes + 1  # forces this combo off below
                    leg_terms.append(combo * leg)
                leg_expr = sum(leg_terms)
                # Chained: next starts exactly when prev ends, no gap (production semantics --
                # the leg happens inside next's own nominal time, not added to the timing); the
                # leg only gates feasibility via the hard cap below and the overage objective.
                model.Add(start_vars[idx] == start_vars[prev_idx] + duration_expr)
                model.Add(leg_expr <= settings.transfer_max_minutes)
                overage = model.NewIntVar(0, 120, f"overage_{prev_idx}_{idx}")
                model.AddMaxEquality(overage, [leg_expr - settings.transfer_target_minutes, 0])
                tier3_terms.append(overage)
                tight_by_pos[pos] = 1  # H9: chained always means gap 0
            else:
                gap_terms, drive_terms = [], []
                for combo, p_option, c_option in combos:
                    gap = _unchained_gap(p_option, c_option, settings, travel_minutes)
                    if gap is None:
                        # No travel data for this specific combo -- forbid it outright (there's
                        # no hard cap on an unchained gap to violate instead, unlike the chained
                        # sentinel above).
                        if not isinstance(combo, int):
                            model.Add(combo == 0)
                        continue
                    # SPEC §6.1 (added 2026-11-25): whether this pair's gap is a same-place
                    # handover (its floor is handover_break_minutes, not driving) -- excluded
                    # from tier2's "total minutes driving alone" below, mirroring stage 1.
                    handover = p_option.drop.key == c_option.pickup.key
                    gap_terms.append(combo * gap)
                    drive_terms.append(combo * (0 if handover else gap))
                gap_expr = sum(gap_terms) if gap_terms else 0
                drive_expr = sum(drive_terms) if drive_terms else 0
                model.Add(start_vars[idx] >= start_vars[prev_idx] + duration_expr + gap_expr)
                tier2_terms.append(drive_expr)
                # Extra waiting beyond the minimum required gap -- the ">=" above only floors
                # the gap, so without this term stage 2 would have no reason to keep it tight.
                realized_gap_expr = start_vars[idx] - start_vars[prev_idx] - duration_expr
                idle_terms.append(realized_gap_expr - gap_expr)

                tight = model.NewBoolVar(f"tight2_{prev_idx}_{idx}")
                threshold = settings.handover_break_minutes
                model.Add(realized_gap_expr <= threshold - 1).OnlyEnforceIf(tight)
                model.Add(realized_gap_expr >= threshold).OnlyEnforceIf(tight.Not())
                tight_by_pos[pos] = tight

                # Rule A (SPEC §6.1, added 2026-11-28; extended to stage 2 2026-11-30): same
                # long_break_minutes reification as stage 1's own per-arc "is_long" boolean, now
                # against the realized gap directly (always well-defined whether or not this
                # pair's minimum gap is itself a re-pick decision).
                is_long = model.NewBoolVar(f"longbreak2_{prev_idx}_{idx}")
                model.Add(
                    realized_gap_expr <= settings.long_break_minutes,
                ).OnlyEnforceIf(is_long.Not())
                model.Add(
                    realized_gap_expr >= settings.long_break_minutes + 1,
                ).OnlyEnforceIf(is_long)
                day_long_break_terms[day].append(is_long)
        for pos in range(1, len(items) - 1):
            model.Add(tight_by_pos[pos] + tight_by_pos[pos + 1] <= 1)

    # Rule A (SPEC §6.1): minimise days-with-a-long-break beyond max_days_with_long_break,
    # mirroring stage 1's own tier_A exactly (one day-level bool, OR'd from that day's own
    # per-pair "is_long" terms, then the excess over the week's one free day).
    long_break_day_vars = []
    for day in by_day:
        terms = day_long_break_terms.get(day, [])
        day_has_long_break = model.NewBoolVar(f"long_break_day2_{day}")
        if terms:
            model.AddMaxEquality(day_has_long_break, terms)
        else:
            model.Add(day_has_long_break == 0)
        long_break_day_vars.append(day_has_long_break)
    tier_A = 0
    if long_break_day_vars:
        long_break_day_count = sum(long_break_day_vars)
        long_break_excess = model.NewIntVar(0, len(long_break_day_vars), "long_break_excess2")
        model.AddMaxEquality(
            long_break_excess, [long_break_day_count - settings.max_days_with_long_break, 0],
        )
        tier_A = long_break_excess

    day_span_terms = []
    if cost_aware:
        for items in by_day.values():
            first_idx = items[0][0]
            last_idx, last_cand, _ = items[-1]
            last_upgrade = upgrade_vars[last_idx]
            last_extra = (
                delta * last_upgrade if last_cand.lesson_type == LessonType.STANDARD else 0
            )
            day_span_terms.append(
                start_vars[last_idx] + last_cand.duration + last_extra - start_vars[first_idx],
            )

    # End-of-day mall-avoidance (SPEC §6.x, added 2026-12-04): stage 2 can still reorder a day
    # and re-pick options (unlike stage 1's own version of this rule, fixed per-arc), so this
    # reads the day's *solved* last item (`items[-1]`, the existing day-span pattern just
    # above) and sums over whichever of its options is actually "bad" -- weighted by that
    # option's own selection literal, so re-picking the last slot's option can still change the
    # outcome. The mall's own Location is resolved the same way stage 1 does it (scanning real
    # candidates), since this function has no other source for it.
    mall_location: Location | None = None
    for _idx, _cand, _ in winning:
        if _cand.pickup.place == Place.MALL:
            mall_location = _cand.pickup
            break
        if _cand.drop.place == Place.MALL:
            mall_location = _cand.drop
            break
    _bad_mall_end_cache: dict[str, bool] = {}

    def _bad_mall_end(drop: Location) -> bool:
        if drop.place == Place.MALL:
            return True
        if mall_location is None:
            return False
        cached = _bad_mall_end_cache.get(drop.key)
        if cached is not None:
            return cached
        minutes = travel_minutes(mall_location, drop)
        result = minutes is not None and minutes <= settings.mall_end_near_minutes
        _bad_mall_end_cache[drop.key] = result
        return result

    mall_end_terms = []
    for day, items in by_day.items():
        if day not in settings.mall_end_avoid_days:
            continue
        last_idx, _last_cand, _ = items[-1]
        for option, ovar in option_vars[last_idx]:
            if _bad_mall_end(option.drop):
                mall_end_terms.append(ovar)

    # Early-start mall-pickup preference (SPEC §6.x, added 2026-12-06): mirrors the end-of-day
    # rule just above, but on the day's *first* item and testing its pickup instead of its
    # drop. `start_vars[first_idx]` is shared across whichever option ends up chosen (option
    # re-pick only changes pickup/drop, never this slot's own start variable), so "early" is
    # reified once per day and AND-ed with each non-mall option's own selection literal.
    early_mall_terms = []
    for day, items in by_day.items():
        first_idx, first_cand, _ = items[0]
        if first_cand.earliest_start >= settings.early_start_mall_pickup_before:
            continue
        is_early = model.NewBoolVar(f"is_early2_d{day}")
        model.Add(
            start_vars[first_idx] < settings.early_start_mall_pickup_before,
        ).OnlyEnforceIf(is_early)
        model.Add(
            start_vars[first_idx] >= settings.early_start_mall_pickup_before,
        ).OnlyEnforceIf(is_early.Not())
        for opt_num, (option, ovar) in enumerate(option_vars[first_idx]):
            if option.pickup.place == Place.MALL:
                continue
            early_penalty = model.NewBoolVar(f"early_mall2_d{day}_{opt_num}")
            model.Add(early_penalty <= ovar)
            model.Add(early_penalty <= is_early)
            model.Add(early_penalty >= ovar + is_early - 1)
            early_mall_terms.append(early_penalty)

    tier_value = sum(value_terms)
    tier2 = sum(tier2_terms) if tier2_terms else 0
    tier3 = sum(tier3_terms) if tier3_terms else 0
    idle_total = sum(idle_terms) if idle_terms else 0
    tier_mall_end = sum(mall_end_terms) if mall_end_terms else 0
    tier_early_mall = sum(early_mall_terms) if early_mall_terms else 0
    if cost_aware:
        cost_terms = (
            [_scaled(settings.solo_drive_cost_per_minute) * term for term in tier2_terms]
            + [_scaled(_CHAIN_OVERAGE_COST_PER_MINUTE) * term for term in tier3_terms]
            + [_scaled(settings.idle_cost_per_minute) * term for term in idle_terms]
            + [_scaled(settings.day_end_cost_per_minute) * term for term in day_span_terms]
            + [_scaled(_MALL_END_COST_PER_OCCURRENCE) * term for term in mall_end_terms]
            + [_scaled(_EARLY_MALL_COST_PER_OCCURRENCE) * term for term in early_mall_terms]
        )
        net_value = tier_value - (sum(cost_terms) if cost_terms else 0)
        tiers = ((net_value, False, None),)
    else:
        # SPEC §6.1/§6.2 (extended 2026-11-30): after teaching value, rule A (no long break
        # beyond one day a week) outranks alone-driving and chain-overage exactly as it does in
        # stage 1, with idle time minimised last -- the tie-break among schedules that are
        # already equally good on every rule above it. End-of-day mall-avoidance (added
        # 2026-12-04) and the early-start mall-pickup preference (added 2026-12-06) rank below
        # even idle, together, per the instructor's own ordering.
        tiers = (
            (tier_value, False, None), (tier_A, True, None), (tier2, True, None),
            (tier3, True, None), (idle_total, True, None), (tier_mall_end, True, None),
            (tier_early_mall, True, None),
        )

    # Stage 2 is cheap by construction (no circuit). Fixed 2026-12-06 (instructor report):
    # stage 1 and stage 2 used to each get a *fresh* `solver_time_limit_seconds`, as if they
    # were two independent budgets, instead of sharing one real total -- on a real week that
    # alone could put the whole solve at 2x the configured limit before either stage's own
    # per-tier overshoot even entered into it. The caller now passes what's actually left of
    # the shared total after stage 1 (`time_budget_seconds`); `_MIN_TIER_BUDGET` is still the
    # floor so a nearly-exhausted total can't starve stage 2 down to zero. "Never upgrade
    # anything" is always a feasible point (it's exactly stage 1's own solution), so stage 2's
    # own search finding nothing should not happen -- but if it ever does (a solver quirk, not
    # a model that's actually infeasible), fail safe to stage 1's schedule verbatim rather than
    # losing the whole solve to it (the job must never vanish a user's run without a usable
    # result).
    stage2_budget = (
        time_budget_seconds if time_budget_seconds is not None
        else settings.solver_time_limit_seconds
    )
    result = _run_tiers(model, tiers, max(_MIN_TIER_BUDGET, stage2_budget))
    if result.last_good_solver is None:
        return _lessons_from_stage1(winning, chain_resolved, locked_indices), True
    solver = result.last_good_solver

    lessons: list[Lesson] = []
    for day, items in by_day.items():
        for pos, (idx, cand, _) in enumerate(items):
            var = upgrade_vars[idx]
            upgraded = False if isinstance(var, int) else bool(solver.Value(var))
            # Option re-pick: whichever sibling actually won (trivially `cand` itself when
            # there was nothing else to pick from).
            chosen = cand
            for option, ovar in option_vars[idx]:
                if isinstance(ovar, int) or solver.Value(ovar):
                    chosen = option
                    break
            lesson_type = LessonType.DOUBLE if upgraded else chosen.lesson_type
            start = solver.Value(start_vars[idx])
            duration = settings.minutes_for(lesson_type) if upgraded else chosen.duration
            drop = dbl_drop[idx] if upgraded else chosen.drop
            chained = pos > 0 and chain_resolved[(items[pos - 1][0], idx)]
            lessons.append(Lesson(
                student_id=cand.student_id, day=day, start=start, end=start + duration,
                lesson_type=lesson_type, pickup=chosen.pickup, drop=drop, chained=chained,
                locked=idx in locked_indices,
            ))
    return lessons, result.possibly_nonreproducible


@dataclass
class Stage2ReflowState:
    """Everything `_solve_stage2` itself needs, captured once right after a real solve (SPEC
    §8's break-suggestion reflow simulation, added 2026-12-01) so the Review screen can ask "if
    I removed this one lesson, how would its day reflow?" without re-running stage 1. Never
    serialized or persisted (CLAUDE.md: no PII beyond what the session already holds in memory
    for the live solve), and invalidated by any manual edit (SPEC §8) since it reflects stage
    1's own schedule, not whatever the instructor has edited since."""

    winning: list[tuple[int, Candidate, int]]
    chain_resolved: dict[tuple[int, int], bool]
    stage1_nodes: list[_Node]
    settings: Settings
    travel_minutes: TravelMinutes
    location_for: LocationFor
    students_by_id: dict[str, Student]
    fairness_boost_by_student: dict[str, float] | None


def evaluate_break_removal(
    state: Stage2ReflowState, remove_idx: int,
) -> list[Lesson] | None:
    """Re-run stage 2 with the lesson at `remove_idx` (an index into `state.stage1_nodes`, i.e.
    one entry of `state.winning`) excluded, so every other lesson on its day reflows around the
    gap it leaves -- day order and chain/unchained nature stay exactly as stage 1 fixed them,
    same as any other stage 2 pass (SPEC §8's break-suggestion simulation, added 2026-12-01).
    Returns the reflowed lesson list (TEST blocks stripped, as `SolveResult.schedule` always
    is), or `None` if `remove_idx` wasn't actually scheduled."""
    filtered = [item for item in state.winning if item[0] != remove_idx]
    if len(filtered) == len(state.winning):
        return None
    # Removing a middle lesson makes its former neighbours newly adjacent -- a pair stage 1
    # never decided a chain for, since it never existed as an arc there. `chain_resolved` only
    # has entries for pairs stage 1 actually considered, so default any other pair to unchained
    # (the conservative, correct choice: a brand-new adjacency from a removal was never
    # validated as chainable, so it shouldn't be assumed to be).
    chain_resolved = defaultdict(bool, state.chain_resolved)
    lessons, _nonreproducible = _solve_stage2(
        filtered, chain_resolved, state.stage1_nodes, state.settings,
        state.travel_minutes, state.location_for, state.students_by_id,
        state.fairness_boost_by_student,
    )
    return [lesson for lesson in lessons if lesson.lesson_type != LessonType.TEST]


def solve(
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...] = (),
    on_checkpoint: Callable[[SolveResult], None] | None = None,
    driving_tests: tuple[DrivingTest, ...] = (),
    fairness_boost_by_student: dict[str, float] | None = None,
    single_variant_hint: tuple[Lesson, ...] | None = None,
    single_variant_wall_clock_cap: float | None = None,
    stage1_only: bool = False,
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
    reflow_sink: dict | None = None,
) -> SolveResult:
    """The production solver (SPEC §7): stage 1 (STANDARD-only circuit, fairness then
    alone-driving/chain-overage/idle/tie-break, lexicographically) followed by stage 2 (DOUBLE
    upgrade and re-timing, SPEC §6.3). `locked_lessons` (H4) are held exactly through both
    stages. `on_checkpoint`, if given, is called with the result-so-far after each stage 1 tier
    (using that tier's STANDARD-only schedule, before stage 2's upgrades) and once more after
    stage 2 completes -- so a caller running this as a background job can publish progress.

    `driving_tests` (SPEC §6.x): each becomes one extra locked, mall-anchored circuit node
    (`_test_lesson`) alongside `locked_lessons`, and its student(s) lose their candidates for
    the test day and every later day that week (`_parsed_without_test_followups`) before stage
    1 ever runs -- both students in a 2-student test share that one node, and never appear in
    the final schedule as a `Lesson` themselves (filtered out below); the caller still has the
    original `DrivingTest` objects (day/time/students) for display, which is all the detail a
    driving test needs.

    For `objective_mode == "cost_aware"` with no `single_variant_hint` (the normal top-level
    call), this runs exactly one legacy solve (stage 1 + 2, inlined below rather than a
    recursive call) and reuses it three ways: as cost-aware stage 1's warm-start hint, as its
    hard floor, and as the final safety comparison -- so cost-aware's own result is never worse
    than legacy's under its own formula, at the cost of exactly one extra solve on top of
    legacy's, never more (SPEC §6.2, re-simplified 2026-11-16 after the previous best-of-three
    design -- a nested legacy sub-solve inside stage 1, plus a second separate top-level legacy
    `solve()` call for the safety net -- was measured to blow up to over 20 minutes on the real
    roster). The cost-aware pass always runs after legacy, regardless of how long legacy itself
    took; `_COST_AWARE_PASS_WALL_CLOCK_CAP_SECONDS` bounds its own wall-clock safety net so one
    slow pass can't run away on its own (SPEC §6.2, re-tuned 2026-11-17).

    `single_variant_hint`, when given directly (bypassing the above), is for
    `repair_cost_aware_result`'s own short, bounded re-solves: stage 1 warm-starts from it and
    runs no legacy solve of its own at all -- the repair pass already compares its own
    before/after score, so it needs neither a floor nor a safety net here.

    `single_variant_wall_clock_cap` and `stage1_only` (added 2026-12-13, for `extension_hints`'
    quick "what if" trials): only meaningful together with `single_variant_hint`. The cap bounds
    every stage 1 tier's own real wall-clock time (not just a deterministic-time budget share,
    which a warm-started tier can still spend in full trying to prove optimality); `stage1_only`
    skips stage 2 entirely and returns stage 1's own schedule verbatim -- a trial only needs to
    know who gets newly scheduled, which stage 1 alone already decides (stage 2 only upgrades/
    re-times what stage 1 already picked, never adds or drops a student)."""
    parsed = _parsed_without_test_followups(parsed, driving_tests)
    students_by_id = {s.id: s for s in parsed.students}

    test_lessons: list[Lesson] = []
    for test in driving_tests:
        first_student = students_by_id.get(test.student_ids[0])
        mall = location_for(first_student, Place.MALL) if first_student else None
        if mall is None:
            raise RuntimeError("driving test: mall location unresolved")
        test_lessons.append(_test_lesson(test, settings, mall))
    all_locked = locked_lessons + tuple(test_lessons)

    _solve_start = time.monotonic()

    def stage1_checkpoint(solver: cp_model.CpSolver, nodes: list[_Node], tier_index: int) -> None:
        if on_checkpoint is None:
            return
        provisional = _build_result(
            [
                Lesson(
                    student_id=n.candidate.student_id, day=n.candidate.day,
                    start=solver.Value(n.start), end=solver.Value(n.start) + n.candidate.duration,
                    lesson_type=n.candidate.lesson_type, pickup=n.candidate.pickup,
                    drop=n.candidate.drop, locked=n.locked,
                )
                for n in nodes
                if solver.Value(n.scheduled) and n.candidate.lesson_type != LessonType.TEST
            ],
            parsed, settings, location_for, nodes,
            tier_index + 1, tier_index + 1, 0.0, False, driving_tests=driving_tests,
            travel_minutes=travel_minutes, fairness_boost_by_student=fairness_boost_by_student,
        )
        on_checkpoint(provisional)

    if settings.objective_mode == "cost_aware" and single_variant_hint is None:
        # The one legacy solve (SPEC §6.2): stage 1 + 2, inlined directly rather than a
        # recursive `solve()` call, so it can be reused below for the hint, the floor, and the
        # final comparison without ever running a second time.
        legacy_settings = dataclass_replace(settings, objective_mode="legacy")
        _legacy_start = time.monotonic()
        (
            legacy_stage1_result, legacy_winning, legacy_chain_resolved, legacy_nodes,
            legacy_used_floor,
        ) = _solve_stage1(
            parsed, legacy_settings, travel_minutes, location_for, all_locked,
            driving_tests=driving_tests, internal_tests=internal_tests,
            internal_test_meeting_point=internal_test_meeting_point,
        )
        if legacy_stage1_result.tiers_completed == 0 and not legacy_winning:
            raise RuntimeError("stage 1 (fairness tier) found no schedule at all")
        legacy_stage1_lessons = tuple(
            _lessons_from_stage1(legacy_winning, legacy_chain_resolved, set()),
        )
        legacy_lessons, legacy_stage2_nonreproducible = _solve_stage2(
            legacy_winning, legacy_chain_resolved, legacy_nodes, legacy_settings, travel_minutes,
            location_for, students_by_id, None,
            time_budget_seconds=legacy_settings.solver_time_limit_seconds
            - legacy_stage1_result.deterministic_time_used,
        )
        legacy_lessons = [
            lesson for lesson in legacy_lessons if lesson.lesson_type != LessonType.TEST
        ]
        legacy_result = _build_result(
            legacy_lessons, parsed, legacy_settings, location_for, legacy_nodes,
            legacy_stage1_result.tiers_completed, legacy_stage1_result.tiers_total,
            legacy_stage1_result.deterministic_time_used,
            legacy_stage1_result.possibly_nonreproducible or legacy_stage2_nonreproducible
            or legacy_used_floor,
            status="OPTIMAL" if legacy_stage1_result.all_optimal and not legacy_used_floor
            else "FEASIBLE",
            objective_gap=legacy_stage1_result.worst_gap, driving_tests=driving_tests,
            travel_minutes=travel_minutes,
        )
        _legacy_done = time.monotonic()
        logging.info(
            "solve() cost_aware: %.1fs for the one legacy solve", _legacy_done - _legacy_start,
            extra={"metric": "legacy_solve_time", "value": _legacy_done - _legacy_start},
        )

        # The cost-aware pass always gets its turn (SPEC §6.2, re-tuned 2026-11-17 after the
        # ceiling-gated version let legacy's own wall-clock variance silently skip it on the
        # real file): its own deterministic budget is `settings.solver_time_limit_seconds`,
        # never reduced by how long the mandatory legacy solve above took, and its wall-clock
        # safety net is capped at `_COST_AWARE_PASS_WALL_CLOCK_CAP_SECONDS` (tighter than the
        # generic 10x multiplier) so one slow pass can't itself run away. The result can still
        # never score worse than legacy's, both via the in-model floor and the comparison below.
        floor_value = cost_aware_score_from_lessons(
            legacy_stage1_lessons, settings, travel_minutes, fairness_boost_by_student,
        )
        stage1_result, winning, chain_resolved, stage1_nodes, used_greedy_floor = (
            _solve_stage1(
                parsed, settings, travel_minutes, location_for, all_locked,
                on_tier_done=stage1_checkpoint,
                fairness_boost_by_student=fairness_boost_by_student,
                single_variant_hint=legacy_stage1_lessons, single_variant_floor=floor_value,
                single_variant_wall_clock_cap=_COST_AWARE_PASS_WALL_CLOCK_CAP_SECONDS,
                driving_tests=driving_tests, internal_tests=internal_tests,
                internal_test_meeting_point=internal_test_meeting_point,
            )
        )
        lessons, stage2_nonreproducible = _solve_stage2(
            winning, chain_resolved, stage1_nodes, settings, travel_minutes, location_for,
            students_by_id, fairness_boost_by_student,
            time_budget_seconds=settings.solver_time_limit_seconds
            - stage1_result.deterministic_time_used,
        )
        lessons = [lesson for lesson in lessons if lesson.lesson_type != LessonType.TEST]
        cost_aware_result = _build_result(
            lessons, parsed, settings, location_for, stage1_nodes,
            stage1_result.tiers_completed, stage1_result.tiers_total,
            stage1_result.deterministic_time_used,
            stage1_result.possibly_nonreproducible or stage2_nonreproducible
            or used_greedy_floor,
            status="OPTIMAL" if stage1_result.all_optimal and not used_greedy_floor
            else "FEASIBLE",
            objective_gap=stage1_result.worst_gap, driving_tests=driving_tests,
            travel_minutes=travel_minutes, fairness_boost_by_student=fairness_boost_by_student,
        )
        _cost_aware_pass_time = time.monotonic() - _legacy_done
        logging.info(
            "solve() cost_aware: %.1fs for the cost-aware pass (stage 1 + 2)",
            _cost_aware_pass_time,
            extra={"metric": "cost_aware_pass_time", "value": _cost_aware_pass_time},
        )

        cost_aware_net_score = cost_aware_score_from_lessons(
            tuple(cost_aware_result.schedule.lessons), settings, travel_minutes,
            fairness_boost_by_student,
        )
        legacy_net_score = cost_aware_score_from_lessons(
            tuple(legacy_result.schedule.lessons), settings, travel_minutes,
            fairness_boost_by_student,
        )
        result = legacy_result if legacy_net_score > cost_aware_net_score else cost_aware_result
        chosen_winning, chosen_chain_resolved, chosen_nodes, chosen_settings = (
            (legacy_winning, legacy_chain_resolved, legacy_nodes, legacy_settings)
            if legacy_net_score > cost_aware_net_score
            else (winning, chain_resolved, stage1_nodes, settings)
        )
    else:
        stage1_result, winning, chain_resolved, stage1_nodes, used_greedy_floor = _solve_stage1(
            parsed, settings, travel_minutes, location_for, all_locked,
            on_tier_done=stage1_checkpoint, fairness_boost_by_student=fairness_boost_by_student,
            single_variant_hint=single_variant_hint,
            single_variant_wall_clock_cap=single_variant_wall_clock_cap,
            skip_remaining_tiers=stage1_only, driving_tests=driving_tests,
            internal_tests=internal_tests, internal_test_meeting_point=internal_test_meeting_point,
        )
        if stage1_result.tiers_completed == 0 and not winning:
            # Unlike stage 2, there is no earlier result to fall back to here -- and this means
            # even the greedy floor found nothing, i.e. truly no student has any schedulable
            # candidate at all.
            raise RuntimeError("stage 1 (fairness tier) found no schedule at all")

        _stage1_done = time.monotonic()
        if stage1_only:
            locked_indices = {idx for idx, node in enumerate(stage1_nodes) if node.locked}
            lessons = _lessons_from_stage1(winning, chain_resolved, locked_indices)
            stage2_nonreproducible = False
        else:
            lessons, stage2_nonreproducible = _solve_stage2(
                winning, chain_resolved, stage1_nodes, settings, travel_minutes, location_for,
                students_by_id, fairness_boost_by_student,
                time_budget_seconds=settings.solver_time_limit_seconds
                - stage1_result.deterministic_time_used,
            )
        lessons = [lesson for lesson in lessons if lesson.lesson_type != LessonType.TEST]
        _stage2_done = time.monotonic()
        logging.info(
            "solve() total: %.1fs stage 1 (incl. setup), %.1fs stage 2, %.1fs overall",
            _stage1_done - _solve_start, _stage2_done - _stage1_done, _stage2_done - _solve_start,
            extra={"metric": "simple_path_timings", "value": {
                "stage1_time": _stage1_done - _solve_start,
                "stage2_time": _stage2_done - _stage1_done,
                "overall_time": _stage2_done - _solve_start,
            }},
        )

        result = _build_result(
            lessons, parsed, settings, location_for, stage1_nodes,
            stage1_result.tiers_completed, stage1_result.tiers_total,
            stage1_result.deterministic_time_used,
            stage1_result.possibly_nonreproducible or stage2_nonreproducible or used_greedy_floor,
            status="OPTIMAL" if stage1_result.all_optimal and not used_greedy_floor else "FEASIBLE",
            objective_gap=stage1_result.worst_gap, driving_tests=driving_tests,
            travel_minutes=travel_minutes, fairness_boost_by_student=fairness_boost_by_student,
        )
        chosen_winning, chosen_chain_resolved, chosen_nodes, chosen_settings = (
            winning, chain_resolved, stage1_nodes, settings,
        )

    if reflow_sink is not None:
        reflow_sink["state"] = Stage2ReflowState(
            winning=chosen_winning, chain_resolved=chosen_chain_resolved,
            stage1_nodes=chosen_nodes, settings=chosen_settings, travel_minutes=travel_minutes,
            location_for=location_for, students_by_id=students_by_id,
            fairness_boost_by_student=fairness_boost_by_student,
        )
    if on_checkpoint is not None:
        on_checkpoint(result)
    return result


def repair_cost_aware_result(
    result: SolveResult,
    parsed: ParseResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    location_for: LocationFor,
    locked_lessons: tuple[Lesson, ...] = (),
    driving_tests: tuple[DrivingTest, ...] = (),
    fairness_boost_by_student: dict[str, float] | None = None,
    repair_time_limit_seconds: int = 8,
    max_repair_attempts: int = 5,
    max_total_repair_seconds: float = 90.0,
) -> SolveResult:
    """SPEC §6.2 repair pass (added 2026-11-16, re-budgeted the same day after it was measured
    to blow up to hours on real data -- see below): for each zero-lesson student reported
    NOT_WORTH_THE_COST whose cheapest STANDARD candidate would still have positive net value
    under this run's own cost-aware formula, force that one lesson in (as an extra locked
    lesson, SPEC H4) and re-solve briefly, warm-started from the current schedule; keep the
    repaired result only if its net score actually improves on the original. A no-op outside
    `objective_mode == "cost_aware"`.

    Distinguishes a genuine search gap (the repair finds a better schedule -- the original
    solve just didn't look hard enough) from a real capacity conflict (the repair can't beat
    the original, because giving that student a lesson genuinely costs more elsewhere than it
    themselves are worth, e.g. the only slot available displaces an already-chained sequence).

    Each attempt calls `solve()` with `single_variant_hint` set, so it runs exactly one short,
    warm-started fairness-tier search and no legacy solve of its own at all (not best-of-three
    plus a nested legacy sub-solve plus a top-level legacy safety net, which is what the first
    version of this function did -- each attempt was then several full solves deep, and
    measured to run for hours on the real roster). `max_repair_attempts` and
    `max_total_repair_seconds` cap the worst case explicitly: at most that many dropped students
    are tried, and the loop stops (keeping whatever it already found) once the wall-clock budget
    is spent."""
    if settings.objective_mode != "cost_aware":
        return result

    candidates = build_candidates(
        parsed, settings, location_for, lesson_types=(LessonType.STANDARD,),
    )
    by_student: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        by_student[candidate.student_id].append(candidate)

    best_result = result
    best_score = cost_aware_score_from_lessons(
        tuple(result.schedule.lessons), settings, travel_minutes, fairness_boost_by_student,
    )
    repair_settings = dataclass_replace(
        settings, solver_time_limit_seconds=repair_time_limit_seconds,
    )

    started = time.monotonic()
    attempts = 0
    for item in result.unscheduled:
        if item.reason != "NOT_WORTH_THE_COST":
            continue
        if attempts >= max_repair_attempts:
            break
        if time.monotonic() - started >= max_total_repair_seconds:
            break
        options = by_student.get(item.student_id, ())
        if not options:
            continue
        attempts += 1
        # The cheapest-looking option: earliest day, earliest start -- not a guarantee of the
        # true optimum (that's what re-solving is for), just a reasonable single pick so this
        # stays a "brief" repair (one extra solve per dropped student, not one per option).
        candidate = min(options, key=lambda c: (c.day, c.earliest_start))
        forced = Lesson(
            student_id=candidate.student_id, day=candidate.day, start=candidate.earliest_start,
            end=candidate.earliest_start + candidate.duration, lesson_type=LessonType.STANDARD,
            pickup=candidate.pickup, drop=candidate.drop, locked=True,
        )
        repaired = solve(
            parsed, repair_settings, travel_minutes, location_for,
            locked_lessons=locked_lessons + (forced,), driving_tests=driving_tests,
            fairness_boost_by_student=fairness_boost_by_student,
            single_variant_hint=tuple(best_result.schedule.lessons),
        )
        repaired_score = cost_aware_score_from_lessons(
            tuple(repaired.schedule.lessons), settings, travel_minutes, fairness_boost_by_student,
        )
        if repaired_score > best_score:
            best_score = repaired_score
            best_result = repaired

    return best_result


def _build_result(
    lessons: list[Lesson],
    parsed: ParseResult,
    settings: Settings,
    location_for: LocationFor,
    stage1_nodes: list[_Node],
    tiers_completed: int,
    tiers_total: int,
    deterministic_time_used: float,
    possibly_nonreproducible: bool,
    status: str = "FEASIBLE",
    objective_gap: float = 0.0,
    driving_tests: tuple[DrivingTest, ...] = (),
    travel_minutes: TravelMinutes | None = None,
    fairness_boost_by_student: dict[str, float] | None = None,
) -> SolveResult:
    """The schedule and unscheduled report (SPEC §7: a student is unscheduled only if they end
    up with zero lessons, across either type). SPEC §6.x: a driving-test student with zero
    *regular* lessons this week is never given an ordinary unscheduled reason -- "no lesson
    because of a test" isn't a scheduling failure, so it gets its own `HAS_TEST` reason instead,
    for the caller to render as "טסט השבוע" rather than a failure message. `travel_minutes` is
    only needed for cost_aware's own NOT_WORTH_THE_COST vs NO_FREE_SLOT split (SPEC §7,
    2026-11-17); omit it for legacy, where that split never triggers."""
    scheduled_student_ids = {lesson.student_id for lesson in lessons}
    node_student_ids = {n.candidate.student_id for n in stage1_nodes}
    test_student_ids = {sid for test in driving_tests for sid in test.student_ids}

    unscheduled: list[Unscheduled] = []
    for student in sorted(parsed.students, key=lambda s: s.id):
        if student.id in scheduled_student_ids:
            continue
        if student.id in test_student_ids:
            unscheduled.append(Unscheduled(student.id, HAS_TEST_REASON, ""))
            continue
        has_model_candidate = student.id in node_student_ids
        reason, detail = _unscheduled_reason_for_student(
            student, settings, location_for, has_model_candidate, stage1_nodes, lessons,
            travel_minutes, fairness_boost_by_student,
        )
        unscheduled.append(Unscheduled(student.id, reason, detail))

    return SolveResult(
        schedule=Schedule(tuple(lessons)),
        status=status,
        objective_gap=objective_gap,
        unscheduled=tuple(unscheduled),
        tiers_completed=tiers_completed,
        tiers_total=tiers_total,
        deterministic_time_used=deterministic_time_used,
        possibly_nonreproducible=possibly_nonreproducible,
    )
