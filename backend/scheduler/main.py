import logging
import threading
import time
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Response, UploadFile
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

from scheduler import export
from scheduler.day_metrics import (
    BreakSuggestion,
    DayMetrics,
    WeekMetrics,
    compute_week_metrics,
)
from scheduler.fairness_state import boost_for, save_fairness_state, update_after_export
from scheduler.geo import GeoError
from scheduler.geo_quality import is_pickable_result, normalize, precision_label
from scheduler.lesson_type_prefs import save_lesson_type_modes
from scheduler.matrix_usage import FREE_MONTHLY_CAP, load_matrix_usage, record_matrix_elements
from scheduler.messages import build_student_message, whatsapp_link
from scheduler.models import (
    DAY_HEADERS,
    MANUALLY_REMOVED_REASON,
    REMOVED_TO_COMPACT_DAY_REASON,
    DayHours,
    DrivingTest,
    InternalTest,
    InternalTestOption,
    Issue,
    Lesson,
    LessonType,
    LessonTypeMode,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    Severity,
    SolveResult,
    Student,
    Unscheduled,
    Window,
    WorkingRange,
    drop_place_for,
)
from scheduler.parser import parse_workbook
from scheduler.places import PlaceEntry, save_places
from scheduler.places import add_alias as add_place_alias_to
from scheduler.places import add_place as add_new_place_to
from scheduler.providers import make_provider
from scheduler.routing import (
    INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME,
    MALL_DISPLAY_NAME,
    HomeResolution,
    PlaceResolution,
    WeekRouting,
    build_location_for,
    build_travel_minutes,
    geocode_home,
    geocode_place_text,
    missing_travel_pair_count,
    pin_is_in_service_area,
    resolve_week,
    sync_week_coordinates,
    week_routing_from_resolutions,
)
from scheduler.rules import (
    TravelMinutes,
    drive_minutes,
    internal_test_option_for_lesson,
    split_overridable,
    transfer_info,
    validate,
)
from scheduler.session import (
    FAIRNESS_STATE_FILE,
    LESSON_TYPE_MODES_FILE,
    MATRIX_USAGE_FILE,
    PLACES_BACKUP_DIR,
    PLACES_FILE,
    WEEK_LOCK_FILE,
    default_settings_overrides,
    next_sunday,
    session,
)
from scheduler.solver import (
    Candidate,
    LocationFor,
    Stage2ReflowState,
    _test_lesson,
    build_candidates,
    build_internal_test_candidates,
    evaluate_break_removal,
    extension_hints,
    fit_check,
    internal_test_pickup_drop_locations,
    internal_test_pickup_place,
)
from scheduler.solver import solve as solve_schedule
from scheduler.week_lock import (
    LockedLessonRecord,
    SentMessageRecord,
    WeekLockRecord,
    build_student_lookup,
    clear_week_lock,
    load_week_lock,
    match_student,
    save_week_lock,
)

# Loaded here, not just by the one-off scripts under scripts/ (each of which calls this
# itself): uvicorn (tasks.ps1/Makefile dev) never reads .env on its own, so without this,
# GOOGLE_MAPS_API_KEY/ORS_API_KEY stay unset for the running app even though they're in .env --
# found when a real upload reported geocoding_error "NO_KEY" despite the key being present.
# A path relative to this file, not the process's cwd, so it works regardless of where the
# server was started from. No-ops quietly if .env doesn't exist (e.g. real env vars already set).
load_dotenv(Path(__file__).resolve().parents[2] / ".env")

# Raises the root logger to INFO so the solver's own per-tier diagnostics (budget, variable
# counts, status, timing -- solver.py's _run_tiers) actually reach the server's console/log, not
# just whatever uvicorn's own access/error loggers already print. uvicorn configures only its
# own "uvicorn.*" loggers by default, leaving the root logger at its default WARNING.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# Layer 3 of the solver's time budget (SPEC §11/§12 M4 scope note): an absolute wall-clock
# ceiling, reported to the caller once passed. For v1 (in-process, one local user, §11's hosting
# decision) this is informational only -- the thread is not forcibly killed, since Python can't
# safely preempt a blocking C++ call; a real kill switch needs a separate process, which is part
# of revisiting hosting later, not v1's scope.
SOLVE_WALL_CLOCK_CEILING_SECONDS = 600

app = FastAPI(title="Driving Lesson Scheduler")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _issue_dict(issue: Issue) -> dict:
    return {
        "severity": issue.severity.value,
        "code": issue.code,
        "row": issue.row,
        "column": issue.column,
        "student_id": issue.student_id,
        "detail": issue.detail,
        "dropped": issue.dropped,
        "day": issue.day,
    }


def _validation_summary(parsed: ParseResult) -> dict:
    """SPEC §2 step 2's validation screen content: counts and every issue, never the parsed
    students' own data (names, addresses, ...) -- those stay server-side until a later screen
    needs them, and are never logged (CLAUDE.md)."""
    return {
        "student_count": len(parsed.students),
        "window_count": parsed.window_count,
        "option_count": parsed.option_count,
        "issues": [_issue_dict(i) for i in parsed.issues],
        "acknowledged": session.validation_acknowledged,
    }


@app.post("/api/upload")
async def upload(file: UploadFile) -> dict:
    """Parses the uploaded export in memory (SPEC §11: never stored by default) and replaces
    any previous session -- there is one upload in flight at a time (§11's v1 hosting decision:
    one user, one machine). Also resolves every home/school/mall once, right away (SPEC §8) --
    not lazily at solve time -- so the validation screen has something to show immediately."""
    content = await file.read()
    session.reset()
    session.parsed = parse_workbook(content)
    _resolve_locations_eagerly()
    return _validation_summary(session.parsed)


def _resolve_locations_eagerly() -> None:
    """Geocodes every referenced home/school/mall once (SPEC §8) and stores the detailed
    resolutions, not just a final Location -- `make_provider()` failing outright (e.g. no API
    key), or the key being rejected by the provider itself (AUTH: bad credentials, billing,
    an API not enabled) on the very first real call, is recorded as session.geocoding_error
    instead of letting resolve_week() carry on and fold the same provider-wide failure into
    every single student's own result (instructor report, 2026-12-19: a billing lapse made all
    34 students look individually broken rather than showing one clear cause)."""
    if session.parsed is None:
        return
    try:
        provider = make_provider()
        homes, place_texts = resolve_week(provider, session.parsed.students, session.places)
    except GeoError as exc:
        session.geocoding_error = exc.category
        return
    session.home_resolutions = homes
    session.place_resolutions = place_texts
    session.week_routing = week_routing_from_resolutions(homes, place_texts)


@app.get("/api/validation")
def validation() -> dict:
    """Re-reads the current session's validation summary (e.g. after a page refresh), without
    requiring a fresh upload."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    return _validation_summary(session.parsed)


@app.post("/api/validation/acknowledge")
def acknowledge_validation() -> dict:
    """SPEC §2 step 2: "Solve stays blocked until he acknowledges that list." A fresh upload
    clears this (Session.reset), so acknowledging one week's issues never silently carries over
    to the next week's upload."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    session.validation_acknowledged = True
    return _validation_summary(session.parsed)


def _candidate_dict(candidate) -> dict:
    return {
        "label": candidate.label, "lat": candidate.lat, "lng": candidate.lng,
        "confidence": candidate.confidence,
        "pickable": is_pickable_result(candidate),
        "precision": precision_label(candidate),
    }


def _home_status_dict(resolution: HomeResolution | None) -> dict | None:
    if resolution is None:
        return None
    return {
        "status": resolution.status,
        "outcome": resolution.outcome,
        "candidates": [_candidate_dict(c) for c in resolution.candidates],
        "selected_index": resolution.selected_index,
        "pin": list(resolution.pin) if resolution.pin else None,
        "overridden": resolution.overridden,
        "only_city_level": resolution.only_city_level_candidates,
        # Visual design pass (2026-11-13): shown next to each candidate so the instructor can
        # judge it against what was actually typed (the original export text, or an edit+retry).
        "typed_address": resolution.queried_address,
    }


def _place_status_dict(resolution: PlaceResolution) -> dict:
    return {
        "text": resolution.text, "kind": resolution.kind.value, "status": resolution.status,
    }


@app.get("/api/validation/locations")
def validation_locations() -> dict:
    """SPEC §8: per student, their home's status (with up to 3 candidates if flagged/failed)
    and each school/mall text they reference, resolved once right after upload -- not during
    a solve. H5: "flagged" and "unresolved" are not schedulable until fixed, pinned, or
    overridden; acknowledging the validation list (above) does not change that."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    students = []
    for student in session.parsed.students:
        referenced = {p for w in student.windows for p in w.places}
        home = (
            _home_status_dict(session.home_resolutions.get(student.id))
            if student.windows else None
        )
        places = []
        if Place.SCHOOL in referenced and student.school_text:
            resolution = session.place_resolutions.get(normalize(student.school_text))
            if resolution is not None:
                places.append(_place_status_dict(resolution))
        if Place.MALL in referenced:
            resolution = session.place_resolutions.get(normalize(MALL_DISPLAY_NAME))
            if resolution is not None:
                places.append(_place_status_dict(resolution))
        students.append({"student_id": student.id, "home": home, "places": places})
    # The internal test's fixed meeting point (SPEC §6.7/§8, added 2026-11-28, instructor
    # report): a standing setting, not roster data, so shown once here rather than nested
    # under any one student -- fixable the same way (map picker) before Solve, not only
    # surfaced as a post-solve failure alert once an internal test is actually entered.
    meeting_point_resolution = session.place_resolutions.get(
        normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME),
    )
    meeting_point = (
        _place_status_dict(meeting_point_resolution) if meeting_point_resolution else None
    )
    return {
        "geocoding_error": session.geocoding_error, "students": students,
        "meeting_point": meeting_point,
    }


def _mark_schedule_outdated() -> None:
    """Visual design pass (2026-11-13): called by every endpoint that changes an input the
    solve could depend on (requests, driving tests, working hours, an address fix) -- only
    matters once there is a schedule to go stale; a change before the first solve is just
    normal setup, not staleness."""
    if session.solve_result is not None:
        session.schedule_outdated = True


def _find_student(student_id: str):
    student = next(
        (s for s in session.parsed.students if s.id == student_id), None,
    ) if session.parsed else None
    if student is None:
        raise HTTPException(status_code=404, detail="STUDENT_NOT_FOUND")
    return student


def _student_current_lesson_index(student_id: str) -> int | None:
    """The index into `session.solve_result.schedule.lessons` of this student's current regular
    lesson, if any (SPEC §2, added 2026-12-16) -- so the Requests screen can offer to delete it
    (via the existing DELETE /api/review/lessons/{index}) in the same breath as removing the
    student, rather than leaving a stale lesson for a student who is no longer meant to get one.
    `None` both when there's no solve yet and when this student simply has no lesson in it."""
    if session.solve_result is None:
        return None
    for index, lesson in enumerate(session.solve_result.schedule.lessons):
        if lesson.student_id == student_id:
            return index
    return None


def _student_requests_dict(student) -> dict:
    return {
        "id": student.id,
        "name": student.name,
        "special_requests": student.special_requests,
        "lesson_type_mode": session.lesson_type_modes.get(
            student.id, LessonTypeMode.STANDARD_ONLY,
        ).value,
        # SPEC §6.3 (added 2026-11-26): false for a student with no explicitly saved stage --
        # highlighted on the Requests screen so the instructor confirms them, rather than
        # silently leaving them at the STANDARD_ONLY default forever.
        "lesson_type_confirmed": student.id in session.lesson_type_modes,
        "must_schedule": student.id in session.must_schedule_students,
        "max_sessions_per_week": session.max_sessions_per_week.get(student.id, 1),
        # SPEC §2/§7/§8 (added 2026-12-16): an explicit whole-student removal for this week --
        # see session.removed_students. `current_lesson_index`, set whenever this student
        # already has a lesson in the current (possibly now-outdated) schedule, is what the
        # Requests screen needs to ask "remove their lesson too?" and act on a yes.
        "removed": student.id in session.removed_students,
        "current_lesson_index": _student_current_lesson_index(student.id),
        "windows": [
            {
                "index": index, "day": w.day, "start": w.start, "end": w.end,
                "places": [p.value for p in w.places],
                "enabled": (student.id, index) not in session.disabled_windows,
            }
            for index, w in enumerate(student.windows)
        ],
    }


