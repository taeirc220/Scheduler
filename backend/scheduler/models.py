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


class LessonType(StrEnum):
    """SPEC §3.1. Durations are settings, not constants; see `Settings.minutes_for`. `TEST`
    (SPEC §6.x, added 2026-11-11) marks a driving-test block's synthetic circuit node -- never
    a real, billable lesson, never upgraded/re-timed by stage 2, never counted in H3's per-
    student-day cap or the fairness tier. `INTERNAL_TEST` ("טסט פנימי", SPEC §6.7, added
    2026-11-27) is the opposite: a real session under the student's own ID, counted exactly
    like a regular lesson (H3/H7/H8, fairness) -- it just has a fixed 100-minute shape (75
    teaching + a 25-minute test at a fixed meeting point) and is never chained on either side."""

    STANDARD = "STANDARD"
    DOUBLE = "DOUBLE"
    TEST = "TEST"
    INTERNAL_TEST = "INTERNAL_TEST"


class LessonTypeMode(StrEnum):
    """SPEC §5.1/§6.3: a required per-student lesson-type stage -- set on the Requests screen,
    remembered across weeks by student ID (2026-11-11). Three fixed stages, no "automatic" any
    more (removed 2026-11-26: with every type fixed, there is nothing left to decide at solve
    time). `STANDARD_ONLY` (the default for a student with no saved stage, SPEC §6.3) means
    every lesson is STANDARD. `DOUBLE_ONLY` means stage 1 builds that student's candidates as
    80-minute DOUBLE directly; if no DOUBLE candidate fits, the student is unscheduled, never
    silently downgraded to STANDARD. `TRANSITIONING` ("מעבר לכפול"): that student's
    chronologically *first* lesson this week is STANDARD and every later one is DOUBLE (a
    single lesson is always STANDARD) -- modelled directly in stage 1 (both candidate types,
    DOUBLE allowed only on a day after that student's own STANDARD day), not decided by stage
    2's (now-removed) automatic-upgrade logic."""

    STANDARD_ONLY = "STANDARD_ONLY"
    TRANSITIONING = "TRANSITIONING"
    DOUBLE_ONLY = "DOUBLE_ONLY"


_STANDARD_DROP = {Place.HOME: Place.HOME, Place.MALL: Place.MALL, Place.SCHOOL: Place.HOME}
_DOUBLE_DROP = {Place.HOME: Place.MALL, Place.MALL: Place.HOME, Place.SCHOOL: Place.MALL}


def drop_place_for(lesson_type: LessonType, pickup_place: Place) -> Place | None:
    """The required drop-off place for a lesson of this type, picked up at this place (SPEC
    §3.1, A1/A2). `None` means this pickup place isn't legal for this type -- shared by
    `rules.validate()`'s shape check and the solver's candidate generation, so the rule is
    defined once.

    STANDARD: home -> home, mall -> mall, school -> home (the instructor's correction: not
    school -> school). DOUBLE: home -> mall, mall -> home, school -> mall. `INTERNAL_TEST`
    (SPEC §6.7) always uses DOUBLE's own table -- "whatever their stage", the instructor's own
    words. Every pickup place is legal for both types now; `None` is currently unreachable but
    kept for a future place this mapping doesn't cover."""
    table = _STANDARD_DROP if lesson_type == LessonType.STANDARD else _DOUBLE_DROP
    return table.get(pickup_place)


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
    # Default STANDARD_ONLY (SPEC §6.3, redefined 2026-11-26 -- no "automatic" stage any more):
    # a student with no saved stage defaults here and is highlighted on the Requests screen so
    # the instructor confirms them.
    lesson_type_mode: LessonTypeMode = LessonTypeMode.STANDARD_ONLY
    # "חובה לשבץ" (SPEC §6.2, added 2026-11-18): session-only, never remembered across weeks
    # (unlike lesson_type_mode) -- applied fresh from session.must_schedule_students on every
    # solve via _effective_parsed(). Modelled as the solver's own highest-priority objective
    # tier, above the fairness tier, never a hard constraint, so a solve can never fail outright
    # over it -- a forced student who truly can't be placed is just unscheduled, with a reason.
    must_schedule: bool = False
    # SPEC §6.5 (2026-11-25): a driving-test student entered by free-text name on the Tests
    # screen, not from the uploaded roster -- a student who already knows their test day often
    # never submits availability at all. Session-only, created on demand by add_driving_test and
    # cleared with the test(s) that reference it (session.walk_in_test_students); has no windows
    # unless the instructor later adds one some other way, so it naturally gets no regular
    # lesson unless one is placed for it (SPEC §6.5's "lesson before the test"). Never appears on
    # the Requests screen or in the uploaded-roster's own student list -- only merged in for
    # solving/review/export via main.py's _effective_parsed().
    walk_in_test: bool = False
    # Max regular sessions per week (SPEC §6.1/H8, added 2026-11-26): a per-student cap on the
    # Requests screen, session-only like must_schedule (never remembered across weeks). Default
    # 1 -- most students take one lesson a week; the instructor raises it by hand for anyone who
    # needs more. A driving test's own block (including its pre-test lesson) never counts toward
    # this -- it isn't a regular lesson in schedule.lessons at all by the time validate() or the
    # solver's own per-student count ever sees it.
    max_sessions_per_week: int = 1

    @property
    def options(self) -> tuple[Option, ...]:
        return merge_windows(self.windows)


