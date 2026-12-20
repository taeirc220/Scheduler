"""In-memory session state for the local, single-user v1 app (SPEC §11's hosting decision):
one instructor's upload, acknowledgements, working hours and solve job, held in server memory
only -- never persisted to disk, never shared across users, since v1 has exactly one (the
developer, operating the app on the instructor's behalf, §11)."""

import os
import threading
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from scheduler.fairness_state import FairnessState, load_fairness_state
from scheduler.lesson_type_prefs import load_lesson_type_modes
from scheduler.models import (
    DrivingTest,
    InternalTest,
    Lesson,
    LessonTypeMode,
    ParseResult,
    Schedule,
    SolveResult,
    Student,
    Window,
    WorkingRange,
)
from scheduler.places import PlaceEntry, load_places
from scheduler.routing import HomeResolution, PlaceResolution, WeekRouting

# SPEC §5.1/H6 (redefined 2026-11-14): the instructor's default per-day earliest *start* of the
# first lesson and latest *end* of the last lesson (a `WorkingRange`'s start/end fields hold
# earliest_start/latest_end here, not one lesson's own start/end), before this run's blocked
# ranges are applied. Friday isn't in here -- it's off unless the Friday toggle is on
# (session.friday_enabled).
DEFAULT_WORKING_HOURS: dict[int, WorkingRange] = {
    # 07:45-19:00 (changed 2026-11-28, instructor request; previously 07:00-20:00).
    day: WorkingRange(7 * 60 + 45, 19 * 60) for day in range(5)  # Sunday-Thursday
}


def next_sunday() -> date:
    """SPEC §2 step 5: the week-start date picker's own default -- today if it's a Sunday,
    otherwise the next one (Python's `weekday()` is Monday=0, so Sunday=6)."""
    today = date.today()
    days_ahead = (6 - today.weekday()) % 7
    return today + timedelta(days=days_ahead)

# The Places list (SPEC §5.2) is the one thing here actually persisted to disk, since it's
# non-personal (place IDs, aliases, addresses of schools/the mall -- never a student's own
# data). Lives outside the repo tree's tracked files (.gitignore's `data/`), overridable for
# tests/alternate setups via PLACES_FILE.
PLACES_FILE = Path(os.environ.get(
    "PLACES_FILE", Path(__file__).resolve().parents[2] / "data" / "places.json",
))

# SPEC §5.2/§8 (added 2026-11-28, instructor report): a timestamped copy of places.json as it
# stood right before each overwrite, kept outside the repo tree entirely (same real-data home
# as C:\SchedulerData's own roster uploads) -- an accidental overwrite (confirmed to have
# happened twice: a test that forgot to redirect PLACES_FILE) is otherwise unrecoverable, since
# save_places() has no version history of its own. Overridable the same way, so a test redirects
# it alongside PLACES_FILE and never touches the real backup folder either.
PLACES_BACKUP_DIR = Path(os.environ.get("PLACES_BACKUP_DIR", r"C:\SchedulerData\backups"))

# Per-student lesson-type preference (SPEC §5.1/§6.3, 2026-11-11): ID-only and non-personal, so
# it persists the same way -- same `data/` directory, same .gitignore coverage, overridable for
# tests via LESSON_TYPE_MODES_FILE.
LESSON_TYPE_MODES_FILE = Path(os.environ.get(
    "LESSON_TYPE_MODES_FILE",
    Path(__file__).resolve().parents[2] / "data" / "lesson_type_modes.json",
))

# The production objective (SPEC §6.2, default reverted 2026-11-18): "legacy". The "cost_aware"
# ("light" profile) objective remains in the code as an experimental, opt-in-only setting via
# this env var -- never a screen the instructor sees. On the real roster's real file (107
# candidates), its warm-started stage-1 pass does not reach FEASIBLE within its wall-clock cap
# even after fixing the hint/floor formula mismatch (see `cost_aware_score_from_lessons`'s
# docstring), so it isn't ready for day-to-day use; see SPEC §6.2's "Known limits" note.
OBJECTIVE_MODE = os.environ.get("OBJECTIVE_MODE", "legacy")
LIGHT_PROFILE_OVERRIDES = {
    "solo_drive_cost_per_minute": 1.0, "idle_cost_per_minute": 0.15,
    "day_end_cost_per_minute": 0.05,
}


def default_settings_overrides() -> dict:
    """The objective_mode (and, for cost_aware, the cost weights) every solve -- the main one
    and the 50/50 comparison alike, since both build their Settings from this same function --
    uses by default (SPEC §6.2)."""
    if OBJECTIVE_MODE == "cost_aware":
        return {"objective_mode": "cost_aware", **LIGHT_PROFILE_OVERRIDES}
    return {"objective_mode": OBJECTIVE_MODE}