@app.get("/api/requests")
def get_requests() -> dict:
    """SPEC §2 step 3: special-requests text and each raw window's on/off state -- in upload
    order (parse row order), not alphabetised, so it matches what the instructor sees in the
    export. The solver decides lesson count and type itself (§6.3); there is no per-student
    count/type input any more."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    return {"students": [_student_requests_dict(s) for s in session.parsed.students]}


class SetWindowEnabled(BaseModel):
    enabled: bool


@app.post("/api/requests/{student_id}/windows/{index}/toggle")
def toggle_window(student_id: str, index: int, body: SetWindowEnabled) -> dict:
    """Turns one raw window on or off (SPEC §2): a disabled window produces no candidates, same
    as if the student had never offered it. Soft preferences are a future upgrade (SPEC §12
    "Later (not v1)") -- this is a hard on/off only."""
    student = _find_student(student_id)
    if not 0 <= index < len(student.windows):
        raise HTTPException(status_code=404, detail="WINDOW_NOT_FOUND")
    key = (student_id, index)
    if body.enabled:
        session.disabled_windows.discard(key)
    else:
        session.disabled_windows.add(key)
    _mark_schedule_outdated()
    return _student_requests_dict(student)


class SetLessonTypeMode(BaseModel):
    mode: LessonTypeMode


# TRANSITIONING (SPEC §6.3, added 2026-11-26; this minimum added 2026-11-27): a student who
# gets a STANDARD lesson on their own first scheduled day and DOUBLE on every later one needs
# at least 2 sessions a week for that to mean anything -- at 1, TRANSITIONING degenerates to
# "one STANDARD lesson", which is just STANDARD_ONLY by another name.
TRANSITIONING_MIN_SESSIONS_PER_WEEK = 2


@app.post("/api/requests/{student_id}/lesson-type")
def set_lesson_type_mode(student_id: str, body: SetLessonTypeMode) -> dict:
    """SPEC §5.1/§6.3: a required per-student lesson-type stage -- STANDARD_ONLY (default for a
    student with no saved stage), TRANSITIONING, or DOUBLE_ONLY. Remembered across weeks by
    student ID only (saved to LESSON_TYPE_MODES_FILE on every change); this is also the explicit
    confirmation that clears the Requests screen's "unconfirmed" highlight. Switching to
    TRANSITIONING (added 2026-11-27) raises max_sessions_per_week to
    TRANSITIONING_MIN_SESSIONS_PER_WEEK if it was lower -- never silently left too low to mean
    anything."""
    student = _find_student(student_id)
    session.lesson_type_modes[student_id] = body.mode
    save_lesson_type_modes(LESSON_TYPE_MODES_FILE, session.lesson_type_modes)
    if body.mode == LessonTypeMode.TRANSITIONING:
        current = session.max_sessions_per_week.get(student_id, 1)
        if current < TRANSITIONING_MIN_SESSIONS_PER_WEEK:
            session.max_sessions_per_week[student_id] = TRANSITIONING_MIN_SESSIONS_PER_WEEK
    _mark_schedule_outdated()
    return _student_requests_dict(student)


class SetMustSchedule(BaseModel):
    must_schedule: bool


@app.post("/api/requests/{student_id}/must-schedule")
def set_must_schedule(student_id: str, body: SetMustSchedule) -> dict:
    """"חובה לשבץ" (SPEC §6.2): forces the solver to treat this student's own first lesson as
    its highest-priority objective, above the fairness tier -- never a hard constraint, so a
    solve can never fail outright over it; a forced student who truly can't be placed is simply
    unscheduled, with a clear reason (§7). Session-only, unlike lesson_type_mode: starts unset
    each week and is never persisted to disk."""
    student = _find_student(student_id)
    if body.must_schedule:
        session.must_schedule_students.add(student_id)
    else:
        session.must_schedule_students.discard(student_id)
    _mark_schedule_outdated()
    return _student_requests_dict(student)


class SetRemoved(BaseModel):
    removed: bool


@app.post("/api/requests/{student_id}/remove")
def set_removed(student_id: str, body: SetRemoved) -> dict:
    """"הסר" / "החזר" (SPEC §2/§7/§8, added 2026-12-16, instructor report): an explicit,
    whole-student removal for this week only -- the instructor doesn't want to give this
    student a lesson this week at all, regardless of what windows they submitted. Unlike
    toggling individual windows (above), a removed student is dropped from `_effective_parsed()`
    entirely, so they reach no candidate generation, no "what if" hint, and no message; unlike
    `MANUALLY_REMOVED_REASON` (set by the solver only when every window happens to be off),
    they also never appear in the unscheduled list at all -- the Review/export screens show
    them in their own group straight from `session.removed_students`. Session-only: never
    persisted, never touches the uploaded workbook. Removing a student who already has a lesson
    in the current (now-outdated) schedule does not delete that lesson by itself -- the caller
    decides whether to also call DELETE /api/review/lessons/{index} using the
    `current_lesson_index` this returns."""
    student = _find_student(student_id)
    if body.removed:
        session.removed_students.add(student_id)
    else:
        session.removed_students.discard(student_id)
    _mark_schedule_outdated()
    return _student_requests_dict(student)


class SetMaxSessionsPerWeek(BaseModel):
    max_sessions_per_week: int = Field(ge=1)


@app.post("/api/requests/{student_id}/max-sessions")
def set_max_sessions_per_week(student_id: str, body: SetMaxSessionsPerWeek) -> dict:
    """H8 (SPEC §6.1, added 2026-11-26): a per-student cap on regular sessions a week, on the
    Requests screen -- default 1 (most students take one lesson a week; the instructor raises
    it by hand for anyone who needs more). Session-only, like must_schedule: starts at the
    default each week and is never persisted to disk. A driving test's own block never counts
    toward this. Rejected (added 2026-11-27) below TRANSITIONING_MIN_SESSIONS_PER_WEEK while the
    student's current stage is TRANSITIONING -- that stage needs a real "later day" to put the
    DOUBLE lesson on."""
    student = _find_student(student_id)
    current_mode = session.lesson_type_modes.get(student_id, LessonTypeMode.STANDARD_ONLY)
    if (
        current_mode == LessonTypeMode.TRANSITIONING
        and body.max_sessions_per_week < TRANSITIONING_MIN_SESSIONS_PER_WEEK
    ):
        raise HTTPException(
            status_code=422, detail="MAX_SESSIONS_BELOW_TRANSITIONING_MINIMUM",
        )
    session.max_sessions_per_week[student_id] = body.max_sessions_per_week
    _mark_schedule_outdated()
    return _student_requests_dict(student)


def _effective_working_hours() -> dict[int, DayHours]:
    """SPEC §5.1/H6 (redefined 2026-11-14): each day's earliest start and latest end, plus this
    run's blocked ranges for that day, with Friday (day 5) coming from its own toggle/hours
    instead of the Sun-Thu defaults. A day missing from the result (Friday when its toggle is
    off, or any day cancelled for this week -- `session.cancelled_days`, added 2026-12-16) is a
    day off."""
    result = {
        day: DayHours(r.start, r.end, session.blocked_ranges.get(day, ()))
        for day, r in session.default_working_hours.items()
    }
    if session.friday_enabled and session.friday_hours is not None:
        result[5] = DayHours(
            session.friday_hours.start, session.friday_hours.end,
            session.blocked_ranges.get(5, ()),
        )
    for day in session.cancelled_days:
        result.pop(day, None)
    return result


def _effective_settings() -> Settings:
    """`Settings(working_hours=_effective_working_hours())`, plus this week's cancelled days
    (SPEC §2/§5.1/§7, added 2026-12-16) -- a cancelled day is already absent from
    `working_hours` above (same structural effect as any other day off), so `cancelled_days`
    changes no scheduling behaviour at all; it only lets the solver's own unscheduled-reason
    messaging (`_day_closure_note`) say "cancelled this week" instead of the generic "not
    worked by default.\""""
    return Settings(
        working_hours=_effective_working_hours(), cancelled_days=frozenset(session.cancelled_days),
    )


def _ranges_dict(ranges_by_day: dict[int, tuple[WorkingRange, ...]]) -> dict:
    return {
        str(day): [{"start": r.start, "end": r.end} for r in ranges]
        for day, ranges in ranges_by_day.items()
    }


def _working_hours_summary() -> dict:
    return {
        "defaults": {
            str(day): {"earliest_start": r.start, "latest_end": r.end}
            for day, r in session.default_working_hours.items()
        },
        "friday_enabled": session.friday_enabled,
        "friday_hours": (
            {
                "earliest_start": session.friday_hours.start,
                "latest_end": session.friday_hours.end,
            } if session.friday_hours is not None else None
        ),
        "blocks": _ranges_dict(session.blocked_ranges),
        "cancelled_days": sorted(session.cancelled_days),
        "working_hours": {
            str(day): {
                "earliest_start": hours.earliest_start, "latest_end": hours.latest_end,
                "blocked": [{"start": b.start, "end": b.end} for b in hours.blocked],
            }
            for day, hours in _effective_working_hours().items()
        },
        "confirmed": session.working_hours_confirmed,
        "week_start": (session.week_start or next_sunday()).isoformat(),
        "week_lock_report": session.week_lock_report,
        "matrix_usage": {
            "elements": load_matrix_usage(MATRIX_USAGE_FILE).elements,
            "cap": FREE_MONTHLY_CAP,
        },
    }


@app.get("/api/working-hours")
def get_working_hours() -> dict:
    """SPEC §2 step 4 / §5.1: the instructor's default week, Friday toggle, and this run's
    blocked ranges, plus the effective (defaults minus blocks) hours -- independent of any
    upload."""
    return _working_hours_summary()


class Range(BaseModel):
    start: int = Field(ge=0, le=24 * 60)
    end: int = Field(ge=0, le=24 * 60)

    @model_validator(mode="after")
    def _end_after_start(self) -> "Range":
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class SetBlockedRanges(BaseModel):
    blocks: dict[int, list[Range]]

    @model_validator(mode="after")
    def _known_days(self) -> "SetBlockedRanges":
        if any(not 0 <= day < len(DAY_HEADERS) for day in self.blocks):
            raise ValueError(f"day must be 0-{len(DAY_HEADERS) - 1}")
        return self


@app.post("/api/working-hours/blocks")
def set_blocked_ranges(body: SetBlockedRanges) -> dict:
    """This run's blocked ranges (SPEC §5.1) -- starts empty each week; a day missing from the
    body, or mapped to an empty list, has no blocks. Requires reconfirming before Solve."""
    session.blocked_ranges = {
        day: tuple(WorkingRange(r.start, r.end) for r in ranges)
        for day, ranges in body.blocks.items()
    }
    session.working_hours_confirmed = False
    _mark_schedule_outdated()
    return _working_hours_summary()


class SetDayHours(BaseModel):
    """H6 (redefined 2026-11-14): the instructor's per-day "first lesson starts no earlier
    than" / "last lesson ends no later than" -- both ends of every lesson that day are bounded
    by these two values."""

    earliest_start: int = Field(ge=0, le=24 * 60)
    latest_end: int = Field(ge=0, le=24 * 60)

    @model_validator(mode="after")
    def _latest_after_earliest(self) -> "SetDayHours":
        if self.latest_end <= self.earliest_start:
            raise ValueError("latest_end must be after earliest_start")
        return self


@app.post("/api/working-hours/days/{day}")
def set_day_hours(day: int, body: SetDayHours) -> dict:
    """One Sunday-Thursday day's earliest start/latest end (SPEC §5.1); survives a fresh
    upload, like the rest of `default_working_hours` (pre-filled from last use). Friday has its
    own endpoint below, since it also carries the on/off toggle."""
    if not 0 <= day < 5:
        raise HTTPException(status_code=422, detail="DAY_MUST_BE_SUNDAY_TO_THURSDAY")
    session.default_working_hours[day] = WorkingRange(body.earliest_start, body.latest_end)
    session.working_hours_confirmed = False
    _mark_schedule_outdated()
    return _working_hours_summary()


class SetFriday(BaseModel):
    enabled: bool
    earliest_start: int = Field(ge=0, le=24 * 60, default=7 * 60)
    latest_end: int = Field(ge=0, le=24 * 60, default=20 * 60)

    @model_validator(mode="after")
    def _latest_after_earliest(self) -> "SetFriday":
        if self.latest_end <= self.earliest_start:
            raise ValueError("latest_end must be after earliest_start")
        return self


@app.post("/api/working-hours/friday")
def set_friday(body: SetFriday) -> dict:
    """Friday is off unless this toggle is on; its hours are kept even while off, so turning it
    back on pre-fills from last use (SPEC §5.1)."""
    session.friday_enabled = body.enabled
    session.friday_hours = WorkingRange(body.earliest_start, body.latest_end)
    session.working_hours_confirmed = False
    _mark_schedule_outdated()
    return _working_hours_summary()


def _day_cancel_impact(day: int) -> dict:
    """What's currently on `day` that cancelling it would affect (SPEC §2/§5.1, added
    2026-12-16, instructor report) -- surfaced so the Working Hours screen can show it before
    the instructor confirms, never silently dropped: lessons already in the current (possibly
    now-outdated) schedule (`overridden` flags a manually-edited one among them), a driving
    test fixed on that exact day, and any internal-test option offered on it (the other
    instructor's own fixed slot -- not necessarily the one the solver actually used)."""
    students_by_id = {s.id: s.name for s in session.parsed.students} if session.parsed else {}
    lessons = [
        {
            "student_id": lesson.student_id,
            "name": students_by_id.get(lesson.student_id, lesson.student_id),
            "lesson_type": lesson.lesson_type.value,
            "overridden": bool(lesson.override_codes),
        }
        for lesson in (
            session.solve_result.schedule.lessons if session.solve_result is not None else ()
        )
        if lesson.day == day
    ]
    driving_tests = [
        {
            "index": index, "test_start": test.test_start,
            "student_names": [students_by_id.get(sid, sid) for sid in test.student_ids],
        }
        for index, test in enumerate(session.driving_tests) if test.day == day
    ]
    internal_tests = [
        {
            "student_id": test.student_id,
            "name": students_by_id.get(test.student_id, test.student_id),
        }
        for test in session.internal_tests if any(option.day == day for option in test.options)
    ]
    return {"lessons": lessons, "driving_tests": driving_tests, "internal_tests": internal_tests}


@app.get("/api/working-hours/days/{day}/cancel-impact")
def get_day_cancel_impact(day: int) -> dict:
    """What cancelling `day` would affect right now (SPEC §2/§5.1) -- read-only, called by the
    Working Hours screen before it lets the instructor confirm the "לא עובד ביום הזה" toggle."""
    if not 0 <= day < len(DAY_HEADERS):
        raise HTTPException(status_code=404, detail="DAY_NOT_FOUND")
    return _day_cancel_impact(day)


class SetDayCancelled(BaseModel):
    cancelled: bool


@app.post("/api/working-hours/days/{day}/cancel")
def set_day_cancelled(day: int, body: SetDayCancelled) -> dict:
    """"לא עובד ביום הזה" (SPEC §2/§5.1, added 2026-12-16, instructor report): cancels (or
    restores) this one day for this week only, on top of `default_working_hours`/
    `friday_enabled` -- structurally just another kind of day off (`_effective_working_hours`
    drops a cancelled day the same way it drops Friday when disabled), so the solver schedules
    nothing on it and "what if" hints never suggest widening it, both for free, simply because
    a cancelled day is absent from `working_hours` (see `extension_hints`, which only ever
    considers days already present there). Existing lessons/overrides/tests on that day are
    never touched by this endpoint itself -- the instructor is expected to have already seen
    them via GET .../cancel-impact and decided to proceed anyway; nothing here silently drops
    them. Session-only, like blocked_ranges: never remembered as a default."""
    if not 0 <= day < len(DAY_HEADERS):
        raise HTTPException(status_code=404, detail="DAY_NOT_FOUND")
    if body.cancelled:
        session.cancelled_days.add(day)
    else:
        session.cancelled_days.discard(day)
    session.working_hours_confirmed = False
    _mark_schedule_outdated()
    return _working_hours_summary()


@app.post("/api/working-hours/confirm")
def confirm_working_hours() -> dict:
    """SPEC §2 step 4: "Solve stays blocked until he confirms them.\""""
    session.working_hours_confirmed = True
    return _working_hours_summary()


class SetWeekStart(BaseModel):
    week_start: date

    @model_validator(mode="after")
    def _is_sunday(self) -> "SetWeekStart":
        if self.week_start.weekday() != 6:
            raise ValueError("week_start must be a Sunday")
        return self


@app.post("/api/working-hours/week-start")
def set_week_start(body: SetWeekStart) -> dict:
    """SPEC §2 step 5: the week this run's schedule is for (used by the export, §10). Also the
    trigger point for "נעל יום והמשך" (SPEC §8, added 2026-12-16): the earliest moment this
    week's identity, this week's own roster, and this week's own routing are all known, so a
    matching WEEK_LOCK_FILE record (same week_start) is re-attached right here."""
    session.week_start = body.week_start
    _attach_week_lock_if_matching()
    return _working_hours_summary()


# --- Driving tests (SPEC §6.x, added 2026-11-11) --------------------------------------------


def _driving_test_dict(test: DrivingTest, settings: Settings, index: int) -> dict:
    """One test's computed block plus its own warnings (outside working hours or a student's
    own window, SPEC §6.x) -- validated alone, not against the full set, so this never reports
    an overlap with another test (that's a hard rejection at add-time, not a standing warning).
    `student_names` (2026-11-25) resolves each student_id to a display name, roster or walk-in
    alike, so the frontend never needs a separate lookup for a walk-in test student's name."""
    parsed = _effective_parsed()
    issues = validate(Schedule(()), parsed, settings, driving_tests=(test,))
    warnings = [i for i in issues if i.severity == Severity.WARNING]
    names_by_id = {s.id: s.name for s in parsed.students}
    return {
        "index": index,
        "day": test.day,
        "test_start": test.test_start,
        "student_ids": list(test.student_ids),
        "student_names": {sid: names_by_id.get(sid, sid) for sid in test.student_ids},
        "block_start": test.block_start(settings),
        "block_end": test.block_end(settings),
        "warnings": [{"code": w.code, "student_id": w.student_id} for w in warnings],
    }


def _driving_tests_summary() -> dict:
    settings = _effective_settings()
    return {
        "tests": [
            _driving_test_dict(test, settings, index)
            for index, test in enumerate(session.driving_tests)
        ],
        "confirmed": session.driving_tests_confirmed,
    }


@app.get("/api/driving-tests")
def get_driving_tests() -> dict:
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    return _driving_tests_summary()


class DrivingTestStudentRef(BaseModel):
    """One slot in a driving test (SPEC §6.5): either an existing roster student (`student_id`)
    or a free-text name for a student not in the uploaded roster (`name`, added 2026-11-25 --
    a student who already knows their test day often never submits availability at all).
    Exactly one of the two."""

    student_id: str | None = None
    name: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "DrivingTestStudentRef":
        if (self.student_id is None) == (self.name is None):
            raise ValueError("each test student needs exactly one of student_id or name")
        if self.name is not None and not self.name.strip():
            raise ValueError("a free-text student name cannot be blank")
        return self


class AddDrivingTest(BaseModel):
    day: int
    test_start: int
    students: list[DrivingTestStudentRef]

    @model_validator(mode="after")
    def _one_or_two_students(self) -> "AddDrivingTest":
        if not 1 <= len(self.students) <= 2:
            raise ValueError("a driving test needs 1 or 2 students")
        return self


def _new_walk_in_test_student(name: str) -> Student:
    """SPEC §6.5 (2026-11-25): a session-only Student with no windows, for a free-text test
    entry -- never added to session.parsed (the uploaded roster), so RequestsScreen and the
    fairness rotation never see it; _effective_parsed() merges it in for everything downstream
    that needs to show or export it."""
    student = Student(
        id=f"walk-in-{uuid4().hex[:10]}", name=name.strip(), row=-1, windows=(),
        walk_in_test=True,
    )
    session.walk_in_test_students[student.id] = student
    return student


@app.post("/api/driving-tests")
def add_driving_test(body: AddDrivingTest) -> dict:
    """SPEC §6.5: date/time/1-2 students, each either a roster student or a free-text name
    (2026-11-25). The block is computed and shown (never asked for directly). Rejected outright
    (never silently adjusted) for: an unknown student_id, the same student twice, a student who
    already has a test this week (decision: one test per student per week), or a block that
    overlaps another test's (H2: one car) -- but allowed, with only a warning, outside working
    hours or either student's own window (SPEC §6.5: fixed by the licensing office). A free-text
    name never collides with "already has a test" or "same student twice" by construction (its
    ID is freshly generated here), but is still checked for a blank/whitespace-only name."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}

    resolved_ids: list[str] = []
    created_walk_ins: list[str] = []
    try:
        for ref in body.students:
            if ref.student_id is not None:
                _find_student(ref.student_id)
                resolved_ids.append(ref.student_id)
            else:
                student = _new_walk_in_test_student(ref.name)
                created_walk_ins.append(student.id)
                resolved_ids.append(student.id)

        if len(set(resolved_ids)) != len(resolved_ids):
            raise HTTPException(status_code=422, detail="DRIVING_TEST_DUPLICATE_STUDENT")

        already_tested = {sid for test in session.driving_tests for sid in test.student_ids}
        duplicate = next((sid for sid in resolved_ids if sid in already_tested), None)
        if duplicate is not None:
            raise HTTPException(status_code=409, detail="DRIVING_TEST_STUDENT_ALREADY_HAS_ONE")

        candidate = DrivingTest(
            day=body.day, test_start=body.test_start, student_ids=tuple(resolved_ids),
        )
        settings = _effective_settings()
        issues = validate(
            Schedule(()), _effective_parsed(), settings,
            driving_tests=(*session.driving_tests, candidate),
        )
        if any(i.code == "TEST_OVERLAP" for i in issues):
            raise HTTPException(status_code=409, detail="DRIVING_TEST_OVERLAPS_ANOTHER")
    except HTTPException:
        # Nothing committed on rejection -- a walk-in Student created just for this call is
        # rolled back too, so a failed add never leaves an orphaned synthetic student behind.
        for walk_in_id in created_walk_ins:
            del session.walk_in_test_students[walk_in_id]
        raise

    session.driving_tests.append(candidate)
    session.driving_tests_confirmed = False  # re-confirm after any change (like working hours)
    _mark_schedule_outdated()
    return _driving_tests_summary()


@app.delete("/api/driving-tests/{index}")
def remove_driving_test(index: int) -> dict:
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    if not 0 <= index < len(session.driving_tests):
        raise HTTPException(status_code=404, detail="DRIVING_TEST_NOT_FOUND")
    del session.driving_tests[index]
    # SPEC §6.5: a walk-in test student (2026-11-25) only ever exists for the test(s) that named
    # it -- once none remain, drop it rather than leaking it in session memory for the rest of
    # the week.
    still_referenced = {sid for test in session.driving_tests for sid in test.student_ids}
    for walk_in_id in list(session.walk_in_test_students):
        if walk_in_id not in still_referenced:
            del session.walk_in_test_students[walk_in_id]
    _mark_schedule_outdated()
    return _driving_tests_summary()


@app.post("/api/driving-tests/confirm")
def confirm_driving_tests() -> dict:
    """SPEC §6.x: its own explicit confirmation gate before Solve, same pattern as working
    hours -- "אין טסטים השבוע" is this same call with nothing added first."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    session.driving_tests_confirmed = True
    return _driving_tests_summary()


# --- Internal tests (SPEC §6.7, added 2026-11-27) --------------------------------------------


def _internal_test_dict(test: InternalTest, index: int) -> dict:
    student = _find_student(test.student_id)
    return {
        "index": index,
        "student_id": test.student_id,
        "student_name": student.name,
        "options": [
            {"day": option.day, "test_start": option.test_start} for option in test.options
        ],
    }


def _internal_tests_summary() -> dict:
    return {
        "tests": [
            _internal_test_dict(test, index) for index, test in enumerate(session.internal_tests)
        ],
        # Shares driving_tests_confirmed's own gate (SPEC §6.7): one "Tests screen" confirmation
        # covers both, rather than adding a second confirm step to the flow.
        "confirmed": session.driving_tests_confirmed,
    }


@app.get("/api/internal-tests")
def get_internal_tests() -> dict:
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    return _internal_tests_summary()


class InternalTestOptionBody(BaseModel):
    day: int
    test_start: int


class SetInternalTest(BaseModel):
    student_id: str
    options: list[InternalTestOptionBody]

    @model_validator(mode="after")
    def _at_least_one_option(self) -> "SetInternalTest":
        if not self.options:
            raise ValueError("an internal test needs at least one offered option")
        return self


@app.post("/api/internal-tests")
def set_internal_test(body: SetInternalTest) -> dict:
    """SPEC §6.7: one or more offered (day, test_start) options for a student -- one internal
    test per student per week, so calling this again for the same student replaces that
    student's own options rather than adding a second entry."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    _find_student(body.student_id)  # 404s if unknown
    session.internal_tests = [
        test for test in session.internal_tests if test.student_id != body.student_id
    ]
    session.internal_tests.append(InternalTest(
        student_id=body.student_id,
        options=tuple(
            InternalTestOption(day=o.day, test_start=o.test_start) for o in body.options
        ),
    ))
    session.driving_tests_confirmed = False  # re-confirm after any change, same as driving tests
    _mark_schedule_outdated()
    return _internal_tests_summary()


@app.delete("/api/internal-tests/{index}")
def remove_internal_test(index: int) -> dict:
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    if not 0 <= index < len(session.internal_tests):
        raise HTTPException(status_code=404, detail="INTERNAL_TEST_NOT_FOUND")
    del session.internal_tests[index]
    _mark_schedule_outdated()
    return _internal_tests_summary()


def _effective_parsed() -> ParseResult:
    """This week's parsed students with any instructor-disabled window removed (SPEC §2) --
    a disabled window never reaches candidate generation, same as if never offered -- and each
    student's `lesson_type_mode` (SPEC §5.1/§6.3) applied from the session:
    `lesson_type_week_overrides` (a "what if" extension hint's lesson-type switch, SPEC §7/§9,
    this week only) takes priority over `lesson_type_modes` (the weeks-long saved stage). Also
    merges in any walk-in driving-test students (SPEC §6.5, 2026-11-25) -- never part of the
    uploaded roster itself (session.parsed), so every other caller that reads session.parsed
    .students directly (the Requests screen's own list, the fairness rotation) stays
    roster-only, unaffected. A student in `session.removed_students` (SPEC §2/§7/§8, added
    2026-12-16) is dropped entirely -- an explicit instructor removal, not a solver outcome, so
    they reach no candidate generation, no "what if" hint, and no message; distinct from a
    disabled window, which still leaves the student in the list, just with fewer candidates."""
    students = [
        replace(
            s,
            windows=tuple(
                w for index, w in enumerate(s.windows)
                if (s.id, index) not in session.disabled_windows
            ) + session.restored_lock_windows.get(s.id, ()),
            lesson_type_mode=session.lesson_type_week_overrides.get(
                s.id, session.lesson_type_modes.get(s.id, LessonTypeMode.STANDARD_ONLY),
            ),
            must_schedule=s.id in session.must_schedule_students,
            max_sessions_per_week=session.max_sessions_per_week.get(s.id, 1),
        )
        for s in session.parsed.students
        if s.id not in session.removed_students
    ]
    students.extend(session.walk_in_test_students.values())
    # "נעל יום והמשך" (SPEC §8, added 2026-12-16): a locked student restored from WEEK_LOCK_FILE
    # who no longer appears in this upload at all -- merged in with its own synthetic window
    # (restored_lock_windows, same as the roster students' own merge above) exactly like a
    # walk-in test student above, never part of the uploaded roster itself.
    students.extend(
        replace(s, windows=s.windows + session.restored_lock_windows.get(s.id, ()))
        for s in session.restored_lock_students.values()
    )
    return ParseResult(students=students, issues=session.parsed.issues)


def _manually_removed_student_ids() -> set[str]:
    """SPEC §7/§8 (added 2026-12-13, instructor report): a student counts as manually removed
    from this week's scheduling only if the instructor turned off *every* window they
    submitted on the Requests screen -- not simply a student who never submitted one (that
    stays `NO_AVAILABILITY`). Reads `session.parsed` (raw, pre-disable), not
    `_effective_parsed()`, since the latter has already dropped the disabled windows entirely."""
    if session.parsed is None:
        return set()
    return {
        s.id for s in session.parsed.students
        if s.windows
        and all((s.id, index) in session.disabled_windows for index in range(len(s.windows)))
    }


# --- "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16, instructor report) -----------------------


def _availability_covers(student: Student, day: int, place: Place, start: int, end: int) -> bool:
    return any(
        option.day == day and option.place == place and option.start <= start and option.end >= end
        for option in student.options
    )


def _save_week_lock_state() -> None:
    """Writes the *current* locked days/lessons and "נשלח" marks to WEEK_LOCK_FILE, replacing
    whatever was there -- called after every lock/unlock and every sent/unsent mark (SPEC §8).
    A no-op if there's no week start yet (nothing to key the record by) or no solve result
    (nothing could be locked yet)."""
    if session.week_start is None:
        return
    if not session.locked_days and not session.sent_messages:
        clear_week_lock(WEEK_LOCK_FILE)
        return
    students_by_id = {s.id: s for s in _effective_parsed().students} if session.parsed else {}
    locked_lessons = tuple(
        LockedLessonRecord(
            phone=students_by_id[lesson.student_id].phone if lesson.student_id in students_by_id
            else None,
            name=students_by_id[lesson.student_id].name if lesson.student_id in students_by_id
            else lesson.student_id,
            day=lesson.day, start=lesson.start, end=lesson.end,
            lesson_type=lesson.lesson_type.value, pickup=lesson.pickup.place.value,
            drop=lesson.drop.place.value, chained=lesson.chained,
            override_codes=lesson.override_codes,
        )
        for lesson in (session.solve_result.schedule.lessons if session.solve_result else ())
        if lesson.locked and lesson.day in session.locked_days
    )
    sent_messages = tuple(
        SentMessageRecord(
            phone=students_by_id[student_id].phone if student_id in students_by_id else None,
            name=students_by_id[student_id].name if student_id in students_by_id else student_id,
            day=day, text=text,
        )
        for (student_id, day), text in session.sent_messages.items()
    )
    save_week_lock(WEEK_LOCK_FILE, WeekLockRecord(
        week_start=session.week_start.isoformat(), locked_days=tuple(sorted(session.locked_days)),
        locked_lessons=locked_lessons, sent_messages=sent_messages,
    ))


def _attach_week_lock_if_matching() -> None:
    """Called right after the instructor sets this run's week start (SPEC §2 step 5) -- the
    earliest point both this week's identity and this week's own roster/routing are known. If
    WEEK_LOCK_FILE holds a record for a *different* week, it's left untouched on disk (so last
    week's locks never leak into a new one); if there's no record at all, this is a no-op.

    Re-attaches by phone (fallback: name) rather than student ID, since a newer Base44 export of
    the same week is not guaranteed to reuse the same IDs. A matched student's lesson is kept
    exactly, with a synthetic window covering it (restored_lock_windows) so H1 never rejects it
    even if their real, current availability changed -- reported as "availability_changed", not
    dropped. A student missing from this upload entirely can only be restored if neither their
    pickup nor their drop is HOME: there is no address left to re-geocode for someone who didn't
    submit anything this week, so a HOME-involved lock with no roster match is reported as
    unrestorable, kept only on disk in case a later upload includes them again."""
    session.locked_days = set()
    session.restored_lock_students = {}
    session.restored_lock_windows = {}
    session.pending_locked_lessons = ()
    session.week_lock_report = None
    if session.parsed is None or session.week_start is None or session.week_routing is None:
        return
    record = load_week_lock(WEEK_LOCK_FILE)
    if record is None or record.week_start != session.week_start.isoformat():
        return
    lookup = build_student_lookup(session.parsed.students)
    locked_lessons: list[Lesson] = []
    matched_names: list[str] = []
    availability_changed_names: list[str] = []
    missing_restored_names: list[str] = []
    missing_unrestorable_names: list[str] = []
    for item in record.locked_lessons:
        pickup_place, drop_place = Place(item.pickup), Place(item.drop)
        found_in_roster = True
        student = match_student(item.phone, item.name, lookup)
        if student is None:
            found_in_roster = False
            if Place.HOME in (pickup_place, drop_place):
                missing_unrestorable_names.append(item.name)
                continue
            synthetic_id = f"locked-missing-{uuid4().hex[:10]}"
            student = Student(id=synthetic_id, name=item.name, row=-1, windows=())
            session.restored_lock_students[synthetic_id] = student
        window = Window(item.day, item.start, item.end, (pickup_place,))
        session.restored_lock_windows[student.id] = (
            *session.restored_lock_windows.get(student.id, ()), window,
        )
        pickup_location = _resolved_location_for(student, pickup_place)
        drop_location = _resolved_location_for(student, drop_place)
        if pickup_location is None or drop_location is None:
            (missing_unrestorable_names if not found_in_roster else availability_changed_names
             ).append(item.name)
            session.restored_lock_windows.pop(student.id, None)
            session.restored_lock_students.pop(student.id, None)
            continue
        locked_lessons.append(Lesson(
            student_id=student.id, day=item.day, start=item.start, end=item.end,
            lesson_type=LessonType(item.lesson_type), pickup=pickup_location, drop=drop_location,
            chained=item.chained, locked=True, override_codes=item.override_codes,
        ))
        if found_in_roster:
            matched_names.append(student.name)
            if not _availability_covers(student, item.day, pickup_place, item.start, item.end):
                availability_changed_names.append(student.name)
        else:
            missing_restored_names.append(student.name)
    session.pending_locked_lessons = tuple(locked_lessons)
    session.locked_days = set(record.locked_days)
    for sent in record.sent_messages:
        student = match_student(sent.phone, sent.name, lookup)
        if student is not None:
            session.sent_messages[(student.id, sent.day)] = sent.text
    session.week_lock_report = {
        "matched": matched_names,
        "availability_changed": availability_changed_names,
        "missing_restored": missing_restored_names,
        "missing_unrestorable": missing_unrestorable_names,
    }


def _schedule_has_rule_violations(
    schedule: Schedule, parsed: ParseResult, settings: Settings,
    travel_minutes: TravelMinutes | None, driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
) -> bool:
    """A final safety net, not a second rule implementation (CLAUDE.md): the solver trusts its
    own constraints by construction and never calls validate() on its own output -- but one
    known gap does let a solved result violate a hard rule regardless: a locked lesson (H4) is
    held at its own exact start with no re-check against the day's working hours (H6), so if the
    instructor narrows a day's hours (or adds a blocked range) after locking a lesson that was
    legal under the old hours, a later partial re-solve (SPEC §8 resolve_partial) keeps it
    exactly, now outside the new hours (found 2026-11-18, instructor report). This is the one
    place that actually checks a solve's result the same way every manual edit already is, and
    the caller must refuse the result outright (never show it in Review or export) when this
    returns True -- logging alone, as it used to, let an instructor-facing H6 violation through
    silently."""
    issues = validate(
        schedule, parsed, settings, travel_minutes, driving_tests=driving_tests,
        internal_tests=internal_tests, internal_test_meeting_point=internal_test_meeting_point,
    )
    errors = [i for i in issues if i.severity == Severity.ERROR]
    if errors:
        logging.error(
            "solve() produced a schedule with %d rule violation(s): %s",
            len(errors), sorted({i.code for i in errors}),
        )
    return bool(errors)


def _split_locked_lessons_by_hours(
    locked_lessons: tuple[Lesson, ...], parsed: ParseResult, settings: Settings,
    travel_minutes: TravelMinutes | None,
) -> tuple[tuple[Lesson, ...], tuple[str, ...]]:
    """SPEC §8 resolve_partial (2026-11-19 instructor report): a locked lesson (H4) is held at
    its own exact start with no re-check against the day's working hours, so if the instructor
    narrows a day's hours (or adds a blocked range) after locking a lesson that was legal under
    the old hours, carrying it forward unchanged into a partial re-solve would reproduce that
    now-illegal lesson exactly. Auto-unlocks it instead (dropped from the locked set entirely,
    so the re-solve is free to decide that student's day like any other unlocked candidate) --
    only for `H6_OUTSIDE_HOURS` specifically; any other violation among the locked lessons is
    left alone, for `_schedule_has_rule_violations`'s own final gate to catch as before. Returns
    `(kept, auto_unlocked_student_ids)`."""
    if not locked_lessons:
        return locked_lessons, ()
    issues = validate(Schedule(locked_lessons), parsed, settings, travel_minutes)
    outside_hours = {
        issue.student_id for issue in issues
        if issue.severity == Severity.ERROR and issue.code == "H6_OUTSIDE_HOURS"
        and issue.student_id is not None
    }
    if not outside_hours:
        return locked_lessons, ()
    kept = tuple(
        lesson for lesson in locked_lessons if lesson.student_id not in outside_hours
    )
    return kept, tuple(sorted(outside_hours))


def _prepare_week_and_travel(
    parsed: ParseResult, settings: Settings, places: dict,
    week_routing: WeekRouting | None, driving_tests: tuple[DrivingTest, ...],
    internal_tests: tuple[InternalTest, ...] = (),
) -> tuple[WeekRouting, TravelMinutes, Location | None]:
    """Shared by the main solve job and the 50/50 comparison job (SPEC §6.6): resolves this
    week's locations (reusing `week_routing` as-is if given, SPEC §8's partial re-solve) and
    builds the drive-time matrix. `session.week_routing` is updated either way, since both jobs
    resolve the exact same students/places -- a mall-sentinel candidate's location, pre-fetched
    here for one job, is simply reused by the other at no extra cost. Returns the internal
    test's meeting point too (SPEC §6.7), resolved once here -- `None` if no internal test is
    entered this week, or its Places entry/geocode isn't available."""
    _t0 = time.monotonic()
    provider = make_provider()
    week = week_routing if week_routing is not None else build_location_for(
        provider, parsed.students, places,
    )
    _t1 = time.monotonic()
    # Both lesson types (build_candidates' default): the matrix must cover every location
    # a DOUBLE upgrade could ever need too, not just stage 1's STANDARD-only candidates.
    candidates = build_candidates(parsed, settings, week.location_for)
    if driving_tests and parsed.students:
        # SPEC §6.x: candidate_location_pairs (routing.py) derives its whole location set
        # from `candidates` alone -- a driving test's mall point needs to be in there too,
        # even on a week where no *regular* candidate happens to use the mall at all, or
        # the matrix would never cover it and the test's own circuit node would have no
        # drive time to/from anything.
        mall = week.location_for(parsed.students[0], Place.MALL)
        if mall is not None:
            candidates = candidates + [
                Candidate(
                    student_id=f"__test_matrix__{i}", lesson_type=LessonType.TEST,
                    day=test.day, pickup=mall, drop=mall, duration=0,
                    earliest_start=0, latest_start=0,
                )
                for i, test in enumerate(driving_tests)
            ]
    meeting_point: Location | None = None
    if internal_tests:
        # Resolved once already, at upload (SPEC §8/§6.7: resolve_week resolves it
        # unconditionally, same as the mall) -- a plain lookup here, never a fresh provider
        # call at solve time. `None` if it isn't a verified Places entry yet; the Tests screen's
        # own failure alert (main.py's _internal_test_failures_dict) says so by name.
        meeting_point_resolution = session.place_resolutions.get(
            normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME),
        )
        meeting_point = (
            meeting_point_resolution.location() if meeting_point_resolution else None
        )
        if meeting_point is not None:
            # `week.coordinates` may not already have this (e.g. `week` was just freshly
            # built, or session.place_resolutions was set independently of it) -- registered
            # explicitly rather than assumed, the exact gap found running this against real
            # data (2026-11-27) and again by a test exercising the fresh-build path
            # (2026-11-28): build_travel_minutes KeyErrors otherwise.
            week.coordinates[meeting_point.key] = meeting_point_resolution.resolved_coordinates
            # Same matrix-coverage trick as the driving test's mall sentinel above: a zero-
            # duration synthetic candidate so the meeting point is guaranteed to be in the
            # travel matrix even on a week with no other candidate located there.
            candidates = candidates + [Candidate(
                student_id="__internal_test_matrix__", lesson_type=LessonType.TEST,
                day=0, pickup=meeting_point, drop=meeting_point, duration=0,
                earliest_start=0, latest_start=0,
            )]
            # SPEC §6.7/§8 (fixed 2026-11-28, instructor report): the sentinel above only
            # covers the meeting point itself -- a specific student's own pickup/drop
            # (home/school/mall) for an offered option is covered by a *regular* candidate
            # only if some day/place of theirs already produces one, which an internal test's
            # own exemption from H1 makes no guarantee of at all (the offered day/time comes
            # from the other instructor's own schedule, not this student's submitted windows).
            # Without this, a pair simply missing from the matrix and a pair genuinely too far
            # apart look identical to `drive_minutes` (both `None`) -- read as "too far" by
            # build_internal_test_candidates, which is the bug this fixes: one more
            # self-loop sentinel per distinct pickup/drop location actually needed, so every
            # (that location, meeting_point) pair is in both the origins and destinations
            # rectangle, same trick as the mall sentinel above.
            locations_needed: dict[str, Location] = {}
            for pickup_location, drop_location in internal_test_pickup_drop_locations(
                internal_tests, parsed, week.location_for,
            ):
                locations_needed.setdefault(pickup_location.key, pickup_location)
                locations_needed.setdefault(drop_location.key, drop_location)
            candidates = candidates + [
                Candidate(
                    student_id=f"__internal_test_matrix_loc__{i}", lesson_type=LessonType.TEST,
                    day=0, pickup=location, drop=location, duration=0,
                    earliest_start=0, latest_start=0,
                )
                for i, location in enumerate(locations_needed.values())
            ]
    _t2 = time.monotonic()
    _elements_before = week.matrix_elements_used
    travel_minutes = build_travel_minutes(provider, week, candidates)
    _t3 = time.monotonic()
    _new_elements = week.matrix_elements_used - _elements_before
    usage = record_matrix_elements(MATRIX_USAGE_FILE, _new_elements)
    logging.info(
        "pre-solve: %.1fs provider+locations, %.1fs candidates (%d), %.1fs matrix call "
        "(%d new matrix elements, %d/%d this month)",
        _t1 - _t0, _t2 - _t1, len(candidates), _t3 - _t2,
        _new_elements, usage.elements, FREE_MONTHLY_CAP,
    )
    session.week_routing = week
    session.missing_travel_pairs = missing_travel_pair_count(week)
    if session.missing_travel_pairs:
        # SPEC §7/§9 (2026-12-11, instructor report): logged here, before the solve itself
        # runs, so a bad week is visible in the log even if nobody checks the Review screen's
        # own warning (built from this same count) -- never the addresses/coordinates
        # themselves (CLAUDE.md: no PII in logs), just the count.
        logging.info(
            "missing travel-time pairs: %d (some NO_FREE_SLOT/DRIVE_TIME_UNKNOWN results may "
            "really be missing data, not congestion)", session.missing_travel_pairs,
        )
    return week, travel_minutes, meeting_point


def _reattach_override_codes(schedule: Schedule, locked_lessons: tuple[Lesson, ...]) -> Schedule:
    """A locked lesson survives a (partial) re-solve exactly (H4) -- same student, day, start,
    end, type, pickup, drop -- but not as the same `Lesson` object: the solver re-derives it
    from a pinned single-point `Candidate` (`_locked_candidate`, solver.py), which has no
    `override_codes` field to carry across. Re-attaches it here, by (student_id, day) -- the
    one pair H4 guarantees stays unique and unchanged -- so a confirmed override (SPEC §6.1/§8,
    added 2026-12-13) still marks the lesson, and `validate()`'s own downgrade step still
    applies, after every re-solve."""
    override_by_key = {
        (lesson.student_id, lesson.day): lesson.override_codes
        for lesson in locked_lessons if lesson.override_codes
    }
    if not override_by_key:
        return schedule
    return Schedule(tuple(
        replace(lesson, override_codes=override_by_key[(lesson.student_id, lesson.day)])
        if (lesson.student_id, lesson.day) in override_by_key else lesson
        for lesson in schedule.lessons
    ))


def _run_solve(
    parsed: ParseResult, settings: Settings, places: dict,
    locked_lessons: tuple[Lesson, ...] = (), week_routing: WeekRouting | None = None,
    driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
) -> None:
    """`week_routing`, if given (a partial re-solve, SPEC §8), is reused as-is instead of
    rebuilt -- `build_location_for`/`build_travel_minutes` already skip anything it has."""
    try:
        week, travel_minutes, meeting_point = _prepare_week_and_travel(
            parsed, settings, places, week_routing, driving_tests, internal_tests,
        )
        # on_checkpoint (SPEC §12 M4 scope note, layer 3): published after every completed
        # tier, so GET /api/review can serve the latest checkpoint while this is still running,
        # and a killed job still leaves the last good schedule in the session, not nothing.
        # fairness_boost_by_student (SPEC §6.2) is harmless to pass even under the legacy
        # objective -- it's only read when objective_mode is "cost_aware".
        fairness_boost_by_student = boost_for(
            session.fairness_state, settings.fairness_boost_per_missed_week,
        )
        reflow_sink: dict = {}
        session.solve_result = solve_schedule(
            parsed, settings, travel_minutes, week.location_for, locked_lessons,
            on_checkpoint=lambda checkpoint: setattr(session, "solve_result", checkpoint),
            driving_tests=driving_tests, fairness_boost_by_student=fairness_boost_by_student,
            internal_tests=internal_tests, internal_test_meeting_point=meeting_point,
            reflow_sink=reflow_sink,
        )
        session.solve_result = replace(
            session.solve_result,
            schedule=_reattach_override_codes(session.solve_result.schedule, locked_lessons),
        )
        session.stage2_reflow_state = reflow_sink.get("state")
        if _schedule_has_rule_violations(
            session.solve_result.schedule, parsed, settings, travel_minutes, driving_tests,
            internal_tests, meeting_point,
        ):
            session.solve_result = None
            session.solve_error = "SCHEDULE_RULE_VIOLATION"
            session.solve_status = "error"
            return
        session.solve_status = "done"
        # SPEC §8 (added 2026-12-16): once consumed by a successful solve, the resulting
        # schedule's own lesson.locked flags are the live source of truth -- clearing this means
        # a later, genuinely fresh re-solve (not resolve_partial) doesn't keep re-injecting a
        # stale restore baseline over whatever the instructor has changed since.
        session.pending_locked_lessons = ()
        session.solve_wall_seconds = (
            time.monotonic() - session.solve_started_at
            if session.solve_started_at is not None else None
        )
        # SPEC §7/§8 (added 2026-12-13, instructor report): a student the instructor manually
        # excluded (every window turned off on the Requests screen) is an intentional decision,
        # not a scheduling failure -- override the solver's own NO_AVAILABILITY after the fact
        # (the solver itself only ever sees the already-filtered `_effective_parsed()`, so it
        # can't tell "submitted nothing" from "turned everything off" apart on its own).
        manually_removed = _manually_removed_student_ids()
        if manually_removed:
            session.solve_result = replace(
                session.solve_result,
                unscheduled=tuple(
                    replace(item, reason=MANUALLY_REMOVED_REASON, detail="")
                    if item.student_id in manually_removed and item.reason == "NO_AVAILABILITY"
                    else item
                    for item in session.solve_result.unscheduled
                ),
            )
        # "What if" hints (SPEC §7/§9, redone 2026-12-13): a handful of real trial resolves
        # (widened day hours, a lesson-type switch) against the actual input -- `solve_status`
        # is already "done" above, so the Review screen shows the real schedule immediately and
        # these just fill in a little later, in this same background thread. `extension_hints_
        # status` lets it show a "מחפש הצעות לשיפור..." note while that keeps running, and each
        # hint is appended to `session.extension_hints` as its own trial finishes (`on_hint`),
        # not only once every trial is done -- a slow trial no longer hides an earlier one's
        # already-found hint. A failure here must never flip the already-"done" solve to
        # "error" -- the real schedule is valid and shown either way; hints are a bonus.
        session.extension_hints_status = "computing"
        try:
            session.extension_hints = tuple(extension_hints(
                session.solve_result, parsed, settings, travel_minutes, week.location_for,
                driving_tests, internal_tests, meeting_point, fairness_boost_by_student,
                on_hint=lambda hint: setattr(
                    session, "extension_hints", (*session.extension_hints, hint),
                ),
            ))
        except Exception:
            logging.exception("extension_hints failed unexpectedly")
        finally:
            session.extension_hints_status = "done"
    except GeoError as exc:
        session.solve_error = exc.category  # never the exception's own text (CLAUDE.md)
        session.solve_status = "error"
    except Exception:  # the job must never vanish a user's run without a status
        # A safe, generic category for the instructor (never the exception's own type or
        # message, CLAUDE.md) -- the real detail goes to the server log only, student IDs at
        # most, never names/addresses (logging.exception captures the traceback; nothing here
        # ever touches student records, so there's nothing personal in it to begin with).
        logging.exception("solve() failed unexpectedly")
        session.solve_error = "SOLVE_FAILED"
        session.solve_status = "error"


def _build_solve_inputs() -> tuple[ParseResult, Settings, dict]:
    """Shared by every solve path."""
    parsed = _effective_parsed()
    settings = Settings(
        working_hours=_effective_working_hours(),
        cancelled_days=frozenset(session.cancelled_days),
        **default_settings_overrides(),
    )
    places = dict(session.places)
    return parsed, settings, places


def _start_solve_thread(locked_lessons: tuple[Lesson, ...] = (),
                        week_routing: WeekRouting | None = None) -> None:
    """`week_routing` defaults to the session's own (built eagerly at upload, SPEC §8) -- a
    caller only passes one explicitly to override that, which nothing currently does."""
    if week_routing is None:
        week_routing = session.week_routing
    parsed, settings, places = _build_solve_inputs()
    driving_tests = tuple(session.driving_tests)
    internal_tests = tuple(session.internal_tests)
    session.solve_status = "running"
    session.solve_error = None
    session.solve_started_at = time.monotonic()
    session.solve_wall_seconds = None
    session.schedule_outdated = False  # a fresh solve, against current inputs, starts here
    session.extension_hints = ()
    session.extension_hints_status = "idle"
    session.solve_thread = threading.Thread(
        target=_run_solve,
        args=(parsed, settings, places, locked_lessons, week_routing, driving_tests,
              internal_tests),
        daemon=True,
    )
    session.solve_thread.start()


@app.post("/api/solve")
def start_solve() -> dict:
    """Starts the solve as a background job (SPEC §12 M4 scope note) if every gate SPEC §2
    requires is already passed; otherwise reports which one isn't, rather than starting anyway."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    if session.geocoding_error is not None:
        # SPEC §8: if nothing could be geocoded at all, every address/school looks unresolved
        # and the solve would be meaningless -- blocked here too, not just in the UI, in case a
        # future screen ever calls this directly without going through that check first.
        return {"error": "GEOCODING_UNAVAILABLE", "geocoding_error": session.geocoding_error}
    if not session.validation_acknowledged:
        return {"error": "VALIDATION_NOT_ACKNOWLEDGED"}
    if not session.working_hours_confirmed:
        return {"error": "WORKING_HOURS_NOT_CONFIRMED"}
    if not session.driving_tests_confirmed:
        return {"error": "DRIVING_TESTS_NOT_CONFIRMED"}
    if session.solve_status == "running":
        # No two CP-SAT runs at once: rejected outright, not silently merged into the one
        # already going.
        return {"error": "SOLVE_ALREADY_RUNNING", **_solve_status_dict()}

    session.solve_result = None  # a fresh solve, not a re-solve: no stale result to keep around
    session.auto_unlocked_students = ()  # no locks carried over from a prior resolve, either
    # SPEC §8 (added 2026-12-16): a locked lesson re-attached from WEEK_LOCK_FILE (same week,
    # no existing schedule yet to carry its own lesson.locked flags) is seeded here as this
    # fresh solve's own locked_lessons baseline -- the same H4 mechanism resolve_partial already
    # uses for an in-session re-solve, just given to the very first solve instead.
    _start_solve_thread(locked_lessons=session.pending_locked_lessons)
    return _solve_status_dict()


def _solve_result_dict() -> dict:
    result = session.solve_result
    return {
        "status": result.status,
        "objective_gap": result.objective_gap,
        "tiers_completed": result.tiers_completed,
        "tiers_total": result.tiers_total,
        "deterministic_time_used": result.deterministic_time_used,
        "possibly_nonreproducible": result.possibly_nonreproducible,
        "scheduled_count": len(result.schedule.lessons),
        "unscheduled_count": len(result.unscheduled),
    }


def _solve_status_dict() -> dict:
    elapsed = (
        time.monotonic() - session.solve_started_at
        if session.solve_started_at is not None else None
    )
    status = session.solve_status
    if status == "running" and elapsed is not None and elapsed > SOLVE_WALL_CLOCK_CEILING_SECONDS:
        status = "timeout"  # reported only -- see SOLVE_WALL_CLOCK_CEILING_SECONDS's note
    body = {
        "status": status, "elapsed_seconds": elapsed,
        "ceiling_seconds": SOLVE_WALL_CLOCK_CEILING_SECONDS,
    }
    if session.solve_status == "done":
        body["result"] = _solve_result_dict()
    if session.solve_status == "error":
        body["error"] = session.solve_error
    return body


@app.get("/api/solve/status")
def solve_status() -> dict:
    return _solve_status_dict()


def _previous_by_lesson(schedule: Schedule) -> dict[int, Lesson | None]:
    """Maps `id(lesson)` (safe for one request's lifetime, same pattern as export.py's
    `leg_by_lesson`) to the previous lesson in its own day's start-sorted order, or `None` for a
    day's first lesson -- so `_lesson_dict` can classify each pair's handover state (SPEC §6.1,
    added 2026-11-25) without changing `review()`'s own lesson list order, which the review
    edit endpoints (swap/move/lock/...) index into positionally."""
    by_day: dict[int, list[Lesson]] = {}
    for lesson in schedule.lessons:
        by_day.setdefault(lesson.day, []).append(lesson)
    previous: dict[int, Lesson | None] = {}
    for day_lessons in by_day.values():
        day_lessons = sorted(day_lessons, key=lambda lesson: lesson.start)
        for index, lesson in enumerate(day_lessons):
            previous[id(lesson)] = day_lessons[index - 1] if index > 0 else None
    return previous


def _internal_test_start_for(
    lesson: Lesson, settings: Settings, meeting_point: Location | None,
    travel_minutes: TravelMinutes,
) -> int | None:
    """SPEC §6.7/§8 (fixed 2026-11-29, instructor report -- critical display bug): the fixed
    test start, recovered from the session's own offered options -- matching by day alone
    (the original approach) is ambiguous whenever a student has 2+ offered options the same
    day, and once showed one option's test_start on a session whose solved start/end only
    actually fit a *different* same-day option, putting the displayed test time outside the
    session's own span. `internal_test_option_for_lesson` (solver.py) disambiguates by each
    option's own feasible start window instead."""
    test = next(
        (t for t in session.internal_tests if t.student_id == lesson.student_id), None,
    )
    if test is None:
        return None
    option = internal_test_option_for_lesson(test, lesson, settings, meeting_point, travel_minutes)
    return option.test_start if option else None


def _lesson_dict(
    lesson: Lesson, previous: Lesson | None, places_by_id: dict[str, PlaceEntry],
    settings: Settings, travel_minutes: TravelMinutes,
    meeting_point: Location | None = None,
) -> dict:
    if previous is None:
        transfer_kind, chained_drive_minutes, solo_drive_minutes = None, None, None
    else:
        transfer_kind, chained_drive_minutes, solo_drive_minutes = transfer_info(
            previous, lesson, settings, travel_minutes,
        )
    is_internal_test = lesson.lesson_type == LessonType.INTERNAL_TEST
    return {
        "student_id": lesson.student_id, "day": lesson.day, "start": lesson.start,
        "end": lesson.end, "lesson_type": lesson.lesson_type.value,
        "pickup": lesson.pickup.place.value, "drop": lesson.drop.place.value,
        # Visual design pass (2026-11-13): the specific place, not just its type -- a school's
        # own name, not just "בית הספר" -- the instructor's most-needed information per lesson.
        "pickup_label": export._place_display(lesson.pickup, places_by_id),
        "drop_label": export._place_display(lesson.drop, places_by_id),
        "chained": lesson.chained, "locked": lesson.locked,
        "override_codes": list(lesson.override_codes),
        # SPEC §6.1 (added 2026-11-25): the three-state handover classification (CHAINED,
        # HANDOVER, SOLO) plus the two display minute figures that replaced the old single,
        # ambiguous "transfer time" (which showed 0 for a same-place handover exactly as it
        # would for a true zero-distance solo drive). None for a day's first lesson.
        "transfer_kind": transfer_kind,
        "chained_drive_minutes": chained_drive_minutes,
        "solo_drive_minutes": solo_drive_minutes,
        # SPEC §10 (added 2026-11-26): display-only flag, never a rule -- a solo drive longer
        # than long_solo_drive_minutes is highlighted in red.
        "solo_drive_is_long": (
            solo_drive_minutes is not None and solo_drive_minutes > settings.long_solo_drive_minutes
        ),
        # SPEC §6.7 (added 2026-11-27): "טסט פנימי" display -- the fixed test time and meeting
        # point, None for every other lesson.
        "internal_test_start": (
            _internal_test_start_for(lesson, settings, meeting_point, travel_minutes)
            if is_internal_test else None
        ),
        "internal_test_meeting_point_label": (
            INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME if is_internal_test else None
        ),
    }


def _unscheduled_dict(item: Unscheduled) -> dict:
    return {
        "student_id": item.student_id, "reason": item.reason, "detail": item.detail,
        "must_schedule": item.student_id in session.must_schedule_students,
    }


def _break_suggestion_dict(suggestion: BreakSuggestion) -> dict:
    student = next(
        (s for s in session.parsed.students if s.id == suggestion.student_id), None,
    ) if session.parsed else None
    return {
        "day": suggestion.day, "lesson_index": suggestion.lesson_index,
        "student_id": suggestion.student_id,
        "student_name": student.name if student else suggestion.student_id,
        "lesson_start": suggestion.lesson_start,
        "idle_saved_minutes": suggestion.idle_saved_minutes,
        "closes_long_break": suggestion.closes_long_break,
        "old_first_start": suggestion.old_first_start,
        "new_first_start": suggestion.new_first_start,
        "old_last_end": suggestion.old_last_end, "new_last_end": suggestion.new_last_end,
    }


_MIN_IDLE_SAVED_MINUTES = 60  # SPEC §8 (2026-12-01): a suggestion that doesn't close a long
                              # break outright is only shown if it saves at least this much
                              # idle time that day -- otherwise a lesson that's merely a little
                              # inconvenient would get suggested for removal too.


def _driving_test_blocks(settings: Settings) -> list[Lesson]:
    """Driving-test blocks as locked, mall-anchored `Lesson`s, mirroring `solve()`'s own
    `_test_lesson` (SPEC §6.5/§8, fixed 2026-12-01): `Schedule.lessons` never contains a TEST
    block -- the solver deliberately strips them out once solving is done -- so day metrics and
    break suggestions, which only ever see `schedule.lessons`, were blind to a test occupying
    real time on its day. Returns `[]` (rather than raising) if a test's mall location can't be
    resolved; that can only happen before a solve ever ran, when there is nothing to display
    for yet anyway."""
    if not session.driving_tests or session.week_routing is None:
        return []
    students_by_id = {s.id: s for s in _effective_parsed().students}
    blocks: list[Lesson] = []
    for test in session.driving_tests:
        first_student = students_by_id.get(test.student_ids[0])
        mall = (
            session.week_routing.location_for(first_student, Place.MALL)
            if first_student else None
        )
        if mall is None:
            continue
        blocks.append(_test_lesson(test, settings, mall))
    return blocks


def _day_summary(
    lessons: list[Lesson], settings: Settings, travel_minutes: TravelMinutes | None,
) -> tuple[int, int, int, int] | None:
    """(first_start, last_end, idle_minutes, long_break_count) for one day's lessons (real
    lessons plus any test blocks, both already merged by the caller) -- `None` if `lessons` is
    empty (every lesson on that day was removed)."""
    metrics = compute_week_metrics(Schedule(lessons=tuple(lessons)), settings, travel_minutes)
    if not metrics.days:
        return None
    day = metrics.days[0]
    ordered = sorted(lessons, key=lambda lesson: lesson.start)
    long_break_count = sum(
        1 for pos in range(1, len(ordered))
        if ordered[pos].start - ordered[pos - 1].end > settings.long_break_minutes
    )
    return day.first_start, day.last_end, day.idle_minutes, long_break_count


def _compute_break_suggestions(
    result: SolveResult, settings: Settings, travel_minutes: TravelMinutes | None,
) -> tuple[BreakSuggestion, ...]:
    """SPEC §8 (reworked 2026-12-01, instructor report): a bare removal used to decide whether
    to suggest a lesson, but a removed lesson's neighbours stay at their old clock times unless
    something actually re-times them -- so the obvious case (the removed lesson's chained
    successor, or any lesson the day's own slack could pull earlier) never triggered the old
    "closes the gap exactly" check. This version removes each candidate lesson for real (via
    `evaluate_break_removal`, a genuine stage-2 reflow of that lesson's day, day order and
    chain/unchained nature unchanged) and only suggests it if the reflowed day either has fewer
    long breaks than before, or saves at least `_MIN_IDLE_SAVED_MINUTES` of idle time -- no
    restriction to a day with exactly one long break, since a real reflow (not a static gap
    count) now decides whether removal actually helps.

    Returns `()` without even trying if `session.stage2_reflow_state` is missing or stale (any
    manual edit since the last real solve invalidates it, SPEC §8) -- a suggestion is only ever
    offered against the solver's own fresh result."""
    state: Stage2ReflowState | None = session.stage2_reflow_state
    if state is None:
        return ()
    test_blocks = _driving_test_blocks(settings)
    test_by_day: dict[int, list[Lesson]] = defaultdict(list)
    for block in test_blocks:
        test_by_day[block.day].append(block)

    by_day: dict[int, list[tuple[int, Lesson]]] = defaultdict(list)
    for index, lesson in enumerate(result.schedule.lessons):
        by_day[lesson.day].append((index, lesson))

    idx_by_student_day = {
        (cand.student_id, cand.day): idx for idx, cand, _start in state.winning
    }

    suggestions: list[BreakSuggestion] = []
    for day, indexed in sorted(by_day.items()):
        day_all = sorted(indexed, key=lambda item: item[1].start)
        day_all_with_tests = sorted(
            [*day_all, *((-1, block) for block in test_by_day.get(day, ()))],
            key=lambda item: item[1].start,
        )
        old_summary = _day_summary(
            [lesson for _index, lesson in day_all_with_tests], settings, travel_minutes,
        )
        if old_summary is None:
            continue
        old_first_start, old_last_end, old_idle, old_long_count = old_summary
        if old_long_count == 0:
            continue

        long_gap_positions = [
            pos for pos in range(1, len(day_all_with_tests))
            if day_all_with_tests[pos][1].start - day_all_with_tests[pos - 1][1].end
            > settings.long_break_minutes
        ]

        # Per gap, the later side is tried first (matches how the instructor themselves would
        # frame it -- "this lesson shows up after a gap"), the earlier side only if the later
        # one doesn't qualify; a position already scored for an earlier gap isn't re-scored
        # (e.g. two long gaps sharing a lesson between them).
        best: tuple[tuple[bool, int], BreakSuggestion] | None = None
        scored_positions: set[int] = set()
        for gap_pos in long_gap_positions:
            for pos in (gap_pos, gap_pos - 1):
                if pos in scored_positions:
                    continue
                scored_positions.add(pos)
                index, lesson = day_all_with_tests[pos]
                if index == -1 or lesson.locked or lesson.lesson_type == LessonType.TEST:
                    continue
                remove_idx = idx_by_student_day.get((lesson.student_id, lesson.day))
                if remove_idx is None:
                    continue
                reflowed = evaluate_break_removal(state, remove_idx)
                if reflowed is None:
                    continue
                reflowed_day = [ls for ls in reflowed if ls.day == day] + test_by_day.get(day, [])
                new_summary = _day_summary(reflowed_day, settings, travel_minutes)
                if new_summary is None:
                    new_first_start, new_last_end, new_idle, new_long_count = (
                        old_first_start, old_last_end, 0, 0,
                    )
                else:
                    new_first_start, new_last_end, new_idle, new_long_count = new_summary
                idle_saved = old_idle - new_idle
                closes = new_long_count < old_long_count
                if not (closes or idle_saved >= _MIN_IDLE_SAVED_MINUTES):
                    continue
                score = (closes, idle_saved)
                if best is None or score > best[0]:
                    best = (score, BreakSuggestion(
                        day=day, lesson_index=index, student_id=lesson.student_id,
                        lesson_start=lesson.start, idle_saved_minutes=idle_saved,
                        closes_long_break=closes, old_first_start=old_first_start,
                        new_first_start=new_first_start, old_last_end=old_last_end,
                        new_last_end=new_last_end,
                    ))
        if best is not None:
            suggestions.append(best[1])
    return tuple(suggestions)


def _break_suggestions_for_result(
    result: SolveResult, settings: Settings, travel_minutes: TravelMinutes | None,
) -> tuple[BreakSuggestion, ...]:
    """Cached per `result.schedule` object (SPEC §8): the reflow simulation above runs real
    CP-SAT calls, too slow to redo on every GET /api/review poll of an unchanged schedule."""
    if session.break_suggestions_cache_schedule is not result.schedule:
        session.break_suggestions_cache_schedule = result.schedule
        session.break_suggestions_cache = _compute_break_suggestions(
            result, settings, travel_minutes,
        )
    return session.break_suggestions_cache


def _day_metrics_dict(day: DayMetrics) -> dict:
    return {
        "day": day.day, "first_start": day.first_start, "last_end": day.last_end,
        "teaching_minutes": day.teaching_minutes, "idle_minutes": day.idle_minutes,
        "solo_drive_minutes": day.solo_drive_minutes, "teaching_share": day.teaching_share,
    }


def _week_metrics_dict(metrics: WeekMetrics) -> dict:
    return {
        "days": [_day_metrics_dict(day) for day in metrics.days],
        "total_teaching_minutes": metrics.total_teaching_minutes,
        "total_idle_minutes": metrics.total_idle_minutes,
        "total_solo_drive_minutes": metrics.total_solo_drive_minutes,
    }


_HOME_USABLE_STATUSES = frozenset({"verified", "overridden", "pinned"})


def _minutes_to_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _internal_test_failure_reason(test: InternalTest) -> str:
    """SPEC §6.7/§8 (reasons split out 2026-11-28, instructor report): names which location is
    actually the problem -- the meeting point (a standing setting, same fix for every student)
    or this specific student's own home -- rather than one generic message that leaves the
    instructor guessing. `build_internal_test_candidates` already screens out an option whose
    two drive legs don't fit in the 75-minute teaching portion or whose locations/travel data
    are missing -- if that leaves zero candidates at all (and both locations check out), the
    problem is the offered times themselves, not a week-scheduling conflict (most likely:
    outside working hours, since H1 itself is only a warning for an internal test)."""
    meeting_point_resolution = session.place_resolutions.get(
        normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME),
    )
    if meeting_point_resolution is None or meeting_point_resolution.status != "verified":
        return (
            f"נקודת המפגש לטסט הפנימי ({INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME}) "
            "לא אומתה -- יש לתקן אותה במסך האימות"
        )
    home_resolution = session.home_resolutions.get(test.student_id)
    if home_resolution is None or home_resolution.status not in _HOME_USABLE_STATUSES:
        return "כתובת הבית של התלמיד/ה לא אומתה -- יש לתקן אותה במסך האימות"
    if session.week_routing is None:
        return "לא ניתן היה לשבץ את הטסט הפנימי בלוח השבוע"
    meeting_point = meeting_point_resolution.location()
    settings = _effective_settings()
    location_for = session.week_routing.location_for
    travel_minutes = session.week_routing.travel_minutes
    candidates = build_internal_test_candidates(
        (test,), _effective_parsed(), settings, location_for, meeting_point, travel_minutes,
    )
    if not candidates:
        option_lines = _internal_test_option_diagnostics(
            test, _effective_parsed(), settings, location_for, meeting_point, travel_minutes,
        )
        return "אף אחת מהאפשרויות שהוצעו לא ניתנת למימוש: " + "; ".join(option_lines)
    return "לא ניתן היה לשבץ את הטסט הפנימי בלוח השבוע (שעות עבודה או עומס שבועי)"