@dataclass(frozen=True)
class WorkingRange:
    """One time range on one day -- today only used for a *blocked* range (SPEC §5.1
    `working_hours`'s `blocked`), a gap (e.g. a lunch break) a lesson's full interval must never
    overlap, regardless of where its start/end otherwise fall."""

    start: int
    end: int


@dataclass(frozen=True)
class DayHours:
    """One day's working hours (SPEC §5.1/§6.1 H6, redefined 2026-11-14). Every lesson,
    including a chained lesson's first leg, must START at or after `earliest_start` AND END at
    or before `latest_end` -- both bounds apply (a DOUBLE ending at 19:00 must start by 17:40
    if `latest_end` is 19:00). `blocked` ranges are separate, explicit gaps (e.g. a lunch
    break) the lesson's full interval must never overlap, independent of the start/end bounds
    above."""

    earliest_start: int
    latest_end: int
    blocked: tuple[WorkingRange, ...] = ()


@dataclass(frozen=True)
class Settings:
    """Per-run settings (SPEC §5.1). `working_hours` is a required input, not a default (§2):
    a day missing from it is a day off."""

    working_hours: dict[int, DayHours]
    # SPEC §2/§5.1/§7 (added 2026-12-16, instructor report): this week's own explicit "לא עובד
    # ביום הזה" cancellations -- a cancelled day is already absent from `working_hours` (same
    # structural effect as a day off by default, e.g. Friday disabled), so this changes no
    # scheduling behaviour at all; it only lets the solver's own unscheduled-reason messaging
    # (`_day_closure_note`) tell "cancelled this week" apart from "not worked by default."
    cancelled_days: frozenset[int] = frozenset()
    standard_minutes: int = 60
    double_minutes: int = 80
    time_step_minutes: int = 5
    transfer_target_minutes: int = 7
    transfer_max_minutes: int = 10
    pickup_buffer_minutes: int = 0
    # H2 mall handover (SPEC §6.1, added 2026-11-25): when the previous lesson's drop and this
    # one's pickup are the *same place* (no driving needed between them -- typically two
    # consecutive mall lessons, or a lesson right next to a driving-test block at the mall), the
    # minimum gap is this setting instead of the usual drive time (which would otherwise be 0).
    # Still an unchained pair (H2), never counted as driving-alone time.
    handover_break_minutes: int = 5
    # H7 Daily session cap (SPEC §6.1, added 2026-11-25). Hard: at most
    # max_sessions_per_day_exception (8) sessions on any one day, and at most
    # max_days_at_exception (1) day in the week may actually reach that exception level (every
    # other day is capped at max_sessions_per_day, 7). Soft: the solver also minimises sessions
    # beyond ideal_sessions_per_day (6) on any day, ranked right after fairness (and must-
    # schedule) -- so it spreads lessons across days rather than dropping them; a 7th lesson is
    # still better than no lesson. A driving-test block (§6.5) counts as one session per student
    # in it (a pair test counts as two, a single-student test as one).
    ideal_sessions_per_day: int = 6
    max_sessions_per_day: int = 7
    max_sessions_per_day_exception: int = 8
    max_days_at_exception: int = 1
    # Rule A (SPEC §6.1, added 2026-11-28). Soft: minimise the number of days beyond
    # max_days_with_long_break (1) that contain any gap longer than long_break_minutes (30)
    # between two sessions (a chained leg is never long; a same-place handover almost never is).
    # Ranked right after fairness/must-schedule, above ideal_sessions_per_day's own spreading
    # tier (tier_sessions) -- so the solver would rather add a 7th session on a day than let a
    # second day acquire a long break, but would rather spread sessions than let a break grow
    # long in the first place.
    long_break_minutes: int = 30
    max_days_with_long_break: int = 1
    # Display-only (SPEC §10, added 2026-11-26): a solo drive longer than this many minutes is
    # highlighted in red on the Review screen and in the export's "נסיעה לבד לפני האיסוף" column
    # -- never a rule, just a visual flag for the instructor to notice a long alone-drive.
    long_solo_drive_minutes: int = 14
    travel_time_scale: float = 1.0
    # Raised from 60 to 90 (option D, instructor decision 2026-12-08): a real week (28 students)
    # measured at 147.5s total wall-clock against a 60s budget here, well under the ~5-minute
    # target -- moderately raising this gives the remaining-tiers pool (and tier2/tier3's own
    # shares of it, see solver.py's `_TIER2_MAX_BUDGET_SHARE`) more real room without risking
    # that target, since actual usage scales with the budget, not the worst-case wall-clock caps.
    solver_time_limit_seconds: int = 90
    # Driving tests (SPEC §6.x, added 2026-11-11; timing redefined 2026-11-14): per-student
    # lesson time before the test, the wait between the last pre-test lesson and the test
    # itself, and the time from the test's start until the drop-off at the mall (covering the
    # test and the drive back together, not as separate figures).
    test_lesson_minutes: int = 40
    test_wait_minutes: int = 10
    test_after_minutes: int = 45
    # Internal tests (SPEC §6.7, added 2026-11-27): total session length and the test portion
    # of it; the teaching portion (internal_test_lesson_minutes) is the difference, split
    # between the drive to and from the fixed meeting point around the test.
    internal_test_total_minutes: int = 100
    internal_test_duration_minutes: int = 25
    # Cost-aware objective (SPEC §6.2, added 2026-11-16): "legacy" keeps the original
    # maximise-count-then-tidy objective unchanged; "cost_aware" weighs each lesson's teaching
    # value against the dead time it costs (driving alone, idle waiting, a later day-end), so a
    # lesson is only scheduled when it's worth that cost. Values are in minutes; the cost
    # settings are "how many minutes of teaching value one minute of X costs" -- see
    # solver.py's _OBJECTIVE_SCALE for how these are turned into CP-SAT integer coefficients.
    objective_mode: str = "legacy"  # "legacy" | "cost_aware"
    solo_drive_cost_per_minute: float = 2.0
    idle_cost_per_minute: float = 0.3
    # Deliberately small (SPEC §6.2): charged on each day's own span (last lesson's end minus
    # first lesson's start, not absolute clock time -- absolute time would make a lesson's
    # mere availability-driven lateness count against it, not just how much the schedule itself
    # stretches the day), so a lesson appended with zero added dead time is always worth
    # scheduling: duration * (1 - day_end_cost_per_minute) > 0 for any value below 1.0.
    day_end_cost_per_minute: float = 0.08
    # Within-week fairness: each student's k-th lesson this week is worth
    # fairness_decay_per_lesson^(k-1) of their first -- "everyone gets a first lesson before
    # anyone gets a second" emerges as a strong soft preference, not a hard rule (so it still
    # yields when a first lesson's own cost is genuinely prohibitive -- SPEC: "not at any
    # price" applies to firsts too).
    fairness_decay_per_lesson: float = 0.55
    # Cross-week fairness: a student's value this week is boosted by this fraction for every
    # consecutive week they had zero lessons, capped at fairness_boost_max, so the same
    # structurally-expensive-to-reach student doesn't become a permanent write-off.
    fairness_boost_per_missed_week: float = 0.15
    fairness_boost_max: float = 1.0
    # End-of-day traffic preference (SPEC §6.x, added 2026-12-04): soft, ranked below fairness,
    # compact days, alone-driving and idle (it only breaks ties among otherwise-equal options).
    # On these days (0=Sunday by this dataclass's own working_hours convention, 3=Wednesday),
    # prefer the day's *last* lesson not to end at the mall or at a student's home within
    # mall_end_near_minutes of it -- a DOUBLE from home/school always ends at the mall, so this
    # in practice prefers ending with a STANDARD (or a mall-start DOUBLE) at a home far enough
    # from the mall.
    mall_end_avoid_days: tuple[int, ...] = (0, 3)
    mall_end_near_minutes: int = 10
    # Early-start mall-pickup preference (SPEC §6.x, added 2026-12-06, instructor report): soft,
    # ranked at the bottom alongside the end-of-day preference above -- it only breaks ties
    # among otherwise-equal options. On any day whose first lesson starts before this clock
    # time, prefer that lesson's pickup to be the mall (קניון איילון) over a home or school
    # pickup, so the instructor's own first drive of the day is more likely to start from a
    # predictable, central place.
    early_start_mall_pickup_before: int = 9 * 60 + 30

    def minutes_for(self, lesson_type: LessonType) -> int:
        if lesson_type == LessonType.INTERNAL_TEST:
            return self.internal_test_total_minutes
        return self.standard_minutes if lesson_type == LessonType.STANDARD else self.double_minutes

    def hours_for(self, day: int) -> DayHours | None:
        return self.working_hours.get(day)

    @property
    def internal_test_lesson_minutes(self) -> int:
        """SPEC §6.7: the teaching portion of an internal-test session, split between the drive
        to and from the fixed meeting point around the 25-minute test itself."""
        return self.internal_test_total_minutes - self.internal_test_duration_minutes