# Cross-week fairness rotation state (SPEC §6.2, added 2026-11-16): ID-only and non-personal
# (a student ID and a missed-week count), same persistence basis as the two files above.
FAIRNESS_STATE_FILE = Path(os.environ.get(
    "FAIRNESS_STATE_FILE",
    Path(__file__).resolve().parents[2] / "data" / "schedule_fairness_state.json",
))

# Monthly Routes matrix element counter (SPEC §9, added 2026-12-20, instructor report): one
# running integer total per calendar month, same non-personal basis as the file above.
MATRIX_USAGE_FILE = Path(os.environ.get(
    "MATRIX_USAGE_FILE",
    Path(__file__).resolve().parents[2] / "data" / "matrix_usage.json",
))

# "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16, instructor report): locked days/lessons and
# their "נשלח" marks, for exactly one week at a time -- holds phone/name (for re-matching, never
# an address, CLAUDE.md), so it lives outside the repo tree entirely, same real-data home as the
# roster uploads themselves (C:\SchedulerData), never under `data/` like the three files above.
WEEK_LOCK_FILE = Path(os.environ.get("WEEK_LOCK_FILE", r"C:\SchedulerData\week_lock.json"))


@dataclass
class Session:
    parsed: ParseResult | None = None
    validation_acknowledged: bool = False
    # Per-window on/off toggles (SPEC §2), keyed by student_id -- a student with no entry here
    # has every window enabled, so this only needs to hold what's been turned off. The solver
    # decides lesson count and type itself (§6.3); there is no per-student request count.
    disabled_windows: set[tuple[str, int]] = field(default_factory=set)  # (student_id, index)
    # "חובה לשבץ" (SPEC §6.2, added 2026-11-18): a per-student "must schedule" toggle on the
    # Requests screen. Unlike lesson_type_modes below, this is this run's own input, not a
    # weeks-long student trait -- starts empty each week and is cleared by reset(), never
    # persisted to disk.
    must_schedule_students: set[str] = field(default_factory=set)  # student_id
    # Explicit whole-student removal for this week (SPEC §2/§7/§8, added 2026-12-16, instructor
    # report): the Requests screen's "הסר" button -- a direct instructor decision to give this
    # student no lesson this week at all, distinct from toggling individual windows above and
    # from `MANUALLY_REMOVED_REASON` (a solver-side reclassification that only applies when
    # every window happens to be off). `_effective_parsed()` drops a removed student from the
    # roster entirely, so they reach no candidate generation, no "what if" hint, and no message.
    # Session-only, like must_schedule_students -- starts empty every week, never persisted, and
    # never touches the uploaded workbook.
    removed_students: set[str] = field(default_factory=set)  # student_id
    # Max sessions per week (SPEC §6.1/H8, added 2026-11-26): a per-student cap on the Requests
    # screen, session-only like must_schedule_students above -- starts empty each week (a
    # missing entry means the default of 1, applied by main.py's _effective_parsed()), never
    # persisted to disk.
    max_sessions_per_week: dict[str, int] = field(default_factory=dict)  # student_id -> int
    # Per-student lesson-type stage (SPEC §5.1/§6.3, redefined 2026-11-26 -- no "automatic"
    # stage any more). A student with no entry here defaults to STANDARD_ONLY and is shown
    # unconfirmed on the Requests screen. Set on the Requests screen; remembered across weeks by
    # student ID only (2026-11-11 -- matches how the instructor actually works: a student stays
    # STANDARD_ONLY for weeks, then moves to DOUBLE_ONLY around their 15th lesson), loaded from
    # LESSON_TYPE_MODES_FILE at startup like `places`, and saved back on every change
    # (main.py's set_lesson_type_mode) -- NOT cleared by reset(), unlike the other per-week
    # upload state below.
    lesson_type_modes: dict[str, LessonTypeMode] = field(
        default_factory=lambda: load_lesson_type_modes(LESSON_TYPE_MODES_FILE),
    )
    # A "what if" extension hint's lesson-type switch, applied (SPEC §7/§9, added 2026-12-13):
    # unlike lesson_type_modes above, this is this week's own override only -- never saved to
    # LESSON_TYPE_MODES_FILE, never remembered next week. Takes priority over lesson_type_modes
    # in main.py's _effective_parsed(). Session-only like must_schedule_students above -- starts
    # empty each week, cleared by reset().
    lesson_type_week_overrides: dict[str, LessonTypeMode] = field(default_factory=dict)
    # Cross-week fairness rotation state (SPEC §6.2, added 2026-11-16): like
    # lesson_type_modes above, loaded at startup, saved on every change, and NOT cleared by
    # reset() -- it tracks missed weeks across uploads, not this week's own input.
    fairness_state: FairnessState = field(
        default_factory=lambda: load_fairness_state(FAIRNESS_STATE_FILE),
    )
    # Working hours (SPEC §5.1): a default week (Sun-Thu) and the Friday toggle/hours are the
    # instructor's own settings, not the upload's -- they survive a fresh upload ("pre-filled
    # from last use"). Blocked ranges are this run's input and start empty each week (session
    # .reset()). The effective working_hours fed to the solver is defaults minus blocks,
    # computed on demand (main.py's _effective_working_hours) -- never stored here directly.
    # Only the confirmation needs repeating each week (SPEC §2: "Solve stays blocked until he
    # confirms them").
    default_working_hours: dict[int, WorkingRange] = field(
        default_factory=lambda: dict(DEFAULT_WORKING_HOURS),
    )
    friday_enabled: bool = False
    friday_hours: WorkingRange | None = None
    blocked_ranges: dict[int, tuple[WorkingRange, ...]] = field(default_factory=dict)
    # Whole-day cancellations for this week only (SPEC §2/§5.1, added 2026-12-16, instructor
    # report): "לא עובד ביום הזה" -- like Friday's own enabled/disabled toggle, but this-week-
    # only and available on any day, layered on top of `default_working_hours`/`friday_enabled`
    # rather than replacing them. This run's own input, like blocked_ranges -- starts empty
    # every week, cleared by reset(), never remembered as a default.
    cancelled_days: set[int] = field(default_factory=set)
    working_hours_confirmed: bool = False
    # Driving tests (SPEC §6.x, added 2026-11-11): this run's own input, like blocked_ranges --
    # starts empty every week (reset()), never remembered as a default. A separate screen,
    # easy to skip ("אין טסטים השבוע"), but still needs its own explicit confirmation before
    # Solve, same pattern as working_hours_confirmed.
    driving_tests: list[DrivingTest] = field(default_factory=list)
    driving_tests_confirmed: bool = False
    # SPEC §6.5 (2026-11-25): free-text driving-test students entered directly on the Tests
    # screen, keyed by the synthetic ID add_driving_test generates for them -- not from the
    # uploaded roster, so kept out of session.parsed entirely and merged in only for
    # solving/review/export by main.py's _effective_parsed(). This run's own input, like
    # driving_tests above: starts empty every week, cleared by reset().
    walk_in_test_students: dict[str, Student] = field(default_factory=dict)
    # Internal tests (SPEC §6.7, added 2026-11-26): this run's own input, like driving_tests --
    # starts empty every week, cleared by reset(). Folded into the same Tests-screen
    # confirmation as driving_tests_confirmed rather than a separate gate.
    internal_tests: list[InternalTest] = field(default_factory=list)
    # Visual design pass, 2026-11-13: True once a change that could affect the schedule
    # (requests, driving tests, working hours, an address fix) happens *after* the current
    # solve_result exists -- so Review never keeps showing a schedule that no longer reflects
    # the inputs without saying so. Cleared when a fresh solve starts -- never on its own.
    schedule_outdated: bool = False
    # SPEC §2 step 5 / §10: this run's week-start date (must be a Sunday), used by the export's
    # per-lesson dates and run-details sheet. Starts empty each week like blocked_ranges (not a
    # remembered default like default_working_hours) -- main.py pre-fills next Sunday on GET.
    week_start: date | None = None
    # Places list (SPEC §5.2): survives a fresh upload too, like working_hours -- it's the
    # instructor's own remembered places, not this week's roster. Loaded from PLACES_FILE at
    # startup; every mutation (add_alias/add_place) is saved back immediately (main.py), so
    # this field is the in-memory copy of what's already on disk, not the only copy of it.
    places: dict[str, PlaceEntry] = field(default_factory=lambda: load_places(PLACES_FILE))
    # Solve job (SPEC §12 M4 scope note, layer 3): runs in-process (§11's v1 hosting decision).
    solve_status: str = "idle"  # idle | running | done | error
    solve_result: SolveResult | None = None
    solve_error: str | None = None
    solve_started_at: float | None = None
    # Wall-clock seconds the completed solve actually took (SPEC §10's run-details sheet wants
    # both this and `solve_result.deterministic_time_used` -- the latter is the stable,
    # comparable number; this one is for reference only, SPEC §11). `solve_started_at` alone
    # isn't enough once the job is done, since it's never cleared mid-run (SPEC §12 M4's
    # "elapsed_seconds" needs it live) and gets reset on the next solve's own start.
    solve_wall_seconds: float | None = None
    solve_thread: threading.Thread | None = None
    # SPEC §8 resolve_partial, 2026-11-19 (instructor report): a locked lesson (H4) that no
    # longer fits the day's current working hours (H6) -- e.g. narrowed after it was locked --
    # is auto-unlocked before the re-solve rather than carried forward unchanged. Holds the
    # student IDs auto-unlocked by the most recent resolve_partial call, for the Review
    # screen's own Hebrew note; set fresh (possibly to `()`) on every resolve_partial call and
    # on a plain fresh solve, so a stale note never lingers from an earlier one.
    auto_unlocked_students: tuple[str, ...] = ()
    # This week's resolved locations/drive times (SPEC §9, M3.5), kept so a review-screen edit
    # that adds a lesson, or a partial re-solve, can reuse it with zero further provider calls
    # instead of re-geocoding. Tied to this week's parsed students -- cleared on a fresh upload.
    week_routing: WeekRouting | None = None
    # How many of this week's needed travel-matrix pairs came back with no drive time at all
    # (SPEC §9/§7, added 2026-12-11, instructor report): set right after the matrix call, before
    # the solve itself runs, so the Review screen can show a Hebrew warning that some
    # "DRIVE_TIME_UNKNOWN"/"NO_FREE_SLOT" results may really be missing data, not congestion.
    # Reset to 0 on every fresh upload and every solve's own matrix call, like week_routing.
    missing_travel_pairs: int = 0
    # "What if" extension hints (SPEC §7/§9, added 2026-12-11, instructor report): students
    # unscheduled only because a day's working hours stop short of their own offered window,
    # who a real probe solve (against the current `solve_result.schedule`, locked as-is) found
    # would fit if that day's hours were widened just enough for them. Computed once right
    # after a successful solve, like `missing_travel_pairs`; cleared on every fresh upload/solve.
    extension_hints: tuple = ()
    # "computing"/"done" (SPEC §9, added 2026-12-13): the real solve already shows `solve_status
    # == "done"` before this starts (hints are found in the same background thread, after)-- this
    # is just so the Review screen can show "מחפש הצעות לשיפור..." while they're still being
    # searched, instead of a silent empty list that looks like "there are none." `extension_hints`
    # itself fills in progressively (each hint appended as its own trial finishes), not only once
    # every trial is done.
    extension_hints_status: str = "idle"
    # Eager geocoding right after upload (SPEC §8, H5): every home's and every distinct school/
    # mall text's resolution, with repair state -- the detail week_routing's own location_for
    # doesn't expose. week_routing.location_for reads live from these same two dicts, so a
    # repair action that mutates one in place needs no separate "apply to week_routing" step.
    home_resolutions: dict[str, HomeResolution] = field(default_factory=dict)
    place_resolutions: dict[str, PlaceResolution] = field(default_factory=dict)
    # Set only if creating the provider itself failed (e.g. no API key) -- distinct from any
    # individual student's own failed/flagged resolution.
    geocoding_error: str | None = None
    # SPEC §8 (added 2026-11-30): the schedule right before the most recently accepted
    # Review-screen break suggestion, for its one-click undo -- single-level, like every other
    # manual edit here (no broader undo stack). Cleared by any other edit, so "undo" never
    # reaches back past whatever the instructor did since.
    pre_break_suggestion_schedule: Schedule | None = None
    # SPEC §8 (reworked 2026-12-01): stage 1's own internal state, captured right after the
    # live solve, so the Review screen's break-suggestion reflow simulation can re-run stage 2
    # with one lesson removed without re-running stage 1. Never serialized/persisted (same
    # privacy profile as `solve_result` itself -- nothing here beyond what the live solve
    # already held in memory); cleared by any manual edit, since it reflects stage 1's own
    # schedule, not whatever the instructor has changed since.
    stage2_reflow_state: object | None = None
    # Cached break suggestions for the current `solve_result.schedule` (the reflow simulation
    # above is a real CP-SAT call per candidate lesson, too slow to redo on every GET
    # /api/review poll) -- `break_suggestions_cache_schedule` is compared with `is`, so any new
    # `Schedule` object (an edit, an accept, a fresh solve) naturally invalidates it.
    break_suggestions_cache: tuple = ()
    break_suggestions_cache_schedule: Schedule | None = None
    # Messages screen "נשלח" marks (SPEC §8, added 2026-12-06): the exact message text that was
    # on screen when the instructor marked a student sent, keyed by student_id -- compared
    # against that student's *current* message on every GET /api/messages, so a lesson change
    # after marking sent shows up as "עודכן - לשלוח שוב" rather than staying silently "sent".
    # Session-only, like must_schedule_students -- starts empty every week, never persisted
    # (phone numbers are session-only input too; nothing here is written to disk). Keyed by
    # (student_id, day) (SPEC §8, redone 2026-12-16, instructor report: the Messages screen's
    # per-day send filter) so marking a student sent while viewing one day's messages only never
    # counts as "sent" for a different day's own, separately-sent message.
    sent_messages: dict[tuple[str, int], str] = field(default_factory=dict)
    # "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16, instructor report): which days are locked
    # right now -- a day with every current lesson's own `locked=True` (same H4 flag the single-
    # lesson lock toggle already uses), tracked separately so the Review screen can show a day
    # badge/undo button even for a day with zero lessons left on it. Re-derived fresh from
    # WEEK_LOCK_FILE on every upload (main.py's _attach_week_lock_if_matching), not carried over
    # by reset() itself -- a different week's own locks must never leak into a new one just
    # because the file on disk still has them.
    locked_days: set[int] = field(default_factory=set)
    # Students restored from WEEK_LOCK_FILE who no longer appear in the newly uploaded roster at
    # all (SPEC §8) -- synthesized the same way session.walk_in_test_students already is, merged
    # into _effective_parsed() only, never into session.parsed.students itself. Only ever holds
    # a MALL/SCHOOL-pickup lesson's student (never HOME): there is no address left to re-geocode
    # for someone absent from this week's own upload, so a HOME-involved lock with no roster
    # match is reported as unrestorable instead (see week_lock_report).
    restored_lock_students: dict[str, Student] = field(default_factory=dict)
    # An extra, synthetic window per restored-lock student (SPEC §8), covering exactly their
    # locked lesson's day/place/time -- added on top of whatever they actually submitted this
    # week (main.py's _effective_parsed()), so H1 (validate()'s own window-fit check) never
    # rejects a kept lock just because the student's real, current availability changed or
    # doesn't cover it. Keyed by the effective student_id (the roster match's own id, or the
    # synthetic id for a student missing from the roster entirely).
    restored_lock_windows: dict[str, tuple[Window, ...]] = field(default_factory=dict)
    # Locked lessons re-attached from WEEK_LOCK_FILE (SPEC §8), fed as this run's *first* solve's
    # own `locked_lessons` baseline (main.py's start_solve) -- once that solve completes, the
    # resulting schedule's own lesson.locked flags are the live source of truth and this is
    # cleared, so a later, genuinely fresh re-solve doesn't keep re-injecting a stale baseline
    # over whatever the instructor has done since.
    pending_locked_lessons: tuple[Lesson, ...] = ()
    # The match report (matched/availability_changed/unrestorable) from the most recent
    # _attach_week_lock_if_matching call (SPEC §8), for the Working Hours screen to show once,
    # right after the instructor confirms this run's week start. `None` until that has run, or
    # if nothing on disk matched this week at all.
    week_lock_report: dict | None = None

    def reset(self) -> None:
        self.parsed = None
        self.validation_acknowledged = False
        self.disabled_windows = set()
        self.must_schedule_students = set()
        self.removed_students = set()
        self.lesson_type_week_overrides = {}
        self.max_sessions_per_week = {}
        self.blocked_ranges = {}
        self.cancelled_days = set()
        self.working_hours_confirmed = False
        self.driving_tests = []
        self.driving_tests_confirmed = False
        self.walk_in_test_students = {}
        self.internal_tests = []
        self.week_start = None
        self.solve_status = "idle"
        self.solve_result = None
        self.solve_error = None
        self.solve_started_at = None
        self.solve_wall_seconds = None
        self.solve_thread = None
        self.auto_unlocked_students = ()
        self.pre_break_suggestion_schedule = None
        self.stage2_reflow_state = None
        self.break_suggestions_cache = ()
        self.break_suggestions_cache_schedule = None
        self.schedule_outdated = False
        self.week_routing = None
        self.missing_travel_pairs = 0
        self.extension_hints = ()
        self.extension_hints_status = "idle"
        self.home_resolutions = {}
        self.place_resolutions = {}
        self.geocoding_error = None
        self.sent_messages = {}
        self.locked_days = set()
        self.restored_lock_students = {}
        self.restored_lock_windows = {}
        self.pending_locked_lessons = ()
        self.week_lock_report = None


session = Session()