def _internal_test_option_diagnostics(
    test: InternalTest, parsed: ParseResult, settings: Settings, location_for: LocationFor,
    meeting_point: Location, travel_minutes: TravelMinutes,
) -> list[str]:
    """SPEC §6.7/§8 (added 2026-11-28, instructor report): the actual drive-time numbers behind
    an "infeasible" option, not a flat generic message -- or, if a leg's drive time genuinely
    isn't in the matrix at all (distinct from a long-but-known one), says so explicitly rather
    than letting that silently read as "too far" (the exact bug this diagnostic was added to
    catch and explain)."""
    student = next((s for s in parsed.students if s.id == test.student_id), None)
    if student is None:
        return ["התלמיד/ה לא נמצא/ה"]
    lesson_minutes = settings.internal_test_lesson_minutes
    lines = []
    for option in test.options:
        day_label = DAY_HEADERS[option.day] if option.day < len(DAY_HEADERS) else str(option.day)
        pickup_place = internal_test_pickup_place(student, option.day)
        if pickup_place is None:
            lines.append(f"{day_label} {_minutes_to_hhmm(option.test_start)}: לא הציע/ה מקום איסוף")
            continue
        drop_place = drop_place_for(LessonType.INTERNAL_TEST, pickup_place)
        pickup_location = location_for(student, pickup_place)
        drop_location = location_for(student, drop_place) if drop_place is not None else None
        if pickup_location is None or drop_location is None or not pickup_location.verified \
                or not drop_location.verified:
            lines.append(
                f"{day_label} {_minutes_to_hhmm(option.test_start)}: "
                "מקום האיסוף/ההורדה לא אומת",
            )
            continue
        pre = drive_minutes(pickup_location, meeting_point, travel_minutes, settings)
        post = drive_minutes(meeting_point, drop_location, travel_minutes, settings)
        pre_text = f"{pre:.0f} דק'" if pre is not None else "לא ניתן לחשב"
        post_text = f"{post:.0f} דק'" if post is not None else "לא ניתן לחשב"
        if pre is None or post is None:
            lines.append(
                f"{day_label} {_minutes_to_hhmm(option.test_start)}: נסיעה לנקודת המפגש "
                f"{pre_text}, משם ליעד {post_text} -- זמן נסיעה לא ידוע, לא בהכרח רחוק מדי",
            )
            continue
        lines.append(
            f"{day_label} {_minutes_to_hhmm(option.test_start)}: נסיעה לנקודת המפגש {pre_text}, "
            f"משם ליעד {post_text} (סה״כ {pre + post:.0f} מתוך {lesson_minutes} דק' זמינות)",
        )
    return lines