@dataclass(frozen=True)
class Location:
    """A pickup or drop point used by a lesson.

    `key` identifies the point for the routing provider / test doubles (e.g. a student ID plus
    place, or a Places-list entry); it is never an address (CLAUDE.md). `verified` is H5's
    verified-location flag (SPEC §6.1): a lesson may only use a `Location` with `verified=True`.
    """

    place: Place
    key: str
    verified: bool = True


@dataclass(frozen=True)
class Lesson:
    """One scheduled lesson (SPEC §6). `chained` marks a lesson whose first leg (H2) carries the
    previous student to their drop-off; `end` is this lesson's own end, including that leg.
    `test_session_count` (SPEC §6.5, added 2026-12-04): 0 for every ordinary lesson; for a
    driving-test block (`LessonType.TEST`) specifically, the number of real students folded into
    it (1 or 2) -- day/week metrics (day_metrics.py) need this to credit each one's own 40-minute
    pre-test lesson as teaching time, and it isn't recoverable from this lesson's own
    `student_id` (a synthetic sentinel, not a real student).

    `override_codes` (SPEC §6.1/§8, added 2026-12-13): the rule codes the instructor confirmed
    breaking when manually scheduling this lesson (add/move/swap/type-change) -- empty for every
    lesson the solver placed itself, or a manual edit that broke no rule. `validate()` downgrades
    a matching issue to a warning rather than blocking (never for `H2_OVERLAP`, the one rule that
    can never be overridden), and this lesson stays locked so a later re-solve keeps it exactly,
    override included."""

    student_id: str
    day: int
    start: int
    end: int
    lesson_type: LessonType
    pickup: Location
    drop: Location
    chained: bool = False
    locked: bool = False
    test_session_count: int = 0
    override_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Schedule:
    lessons: tuple[Lesson, ...]


@dataclass(frozen=True)
class DrivingTest:
    """One driving test (SPEC §6.x, added 2026-11-11; timing redefined 2026-11-14): entered by
    the instructor before Solve, for 1 or 2 students who share one physical block. The
    instructor picks both students up together at the mall and both stay in the car for the
    whole block (pre-test lessons back to back, then a wait, then the test itself and the drive
    back), even though only one of them is actually being taught or examined at any given
    moment -- so for a 2-student test, the block's start/end are the *same* for both students,
    not two separate half-length blocks. `student_ids` is 1 or 2 student IDs; the instructor's
    own licensing-office-fixed schedule, so the block itself may fall outside working hours or
    either student's own windows (flagged with a warning, SPEC §6.x -- never an error)."""

    day: int
    test_start: int
    student_ids: tuple[str, ...]

    def block_start(self, settings: "Settings") -> int:
        return (
            self.test_start - settings.test_wait_minutes
            - settings.test_lesson_minutes * len(self.student_ids)
        )

    def block_end(self, settings: "Settings") -> int:
        return self.test_start + settings.test_after_minutes


@dataclass(frozen=True)
class InternalTestOption:
    """One offered (day, exact test start) for an internal test (SPEC §6.7, added 2026-11-27):
    the other instructor's own fixed schedule returns these, after our instructor sends him
    the student's windows -- the solver picks at most one, whichever fits the week best."""

    day: int
    test_start: int