def _internal_test_failures_dict() -> list[dict]:
    if session.solve_result is None:
        return []
    scheduled = {
        lesson.student_id for lesson in session.solve_result.schedule.lessons
        if lesson.lesson_type == LessonType.INTERNAL_TEST
    }
    names_by_id = {s.id: s.name for s in _effective_parsed().students}
    return [
        {
            "student_id": test.student_id,
            "student_name": names_by_id.get(test.student_id, test.student_id),
            "reason": _internal_test_failure_reason(test),
        }
        for test in session.internal_tests
        if test.student_id not in scheduled
    ]


@app.get("/api/review")
def review() -> dict:
    """SPEC §2 step 6: the solved week. Also serves the latest checkpoint while a solve is
    still running (SPEC §12 M4 scope note, layer 3) -- `partial` says which; there's simply
    nothing yet only if no tier has completed at all. Editing/locking lessons and re-solving
    are a later step -- this is the read-only calendar view."""
    if session.solve_result is None:
        return {"error": "NO_SOLVE_RESULT"}
    result = session.solve_result
    settings = _effective_settings()
    places_by_id = {entry.place_id: entry for entry in session.places.values()}
    travel_minutes = (
        session.week_routing.travel_minutes if session.week_routing
        else (lambda origin, destination: None)
    )
    meeting_point_resolution = session.place_resolutions.get(
        normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME),
    )
    meeting_point = meeting_point_resolution.location() if meeting_point_resolution else None
    previous_by_lesson = _previous_by_lesson(result.schedule)
    return {
        **_solve_result_dict(),
        "partial": session.solve_status == "running",
        "lessons": [
            _lesson_dict(
                lesson, previous_by_lesson[id(lesson)], places_by_id, settings, travel_minutes,
                meeting_point,
            )
            for lesson in result.schedule.lessons
        ],
        "unscheduled": [_unscheduled_dict(item) for item in result.unscheduled],
        # SPEC §2/§7/§8 (added 2026-12-16): students explicitly removed on the Requests screen --
        # never part of `unscheduled` (the solver never even saw them), so the Review screen's
        # own "הוסרו ידנית" group is built straight from `session.removed_students`, not from a
        # reason code.
        "removed_students": [
            {"id": s.id, "name": s.name}
            for s in session.parsed.students if s.id in session.removed_students
        ] if session.parsed else [],
        "driving_tests": [
            _driving_test_dict(test, settings, index)
            for index, test in enumerate(session.driving_tests)
        ],
        "internal_test_failures": _internal_test_failures_dict(),
        "outdated": session.schedule_outdated,
        "auto_unlocked_students": list(session.auto_unlocked_students),
        "locked_days": sorted(session.locked_days),
        "week_metrics": _week_metrics_dict(
            compute_week_metrics(
                Schedule(lessons=result.schedule.lessons + tuple(_driving_test_blocks(settings))),
                settings, travel_minutes,
            ),
        ),
        "break_suggestions": [
            _break_suggestion_dict(s)
            for s in _break_suggestions_for_result(result, settings, travel_minutes)
        ],
        "break_suggestion_undo_available": session.pre_break_suggestion_schedule is not None,
        "missing_travel_pairs": session.missing_travel_pairs,
        "extension_hints": [
            {
                "kind": hint.kind,
                "day": hint.day,
                "earliest_start": hint.earliest_start,
                "latest_end": hint.latest_end,
                "student_id": hint.student_id,
                "newly_scheduled": list(hint.newly_scheduled),
            }
            for hint in session.extension_hints
        ],
        "extension_hints_status": session.extension_hints_status,
    }