@dataclass(frozen=True)
class InternalTest:
    """SPEC §6.7 (added 2026-11-27): one student's internal test ("טסט פנימי"), entered as one
    or more offered options on/near the Tests screen -- one per student per week. Unlike
    `DrivingTest`, this is a real session under the student's own ID (100 minutes: 75 teaching
    + a 25-minute test at the fixed meeting point), counted like any other lesson for H3/H7/H8
    and fairness; modelled as extra stage-1 candidates, one per offered option, not a locked
    sentinel node."""

    student_id: str
    options: tuple[InternalTestOption, ...]


@dataclass(frozen=True)
class Issue:
    """A validation problem. Carries location only, never personal details (CLAUDE.md).

    `dropped` names what the parser removed because of this issue: "student", "window",
    "tag", "text" or "column". The UI lists every such item and blocks Solve until the
    instructor acknowledges them (SPEC §4).

    `day` (added 2026-12-13, manual-edit overrides, SPEC §8): set on a day-level issue that
    has no single `student_id` to key off (H7's two daily-session-cap codes) -- lets a caller
    match such an issue to a specific day's override the same way `student_id` lets it match a
    per-student one. `None` for every other issue; redundant there (the day is already in
    `detail`) so it isn't filled in just for completeness.
    """

    severity: Severity
    code: str
    row: int | None = None
    column: str | None = None
    student_id: str | None = None
    detail: str = ""
    dropped: str | None = None
    day: int | None = None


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


# Reason codes for an unscheduled student (SPEC §7), in the order they're checked: the most
# specific structural reason wins; NO_FREE_SLOT (legacy objective) or NOT_WORTH_THE_COST
# (cost_aware objective, SPEC §6.2, added 2026-11-16) is the catch-all once every other one is
# ruled out -- a real, otherwise-feasible candidate existed but lost, either to higher-value
# lessons (legacy) or because its own cost outweighed its value (cost_aware). DRIVE_TIME_UNKNOWN
# (added 2026-12-11, instructor report) is checked first among these last two: a candidate that
# reached the model but whose only real placements all depend on a travel-time pair the matrix
# call never resolved -- read identically to NO_FREE_SLOT by the solver itself (both look like
# "the model had it, but it didn't win"), so this is what tells the instructor apart whether
# that is really a missing-data problem rather than congestion.
UNSCHEDULED_REASONS = (
    "NO_AVAILABILITY",
    "WINDOW_TOO_SHORT",
    "ADDRESS_MISSING_OR_FAILED",
    "PLACE_UNRESOLVED",
    "LOCATION_UNVERIFIED",
    # DAY_BLOCKED_OR_OFF (added 2026-12-13, instructor report): a specialisation of
    # OUTSIDE_WORKING_HOURS, checked at the same point -- every one of the student's real
    # candidates failed on working hours specifically because their only day(s) are either not
    # worked this week (off) or entirely blocked out (blocked_ranges), not merely a window that
    # misses narrower-than-offered hours. Told apart because the fix is different (confirm the
    # day/unblock it, not just widen hours).
    "DAY_BLOCKED_OR_OFF",
    "OUTSIDE_WORKING_HOURS",
    "DRIVE_TIME_UNKNOWN",
    "NO_FREE_SLOT",
    "NOT_WORTH_THE_COST",
)