@app.post("/api/review/extension-hints/{index}/apply")
def apply_extension_hint(index: int) -> dict:
    """SPEC §7/§9 (added 2026-12-13): one-click "החל ושבץ מחדש" for a "what if" hint -- applies
    the exact change that hint's own trial resolve used (a day's widened hours, confirmed on
    the spot since the instructor just chose it; or a lesson-type switch for this week only,
    `lesson_type_week_overrides`) and starts a real solve with it, through the same gates and
    background job `start_solve()` already uses. The stale hint list is cleared immediately --
    it described the *previous* schedule's gaps, not whatever this new solve finds."""
    if not 0 <= index < len(session.extension_hints):
        raise HTTPException(status_code=404, detail="HINT_NOT_FOUND")
    hint = session.extension_hints[index]
    session.extension_hints = ()
    if hint.kind == "lesson_type_switch":
        session.lesson_type_week_overrides[hint.student_id] = LessonTypeMode.STANDARD_ONLY
    elif hint.day == 5:  # Friday has its own toggle/hours, not default_working_hours
        session.friday_enabled = True
        session.friday_hours = WorkingRange(hint.earliest_start, hint.latest_end)
        session.working_hours_confirmed = True
    else:
        session.default_working_hours[hint.day] = WorkingRange(
            hint.earliest_start, hint.latest_end,
        )
        session.working_hours_confirmed = True
    return start_solve()


@app.get("/api/review/unscheduled/{student_id}/fit-check")
def fit_check_unscheduled_student(student_id: str) -> dict:
    """SPEC §7 (added 2026-12-11, instructor report): for one unscheduled student, a real probe
    -- the current schedule locked exactly as solved (H4), that student alone hard-constrained
    to be scheduled, every other rule in §6 still enforced -- to tell a genuine capacity dead
    end (no slot exists even on its own) from a competitive loss (a slot exists; the schedule
    just didn't pick them). Read-only: never changes the session or the displayed schedule.
    `scripts/fit_check.py` is a thin CLI wrapper around this endpoint."""
    if session.solve_result is None or session.parsed is None:
        return {"error": "NO_SOLVE_RESULT"}
    result = session.solve_result
    existing = next((u for u in result.unscheduled if u.student_id == student_id), None)
    if existing is None:
        return {"error": "STUDENT_NOT_UNSCHEDULED"}
    settings = _effective_settings()
    travel_minutes = (
        session.week_routing.travel_minutes if session.week_routing
        else (lambda origin, destination: None)
    )
    location_for = (
        session.week_routing.location_for
        if session.week_routing and session.week_routing.location_for
        else (lambda student, place: None)
    )
    fits = fit_check(
        result, _effective_parsed(), settings, travel_minutes, location_for, student_id,
        tuple(session.driving_tests),
    )
    return {"fits": fits, "reason": existing.reason, "detail": existing.detail}


@app.get("/api/export")
def export_workbook() -> Response:
    """SPEC §10/§12 M5: the Excel export -- built fresh from the current session on every
    request (never cached/stored server-side), returned directly to the browser so nothing is
    saved inside the repo or on disk at all."""
    if session.solve_result is None or session.parsed is None:
        raise HTTPException(status_code=400, detail="NO_SOLVE_RESULT")
    week_start = session.week_start or next_sunday()
    travel_minutes = session.week_routing.travel_minutes if session.week_routing else (
        lambda origin, destination: None
    )

    # Cross-week fairness rotation (SPEC §6.2, added 2026-11-16): counted once per week, at
    # export, keyed by week_start -- re-exporting the same week's workbook is a no-op
    # (update_after_export returns the same state unchanged). A test-only student (SPEC §6.5)
    # counts as missed here too, same as the fairness objective itself never treating a test as
    # a real lesson. Deliberately session.parsed, not _effective_parsed(): a walk-in test
    # student (SPEC §6.5, 2026-11-25) isn't a roster student and has no cross-week fairness
    # history to track.
    scheduled_student_ids = {
        lesson.student_id for lesson in session.solve_result.schedule.lessons
    }
    session.fairness_state = update_after_export(
        session.fairness_state, week_start.isoformat(),
        all_student_ids={student.id for student in session.parsed.students},
        scheduled_student_ids=scheduled_student_ids,
    )
    save_fairness_state(FAIRNESS_STATE_FILE, session.fairness_state)
    data = export.build_workbook(
        # _effective_parsed(), not session.parsed: includes any walk-in test student (SPEC
        # §6.5, 2026-11-25) so they get their by-student-sheet note and messages-sheet test line.
        _effective_parsed(),
        session.solve_result,
        _effective_settings(),
        travel_minutes,
        week_start,
        session.places,
        session.home_resolutions,
        session.solve_result.deterministic_time_used,
        session.solve_wall_seconds,
        datetime.now().isoformat(timespec="seconds"),
        tuple(session.driving_tests),
        tuple(session.internal_tests),
        (
            session.place_resolutions[normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME)]
            .location()
            if normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME) in session.place_resolutions
            else None
        ),
        test_blocks=tuple(_driving_test_blocks(_effective_settings())),
        removed_students=tuple(
            s for s in session.parsed.students if s.id in session.removed_students
        ),
    )
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="schedule_{week_start}.xlsx"'},
    )


def _messages_list(days: set[int] | None = None) -> list[dict]:
    """SPEC §8 (added 2026-12-06; day filter added 2026-12-16, instructor report): one entry
    per scheduled (or test-only) student, built from the exact same text as the export's own
    "הודעות" sheet (scheduler.messages.build_student_message), so the Messages screen and the
    exported file never differ.

    `days` (`None` means every day, the old/default behaviour): when given, each student's
    message includes only their lessons (and driving test) on those days -- not their whole
    week's schedule -- and a student with nothing on those days is left out of the result
    entirely, same as a student with no message at all today. The use case (instructor report):
    a full-week "dummy" schedule run just to pull out one real day's lessons, where students
    must never be messaged about a day that isn't actually happening.

    Each item's own `"days"` (the days its message actually covers) is what
    `set_message_sent` below marks/unmarks sent *per day* against `session.sent_messages`, so
    sending a day-filtered message now never counts as having sent a different day's own,
    separately-tracked message."""
    result = session.solve_result
    settings = _effective_settings()
    places_by_id = {entry.place_id: entry for entry in session.places.values()}
    travel_minutes = (
        session.week_routing.travel_minutes if session.week_routing
        else (lambda origin, destination: None)
    )
    meeting_point_resolution = session.place_resolutions.get(
        normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME),
    )
    meeting_point = meeting_point_resolution.location() if meeting_point_resolution else None
    week_start = session.week_start or next_sunday()
    tests_by_student = {
        sid: test for test in session.driving_tests for sid in test.student_ids
    }
    internal_tests_by_student = {test.student_id: test for test in session.internal_tests}
    items = []
    for student in _effective_parsed().students:
        lessons = sorted(
            (
                lesson for lesson in result.schedule.lessons
                if lesson.student_id == student.id and (days is None or lesson.day in days)
            ),
            key=lambda lesson: (lesson.day, lesson.start),
        )
        test = tests_by_student.get(student.id)
        if test is not None and days is not None and test.day not in days:
            test = None
        message = build_student_message(
            student, lessons, test,
            internal_tests_by_student.get(student.id), settings, week_start, places_by_id,
            travel_minutes, meeting_point,
        )
        if message is None:
            continue
        relevant_days = sorted({lesson.day for lesson in lessons} | ({test.day} if test else set()))
        sent_texts = {session.sent_messages.get((student.id, day)) for day in relevant_days}
        status = (
            "sent" if all(text == message for text in sent_texts)
            else "needs_resend" if any(text is not None for text in sent_texts)
            else "not_sent"
        )
        items.append({
            "student_id": student.id,
            "name": student.name,
            "message": message,
            "whatsapp_link": whatsapp_link(student.phone, message),
            "status": status,
            "days": relevant_days,
        })
    return items


@app.get("/api/messages")
def get_messages(days: str | None = None) -> dict:
    """SPEC §8: the "הודעות" step after Review -- one row per scheduled (or test-only)
    student. "נשלח" marks are never exported (the instructor still sends every message himself
    on WhatsApp, SPEC §8's Q14 decision) -- this only tracks what he's already done. Persisted
    alongside any locked days for this same week (SPEC §8, "נעל יום והמשך", added 2026-12-16), so
    a re-run after a newer export or a restart doesn't lose a day already sent; otherwise
    session-only. A lesson change after a student was marked sent flips them back to
    "needs_resend" rather than staying silently marked.

    `days` (SPEC §8, added 2026-12-16): an optional comma-separated list of day indices (0 =
    Sunday) -- when given, restricts every message to only those days (see `_messages_list`)
    and hides any student with nothing on them; omitted (the default) means every day, same as
    before this filter existed."""
    if session.solve_result is None:
        return {"error": "NO_SOLVE_RESULT"}
    days_set = {int(d) for d in days.split(",") if d != ""} if days else None
    items = _messages_list(days_set)
    sent_count = sum(1 for item in items if item["status"] == "sent")
    return {"students": items, "sent_count": sent_count, "total": len(items)}


class SetMessageSent(BaseModel):
    sent: bool
    # The day filter active when this was sent/unsent (SPEC §8, added 2026-12-16) -- same
    # format as GET /api/messages's own `days` query, just as a list here since it's a JSON
    # body. `None`/omitted means every day, matching that student's full-week message.
    days: list[int] | None = None


@app.post("/api/messages/{student_id}/sent")
def set_message_sent(student_id: str, body: SetMessageSent) -> dict:
    """Marks (or unmarks) one student's message as sent, for exactly the days that message
    covered (SPEC §8) -- `session.sent_messages` is keyed by (student_id, day), so marking sent
    while viewing one day's filtered messages never marks a different day as sent too; marking
    sent snapshots the *current* message text for each of those days, so a later lesson change
    is detected on the next GET /api/messages rather than leaving a stale "sent" mark."""
    if session.solve_result is None:
        raise HTTPException(status_code=400, detail="NO_SOLVE_RESULT")
    days_set = set(body.days) if body.days else None
    if body.sent:
        items = _messages_list(days_set)
        item = next((i for i in items if i["student_id"] == student_id), None)
        if item is None:
            _find_student(student_id)  # 404s if the student itself is unknown
            raise HTTPException(status_code=404, detail="STUDENT_HAS_NO_MESSAGE")
        for day in item["days"]:
            session.sent_messages[(student_id, day)] = item["message"]
    else:
        _find_student(student_id)  # 404s if unknown
        if days_set is not None:
            for day in days_set:
                session.sent_messages.pop((student_id, day), None)
        else:
            for key in [key for key in session.sent_messages if key[0] == student_id]:
                session.sent_messages.pop(key, None)
    _save_week_lock_state()
    items = _messages_list(days_set)
    sent_count = sum(1 for i in items if i["status"] == "sent")
    return {"students": items, "sent_count": sent_count, "total": len(items)}