# Not part of the structural cascade above: a driving-test student with zero regular lessons
# this week (SPEC §6.x) short-circuits straight to this reason instead, since it isn't a
# scheduling failure at all -- the caller renders it as "טסט השבוע", not a failure message.
HAS_TEST_REASON = "HAS_TEST"

# Also not part of the cascade: set only by the instructor accepting a Review-screen long-break
# suggestion (SPEC §8, added 2026-11-30) -- a manual removal, never something the solver itself
# decides, so it's deliberately excluded from UNSCHEDULED_REASONS above.
REMOVED_TO_COMPACT_DAY_REASON = "REMOVED_TO_COMPACT_DAY"

# Also not part of the cascade, and not a solver decision at all (added 2026-12-13, instructor
# report): main.py overrides the solver's own NO_AVAILABILITY to this, after the fact, only
# when the instructor turned off *every* window a student submitted on the Requests screen
# (session.disabled_windows) -- an intentional exclusion (e.g. the student already got a lesson
# outside the system this week), not a scheduling failure. Shown in its own collapsed group,
# never counted in the Review screen's failure banner/count (SPEC §7/§8). `NO_AVAILABILITY`
# itself stays reserved for a student who truly submitted zero windows.
MANUALLY_REMOVED_REASON = "MANUALLY_REMOVED"


@dataclass(frozen=True)
class Unscheduled:
    """A student with zero scheduled lessons, with the reason (SPEC §7). `detail` is a plain-
    Hebrew elaboration, built only from data already computed for candidate generation -- never
    a new rule (added 2026-12-11, instructor report): which place kind ("mall"/"school") for
    `PLACE_UNRESOLVED`; the offered window(s) for `OUTSIDE_WORKING_HOURS`; the lesson type and
    stage for `WINDOW_TOO_SHORT`; a fixed congestion note for `NO_FREE_SLOT`. Empty for every
    other reason, including `DRIVE_TIME_UNKNOWN` (the reason label itself says enough)."""

    student_id: str
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class SolveResult:
    """The solver's output (SPEC §7): the schedule, its optimisation status and gap, and every
    unscheduled student (zero lessons) with a reason. `status` is "OPTIMAL" or "FEASIBLE".
    `tiers_completed` is how many of stage 1's objective tiers actually reached a usable
    (`OPTIMAL`/`FEASIBLE`) result, out of `tiers_total` (stage 2's DOUBLE-upgrade pass is not
    counted here -- it's cheap enough to always complete). A tier that ran out of budget before
    reaching even `FEASIBLE` is *skipped*, not fatal to the ones ranked below it (2026-12-08,
    instructor decision) -- so `tiers_completed` counts successes, not the length of an
    unbroken leading run; the returned schedule reflects every tier that did succeed, whatever
    its position. `tiers_total` varies by settings
    (legacy vs. cost_aware have different tier counts, and "חובה לשבץ"/internal tests add a tier
    ahead of fairness only when at least one applies) -- fixed bug, 2026-11-30: the exported run
    details used to hardcode "out of 5", which could read as more or fewer tiers than this run
    actually had. `deterministic_time_used` is the summed deterministic
    time (CP-SAT's own stable unit, not wall-clock) across every tier that ran -- the reliable
    number for comparing solver changes; wall-clock varies with machine load and should only be
    recorded alongside it in the run log (§10), never compared across runs on its own.
    `possibly_nonreproducible` is True if some tier was cut short by its wall-clock safety net
    (SPEC §11) rather than by its deterministic budget -- a sign the machine was under unusual
    load or stalled, so re-running the same input and settings might not give the same result."""

    schedule: Schedule
    status: str
    objective_gap: float
    unscheduled: tuple[Unscheduled, ...]
    tiers_completed: int = 6
    tiers_total: int = 5
    deterministic_time_used: float = 0.0
    possibly_nonreproducible: bool = False