def _place_dict(entry: PlaceEntry) -> dict:
    return {"place_id": entry.place_id, "address": entry.address, "aliases": list(entry.aliases)}


@app.get("/api/places")
def get_places() -> dict:
    """SPEC §5.2: every distinct place (a school or the mall), deduped -- several aliases can
    point to the same entry."""
    by_id = {entry.place_id: entry for entry in session.places.values()}
    return {"places": [_place_dict(entry) for entry in by_id.values()]}


class AddAlias(BaseModel):
    alias: str


@app.post("/api/places/{place_id}/alias")
def add_alias_to_place(place_id: str, body: AddAlias) -> dict:
    """SPEC §5.2/§8: the validation screen matched an unresolved school text to an existing
    place -- `alias` is added to it, not treated as a new place."""
    try:
        session.places = add_place_alias_to(session.places, place_id, body.alias)
    except KeyError:
        raise HTTPException(status_code=404, detail="PLACE_NOT_FOUND") from None
    save_places(PLACES_FILE, session.places, PLACES_BACKUP_DIR)
    _mark_schedule_outdated()
    return get_places()


class CreatePlace(BaseModel):
    place_id: str
    address: str
    alias: str


@app.post("/api/places")
def create_place(body: CreatePlace) -> dict:
    """SPEC §5.2/§8: a school (or the mall) not yet in the list at all, added with its first
    alias -- the text the instructor matched it from."""
    try:
        session.places = add_new_place_to(session.places, body.place_id, body.address, body.alias)
    except ValueError:
        raise HTTPException(status_code=409, detail="PLACE_ALREADY_EXISTS") from None
    save_places(PLACES_FILE, session.places, PLACES_BACKUP_DIR)
    _mark_schedule_outdated()
    return get_places()


# --- Location repair (SPEC §8, H5) -------------------------------------------------------------


def _resync_week_routing() -> None:
    if session.week_routing is not None:
        sync_week_coordinates(
            session.week_routing, session.home_resolutions, session.place_resolutions,
        )


def _home_resolution_or_404(student_id: str) -> HomeResolution:
    _find_student(student_id)  # 404s if the student itself is unknown
    resolution = session.home_resolutions.get(student_id)
    if resolution is None:
        raise HTTPException(status_code=404, detail="HOME_NOT_RESOLVED")
    return resolution


class EditHomeAddress(BaseModel):
    address: str


@app.post("/api/validation/locations/{student_id}/home/edit")
def edit_home_address(student_id: str, body: EditHomeAddress) -> dict:
    """SPEC §8: edit the address text and retry. A fresh geocode attempt replaces the old
    HomeResolution outright -- an edit is a new lookup, not a correction of the old result."""
    student = _find_student(student_id)
    try:
        provider = make_provider()
        resolution = geocode_home(provider, student, address=body.address)
    except GeoError as exc:
        raise HTTPException(status_code=502, detail=exc.category) from None
    session.home_resolutions[student_id] = resolution
    _resync_week_routing()
    _mark_schedule_outdated()
    return validation_locations()


class SelectCandidate(BaseModel):
    candidate_index: int


@app.post("/api/validation/locations/{student_id}/home/select")
def select_home_candidate(student_id: str, body: SelectCandidate) -> dict:
    """SPEC §8: pick one of the (up to 3) candidates already shown for this flagged/failed
    home -- counts as verified, same as fixing the address outright. Only a street-address/
    premise-level candidate may be picked (SPEC §9): a city- or street-level one would silently
    place the student at a city-/street-centroid and corrupt every drive time built from it --
    the UI never offers a pick button for one, but this is the actual enforcement, not just the
    UI's own courtesy."""
    resolution = _home_resolution_or_404(student_id)
    if not 0 <= body.candidate_index < len(resolution.candidates):
        raise HTTPException(status_code=404, detail="CANDIDATE_NOT_FOUND")
    if not is_pickable_result(resolution.candidates[body.candidate_index]):
        raise HTTPException(status_code=422, detail="CANDIDATE_NOT_PICKABLE")
    resolution.selected_index = body.candidate_index
    _resync_week_routing()
    _mark_schedule_outdated()
    return validation_locations()


class SetHomePin(BaseModel):
    lat: float
    lng: float


@app.post("/api/validation/locations/{student_id}/home/pin")
def set_home_pin(student_id: str, body: SetHomePin) -> dict:
    """SPEC §8/§9: a manual pin must pass the same service-area sanity check as a geocoded
    result before it counts as verified."""
    resolution = _home_resolution_or_404(student_id)
    if not pin_is_in_service_area(body.lat, body.lng):
        raise HTTPException(status_code=422, detail="PIN_OUTSIDE_SERVICE_AREA")
    resolution.pin = (body.lat, body.lng)
    _resync_week_routing()
    _mark_schedule_outdated()
    return validation_locations()


class SetHomeOverride(BaseModel):
    overridden: bool


@app.post("/api/validation/locations/{student_id}/home/override")
def override_home(student_id: str, body: SetHomeOverride) -> dict:
    """SPEC §8/H5: an explicit override -- this home is used for scheduling despite staying
    flagged, distinct from just acknowledging the validation list (which never makes a flagged
    location schedulable on its own)."""
    resolution = _home_resolution_or_404(student_id)
    resolution.overridden = body.overridden
    _resync_week_routing()
    _mark_schedule_outdated()
    return validation_locations()


class MapPlaceAlias(BaseModel):
    text: str
    place_id: str


@app.post("/api/validation/locations/place/alias")
def map_place_to_alias(body: MapPlaceAlias) -> dict:
    """SPEC §5.2/§8: an unresolved school/mall text, matched to an existing place -- adds the
    alias (so it resolves for every student who typed it, this week and in future ones, SPEC
    §5.2) and re-resolves this week's PlaceResolution for it right away."""
    key = normalize(body.text)
    existing = session.place_resolutions.get(key)
    if existing is None:
        raise HTTPException(status_code=404, detail="PLACE_TEXT_NOT_FOUND")
    try:
        session.places = add_place_alias_to(session.places, body.place_id, body.text)
    except KeyError:
        raise HTTPException(status_code=404, detail="PLACE_NOT_FOUND") from None
    save_places(PLACES_FILE, session.places, PLACES_BACKUP_DIR)
    try:
        provider = make_provider()
        resolution = geocode_place_text(provider, session.places, body.text, existing.kind)
    except GeoError as exc:
        raise HTTPException(status_code=502, detail=exc.category) from None
    session.place_resolutions[key] = resolution
    _resync_week_routing()
    _mark_schedule_outdated()
    return validation_locations()


class SearchPlace(BaseModel):
    query: str


@app.post("/api/validation/locations/place/search")
def search_place(body: SearchPlace) -> dict:
    """SPEC §5.2/§8 (added 2026-11-28, instructor report): the instructor can't reasonably know
    a raw Google place ID -- this is the "search by name/address" alternative to typing one, a
    plain text search (not tied to any one unresolved text) whose results are themselves
    pickable via `/api/validation/locations/place/match`. Only a result with its own place ID
    is returned (the only Google content allowed to be stored, SPEC §5.2) -- a provider without
    one (e.g. ORS) simply returns no candidates here, same as a Places search finding nothing."""
    if not body.query.strip():
        return {"candidates": []}
    try:
        provider = make_provider()
    except GeoError as exc:
        raise HTTPException(status_code=502, detail=exc.category) from None
    try:
        results = provider.geocode(body.query)
    except GeoError as exc:
        raise HTTPException(status_code=502, detail=exc.category) from None
    return {
        "candidates": [
            {"label": r.label, "place_id": r.place_id, "lat": r.lat, "lng": r.lng}
            for r in results if r.place_id is not None
        ],
    }


class MatchPlace(BaseModel):
    text: str
    place_id: str
    address: str


@app.post("/api/validation/locations/place/match")
def match_place(body: MatchPlace) -> dict:
    """SPEC §5.2/§8 (added 2026-11-28): the instructor picked a search result (`search_place`
    above) for an unresolved text -- adds it as a brand-new Places entry if this place_id isn't
    already in the list, or just an alias if it is (same two cases `create_place`/
    `add_alias_to_place` already cover separately, unified here since the instructor is
    choosing a *result*, not deciding up front which of the two applies)."""
    key = normalize(body.text)
    existing = session.place_resolutions.get(key)
    if existing is None:
        raise HTTPException(status_code=404, detail="PLACE_TEXT_NOT_FOUND")
    already_listed = any(entry.place_id == body.place_id for entry in session.places.values())
    if already_listed:
        session.places = add_place_alias_to(session.places, body.place_id, body.text)
    else:
        session.places = add_new_place_to(session.places, body.place_id, body.address, body.text)
    save_places(PLACES_FILE, session.places, PLACES_BACKUP_DIR)
    try:
        provider = make_provider()
        resolution = geocode_place_text(provider, session.places, body.text, existing.kind)
    except GeoError as exc:
        raise HTTPException(status_code=502, detail=exc.category) from None
    session.place_resolutions[key] = resolution
    _resync_week_routing()
    _mark_schedule_outdated()
    return validation_locations()


# --- Review edits (SPEC §8) -------------------------------------------------------------------
# move, lock/unlock, delete, add-from-unscheduled, change-type, and swap-student are all here.


def _get_schedule() -> Schedule:
    if session.solve_result is None:
        raise HTTPException(status_code=400, detail="NO_SOLVE_RESULT")
    return session.solve_result.schedule


def _lesson_at(schedule: Schedule, index: int) -> Lesson:
    if not 0 <= index < len(schedule.lessons):
        raise HTTPException(status_code=404, detail="LESSON_NOT_FOUND")
    return schedule.lessons[index]


def _validate_edit(schedule: Schedule) -> list[Issue]:
    """Every review-screen edit goes through the one rules module (CLAUDE.md) -- never a
    separate, UI-side notion of what's legal. Must use `_effective_parsed()`, not the raw
    `session.parsed`: a disabled window (SPEC §2's per-window toggle) "produces no candidates,
    same as if it were never offered" -- but the raw roster still has it, so checking against
    that would let an edit's H1 window-fit check quietly pass against a window the instructor
    explicitly turned off (found while investigating a reported lesson that ended after its
    student's window)."""
    settings = _effective_settings()
    travel_minutes = session.week_routing.travel_minutes if session.week_routing else None
    meeting_point_resolution = session.place_resolutions.get(
        normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME),
    )
    meeting_point = meeting_point_resolution.location() if meeting_point_resolution else None
    return validate(
        schedule, _effective_parsed(), settings, travel_minutes,
        driving_tests=tuple(session.driving_tests),
        internal_tests=tuple(session.internal_tests), internal_test_meeting_point=meeting_point,
    )


def _resolve_chain_flags(
    lessons: tuple[Lesson, ...], travel_minutes: TravelMinutes | None, settings: Settings,
) -> tuple[Lesson, ...]:
    """A lesson's `chained` flag can go stale in either direction after an edit (delete, move,
    swap, add, type-change, ...), in a way the UI-side edit itself has no reason to know about:
    1. `chained=True` is only valid if some other lesson now ends exactly when it starts (H2) --
       clear it if its predecessor moved or vanished, or validate() correctly (but unhelpfully)
       rejects the now-stale flag as H2_CHAIN_NOT_CONSECUTIVE instead of simply not chaining.
    2. Two lessons can land back-to-back (gap 0) *without* `chained` being set -- e.g. a move
       that happens to close the gap to exactly zero. If the resulting leg is actually legal
       (<= transfer_max_minutes), set `chained=True` rather than let validate() reject a
       perfectly legal chain as H2_GAP_TOO_SHORT for a gap that was never meant to exist. If the
       leg is NOT legal, the flag is left False and validate() correctly rejects the edit (no
       real gap exists, and chaining isn't legal either) -- a real production incident (one
       more candidate-complete student made several back-to-back pairs incorrectly unchained)."""
    by_day: dict[int, list[Lesson]] = {}
    for lesson in lessons:
        by_day.setdefault(lesson.day, []).append(lesson)

    resolved: dict[int, Lesson] = {}
    for day_lessons in by_day.values():
        ordered = sorted(day_lessons, key=lambda lesson: lesson.start)
        for pos, lesson in enumerate(ordered):
            back_to_back = pos > 0 and lesson.start == ordered[pos - 1].end
            if not back_to_back:
                resolved[id(lesson)] = replace(lesson, chained=False) if lesson.chained else lesson
                continue
            if lesson.chained or travel_minutes is None:
                resolved[id(lesson)] = lesson
                continue
            prev = ordered[pos - 1]
            leg = drive_minutes(lesson.pickup, prev.drop, travel_minutes, settings)
            can_chain = leg is not None and leg <= settings.transfer_max_minutes
            resolved[id(lesson)] = replace(lesson, chained=True) if can_chain else lesson
    return tuple(resolved[id(lesson)] for lesson in lessons)


def _apply_edit(
    lessons: tuple[Lesson, ...], override_indices: tuple[int, ...] = (),
    confirm_override: bool = False,
) -> list[Issue]:
    """Validates the proposed schedule and only applies it if every hard rule still passes (or
    the instructor already confirmed past whatever overridable one didn't, see below); the
    session (and so GET /api/review) is left exactly as it was otherwise. A warning (e.g.
    H2_CHAIN_LEG_OVER_TARGET -- legal, just over the soft target) never blocks an edit, same as
    it never blocks a solve; only an error does.

    Overrides (SPEC §6.1/§8, added 2026-12-13): manual add/move/swap/lesson-type-change let the
    instructor confirm past any rule but H2_OVERLAP (`split_overridable`, rules.py -- the same
    list `validate()`'s own downgrade step uses, so a confirmed override really does stop
    blocking on every later check too, not just this one). Without `confirm_override`, an
    overridable error is returned here exactly like a blocking one -- `_reject_or_confirm`
    (the caller) is what tells the two apart to raise 422 vs. 409. With it, every lesson at
    `override_indices` (the one(s) this edit actually touched) gets its own matching issue
    codes recorded on `override_codes` -- by student where the issue has one, by day for H7's
    two day-level codes -- and is locked, same as any other confirmed override, so a later
    re-solve keeps it exactly.

    Clears any pending break-suggestion undo (SPEC §8): that one-click undo only ever reaches
    back to the single edit that accepted the suggestion, never past whatever the instructor
    does next -- the accept endpoint itself re-sets it right after this call succeeds. Also
    invalidates the break-suggestion reflow state, since it reflects stage 1's own schedule,
    not whatever this edit is about to produce -- no new suggestion is computed until the next
    real solve."""
    session.pre_break_suggestion_schedule = None
    session.stage2_reflow_state = None
    settings = _effective_settings()
    travel_minutes = session.week_routing.travel_minutes if session.week_routing else None
    lessons = _resolve_chain_flags(lessons, travel_minutes, settings)
    blocking, overridable = split_overridable(_validate_edit(Schedule(lessons)))
    if blocking:
        return blocking
    if overridable and not confirm_override:
        return overridable
    if overridable:
        codes_by_student: dict[str, set[str]] = defaultdict(set)
        codes_by_day: dict[int, set[str]] = defaultdict(set)
        all_codes = {issue.code for issue in overridable}
        for issue in overridable:
            if issue.student_id is not None:
                codes_by_student[issue.student_id].add(issue.code)
            if issue.day is not None:
                codes_by_day[issue.day].add(issue.code)
        lessons_list = list(lessons)
        for idx in override_indices:
            lesson = lessons_list[idx]
            codes = codes_by_student.get(lesson.student_id, set()) | codes_by_day.get(
                lesson.day, set(),
            )
            if "H7_TOO_MANY_EXCEPTION_DAYS" in all_codes:
                codes = codes | {"H7_TOO_MANY_EXCEPTION_DAYS"}
            lessons_list[idx] = replace(lesson, override_codes=tuple(sorted(codes)), locked=True)
        lessons = tuple(lessons_list)
    session.solve_result = replace(session.solve_result, schedule=Schedule(lessons))
    return []


def _reject_if_invalid(issues: list[Issue]) -> None:
    if issues:
        raise HTTPException(status_code=422, detail=[_issue_dict(i) for i in issues])


def _reject_or_confirm(issues: list[Issue]) -> None:
    """For the override-aware edit endpoints (add/move/swap/lesson-type-change): `_apply_edit`
    already decided blocking vs. overridable-but-unconfirmed -- this just picks the matching
    HTTP status for whichever list it returned (both are ERROR-only by construction, so
    `split_overridable` here only re-derives which category this already-settled list is, never
    makes a new decision). Empty means `_apply_edit` already applied the change."""
    if not issues:
        return
    blocking, overridable = split_overridable(issues)
    if blocking:
        raise HTTPException(status_code=422, detail=[_issue_dict(i) for i in blocking])
    raise HTTPException(status_code=409, detail=[_issue_dict(i) for i in overridable])


class SetLocked(BaseModel):
    locked: bool


@app.post("/api/review/lessons/{index}/lock")
def lock_lesson(index: int, body: SetLocked) -> dict:
    """SPEC §8 lock/unlock: fixed on the next partial re-solve (H4)."""
    schedule = _get_schedule()
    lesson = _lesson_at(schedule, index)
    lessons = list(schedule.lessons)
    lessons[index] = replace(lesson, locked=body.locked)
    _reject_if_invalid(_apply_edit(tuple(lessons)))
    return review()


@app.post("/api/review/days/{day}/lock")
def lock_day(day: int, body: SetLocked) -> dict:
    """"נעל יום והמשך" (SPEC §2/§8, added 2026-12-16, instructor report): locks (or unlocks)
    every lesson currently on `day` at once, the same per-lesson H4 flag `lock_lesson` already
    uses -- a locked day's own lessons are held exactly through the next partial re-solve
    (resolve_partial), which only fills the still-unlocked days. Also saves the day to
    WEEK_LOCK_FILE (locking) or drops it (unlocking) so it survives a later restart or a newer
    export re-uploaded for the same week."""
    if not 0 <= day < len(DAY_HEADERS):
        raise HTTPException(status_code=404, detail="DAY_NOT_FOUND")
    schedule = _get_schedule()
    lessons = [
        replace(lesson, locked=body.locked) if lesson.day == day else lesson
        for lesson in schedule.lessons
    ]
    _reject_if_invalid(_apply_edit(tuple(lessons)))
    if body.locked:
        session.locked_days.add(day)
    else:
        session.locked_days.discard(day)
    _save_week_lock_state()
    return review()


@app.post("/api/review/week-lock/clear")
def clear_week_lock_endpoint() -> dict:
    """"התחל שבוע חדש" (SPEC §2/§8, added 2026-12-16): forgets every locked day and "נשלח" mark
    for this week, on disk and in this session -- for when the instructor wants to abandon the
    half-finished week rather than continue it. The frontend confirms with the instructor before
    calling this; nothing here asks again."""
    clear_week_lock(WEEK_LOCK_FILE)
    session.locked_days = set()
    session.restored_lock_students = {}
    session.restored_lock_windows = {}
    session.pending_locked_lessons = ()
    session.week_lock_report = None
    session.sent_messages = {}
    return review() if session.solve_result is not None else {"ok": True}


@app.post("/api/review/break-suggestions/{day}/accept")
def accept_break_suggestion(day: int) -> dict:
    """SPEC §8 (reworked 2026-12-01, instructor report): accepts the one break suggestion for
    `day`, if there still is one -- removing its lesson and reflowing the rest of that day
    exactly as the suggestion itself was evaluated (a real stage-2 reflow, not a bare deletion,
    `delete_lesson`-style), so the instructor actually gets the idle minutes/closed break the
    suggestion promised, not just the removal with everyone else still sitting at their old
    clock times. The student lands in the unscheduled list (`REMOVED_TO_COMPACT_DAY_REASON`)
    rather than just vanishing. The pre-removal schedule is snapshotted for the matching
    one-click undo below."""
    schedule = _get_schedule()
    settings = _effective_settings()
    travel_minutes = session.week_routing.travel_minutes if session.week_routing else None
    suggestion = next(
        (
            s for s in _break_suggestions_for_result(session.solve_result, settings, travel_minutes)
            if s.day == day
        ),
        None,
    )
    if suggestion is None:
        raise HTTPException(status_code=404, detail="NO_BREAK_SUGGESTION_FOR_DAY")

    state = session.stage2_reflow_state
    idx_by_student_day = (
        {(cand.student_id, cand.day): idx for idx, cand, _start in state.winning}
        if state is not None else {}
    )
    remove_idx = idx_by_student_day.get((suggestion.student_id, day))
    reflowed = evaluate_break_removal(state, remove_idx) if remove_idx is not None else None
    if reflowed is None:
        raise HTTPException(status_code=409, detail="BREAK_SUGGESTION_STALE")

    other_days = [lesson for lesson in schedule.lessons if lesson.day != day]
    new_day_lessons = [lesson for lesson in reflowed if lesson.day == day]
    lessons = sorted(other_days + new_day_lessons, key=lambda lesson: (lesson.day, lesson.start))
    _reject_if_invalid(_apply_edit(tuple(lessons)))
    # `Unscheduled` means zero lessons this week (SPEC §7) -- only true here if this was this
    # student's only lesson; with everyone else's max_sessions_per_week at 1 (the common case),
    # it almost always is, but a student allowed more than one still has another.
    still_has_a_lesson = any(
        lesson.student_id == suggestion.student_id for lesson in lessons
    )
    if not still_has_a_lesson:
        session.solve_result = replace(
            session.solve_result,
            unscheduled=(
                *session.solve_result.unscheduled,
                Unscheduled(
                    student_id=suggestion.student_id, reason=REMOVED_TO_COMPACT_DAY_REASON,
                ),
            ),
        )
    session.pre_break_suggestion_schedule = schedule  # the pre-removal schedule, for undo
    return review()


@app.post("/api/review/break-suggestions/undo")
def undo_break_suggestion() -> dict:
    """One-click undo for the accept above -- single-level, like every other manual edit here
    (SPEC §8): restores the exact pre-removal schedule and drops the unscheduled entry it
    added, rather than re-deriving anything."""
    if session.pre_break_suggestion_schedule is None:
        raise HTTPException(status_code=400, detail="NO_BREAK_SUGGESTION_TO_UNDO")
    restored_schedule = session.pre_break_suggestion_schedule
    removed_student_ids = {
        lesson.student_id for lesson in restored_schedule.lessons
    } - {lesson.student_id for lesson in session.solve_result.schedule.lessons}
    session.solve_result = replace(
        session.solve_result,
        schedule=restored_schedule,
        unscheduled=tuple(
            item for item in session.solve_result.unscheduled
            if not (
                item.reason == REMOVED_TO_COMPACT_DAY_REASON
                and item.student_id in removed_student_ids
            )
        ),
    )
    session.pre_break_suggestion_schedule = None
    return review()


class MoveLesson(BaseModel):
    day: int = Field(ge=0, le=len(DAY_HEADERS) - 1)
    start: int = Field(ge=0, le=24 * 60)
    confirm_override: bool = False


@app.post("/api/review/lessons/{index}/move")
def move_lesson(index: int, body: MoveLesson) -> dict:
    """SPEC §8 move: the lesson's own length is kept; everything else (H1/H2/H5/H6...) is
    re-checked by validate(), not assumed. `confirm_override` (SPEC §6.1/§8, added
    2026-12-13): any rule but H2_OVERLAP can be confirmed past -- see `_apply_edit`."""
    schedule = _get_schedule()
    lesson = _lesson_at(schedule, index)
    duration = lesson.end - lesson.start
    lessons = list(schedule.lessons)
    lessons[index] = replace(lesson, day=body.day, start=body.start, end=body.start + duration)
    _reject_or_confirm(_apply_edit(
        tuple(lessons), override_indices=(index,), confirm_override=body.confirm_override,
    ))
    return review()


@app.delete("/api/review/lessons/{index}")
def delete_lesson(index: int) -> dict:
    """SPEC §8 delete: removed from the schedule. It does not reappear in the unscheduled list
    -- that list is the solver's own accounting of *its* run, not a log of instructor edits."""
    schedule = _get_schedule()
    _lesson_at(schedule, index)  # 404s if out of range, same as the other edit endpoints
    lessons = list(schedule.lessons)
    del lessons[index]
    _reject_if_invalid(_apply_edit(tuple(lessons)))
    return review()


@app.post("/api/review/resolve")
def resolve_partial() -> dict:
    """SPEC §8 re-solve: locked lessons held exactly, the rest re-optimised -- reuses
    session.week_routing, so anything already resolved costs no further provider calls. A
    locked lesson that no longer fits the day's current working hours is auto-unlocked first
    (2026-11-19, see `_split_locked_lessons_by_hours`), not carried forward unchanged."""
    if session.parsed is None:
        return {"error": "NO_UPLOAD"}
    if session.solve_result is None:
        return {"error": "NO_SOLVE_RESULT"}
    if session.solve_status == "running":
        return {"error": "SOLVE_ALREADY_RUNNING", **_solve_status_dict()}

    all_locked = tuple(
        lesson for lesson in session.solve_result.schedule.lessons if lesson.locked
    )
    settings = _effective_settings()
    travel_minutes = session.week_routing.travel_minutes if session.week_routing else None
    locked_lessons, auto_unlocked = _split_locked_lessons_by_hours(
        all_locked, _effective_parsed(), settings, travel_minutes,
    )
    session.auto_unlocked_students = auto_unlocked
    _start_solve_thread(locked_lessons=locked_lessons)
    return _solve_status_dict()


def _resolved_location_for(student, place: Place):
    """`None` from this (not an exception) means the location isn't resolved yet -- the
    instructor needs to fix that on the validation screen first, same as the solver would."""
    if session.week_routing is None or session.week_routing.location_for is None:
        raise HTTPException(status_code=400, detail="NO_WEEK_ROUTING")
    return session.week_routing.location_for(student, place)


class AddLesson(BaseModel):
    student_id: str
    lesson_type: LessonType
    day: int = Field(ge=0, le=len(DAY_HEADERS) - 1)
    start: int = Field(ge=0, le=24 * 60)
    pickup: Place
    confirm_override: bool = False


@app.post("/api/review/add")
def add_lesson(body: AddLesson) -> dict:
    """SPEC §8 "add a lesson from the unscheduled list": the instructor picks which pickup
    place and when; everything else (A1/A2's required drop-off, H1/H2/H5/H6...) is derived and
    then re-checked by validate(), same as any other edit. Locked automatically (SPEC §6.2,
    2026-11-16): a lesson the instructor deliberately added back is kept on every later
    re-solve regardless of the cost-aware objective's own cost/value weighing, exactly like
    any other H4 lock -- never silently dropped again as "not worth it." `confirm_override`
    (SPEC §6.1/§8, added 2026-12-13): any rule but H2_OVERLAP can be confirmed past -- see
    `_apply_edit`."""
    schedule = _get_schedule()
    student = _find_student(body.student_id)
    required_drop = drop_place_for(body.lesson_type, body.pickup)
    if required_drop is None:
        raise HTTPException(status_code=422, detail="ILLEGAL_PICKUP_PLACE")
    pickup_location = _resolved_location_for(student, body.pickup)
    drop_location = _resolved_location_for(student, required_drop)
    if pickup_location is None or drop_location is None:
        raise HTTPException(status_code=422, detail="LOCATION_UNRESOLVED")

    settings = _effective_settings()
    duration = settings.minutes_for(body.lesson_type)
    new_lesson = Lesson(
        student_id=student.id, day=body.day, start=body.start, end=body.start + duration,
        lesson_type=body.lesson_type, pickup=pickup_location, drop=drop_location, locked=True,
    )
    _reject_or_confirm(_apply_edit(
        (*schedule.lessons, new_lesson), override_indices=(len(schedule.lessons),),
        confirm_override=body.confirm_override,
    ))
    return review()


class ChangeLessonType(BaseModel):
    lesson_type: LessonType
    confirm_override: bool = False


@app.post("/api/review/lessons/{index}/type")
def change_lesson_type(index: int, body: ChangeLessonType) -> dict:
    """SPEC §8 change type: the pickup place and student are kept; the required drop-off
    (A1/A2) can differ by type (e.g. STANDARD home->home vs. DOUBLE home->mall), so it's
    re-derived and re-resolved, never assumed to still be the old drop-off. `confirm_override`
    (SPEC §6.1/§8, added 2026-12-13): any rule but H2_OVERLAP can be confirmed past -- see
    `_apply_edit`."""
    schedule = _get_schedule()
    lesson = _lesson_at(schedule, index)
    student = _find_student(lesson.student_id)
    required_drop = drop_place_for(body.lesson_type, lesson.pickup.place)
    if required_drop is None:
        raise HTTPException(status_code=422, detail="ILLEGAL_PICKUP_PLACE")
    drop_location = _resolved_location_for(student, required_drop)
    if drop_location is None:
        raise HTTPException(status_code=422, detail="LOCATION_UNRESOLVED")

    settings = _effective_settings()
    duration = settings.minutes_for(body.lesson_type)
    lessons = list(schedule.lessons)
    lessons[index] = replace(
        lesson, lesson_type=body.lesson_type, end=lesson.start + duration, drop=drop_location,
    )
    _reject_or_confirm(_apply_edit(
        tuple(lessons), override_indices=(index,), confirm_override=body.confirm_override,
    ))
    return review()


class SwapStudents(BaseModel):
    other_index: int
    confirm_override: bool = False


def _rebuilt_for_other_student(lesson: Lesson, student) -> Lesson | None:
    """The same slot (day/start/end/type/locked), but for a different student. Tries the
    original pickup place first (e.g. still "home") so the swap changes as little as possible
    when it can; if that place doesn't resolve for the new student (e.g. the old lesson was a
    school pickup and the new student never offered a school window at all), falls back to any
    other pickup place A1/A2 allows for this lesson's type that *does* resolve for them --
    found as a real production bug (2026-11-10): a swap between two already-scheduled students
    was rejected as LOCATION_UNRESOLVED even though both have a perfectly good home location,
    just because the slot being exchanged happened to be a school pickup and the incoming
    student had never geocoded a school. Whether the new place actually fits the student's own
    window at that time is still validate()'s call (H1), not decided here -- a candidate that
    resolves but doesn't fit is correctly rejected with a specific reason instead of a blanket
    LOCATION_UNRESOLVED either way."""
    candidate_places = (
        lesson.pickup.place,
        *(p for p in (Place.HOME, Place.MALL, Place.SCHOOL) if p != lesson.pickup.place),
    )
    for pickup_place in candidate_places:
        required_drop = drop_place_for(lesson.lesson_type, pickup_place)
        if required_drop is None:
            continue
        pickup_location = _resolved_location_for(student, pickup_place)
        drop_location = _resolved_location_for(student, required_drop)
        if pickup_location is not None and drop_location is not None:
            return replace(
                lesson, student_id=student.id, pickup=pickup_location, drop=drop_location,
            )
    return None


@app.post("/api/review/lessons/{index}/swap")
def swap_lesson_students(index: int, body: SwapStudents) -> dict:
    """SPEC §8 swap student: the two slots' own times/types/chaining are kept; only which
    student fills each is exchanged, with each side's Location re-resolved for its new
    student, never reused from the old one. `confirm_override` (SPEC §6.1/§8, added
    2026-12-13): any rule but H2_OVERLAP can be confirmed past for either side -- see
    `_apply_edit`."""
    if index == body.other_index:
        raise HTTPException(status_code=422, detail="CANNOT_SWAP_WITH_ITSELF")
    schedule = _get_schedule()
    lesson_a = _lesson_at(schedule, index)
    lesson_b = _lesson_at(schedule, body.other_index)
    student_a = _find_student(lesson_a.student_id)
    student_b = _find_student(lesson_b.student_id)

    new_a = _rebuilt_for_other_student(lesson_a, student_b)
    new_b = _rebuilt_for_other_student(lesson_b, student_a)
    if new_a is None or new_b is None:
        raise HTTPException(status_code=422, detail="LOCATION_UNRESOLVED")

    lessons = list(schedule.lessons)
    lessons[index], lessons[body.other_index] = new_a, new_b
    _reject_or_confirm(_apply_edit(
        tuple(lessons), override_indices=(index, body.other_index),
        confirm_override=body.confirm_override,
    ))
    return review()


# Production mode (windows/start_scheduler.ps1): the built frontend is served by this same
# process, so the instructor only ever starts one thing. Mounted last and at "/" so it never
# shadows an /api/* route above. `html=True` serves frontend/dist/index.html both for "/" and
# for any unknown sub-path (this is a single-page app with no client-side router -- see
# INSTALL.md -- so there is no deep-link path that needs its own fallback). Silently absent in
# dev (`.\tasks.ps1 dev` uses Vite on :5173 instead and never builds frontend/dist), so this
# must not raise if the directory doesn't exist.
_FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if _FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=_FRONTEND_DIST, html=True), name="frontend")
