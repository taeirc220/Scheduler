"""Tests for the FastAPI app's session endpoints (SPEC §2, M4 step 2): upload, validation,
requests, working hours, and solve. No real network calls -- solve tests use a fake provider."""

import time
import zlib
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

import scheduler.main as main_module
from scheduler.fairness_state import FairnessState
from scheduler.geo import GeoError, GeoResult, MatrixResult
from scheduler.geo_quality import Verdict, normalize
from scheduler.lesson_type_prefs import load_lesson_type_modes
from scheduler.main import app
from scheduler.models import (
    DayHours,
    DrivingTest,
    Lesson,
    LessonType,
    LessonTypeMode,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    SolveResult,
    Student,
    Window,
    WorkingRange,
)
from scheduler.places import PlaceEntry
from scheduler.routing import (
    INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME,
    MALL_DISPLAY_NAME,
    HomeResolution,
    PlaceResolution,
    WeekRouting,
    resolve_week,
    week_routing_from_resolutions,
)
from scheduler.session import next_sunday, session
from scheduler.solver import Candidate, Stage2ReflowState, _Node
from scheduler.week_lock import load_week_lock

client = TestClient(app)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_week_anonymized.xlsx"


def _upload_fixture():
    with FIXTURE.open("rb") as f:
        return client.post(
            "/api/upload",
            files={"file": ("sample_week_anonymized.xlsx", f, "application/octet-stream")},
        )


def test_upload_parses_the_fixture_and_returns_its_known_counts():
    response = _upload_fixture()
    assert response.status_code == 200
    body = response.json()
    assert (body["student_count"], body["window_count"], body["option_count"]) == (25, 74, 84)
    assert body["issues"] == []


def test_upload_stores_the_parse_result_in_the_session():
    _upload_fixture()
    assert session.parsed is not None
    assert len(session.parsed.students) == 25


def test_validation_without_an_upload_reports_no_upload():
    session.reset()
    response = client.get("/api/validation")
    assert response.json() == {"error": "NO_UPLOAD"}


def test_validation_reflects_the_last_upload_without_a_new_one():
    _upload_fixture()
    response = client.get("/api/validation")
    assert response.json()["student_count"] == 25


def test_a_second_upload_replaces_the_first_sessions_data():
    _upload_fixture()
    first_students = len(session.parsed.students)

    response = client.post(
        "/api/upload",
        files={"file": ("broken.xlsx", b"not a real workbook", "application/octet-stream")},
    )

    assert response.status_code == 200
    assert response.json()["issues"][0]["code"] == "FILE_UNREADABLE"
    assert session.parsed.students == []  # the old session is gone, not merged
    assert first_students == 25  # sanity: the first upload really had parsed something


def test_validation_response_never_echoes_student_names_or_addresses():
    response = _upload_fixture()
    body = response.json()
    # The validation summary is counts + issues only; student_id may appear in an issue, but
    # no field here can ever carry a name, address, email or phone (CLAUDE.md).
    assert set(body) == {
        "student_count", "window_count", "option_count", "issues", "acknowledged",
    }
    for issue in body["issues"]:
        assert set(issue) == {
            "severity", "code", "row", "column", "student_id", "detail", "dropped", "day",
        }


def test_validation_starts_unacknowledged_after_an_upload():
    response = _upload_fixture()
    assert response.json()["acknowledged"] is False


def test_acknowledge_sets_the_flag():
    _upload_fixture()
    response = client.post("/api/validation/acknowledge")
    assert response.json()["acknowledged"] is True
    assert client.get("/api/validation").json()["acknowledged"] is True


def test_acknowledge_without_an_upload_reports_no_upload():
    session.reset()
    response = client.post("/api/validation/acknowledge")
    assert response.json() == {"error": "NO_UPLOAD"}


def test_a_new_upload_clears_a_previous_acknowledgement():
    _upload_fixture()
    client.post("/api/validation/acknowledge")

    response = _upload_fixture()  # a fresh upload for the "next week"

    assert response.json()["acknowledged"] is False


def test_requests_without_an_upload_reports_no_upload():
    session.reset()
    assert client.get("/api/requests").json() == {"error": "NO_UPLOAD"}


def test_requests_default_to_every_window_enabled():
    _upload_fixture()
    body = client.get("/api/requests").json()
    first = next(s for s in body["students"] if s["id"] == "S001")
    assert first["windows"]
    assert all(w["enabled"] for w in first["windows"])


def test_requests_list_matches_upload_order_not_alphabetised():
    _upload_fixture()
    body = client.get("/api/requests").json()
    assert [s["id"] for s in body["students"]] == [s.id for s in session.parsed.students]


def test_toggle_window_off_then_on():
    _upload_fixture()
    off = client.post("/api/requests/S001/windows/0/toggle", json={"enabled": False})
    assert off.json()["windows"][0]["enabled"] is False
    assert client.get("/api/requests").json()["students"][0]["windows"][0]["enabled"] is False

    on = client.post("/api/requests/S001/windows/0/toggle", json={"enabled": True})
    assert on.json()["windows"][0]["enabled"] is True


def test_toggle_unknown_window_index_is_404():
    _upload_fixture()
    response = client.post("/api/requests/S001/windows/999/toggle", json={"enabled": False})
    assert response.status_code == 404


def test_a_new_upload_clears_window_toggles():
    _upload_fixture()
    client.post("/api/requests/S001/windows/0/toggle", json={"enabled": False})

    _upload_fixture()  # fresh "next week" upload

    body = client.get("/api/requests").json()
    first = next(s for s in body["students"] if s["id"] == "S001")
    assert all(w["enabled"] for w in first["windows"])


# --- Per-student lesson type (SPEC §5.1/§6.3, added 2026-11-10) -----------------------------


def test_requests_default_to_standard_only_lesson_type():
    # SPEC §6.3 (redefined 2026-11-26): no "automatic" stage any more -- a student with no
    # saved stage defaults to STANDARD_ONLY and is shown unconfirmed.
    session.lesson_type_modes = {}
    _upload_fixture()
    body = client.get("/api/requests").json()
    assert all(s["lesson_type_mode"] == "STANDARD_ONLY" for s in body["students"])
    assert all(s["lesson_type_confirmed"] is False for s in body["students"])


def test_set_lesson_type_mode_round_trips(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    response = client.post("/api/requests/S001/lesson-type", json={"mode": "DOUBLE_ONLY"})
    assert response.json()["lesson_type_mode"] == "DOUBLE_ONLY"
    assert response.json()["lesson_type_confirmed"] is True
    assert (
        client.get("/api/requests").json()["students"][0]["lesson_type_mode"] == "DOUBLE_ONLY"
    )

    back_to_standard = client.post(
        "/api/requests/S001/lesson-type", json={"mode": "STANDARD_ONLY"},
    )
    assert back_to_standard.json()["lesson_type_mode"] == "STANDARD_ONLY"
    assert back_to_standard.json()["lesson_type_confirmed"] is True


def test_set_lesson_type_mode_rejects_the_retired_auto_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    response = client.post("/api/requests/S001/lesson-type", json={"mode": "AUTO"})
    assert response.status_code == 422


def test_set_lesson_type_mode_accepts_transitioning(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    response = client.post("/api/requests/S001/lesson-type", json={"mode": "TRANSITIONING"})
    assert response.json()["lesson_type_mode"] == "TRANSITIONING"


def test_switching_to_transitioning_raises_max_sessions_to_2(monkeypatch, tmp_path):
    # SPEC §6.3 (added 2026-11-27): TRANSITIONING needs a real "later day" for the DOUBLE
    # lesson, so switching to it must never leave the cap at the default of 1.
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    assert client.get("/api/requests").json()["students"][0]["max_sessions_per_week"] == 1

    response = client.post("/api/requests/S001/lesson-type", json={"mode": "TRANSITIONING"})

    assert response.json()["max_sessions_per_week"] == 2


def test_switching_to_transitioning_never_lowers_an_already_higher_max(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    client.post("/api/requests/S001/max-sessions", json={"max_sessions_per_week": 4})

    response = client.post("/api/requests/S001/lesson-type", json={"mode": "TRANSITIONING"})

    assert response.json()["max_sessions_per_week"] == 4


def test_lowering_max_sessions_below_2_is_rejected_while_transitioning(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    client.post("/api/requests/S001/lesson-type", json={"mode": "TRANSITIONING"})

    response = client.post("/api/requests/S001/max-sessions", json={"max_sessions_per_week": 1})

    assert response.status_code == 422
    assert response.json()["detail"] == "MAX_SESSIONS_BELOW_TRANSITIONING_MINIMUM"
    # Rejected outright -- the previous value is unchanged.
    assert client.get("/api/requests").json()["students"][0]["max_sessions_per_week"] == 2


def test_max_sessions_below_2_is_fine_for_other_stages(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    client.post("/api/requests/S001/lesson-type", json={"mode": "DOUBLE_ONLY"})

    response = client.post("/api/requests/S001/max-sessions", json={"max_sessions_per_week": 1})

    assert response.status_code == 200
    assert response.json()["max_sessions_per_week"] == 1


def test_switching_away_from_transitioning_allows_lowering_again(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    client.post("/api/requests/S001/lesson-type", json={"mode": "TRANSITIONING"})
    client.post("/api/requests/S001/lesson-type", json={"mode": "STANDARD_ONLY"})

    response = client.post("/api/requests/S001/max-sessions", json={"max_sessions_per_week": 1})

    assert response.status_code == 200


def test_set_lesson_type_mode_unknown_student_is_404(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    response = client.post("/api/requests/NOPE/lesson-type", json={"mode": "STANDARD_ONLY"})
    assert response.status_code == 404


def test_set_lesson_type_mode_rejects_an_unknown_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _upload_fixture()
    response = client.post("/api/requests/S001/lesson-type", json={"mode": "BOTH_PLEASE"})
    assert response.status_code == 422


def test_a_new_upload_keeps_lesson_type_modes(monkeypatch, tmp_path):
    # SPEC §5.1/§6.3 (2026-11-11): this now describes a weeks-long stage (STANDARD_ONLY ->
    # DOUBLE_ONLY around the student's 15th lesson), so, unlike window toggles, it must survive
    # a fresh upload -- the opposite of the behavior this test checked before that change.
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    session.lesson_type_modes = {}
    _upload_fixture()
    client.post("/api/requests/S001/lesson-type", json={"mode": "STANDARD_ONLY"})

    _upload_fixture()  # fresh "next week" upload

    body = client.get("/api/requests").json()
    assert body["students"][0]["lesson_type_mode"] == "STANDARD_ONLY"


def test_set_lesson_type_mode_persists_to_disk_across_a_fresh_load(monkeypatch, tmp_path):
    # Simulates an app restart: a fresh load from the same file must see what was saved.
    path = tmp_path / "lesson_type_modes.json"
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", path)
    session.lesson_type_modes = {}
    _upload_fixture()
    client.post("/api/requests/S001/lesson-type", json={"mode": "DOUBLE_ONLY"})

    assert load_lesson_type_modes(path) == {"S001": LessonTypeMode.DOUBLE_ONLY}


def test_a_student_never_seen_before_defaults_to_standard_only(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    session.lesson_type_modes = {"SOME_OTHER_STUDENT": LessonTypeMode.DOUBLE_ONLY}
    _upload_fixture()
    body = client.get("/api/requests").json()
    assert all(s["lesson_type_mode"] == "STANDARD_ONLY" for s in body["students"])
    assert all(s["lesson_type_confirmed"] is False for s in body["students"])




def test_requests_default_to_not_must_schedule():
    _upload_fixture()
    body = client.get("/api/requests").json()
    assert all(s["must_schedule"] is False for s in body["students"])


def test_set_must_schedule_round_trips():
    _upload_fixture()
    response = client.post("/api/requests/S001/must-schedule", json={"must_schedule": True})
    assert response.json()["must_schedule"] is True
    assert client.get("/api/requests").json()["students"][0]["must_schedule"] is True

    back_off = client.post("/api/requests/S001/must-schedule", json={"must_schedule": False})
    assert back_off.json()["must_schedule"] is False


def test_set_must_schedule_unknown_student_is_404():
    _upload_fixture()
    response = client.post("/api/requests/NOPE/must-schedule", json={"must_schedule": True})
    assert response.status_code == 404


def test_a_new_upload_clears_must_schedule():
    # Unlike lesson_type_mode, "חובה לשבץ" (SPEC §6.2) is this run's own input, not a
    # weeks-long student trait -- a fresh upload must start with none set, never carried over.
    _upload_fixture()
    client.post("/api/requests/S001/must-schedule", json={"must_schedule": True})

    _upload_fixture()  # fresh "next week" upload

    body = client.get("/api/requests").json()
    assert all(s["must_schedule"] is False for s in body["students"])


def test_requests_default_to_not_removed():
    _upload_fixture()
    body = client.get("/api/requests").json()
    assert all(s["removed"] is False for s in body["students"])
    assert all(s["current_lesson_index"] is None for s in body["students"])


def test_set_removed_round_trips():
    _upload_fixture()
    response = client.post("/api/requests/S001/remove", json={"removed": True})
    assert response.json()["removed"] is True
    assert client.get("/api/requests").json()["students"][0]["removed"] is True

    back_off = client.post("/api/requests/S001/remove", json={"removed": False})
    assert back_off.json()["removed"] is False


def test_set_removed_unknown_student_is_404():
    _upload_fixture()
    response = client.post("/api/requests/NOPE/remove", json={"removed": True})
    assert response.status_code == 404


def test_a_new_upload_clears_removed_students():
    _upload_fixture()
    client.post("/api/requests/S001/remove", json={"removed": True})

    _upload_fixture()  # fresh "next week" upload

    body = client.get("/api/requests").json()
    assert all(s["removed"] is False for s in body["students"])


def test_requests_default_max_sessions_per_week_to_1():
    _upload_fixture()
    body = client.get("/api/requests").json()
    assert all(s["max_sessions_per_week"] == 1 for s in body["students"])


def test_set_max_sessions_per_week_round_trips():
    _upload_fixture()
    response = client.post(
        "/api/requests/S001/max-sessions", json={"max_sessions_per_week": 3},
    )
    assert response.json()["max_sessions_per_week"] == 3
    assert client.get("/api/requests").json()["students"][0]["max_sessions_per_week"] == 3


def test_set_max_sessions_per_week_unknown_student_is_404():
    _upload_fixture()
    response = client.post("/api/requests/NOPE/max-sessions", json={"max_sessions_per_week": 2})
    assert response.status_code == 404


def test_set_max_sessions_per_week_rejects_zero_or_negative():
    _upload_fixture()
    response = client.post("/api/requests/S001/max-sessions", json={"max_sessions_per_week": 0})
    assert response.status_code == 422


def test_a_new_upload_clears_max_sessions_per_week():
    # Session-only (SPEC §6.1/H8), like must_schedule -- never carried over to the next week.
    _upload_fixture()
    client.post("/api/requests/S001/max-sessions", json={"max_sessions_per_week": 3})

    _upload_fixture()  # fresh "next week" upload

    body = client.get("/api/requests").json()
    assert all(s["max_sessions_per_week"] == 1 for s in body["students"])


def test_working_hours_start_with_sun_thu_defaults_no_blocks_and_unconfirmed():
    session.reset()
    body = client.get("/api/working-hours").json()
    assert body["defaults"] == {
        str(day): {"earliest_start": 465, "latest_end": 1140} for day in range(5)
    }
    assert body["friday_enabled"] is False
    assert body["blocks"] == {}
    assert "5" not in body["working_hours"]  # Friday off by default: a day off
    assert body["confirmed"] is False
    assert date.fromisoformat(body["week_start"]).weekday() == 6  # pre-filled: next Sunday


def test_working_hours_reports_matrix_usage_against_the_free_cap(tmp_path, monkeypatch):
    """SPEC §9, added 2026-12-20, instructor report: a running monthly counter, shown so the
    instructor can see how close a run gets before it costs money."""
    from scheduler.matrix_usage import FREE_MONTHLY_CAP

    monkeypatch.setattr(main_module, "MATRIX_USAGE_FILE", tmp_path / "matrix_usage.json")
    session.reset()
    body = client.get("/api/working-hours").json()
    assert body["matrix_usage"] == {"elements": 0, "cap": FREE_MONTHLY_CAP}


def test_a_solve_adds_its_new_elements_to_the_monthly_matrix_usage_counter(tmp_path, monkeypatch):
    monkeypatch.setattr(main_module, "MATRIX_USAGE_FILE", tmp_path / "matrix_usage.json")
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    # _set_minimal_ready_session() replaces default_working_hours wholesale (SPEC §5.1: it's
    # the instructor's own remembered setting, not cleared by session.reset()) -- restore it
    # so this test doesn't leak a full-day default into whichever test runs next.
    original_default_working_hours = dict(session.default_working_hours)
    try:
        _set_minimal_ready_session()

        response = client.post("/api/solve")
        assert response.json()["status"] == "running"
        session.solve_thread.join(timeout=10)

        usage = client.get("/api/working-hours").json()["matrix_usage"]
        assert usage["elements"] > 0

        # A second, unchanged re-solve costs nothing further (SPEC §9's reuse -- the matrix
        # cache survives across solves, same WeekRouting object).
        client.post("/api/solve")
        session.solve_thread.join(timeout=10)
        usage_after_resolve = client.get("/api/working-hours").json()["matrix_usage"]
        assert usage_after_resolve["elements"] == usage["elements"]
    finally:
        session.default_working_hours = original_default_working_hours


def test_set_week_start_accepts_a_sunday():
    session.reset()
    a_sunday = next_sunday() + timedelta(days=7)

    response = client.post(
        "/api/working-hours/week-start", json={"week_start": a_sunday.isoformat()},
    )

    assert response.status_code == 200
    assert response.json()["week_start"] == a_sunday.isoformat()


def test_set_week_start_rejects_a_non_sunday():
    session.reset()
    not_a_sunday = next_sunday() + timedelta(days=1)

    response = client.post(
        "/api/working-hours/week-start", json={"week_start": not_a_sunday.isoformat()},
    )

    assert response.status_code == 422


def test_set_blocked_ranges_carves_them_out_of_the_default():
    session.reset()
    response = client.post(
        "/api/working-hours/blocks",
        json={"blocks": {"0": [{"start": 480, "end": 600}]}},
    )
    body = response.json()
    # Default day 0 is 07:45-19:00 (earliest start/latest end); the block stays listed
    # separately, never splitting the earliest/latest bounds themselves (H6 redefined
    # 2026-11-14).
    assert body["working_hours"]["0"] == {
        "earliest_start": 465, "latest_end": 1140,
        "blocked": [{"start": 480, "end": 600}],
    }
    assert body["confirmed"] is False


def test_set_blocked_ranges_rejects_end_before_start():
    response = client.post(
        "/api/working-hours/blocks",
        json={"blocks": {"0": [{"start": 720, "end": 480}]}},
    )
    assert response.status_code == 422


def test_set_blocked_ranges_rejects_an_out_of_range_day():
    response = client.post(
        "/api/working-hours/blocks",
        json={"blocks": {"6": [{"start": 480, "end": 720}]}},
    )
    assert response.status_code == 422


# --- Per-day earliest start/latest end (SPEC §5.1/H6, redefined 2026-11-14) ----------------


def test_set_day_hours_updates_that_days_defaults():
    session.reset()
    response = client.post(
        "/api/working-hours/days/1", json={"earliest_start": 465, "latest_end": 1110},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["defaults"]["1"] == {"earliest_start": 465, "latest_end": 1110}
    assert body["working_hours"]["1"]["earliest_start"] == 465
    assert body["working_hours"]["1"]["latest_end"] == 1110
    assert body["confirmed"] is False


def test_set_day_hours_rejects_latest_before_earliest():
    response = client.post(
        "/api/working-hours/days/0", json={"earliest_start": 600, "latest_end": 480},
    )
    assert response.status_code == 422


def test_set_day_hours_rejects_friday_and_beyond():
    response = client.post(
        "/api/working-hours/days/5", json={"earliest_start": 480, "latest_end": 600},
    )
    assert response.status_code == 422


def test_set_day_hours_survives_a_fresh_upload_like_the_rest_of_the_defaults():
    session.reset()
    client.post("/api/working-hours/days/0", json={"earliest_start": 465, "latest_end": 1110})
    client.post("/api/working-hours/confirm")

    _upload_fixture()

    body = client.get("/api/working-hours").json()
    assert body["defaults"]["0"] == {"earliest_start": 465, "latest_end": 1110}
    assert body["confirmed"] is False  # must be reconfirmed


def test_friday_is_off_until_enabled():
    session.reset()
    body = client.get("/api/working-hours").json()
    assert "5" not in body["working_hours"]

    response = client.post(
        "/api/working-hours/friday",
        json={"enabled": True, "earliest_start": 540, "latest_end": 720},
    )
    body = response.json()
    assert body["friday_enabled"] is True
    assert body["working_hours"]["5"] == {
        "earliest_start": 540, "latest_end": 720, "blocked": [],
    }
    assert body["confirmed"] is False


def test_confirm_working_hours():
    response = client.post("/api/working-hours/confirm")
    assert response.json()["confirmed"] is True
    assert client.get("/api/working-hours").json()["confirmed"] is True


def test_changing_working_hours_after_confirming_requires_reconfirmation():
    client.post("/api/working-hours/confirm")

    response = client.post(
        "/api/working-hours/blocks", json={"blocks": {"0": [{"start": 480, "end": 600}]}},
    )

    assert response.json()["confirmed"] is False


def test_blocked_ranges_start_empty_each_week_but_friday_setting_does_not():
    session.reset()
    client.post("/api/working-hours/blocks", json={"blocks": {"0": [{"start": 480, "end": 600}]}})
    client.post(
        "/api/working-hours/friday",
        json={"enabled": True, "earliest_start": 540, "latest_end": 720},
    )
    client.post("/api/working-hours/confirm")

    _upload_fixture()  # a fresh "next week" upload

    body = client.get("/api/working-hours").json()
    assert body["blocks"] == {}  # this run's blocks reset
    assert body["friday_enabled"] is True  # but the Friday setting is pre-filled, kept
    assert body["friday_hours"] == {"earliest_start": 540, "latest_end": 720}
    assert body["confirmed"] is False  # must be reconfirmed


# --- Cancelling a whole day for this week (SPEC §2/§5.1, added 2026-12-16) -----------------


def test_working_hours_start_with_no_cancelled_days():
    session.reset()
    assert client.get("/api/working-hours").json()["cancelled_days"] == []


def test_cancelling_a_day_removes_it_from_effective_working_hours():
    session.reset()
    body = client.get("/api/working-hours").json()
    assert "0" in body["working_hours"]  # worked by default

    response = client.post("/api/working-hours/days/0/cancel", json={"cancelled": True})

    assert response.json()["cancelled_days"] == [0]
    assert "0" not in response.json()["working_hours"]
    assert response.json()["confirmed"] is False


def test_restoring_a_cancelled_day_brings_back_its_default_hours():
    session.reset()
    client.post("/api/working-hours/days/0/cancel", json={"cancelled": True})

    response = client.post("/api/working-hours/days/0/cancel", json={"cancelled": False})

    assert response.json()["cancelled_days"] == []
    assert "0" in response.json()["working_hours"]


def test_cancelling_an_out_of_range_day_is_404():
    response = client.post("/api/working-hours/days/9/cancel", json={"cancelled": True})
    assert response.status_code == 404


def test_cancel_impact_for_an_out_of_range_day_is_404():
    response = client.get("/api/working-hours/days/9/cancel-impact")
    assert response.status_code == 404


def test_cancel_impact_is_empty_before_any_upload():
    session.reset()
    assert client.get("/api/working-hours/days/0/cancel-impact").json() == {
        "lessons": [], "driving_tests": [], "internal_tests": [],
    }


def test_cancelling_a_day_after_a_solve_marks_the_schedule_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/working-hours/days/0/cancel", json={"cancelled": True})
    assert client.get("/api/review").json()["outdated"] is True


def test_cancelled_days_start_empty_each_week():
    session.reset()
    client.post("/api/working-hours/days/0/cancel", json={"cancelled": True})

    _upload_fixture()  # a fresh "next week" upload

    assert client.get("/api/working-hours").json()["cancelled_days"] == []


# --- Solve (background job, SPEC §12 M4 scope note) -----------------------------------------


def _synthetic_point(key: str) -> tuple[float, float]:
    """A distinct, deterministic coordinate per key -- mirrors test_routing.py's
    FixtureProvider so different addresses never collide onto one HOME location key."""
    digest = zlib.crc32(key.encode())
    return (32.0 + (digest % 1000) / 10000, 34.8 + ((digest // 1000) % 1000) / 10000)


class _FakeProvider:
    """geocode()/place_details()/matrix_rect() stand-ins: no network, deterministic."""

    def geocode(self, text):
        lat, lng = _synthetic_point(text)
        return [GeoResult(lat=lat, lng=lng)]

    def place_details(self, place_id):
        return GeoResult(lat=32.0, lng=34.8, place_id=place_id)

    def matrix_rect(self, origins, destinations):
        durations = [[60.0 for _ in destinations] for _ in origins]
        return MatrixResult(durations_s=durations, distances_m=None,
                            snapped_m=[None] * len(origins), elapsed_s=0.0)

    def matrix(self, points):
        raise NotImplementedError


def _set_minimal_ready_session():
    """Two students, one HOME window each, already past validation/working-hours gates --
    small enough that solve() finishes in well under a second."""
    session.reset()
    session.places = {}  # session.reset() deliberately keeps places (SPEC §5.2) -- clear
    # it explicitly here so tests don't depend on what an earlier test left behind.
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True


def test_narrowing_sunday_hours_before_the_first_solve_is_respected(monkeypatch):
    """End-to-end instructor report (2026-11-19): a fresh upload, with Sunday's hours narrowed
    through the real Working Hours endpoints -- "first lesson starts no earlier than" 07:45 and
    "last lesson ends no later than" 12:30 -- confirmed, *before* ever solving (no locked
    lessons involved at all, unlike the H4/H6 interaction found and fixed separately). Every
    Sunday lesson in the result must respect both bounds."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _upload_fixture()
    assert client.post("/api/validation/acknowledge").status_code == 200

    earliest_745, latest_1230 = 7 * 60 + 45, 12 * 60 + 30
    hours_response = client.post(
        "/api/working-hours/days/0",
        json={"earliest_start": earliest_745, "latest_end": latest_1230},
    )
    assert hours_response.status_code == 200
    assert hours_response.json()["defaults"]["0"] == {
        "earliest_start": earliest_745, "latest_end": latest_1230,
    }
    confirm_response = client.post("/api/working-hours/confirm")
    assert confirm_response.status_code == 200
    assert confirm_response.json()["confirmed"] is True
    session.driving_tests_confirmed = True

    client.post("/api/solve")
    status = _wait_for_solve(timeout=300)  # the full 25-student fixture, not the 2-student mock
    assert status["status"] == "done"

    sunday_lessons = [
        lesson for lesson in client.get("/api/review").json()["lessons"] if lesson["day"] == 0
    ]
    assert sunday_lessons  # the fixture does offer Sunday availability -- a real exercise
    for lesson in sunday_lessons:
        assert lesson["start"] >= earliest_745
        assert lesson["end"] <= latest_1230


def _wait_for_solve(timeout=30):
    deadline = time.monotonic() + timeout
    status = client.get("/api/solve/status").json()
    while status["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        status = client.get("/api/solve/status").json()
    return status


def test_solve_without_an_upload_reports_no_upload():
    session.reset()
    assert client.post("/api/solve").json() == {"error": "NO_UPLOAD"}


def test_solve_blocked_until_validation_acknowledged():
    _set_minimal_ready_session()
    session.validation_acknowledged = False
    assert client.post("/api/solve").json() == {"error": "VALIDATION_NOT_ACKNOWLEDGED"}


def test_solve_blocked_until_working_hours_confirmed():
    _set_minimal_ready_session()
    session.working_hours_confirmed = False
    assert client.post("/api/solve").json() == {"error": "WORKING_HOURS_NOT_CONFIRMED"}


def test_solve_blocked_when_geocoding_is_unavailable():
    """SPEC §8: if nothing could be geocoded at all (no key/quota/network -- the provider
    itself failed), solve is refused outright rather than running on an all-unresolved week."""
    _set_minimal_ready_session()
    session.geocoding_error = "NO_KEY"
    assert client.post("/api/solve").json() == {
        "error": "GEOCODING_UNAVAILABLE", "geocoding_error": "NO_KEY",
    }


def test_solve_runs_and_reports_done_with_a_result_summary(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()

    start = client.post("/api/solve")
    assert start.json()["status"] in ("running", "done")

    status = _wait_for_solve()

    assert status["status"] == "done"
    assert status["result"]["scheduled_count"] == 2
    assert status["result"]["unscheduled_count"] == 0
    assert status["result"]["status"] in ("OPTIMAL", "FEASIBLE")
    assert "elapsed_seconds" in status and status["elapsed_seconds"] is not None
    assert status["ceiling_seconds"] == main_module.SOLVE_WALL_CLOCK_CEILING_SECONDS


def test_solve_without_a_provider_key_reports_a_category_not_an_exception_message(monkeypatch):
    """make_provider() isn't faked here: it hits the real GoogleProvider.from_env, which raises
    GeoError("NO_KEY") before any network call if the key isn't set -- confirming the job
    reports only a safe category, never leaking exception text (CLAUDE.md)."""
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    _set_minimal_ready_session()

    client.post("/api/solve")
    status = _wait_for_solve()

    assert status["status"] == "error"
    assert status["error"] == "NO_KEY"


def test_a_solve_result_that_violates_a_rule_is_blocked_not_shown(monkeypatch, caplog):
    """A known gap lets a solved result violate a hard rule despite the solver's own
    constraints: a locked lesson (H4) is held at its exact start with no re-check against the
    day's working hours (H6), so a schedule that was legal when locked can become illegal after
    the instructor narrows that day's hours and triggers a partial re-solve (instructor report,
    2026-11-18). A deliberately broken result (ends after the student's only window) must be
    logged AND refused outright -- never shown in Review or exported -- not just logged."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()  # S1's only window is day 0, 480-600

    broken_lesson = Lesson(
        student_id="S1", day=0, start=480, end=700, lesson_type=LessonType.STANDARD,
        pickup=Location(Place.HOME, key="home:S1", verified=True),
        drop=Location(Place.HOME, key="home:S1", verified=True),
    )
    broken_result = SolveResult(
        schedule=Schedule((broken_lesson,)), status="FEASIBLE", objective_gap=0.0,
        unscheduled=(), tiers_completed=5, deterministic_time_used=0.1,
        possibly_nonreproducible=False,
    )
    monkeypatch.setattr(main_module, "solve_schedule", lambda *a, **k: broken_result)

    import logging as logging_module
    with caplog.at_level(logging_module.ERROR):
        client.post("/api/solve")
        status = _wait_for_solve()

    assert any("rule violation" in record.message for record in caplog.records)
    assert status["status"] == "error"
    assert status["error"] == "SCHEDULE_RULE_VIOLATION"
    # refused outright, not shown to the instructor and not exportable
    assert client.get("/api/review").json() == {"error": "NO_SOLVE_RESULT"}


def test_solve_failure_reports_a_safe_category_never_the_exception_type_or_message(monkeypatch):
    """Any exception from the solve itself (not a known GeoError) must surface as the generic
    "SOLVE_FAILED" category -- never the exception's own class name or message (CLAUDE.md; a
    real incident showed the instructor a raw "RuntimeError" with no explanation)."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))

    def explode(*args, **kwargs):
        raise RuntimeError("some very specific internal detail that must never reach the UI")

    monkeypatch.setattr(main_module, "solve_schedule", explode)
    _set_minimal_ready_session()

    client.post("/api/solve")
    status = _wait_for_solve()

    assert status["status"] == "error"
    assert status["error"] == "SOLVE_FAILED"


def test_starting_solve_again_while_running_is_rejected_not_merged(monkeypatch):
    """No two CP-SAT runs at once: a second POST while one is running is rejected outright with
    a clear error, not silently merged into or replacing the one already going."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    session.solve_status = "running"  # simulate mid-solve without racing the real thread
    session.solve_started_at = time.monotonic()

    response = client.post("/api/solve")

    assert response.json()["error"] == "SOLVE_ALREADY_RUNNING"
    assert response.json()["status"] == "running"


def test_a_real_solve_still_reaches_done_normally(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()

    client.post("/api/solve")
    status = _wait_for_solve()

    assert status["status"] == "done"


def test_solve_leaves_week_routing_on_the_session_for_reuse(monkeypatch):
    """So a later partial re-solve (SPEC §8) or an added lesson can reuse the already-resolved
    locations/drive times with zero further provider calls."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()

    client.post("/api/solve")
    _wait_for_solve()

    assert session.week_routing is not None
    assert session.week_routing.location_for is not None
    assert session.week_routing.coordinates  # at least the two students' homes


# --- Review (read-only, SPEC §2 step 6) ------------------------------------------------------


def test_review_before_a_solve_reports_no_result():
    session.reset()
    assert client.get("/api/review").json() == {"error": "NO_SOLVE_RESULT"}


def test_review_while_running_with_no_checkpoint_yet_reports_no_result():
    _set_minimal_ready_session()
    session.solve_status = "running"  # simulate mid-solve without racing the real thread
    session.solve_started_at = time.monotonic()

    assert client.get("/api/review").json() == {"error": "NO_SOLVE_RESULT"}


def test_review_returns_the_latest_checkpoint_while_still_running():
    """What on_checkpoint actually does mid-solve, exercised directly: a checkpoint lands in
    session.solve_result while solve_status is still "running" (SPEC §12 M4 scope note)."""
    _set_minimal_ready_session()
    session.solve_status = "running"
    session.solve_started_at = time.monotonic()
    session.solve_result = SolveResult(
        schedule=Schedule((
            Lesson(student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
                  pickup=Location(Place.HOME, key="home:S1"),
                  drop=Location(Place.HOME, key="home:S1")),
        )),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.5,
    )

    body = client.get("/api/review").json()

    assert body["partial"] is True
    assert body["tiers_completed"] == 1
    assert len(body["lessons"]) == 1


def test_review_classifies_a_same_place_pair_as_handover_not_chained_or_solo():
    """SPEC §6.1/H2 (added 2026-11-25): two consecutive lessons whose drop/pickup are the exact
    same place (here, both at a shared mall location) must be reported as HANDOVER, with both
    minute figures empty -- not SOLO with a 0 figure, the old, confusing behavior."""
    _set_minimal_ready_session()
    session.solve_status = "done"
    mall = Location(Place.MALL, key="shared:mall")
    session.solve_result = SolveResult(
        schedule=Schedule((
            Lesson(student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
                   pickup=mall, drop=mall),
            Lesson(student_id="S2", day=0, start=545, end=605, lesson_type=LessonType.STANDARD,
                   pickup=mall, drop=mall),
        )),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.5,
    )

    lessons = client.get("/api/review").json()["lessons"]

    assert lessons[0]["transfer_kind"] is None  # day's first lesson
    assert lessons[1]["transfer_kind"] == "HANDOVER"
    assert lessons[1]["chained_drive_minutes"] is None
    assert lessons[1]["solo_drive_minutes"] is None


class _FakeWeekRouting:
    """A session.week_routing stand-in exposing just travel_minutes, for tests that need a
    specific, controllable drive time without a full WeekRouting/geocoding setup."""

    def __init__(self, minutes: float | None):
        self.minutes = minutes

    def travel_minutes(self, origin, destination):
        return self.minutes


def test_review_flags_a_long_solo_drive_in_red(monkeypatch):
    """SPEC §10 (added 2026-11-26): a solo drive longer than long_solo_drive_minutes (default
    14) is flagged -- display only, never a rule."""
    _set_minimal_ready_session()
    session.solve_status = "done"
    session.week_routing = _FakeWeekRouting(15.0)  # over the default 14-minute threshold
    session.solve_result = SolveResult(
        schedule=Schedule((
            Lesson(student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
                   pickup=Location(Place.HOME, key="home:S1"),
                   drop=Location(Place.HOME, key="home:S1")),
            Lesson(student_id="S2", day=0, start=600, end=660, lesson_type=LessonType.STANDARD,
                   pickup=Location(Place.HOME, key="home:S2"),
                   drop=Location(Place.HOME, key="home:S2")),
        )),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.5,
    )

    lessons = client.get("/api/review").json()["lessons"]

    assert lessons[1]["transfer_kind"] == "SOLO"
    assert lessons[1]["solo_drive_minutes"] == 15
    assert lessons[1]["solo_drive_is_long"] is True


def test_review_does_not_flag_a_solo_drive_at_or_under_the_threshold():
    _set_minimal_ready_session()
    session.solve_status = "done"
    session.week_routing = _FakeWeekRouting(14.0)  # exactly at the default threshold
    session.solve_result = SolveResult(
        schedule=Schedule((
            Lesson(student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
                   pickup=Location(Place.HOME, key="home:S1"),
                   drop=Location(Place.HOME, key="home:S1")),
            Lesson(student_id="S2", day=0, start=600, end=660, lesson_type=LessonType.STANDARD,
                   pickup=Location(Place.HOME, key="home:S2"),
                   drop=Location(Place.HOME, key="home:S2")),
        )),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.5,
    )

    lessons = client.get("/api/review").json()["lessons"]

    assert lessons[1]["solo_drive_minutes"] == 14
    assert lessons[1]["solo_drive_is_long"] is False


def test_review_after_a_solve_lists_lessons_and_unscheduled_and_is_not_partial(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()

    client.post("/api/solve")
    _wait_for_solve()
    body = client.get("/api/review").json()

    assert body["partial"] is False
    assert body["scheduled_count"] == 2
    assert len(body["lessons"]) == 2
    assert body["unscheduled"] == []
    lesson = body["lessons"][0]
    assert set(lesson) == {
        "student_id", "day", "start", "end", "lesson_type", "pickup", "drop",
        "pickup_label", "drop_label", "chained", "locked", "override_codes",
        "transfer_kind", "chained_drive_minutes", "solo_drive_minutes", "solo_drive_is_long",
        "internal_test_start", "internal_test_meeting_point_label",
    }
    assert "possibly_nonreproducible" in body
    assert "deterministic_time_used" in body


def test_review_includes_week_metrics(monkeypatch):
    # SPEC §6.2 item 3 (2026-11-16): per-day and weekly compactness metrics, so the instructor
    # can judge the schedule directly on the Review screen.
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()

    client.post("/api/solve")
    _wait_for_solve()
    body = client.get("/api/review").json()

    metrics = body["week_metrics"]
    assert set(metrics) == {
        "days", "total_teaching_minutes", "total_idle_minutes", "total_solo_drive_minutes",
    }
    assert len(metrics["days"]) == 1  # both students share day 0 in this fixture
    day = metrics["days"][0]
    assert set(day) == {
        "day", "first_start", "last_end", "teaching_minutes", "idle_minutes",
        "solo_drive_minutes", "teaching_share",
    }
    assert day["teaching_minutes"] == metrics["total_teaching_minutes"]


def test_review_lesson_labels_show_the_specific_schools_name(monkeypatch):
    _solve_school_student_and_home_student(monkeypatch)
    body = client.get("/api/review").json()
    school_lesson = next(lesson for lesson in body["lessons"] if lesson["student_id"] == "A")
    assert school_lesson["pickup"] == "SCHOOL"
    assert school_lesson["pickup_label"] == "בית ספר לדוגמה"  # the specific school, not "בית הספר"


# --- Places list (SPEC §5.2) -----------------------------------------------------------------


def test_places_starts_from_whatever_is_already_in_the_session():
    session.places = {}
    assert client.get("/api/places").json() == {"places": []}


def test_create_place_then_list_it(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "PLACES_FILE", tmp_path / "places.json")
    session.places = {}

    response = client.post(
        "/api/places", json={"place_id": "P1", "address": "addr", "alias": "בליך"},
    )

    assert response.status_code == 200
    (place,) = response.json()["places"]
    assert (place["place_id"], place["address"], place["aliases"]) == ("P1", "addr", ["בליך"])
    assert client.get("/api/places").json() == response.json()


def test_create_place_persists_to_disk(monkeypatch, tmp_path):
    places_file = tmp_path / "places.json"
    monkeypatch.setattr(main_module, "PLACES_FILE", places_file)
    session.places = {}

    client.post("/api/places", json={"place_id": "P1", "address": "addr", "alias": "בליך"})

    assert places_file.exists()


def test_create_place_rejects_a_duplicate_place_id(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "PLACES_FILE", tmp_path / "places.json")
    session.places = {}
    client.post("/api/places", json={"place_id": "P1", "address": "addr", "alias": "בליך"})

    response = client.post(
        "/api/places", json={"place_id": "P1", "address": "other", "alias": "אחר"},
    )

    assert response.status_code == 409


def test_add_alias_to_an_existing_place(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "PLACES_FILE", tmp_path / "places.json")
    session.places = {}
    client.post("/api/places", json={"place_id": "P1", "address": "addr", "alias": "בליך"})

    response = client.post("/api/places/P1/alias", json={"alias": "תיכון בליך"})

    (place,) = response.json()["places"]
    assert place["aliases"] == ["בליך", "תיכון בליך"]


def test_add_alias_to_an_unknown_place_is_404(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "PLACES_FILE", tmp_path / "places.json")
    session.places = {}

    response = client.post("/api/places/NOPE/alias", json={"alias": "x"})

    assert response.status_code == 404


class _SearchResultProvider(_FakeProvider):
    """geocode() returns a mix of results with and without a place_id (SPEC §5.2: only a
    place_id'd result may be stored) -- search_place must filter the latter out."""

    def geocode(self, text):
        return [
            GeoResult(lat=32.0, lng=34.8, place_id="search-hit-1", label="תוצאה א"),
            GeoResult(lat=32.1, lng=34.9, place_id=None, label="תוצאה בלי מזהה"),
        ]


def test_search_place_returns_only_results_with_a_place_id(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _SearchResultProvider())
    response = client.post("/api/validation/locations/place/search", json={"query": "בליך"})
    assert response.status_code == 200
    candidates = response.json()["candidates"]
    assert len(candidates) == 1
    assert candidates[0]["place_id"] == "search-hit-1"
    assert candidates[0]["label"] == "תוצאה א"


def test_search_place_with_a_blank_query_returns_no_candidates(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _SearchResultProvider())
    response = client.post("/api/validation/locations/place/search", json={"query": "   "})
    assert response.status_code == 200
    assert response.json()["candidates"] == []


def _set_session_for_place_match_tests(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "PLACES_FILE", tmp_path / "places.json")
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    session.reset()
    session.places = {}
    student = Student(
        id="S1", name="A", row=2,
        windows=(Window(day=0, start=480, end=600, places=(Place.SCHOOL,)),),
        school_text="בית ספר לא ידוע",
    )
    session.parsed = ParseResult(students=[student], issues=[])
    homes, place_texts = resolve_week(_FakeProvider(), session.parsed.students, session.places)
    session.home_resolutions = homes
    session.place_resolutions = place_texts
    session.week_routing = week_routing_from_resolutions(homes, place_texts)
    return "בית ספר לא ידוע"


def test_match_place_adds_a_brand_new_place_and_resolves_it(monkeypatch, tmp_path):
    text = _set_session_for_place_match_tests(monkeypatch, tmp_path)
    assert session.place_resolutions[normalize(text)].status == "unresolved"

    response = client.post(
        "/api/validation/locations/place/match",
        json={"text": text, "place_id": "new-school-id", "address": "some address"},
    )

    assert response.status_code == 200
    assert session.place_resolutions[normalize(text)].status == "verified"
    assert any(e.place_id == "new-school-id" for e in session.places.values())


def test_match_place_adds_an_alias_to_an_already_listed_place(monkeypatch, tmp_path):
    text = _set_session_for_place_match_tests(monkeypatch, tmp_path)
    session.places = {
        normalize("שם אחר"): PlaceEntry(
            place_id="existing-id", address="addr", aliases=("שם אחר",),
        ),
    }

    response = client.post(
        "/api/validation/locations/place/match",
        json={"text": text, "place_id": "existing-id", "address": "addr"},
    )

    assert response.status_code == 200
    entry = next(e for e in session.places.values() if e.place_id == "existing-id")
    assert text in entry.aliases
    assert "שם אחר" in entry.aliases  # the original alias is kept, not replaced


def test_match_place_unknown_text_is_404(monkeypatch, tmp_path):
    _set_session_for_place_match_tests(monkeypatch, tmp_path)
    response = client.post(
        "/api/validation/locations/place/match",
        json={"text": "לא קיים בכלל", "place_id": "x", "address": "addr"},
    )
    assert response.status_code == 404


def test_school_resolution_in_a_solve_uses_the_places_list(monkeypatch, tmp_path):
    """End-to-end: a school added via the Places list resolves during solve() instead of
    staying PLACE_UNRESOLVED, confirming session.places is actually wired into the pipeline."""
    monkeypatch.setattr(main_module, "PLACES_FILE", tmp_path / "places.json")
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.places = {}
    client.post("/api/places", json={"place_id": "P1", "address": "addr", "alias": "בית ספר א"})

    session.reset()
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=600, places=(Place.SCHOOL,)),),
                    school_text="בית ספר א", home_address="address a"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True

    client.post("/api/solve")
    status = _wait_for_solve()

    assert status["status"] == "done"
    assert status["result"]["unscheduled_count"] == 0  # PLACE_UNRESOLVED would appear otherwise


class _FakeProviderNoTravel(_FakeProvider):
    """Zero travel time everywhere -- so two students who want the exact same single slot are
    in genuine, unavoidable conflict (SPEC §6.2's must-schedule tier test below), not just
    separated by an avoidable drive."""

    def matrix_rect(self, origins, destinations):
        durations = [[0.0 for _ in destinations] for _ in origins]
        return MatrixResult(durations_s=durations, distances_m=None,
                            snapped_m=[None] * len(origins), elapsed_s=0.0)


class _FakeProviderUnknownTravel(_FakeProvider):
    """Every pair comes back with no duration at all (SPEC §7/§9, added 2026-12-11, instructor
    report) -- the matrix call that genuinely can't resolve a drive time, not just a zero one."""

    def matrix_rect(self, origins, destinations):
        durations = [[None for _ in destinations] for _ in origins]
        return MatrixResult(durations_s=durations, distances_m=None,
                            snapped_m=[None] * len(origins), elapsed_s=0.0)


def test_review_reports_missing_travel_pairs(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderUnknownTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    client.post("/api/solve")
    _wait_for_solve()
    assert client.get("/api/review").json()["missing_travel_pairs"] > 0


def test_review_reports_extension_hints_key(monkeypatch):
    """Plumbing only (the hint logic itself is unit-tested in test_solver.py): a solve with
    nothing blocked by working hours reports an empty list, not a missing key. SPEC §9 (added
    2026-12-13): `extension_hints_status` must settle at "done" once the background thread
    finishes computing them (`solve_status` itself turns "done" before that, see
    `test_extension_hint_apply_widens_hours_and_resolves`'s own `solve_thread.join`)."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    client.post("/api/solve")
    _wait_for_solve()
    session.solve_thread.join(timeout=30)
    review = client.get("/api/review").json()
    assert review["extension_hints"] == []
    assert review["extension_hints_status"] == "done"


def test_manually_disabling_every_window_reclassifies_no_availability(monkeypatch):
    """SPEC §7/§8 (added 2026-12-13, instructor report): turning off every window a student
    submitted on the Requests screen is an intentional exclusion, not a scheduling failure --
    the solver itself only ever sees the already-filtered `_effective_parsed()`, so main.py
    overrides its own NO_AVAILABILITY after the fact, by student ID, using the raw (pre-
    disable) `session.parsed` plus `session.disabled_windows`."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    assert client.post(
        "/api/requests/S2/windows/0/toggle", json={"enabled": False},
    ).status_code == 200

    client.post("/api/solve")
    _wait_for_solve()
    review = client.get("/api/review").json()
    by_student = {item["student_id"]: item for item in review["unscheduled"]}
    assert by_student["S2"]["reason"] == "MANUALLY_REMOVED"
    assert "S2" not in {lesson["student_id"] for lesson in review["lessons"]}


def test_a_student_with_no_submitted_windows_keeps_no_availability(monkeypatch):
    """The other half of the same split: a student who never offered a window at all (nothing
    to turn off) must stay NO_AVAILABILITY, not be mistaken for a manual exclusion."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3, windows=(), home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True

    client.post("/api/solve")
    _wait_for_solve()
    review = client.get("/api/review").json()
    by_student = {item["student_id"]: item for item in review["unscheduled"]}
    assert by_student["S2"]["reason"] == "NO_AVAILABILITY"


def test_extension_hint_apply_widens_hours_and_resolves(monkeypatch):
    """End-to-end: S2 only offers a window entirely after the day's working hours end -- the
    real trial resolve behind extension_hints finds widening the day lets S2 in too, and
    applying that hint actually widens the session's own hours and re-solves with both in."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=540, places=(Place.HOME,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3,
                    windows=(Window(day=0, start=600, end=660, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(480, 540)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True

    client.post("/api/solve")
    _wait_for_solve()
    session.solve_thread.join(timeout=30)  # extension_hints runs after solve_status="done"
    hints = client.get("/api/review").json()["extension_hints"]
    assert len(hints) == 1
    assert hints[0]["newly_scheduled"] == ["S2"]

    client.post("/api/review/extension-hints/0/apply")
    _wait_for_solve()
    session.solve_thread.join(timeout=30)
    after = client.get("/api/review").json()
    assert {lesson["student_id"] for lesson in after["lessons"]} == {"S1", "S2"}
    assert session.default_working_hours[0].end >= 660


def test_extension_hint_apply_rejects_an_out_of_range_index():
    session.reset()
    assert client.post("/api/review/extension-hints/0/apply").status_code == 404


def test_fit_check_endpoint_through_the_full_solve_api(monkeypatch):
    """End-to-end: two students who both only ever want the exact same single slot, so the
    loser has no slot even alone (fit_check must say so), plus the two read-only error cases."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=540, places=(Place.HOME,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3,
                    windows=(Window(day=0, start=480, end=540, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True

    client.post("/api/solve")
    _wait_for_solve()
    winner = client.get("/api/review").json()["lessons"][0]["student_id"]
    loser_id = "S2" if winner == "S1" else "S1"

    body = client.get(f"/api/review/unscheduled/{loser_id}/fit-check").json()
    assert body["fits"] is False
    assert body["reason"]

    assert client.get(f"/api/review/unscheduled/{winner}/fit-check").json() == {
        "error": "STUDENT_NOT_UNSCHEDULED",
    }

    session.reset()
    assert client.get(f"/api/review/unscheduled/{loser_id}/fit-check").json() == {
        "error": "NO_SOLVE_RESULT",
    }


def test_must_schedule_wins_a_shared_slot_through_the_full_solve_api(monkeypatch):
    """End-to-end: two students who both want the exact same single 60-minute slot (so only one
    can ever be scheduled). Marking the loser "חובה לשבץ" through the Requests screen's own
    endpoint must flip the outcome, confirmed through the real upload -> requests -> solve ->
    review path, not just the solver's own unit test."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))

    def shared_slot_session():
        session.reset()
        session.places = {}
        session.parsed = ParseResult(
            students=[
                Student(id="S1", name="A", row=2,
                        windows=(Window(day=0, start=480, end=540, places=(Place.HOME,)),),
                        home_address="address a"),
                Student(id="S2", name="B", row=3,
                        windows=(Window(day=0, start=480, end=540, places=(Place.HOME,)),),
                        home_address="address b"),
            ],
            issues=[],
        )
        session.validation_acknowledged = True
        session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
        session.working_hours_confirmed = True
        session.driving_tests_confirmed = True

    shared_slot_session()
    client.post("/api/solve")
    baseline = _wait_for_solve()
    assert baseline["result"]["scheduled_count"] == 1
    baseline_winner = client.get("/api/review").json()["lessons"][0]["student_id"]
    loser_id = "S2" if baseline_winner == "S1" else "S1"

    shared_slot_session()  # same input, must_schedule is session-only -- set it fresh
    client.post(f"/api/requests/{loser_id}/must-schedule", json={"must_schedule": True})
    client.post("/api/solve")
    forced = _wait_for_solve()

    assert forced["result"]["scheduled_count"] == 1
    after = client.get("/api/review").json()
    assert after["lessons"][0]["student_id"] == loser_id
    # the other student (not forced) is the one left unscheduled now, not the forced one
    assert [u["student_id"] for u in after["unscheduled"]] == [baseline_winner]


# --- Review edits (SPEC §8) -------------------------------------------------------------------


def _solve_two_students(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    client.post("/api/solve")
    _wait_for_solve()


def test_lock_sets_the_flag_and_is_reflected_in_review(monkeypatch):
    _solve_two_students(monkeypatch)

    response = client.post("/api/review/lessons/0/lock", json={"locked": True})

    assert response.json()["lessons"][0]["locked"] is True
    assert client.get("/api/review").json()["lessons"][0]["locked"] is True


class _FakeProviderOverTransferMax(_FakeProvider):
    """A 15-minute transfer everywhere: over transfer_max_minutes (10) -- no pair can ever
    legally chain, for the regression test below."""

    def matrix_rect(self, origins, destinations):
        durations = [[15 * 60.0 for _ in destinations] for _ in origins]
        return MatrixResult(durations_s=durations, distances_m=None,
                             snapped_m=[None] * len(origins), elapsed_s=0.0)


class _FakeProviderWithWarningLeg(_FakeProvider):
    """A 9-minute transfer everywhere: over transfer_target_minutes (7, a warning) but still
    under transfer_max_minutes (10, legal) -- for the regression test below."""

    def matrix_rect(self, origins, destinations):
        durations = [[9 * 60.0 for _ in destinations] for _ in origins]
        return MatrixResult(durations_s=durations, distances_m=None,
                            snapped_m=[None] * len(origins), elapsed_s=0.0)


def test_an_edit_is_not_blocked_by_a_pre_existing_warning_elsewhere(monkeypatch):
    """A schedule that already has a legal H2_CHAIN_LEG_OVER_TARGET warning (soft -- the
    solver's own objective just prefers to minimise it, SPEC §6.2) must not block an unrelated
    edit: only an error should (found while testing the Review screen against real-shaped
    data, where this warning is common)."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderWithWarningLeg())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    client.post("/api/solve")
    _wait_for_solve()
    lessons = client.get("/api/review").json()["lessons"]
    assert any(lesson["chained"] for lesson in lessons)  # confirms the warning scenario applies

    response = client.post("/api/review/lessons/0/lock", json={"locked": True})

    assert response.status_code == 200
    assert response.json()["lessons"][0]["locked"] is True


def test_lock_unknown_index_is_404(monkeypatch):
    _solve_two_students(monkeypatch)
    response = client.post("/api/review/lessons/999/lock", json={"locked": True})
    assert response.status_code == 404


def test_lock_without_a_solve_result_is_400():
    session.reset()
    response = client.post("/api/review/lessons/0/lock", json={"locked": True})
    assert response.status_code == 400


def test_move_to_a_no_op_slot_succeeds(monkeypatch):
    _solve_two_students(monkeypatch)
    lesson = client.get("/api/review").json()["lessons"][0]

    response = client.post(
        "/api/review/lessons/0/move", json={"day": lesson["day"], "start": lesson["start"]},
    )

    assert response.status_code == 200
    assert response.json()["lessons"][0]["start"] == lesson["start"]


def _set_two_student_session_wide_window():
    """Like `_set_minimal_ready_session`, but with a 320-minute window (instead of 120) -- wide
    enough to place a 60-minute lesson away from the other and then move it back."""
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=800, places=(Place.HOME,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3,
                    windows=(Window(day=0, start=480, end=800, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True


def test_move_into_a_back_to_back_slot_is_chained_automatically(monkeypatch):
    """A move that lands one lesson exactly where another ends (gap 0) must be recognised as a
    legal chain (SPEC H2) rather than rejected as a too-short gap -- a real production bug
    (adding one more candidate-complete student made several legally-chainable back-to-back
    pairs land with `chained` still False, since nothing but an edit ever sets it). The second
    lesson is first moved away -- so it starts out definitely not chained, regardless of what
    the solver itself picked -- then into the back-to-back slot, to exercise the fix either way."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_two_student_session_wide_window()
    client.post("/api/solve")
    _wait_for_solve()

    lessons = client.get("/api/review").json()["lessons"]
    first, second = lessons[0], lessons[1]

    away = client.post(
        "/api/review/lessons/1/move", json={"day": first["day"], "start": first["end"] + 60},
    )
    assert away.status_code == 200
    moved_away = next(
        lesson for lesson in away.json()["lessons"]
        if lesson["student_id"] == second["student_id"]
    )
    assert moved_away["chained"] is False

    response = client.post(
        "/api/review/lessons/1/move", json={"day": first["day"], "start": first["end"]},
    )

    assert response.status_code == 200
    moved = next(
        lesson for lesson in response.json()["lessons"]
        if lesson["student_id"] == second["student_id"]
    )
    assert moved["start"] == first["end"]
    assert moved["chained"] is True


def test_move_into_a_back_to_back_slot_with_no_legal_chain_is_rejected(monkeypatch):
    """The other side of the same fix: a back-to-back move that is NOT a legal chain (leg over
    transfer_max_minutes) must still be rejected with a clear reason, not silently accepted."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderOverTransferMax())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_two_student_session_wide_window()
    client.post("/api/solve")
    _wait_for_solve()
    lessons = client.get("/api/review").json()["lessons"]
    first = lessons[0]

    response = client.post(
        "/api/review/lessons/1/move", json={"day": first["day"], "start": first["end"]},
    )

    assert response.status_code == 409  # overridable -- needs confirmation, not blocked outright
    codes = {issue["code"] for issue in response.json()["detail"]}
    assert "H2_GAP_TOO_SHORT" in codes
    assert client.get("/api/review").json()["lessons"] == lessons  # untouched


def test_move_outside_every_window_and_working_hour_is_rejected_and_leaves_the_schedule_unchanged(
    monkeypatch,
):
    _solve_two_students(monkeypatch)
    before = client.get("/api/review").json()["lessons"]

    response = client.post("/api/review/lessons/0/move", json={"day": 5, "start": 1000})

    assert response.status_code == 409  # overridable -- needs confirmation, not blocked outright
    assert response.json()["detail"]  # at least one Issue explaining why
    assert client.get("/api/review").json()["lessons"] == before  # untouched


def test_move_into_a_disabled_window_is_rejected_even_though_a_raw_window_would_cover_it(
    monkeypatch,
):
    """Real gap found investigating a reported lesson that ended after its student's window
    (SPEC §2's per-window toggle): `_validate_edit` checked the edit against the raw, unfiltered
    roster, so a disabled window -- meant to produce no candidates, same as never offered -- was
    still available to validate() for an edit's H1 check. A student with a narrow enabled window
    and a wider *disabled* one: a move that only fits the wider (disabled) window must still be
    rejected."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(
                        Window(day=0, start=420, end=525, places=(Place.HOME,)),  # 07:00-08:45
                        Window(day=0, start=420, end=600, places=(Place.HOME,)),  # 07:00-10:00
                    ),
                    home_address="address a"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    client.post("/api/solve")
    _wait_for_solve()
    assert len(client.get("/api/review").json()["lessons"]) == 1

    # Disable the wider window -- only the narrow 07:00-08:45 one stays usable.
    response = client.post("/api/requests/S1/windows/1/toggle", json={"enabled": False})
    assert response.status_code == 200

    # A STANDARD (60 min) lesson starting at 08:00 ends at 09:00 -- fits the wide window (which
    # is now disabled) but not the narrow one (ends 08:45).
    response = client.post("/api/review/lessons/0/move", json={"day": 0, "start": 480})

    assert response.status_code == 409  # overridable -- needs confirmation, not blocked outright
    assert any(issue["code"] == "H1_WINDOW" for issue in response.json()["detail"])


def test_moving_a_lesson_past_the_h7_daily_session_cap_is_blocked():
    """SPEC §6.1 H7 (added 2026-11-25, overridable per the 2026-12-13 manual-edit-overrides
    change): a manual edit that would push a day over the 8-session cap needs the instructor's
    confirmation, with a plain Hebrew-labelled code explaining why, and is not applied
    unconfirmed."""
    session.reset()
    session.places = {}
    students = [
        Student(
            id=f"S{i}", name=f"n{i}", row=2,
            windows=(Window(day=0, start=0, end=24 * 60, places=(Place.HOME,)),
                     Window(day=1, start=0, end=24 * 60, places=(Place.HOME,))),
            home_address=f"address {i}",
        )
        for i in range(9)
    ]
    session.parsed = ParseResult(students=students, issues=[])
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True

    day0_lessons = tuple(
        Lesson(
            student_id=f"S{i}", day=0, start=i * 100, end=i * 100 + 60,
            lesson_type=LessonType.STANDARD,
            pickup=Location(Place.HOME, key=f"home:S{i}"),
            drop=Location(Place.HOME, key=f"home:S{i}"),
        )
        for i in range(8)
    )
    day1_lesson = Lesson(
        student_id="S8", day=1, start=0, end=60, lesson_type=LessonType.STANDARD,
        pickup=Location(Place.HOME, key="home:S8"), drop=Location(Place.HOME, key="home:S8"),
    )
    session.solve_result = SolveResult(
        schedule=Schedule((*day0_lessons, day1_lesson)),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.1,
    )

    # Move S8's lesson onto day 0 too -- 9 sessions that day, over the 8-session hard cap.
    response = client.post("/api/review/lessons/8/move", json={"day": 0, "start": 900})

    assert response.status_code == 409  # overridable -- needs confirmation, not blocked outright
    assert any(issue["code"] == "H7_TOO_MANY_SESSIONS" for issue in response.json()["detail"])
    # Not confirmed -- the schedule is unchanged, not partially applied.
    assert len(client.get("/api/review").json()["lessons"]) == 9


def test_an_edit_that_would_exceed_a_students_h8_cap_is_blocked():
    """SPEC §6.1 H8 (added 2026-11-26): a manual edit is rejected with a plain Hebrew-labelled
    code if it would leave a student over their own max_sessions_per_week (default 1)."""
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(
                id="S1", name="n1", row=2,
                windows=(Window(day=0, start=0, end=24 * 60, places=(Place.HOME,)),
                         Window(day=1, start=0, end=24 * 60, places=(Place.HOME,))),
                home_address="address 1",
            ),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    session.solve_result = SolveResult(
        schedule=Schedule((
            Lesson(
                student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
                pickup=Location(Place.HOME, key="home:S1"),
                drop=Location(Place.HOME, key="home:S1"),
            ),
            Lesson(
                student_id="S1", day=1, start=480, end=540, lesson_type=LessonType.STANDARD,
                pickup=Location(Place.HOME, key="home:S1"),
                drop=Location(Place.HOME, key="home:S1"),
            ),
        )),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.1,
    )

    # Any edit re-validates the whole schedule -- S1 already has 2 lessons, over the default
    # cap of 1, so even an unrelated lock is rejected.
    response = client.post("/api/review/lessons/0/lock", json={"locked": True})

    assert response.status_code == 422
    assert any(
        issue["code"] == "H8_TOO_MANY_SESSIONS_FOR_STUDENT" for issue in response.json()["detail"]
    )


def test_delete_removes_the_lesson_and_does_not_add_it_to_unscheduled(monkeypatch):
    _solve_two_students(monkeypatch)
    before = client.get("/api/review").json()

    response = client.delete("/api/review/lessons/0")

    assert len(response.json()["lessons"]) == len(before["lessons"]) - 1
    assert response.json()["unscheduled"] == []  # an edit, not a solver outcome


def test_delete_unknown_index_is_404(monkeypatch):
    _solve_two_students(monkeypatch)
    assert client.delete("/api/review/lessons/999").status_code == 404


def test_resolve_without_an_upload_reports_no_upload():
    session.reset()
    assert client.post("/api/review/resolve").json() == {"error": "NO_UPLOAD"}


def _set_single_long_break_session():
    """Two students, one 60-minute gap -- B is the only lesson removing which closes it
    entirely (SPEC §8's break-suggestion feature, added 2026-11-30)."""
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(
                id="A", name="שם א", row=2,
                windows=(Window(day=0, start=0, end=24 * 60, places=(Place.HOME,)),),
                home_address="address A",
            ),
            Student(
                id="B", name="שם ב", row=3,
                windows=(Window(day=0, start=0, end=24 * 60, places=(Place.HOME,)),),
                home_address="address B",
            ),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    loc_a = Location(Place.HOME, key="home:A")
    loc_b = Location(Place.HOME, key="home:B")
    session.solve_result = SolveResult(
        schedule=Schedule((
            Lesson(
                student_id="A", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
                pickup=loc_a, drop=loc_a,
            ),
            Lesson(
                student_id="B", day=0, start=600, end=660, lesson_type=LessonType.STANDARD,
                pickup=loc_b, drop=loc_b,
            ),
        )),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.1,
    )
    # The break-suggestion reflow (SPEC §8, reworked 2026-12-01) needs stage 1's own state --
    # built here exactly as `solve()` itself would have left it for this trivial two-lesson day.
    # Pinned to a single-point window (not the student's real full-day one) so stage 2's
    # reflow has no freedom to place the surviving lesson anywhere but its original slot --
    # otherwise, with nothing left to time against once the other lesson is removed, CP-SAT
    # could legally pick any point in a wider window, making this test's exact-time assertions
    # flaky.
    cand_a = Candidate(
        student_id="A", lesson_type=LessonType.STANDARD, day=0, pickup=loc_a, drop=loc_a,
        duration=60, earliest_start=480, latest_start=480,
    )
    cand_b = Candidate(
        student_id="B", lesson_type=LessonType.STANDARD, day=0, pickup=loc_b, drop=loc_b,
        duration=60, earliest_start=600, latest_start=600,
    )
    session.stage2_reflow_state = Stage2ReflowState(
        winning=[(0, cand_a, 480), (1, cand_b, 600)],
        chain_resolved={},
        stage1_nodes=[
            _Node(candidate=cand_a, scheduled=None, start=None),
            _Node(candidate=cand_b, scheduled=None, start=None),
        ],
        settings=Settings(working_hours={0: DayHours(0, 24 * 60)}),
        travel_minutes=None,
        location_for=lambda student, _place: loc_a if student.id == "A" else loc_b,
        students_by_id={s.id: s for s in session.parsed.students},
        fairness_boost_by_student=None,
    )


def test_review_lists_the_break_suggestion():
    _set_single_long_break_session()
    body = client.get("/api/review").json()
    assert body["break_suggestions"] == [{
        "day": 0, "lesson_index": 1, "student_id": "B", "student_name": "שם ב",
        "lesson_start": 600, "idle_saved_minutes": 60, "closes_long_break": True,
        "old_first_start": 480, "new_first_start": 480,
        "old_last_end": 660, "new_last_end": 540,
    }]
    assert body["break_suggestion_undo_available"] is False


def test_accepting_a_break_suggestion_unschedules_the_student_and_allows_undo():
    _set_single_long_break_session()

    accepted = client.post("/api/review/break-suggestions/0/accept").json()
    assert len(accepted["lessons"]) == 1
    assert accepted["lessons"][0]["student_id"] == "A"
    assert accepted["unscheduled"] == [{
        "student_id": "B", "reason": "REMOVED_TO_COMPACT_DAY", "detail": "", "must_schedule": False,
    }]
    assert accepted["break_suggestion_undo_available"] is True

    undone = client.post("/api/review/break-suggestions/undo").json()
    assert len(undone["lessons"]) == 2
    assert undone["unscheduled"] == []
    assert undone["break_suggestion_undo_available"] is False


def test_accepting_a_break_suggestion_for_a_day_with_none_is_404():
    _set_single_long_break_session()  # the only suggestion is for day 0, not day 1
    assert client.post("/api/review/break-suggestions/1/accept").status_code == 404


def test_undo_without_a_pending_break_suggestion_is_400():
    _set_single_long_break_session()
    assert client.post("/api/review/break-suggestions/undo").status_code == 400


def _student(student_id, name):
    return Student(
        id=student_id, name=name, row=2,
        windows=(Window(day=0, start=0, end=24 * 60, places=(Place.HOME,)),),
        home_address=f"address {student_id}",
    )


def _standard(student_id, start, end):
    loc = Location(Place.HOME, key=f"home:{student_id}")
    return Lesson(
        student_id=student_id, day=0, start=start, end=end, lesson_type=LessonType.STANDARD,
        pickup=loc, drop=loc,
    )


def test_break_suggestion_prefers_removing_the_first_lesson_when_only_that_helps():
    """SPEC §8 (reworked 2026-12-01, instructor report): C(07:45-08:45), a 135-minute gap, then
    D(11:00-12:00) and E(12:10-13:10) close together. Removing D alone still leaves a 205-minute
    gap (C to E) -- worse, not better -- so only removing C (the day's first lesson) helps; the
    day is then reported as starting later, exactly the instructor's own reported example."""
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[_student("C", "שם C"), _student("D", "שם D"), _student("E", "שם E")],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    session.solve_result = SolveResult(
        schedule=Schedule((
            _standard("C", 465, 525), _standard("D", 660, 720), _standard("E", 730, 790),
        )),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.1,
    )
    pinned = {
        "C": (465, 465), "D": (660, 660), "E": (730, 730),
    }
    candidates = {
        sid: Candidate(
            student_id=sid, lesson_type=LessonType.STANDARD, day=0,
            pickup=Location(Place.HOME, key=f"home:{sid}"),
            drop=Location(Place.HOME, key=f"home:{sid}"),
            duration=60, earliest_start=lo, latest_start=hi,
        )
        for sid, (lo, hi) in pinned.items()
    }
    session.stage2_reflow_state = Stage2ReflowState(
        winning=[(0, candidates["C"], 465), (1, candidates["D"], 660), (2, candidates["E"], 730)],
        chain_resolved={},
        stage1_nodes=[
            _Node(candidate=candidates[sid], scheduled=None, start=None) for sid in ("C", "D", "E")
        ],
        settings=Settings(working_hours={0: DayHours(0, 24 * 60)}),
        travel_minutes=lambda _origin, _destination: 0,
        location_for=lambda student, _place: Location(Place.HOME, key=f"home:{student.id}"),
        students_by_id={s.id: s for s in session.parsed.students},
        fairness_boost_by_student=None,
    )

    body = client.get("/api/review").json()
    assert body["break_suggestions"] == [{
        "day": 0, "lesson_index": 0, "student_id": "C", "student_name": "שם C",
        "lesson_start": 465, "idle_saved_minutes": 135, "closes_long_break": True,
        "old_first_start": 465, "new_first_start": 660,
        "old_last_end": 790, "new_last_end": 790,
    }]


def test_week_metrics_counts_a_driving_test_block_as_occupied_time():
    """SPEC §6.5/§8 (fixed 2026-12-01, instructor report): a driving-test block is stripped
    from the final schedule, so a 140-minute gap either side of it used to show up as one long
    idle block instead of the two short, legal gaps either side of the test itself."""
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[_student("A", "שם A"), _student("T", "שם T"), _student("B", "שם B")],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    mall = Location(Place.MALL, key="shared:mall")
    session.driving_tests = [DrivingTest(day=0, test_start=620, student_ids=("T",))]
    session.week_routing = WeekRouting(
        location_for=lambda student, place: (
            mall if place == Place.MALL else Location(place, key=f"home:{student.id}")
        ),
        travel_minutes=lambda _origin, _destination: 0,
    )
    session.solve_result = SolveResult(
        schedule=Schedule((_standard("A", 480, 540), _standard("B", 680, 740))),
        status="FEASIBLE", objective_gap=0.0, unscheduled=(), tiers_completed=1,
        deterministic_time_used=0.1,
    )

    body = client.get("/api/review").json()
    day0 = next(d for d in body["week_metrics"]["days"] if d["day"] == 0)
    # Test block occupies 09:30-11:05 (570-665): A->test = 30 min, test->B = 15 min, both
    # legal -- not the 140-minute gap a test-blind calculation would have reported.
    assert day0["idle_minutes"] == 30 + 15
    # A + B (60 each) plus T's own 40-minute pre-test lesson (SPEC §6.5, fixed 2026-12-04) --
    # the wait/test/drive-back portion of the block stays neither teaching nor idle.
    assert day0["teaching_minutes"] == 120 + 40


def test_resolve_without_a_solve_result_reports_no_result(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    assert client.post("/api/review/resolve").json() == {"error": "NO_SOLVE_RESULT"}


def test_resolve_keeps_a_locked_lesson_exactly(monkeypatch):
    _solve_two_students(monkeypatch)
    locked = client.post("/api/review/lessons/0/lock", json={"locked": True}).json()["lessons"][0]

    client.post("/api/review/resolve")
    status = _wait_for_solve()

    assert status["status"] == "done"
    after = client.get("/api/review").json()["lessons"]
    match = next(lesson for lesson in after if lesson["student_id"] == locked["student_id"])
    assert (match["day"], match["start"], match["locked"]) == (
        locked["day"], locked["start"], True,
    )


def test_resolve_after_narrowing_hours_past_a_locked_lesson_auto_unlocks_it(monkeypatch):
    """End-to-end instructor report (2026-11-18, revised 2026-11-19): lock a lesson, then narrow
    its day's working hours (and add a blocked range covering it too) so the locked lesson no
    longer fits, then trigger a partial re-solve exactly as the Working Hours screen -> re-solve
    flow does. The locked lesson's own hard-coded domain ignores the new hours (H4 holding it
    exactly, with no H6 re-check) -- auto-unlocked before the re-solve instead of either
    reproducing the violation or refusing the whole result (2026-11-18's first fix): the resolve
    must still succeed, the auto-unlocked student must be named, and the final schedule must
    respect the new hours for everyone, including that student if they're still scheduled at
    all."""
    _solve_two_students(monkeypatch)
    locked = client.post("/api/review/lessons/0/lock", json={"locked": True}).json()["lessons"][0]

    hours_response = client.post(
        "/api/working-hours/days/0", json={"earliest_start": 0, "latest_end": 400},
    )
    assert hours_response.status_code == 200
    blocks_response = client.post(
        "/api/working-hours/blocks", json={"blocks": {"0": [{"start": 0, "end": 400}]}},
    )
    assert blocks_response.status_code == 200
    assert client.post("/api/working-hours/confirm").status_code == 200

    client.post("/api/review/resolve")
    status = _wait_for_solve()

    assert status["status"] == "done"
    after = client.get("/api/review").json()
    assert after["auto_unlocked_students"] == [locked["student_id"]]
    for lesson in after["lessons"]:
        assert 0 <= lesson["start"] and lesson["end"] <= 400
    # the auto-unlocked student is no longer forced to keep their old (now-illegal) lock
    unlocked_now = next(
        (lesson for lesson in after["lessons"] if lesson["student_id"] == locked["student_id"]),
        None,
    )
    assert unlocked_now is None or unlocked_now["locked"] is False


def test_resolve_reuses_week_routing_with_no_further_geocode_calls(monkeypatch):
    provider = _FakeProvider()
    calls = []
    real_geocode = provider.geocode
    provider.geocode = lambda text: (calls.append(text), real_geocode(text))[1]
    monkeypatch.setattr(main_module, "make_provider", lambda: provider)
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    client.post("/api/solve")
    _wait_for_solve()
    calls_after_first_solve = len(calls)

    client.post("/api/review/resolve")
    _wait_for_solve()

    assert len(calls) == calls_after_first_solve  # nothing new geocoded on the re-solve


# --- Add from unscheduled (SPEC §8) ----------------------------------------------------------


def _solve_one_student_two_windows(monkeypatch):
    """S1 offers day 0 and day 1 -- SPEC §6.3: the solver gives up to one lesson per distinct
    available day, up to max_sessions_per_week (H8, here raised to 2 so solve() uses both)."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.max_sessions_per_week = {"S1": 2}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(
                        Window(day=0, start=480, end=600, places=(Place.HOME,)),
                        Window(day=1, start=480, end=600, places=(Place.HOME,)),
                    ),
                    home_address="address a"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    client.post("/api/solve")
    _wait_for_solve()


def test_add_lesson_rejected_when_it_would_double_book_a_day(monkeypatch):
    _solve_one_student_two_windows(monkeypatch)  # S1 already has a lesson on both day 0 and 1

    response = client.post(
        "/api/review/add",
        json={"student_id": "S1", "lesson_type": "STANDARD", "day": 0, "start": 480,
             "pickup": "HOME"},
    )

    assert response.status_code == 422
    assert len(client.get("/api/review").json()["lessons"]) == 2  # unchanged


def test_add_lesson_succeeds_for_a_day_freed_up_by_a_delete(monkeypatch):
    _solve_one_student_two_windows(monkeypatch)
    lessons = client.get("/api/review").json()["lessons"]
    day1_index = next(i for i, lesson in enumerate(lessons) if lesson["day"] == 1)
    client.delete(f"/api/review/lessons/{day1_index}")  # frees day 1 back up

    response = client.post(
        "/api/review/add",
        json={"student_id": "S1", "lesson_type": "STANDARD", "day": 1, "start": 480,
             "pickup": "HOME"},
    )

    assert response.status_code == 200
    assert len(response.json()["lessons"]) == 2
    added = next(lesson for lesson in response.json()["lessons"] if lesson["day"] == 1)
    assert (added["start"], added["pickup"], added["drop"]) == (480, "HOME", "HOME")


def test_add_lesson_is_locked_automatically(monkeypatch):
    # SPEC §6.2 (2026-11-16): a lesson the instructor adds back by hand is always kept
    # regardless of cost -- enforced the same way as any other H4 lock, by being locked
    # automatically on creation.
    _solve_one_student_two_windows(monkeypatch)
    lessons = client.get("/api/review").json()["lessons"]
    day1_index = next(i for i, lesson in enumerate(lessons) if lesson["day"] == 1)
    client.delete(f"/api/review/lessons/{day1_index}")

    response = client.post(
        "/api/review/add",
        json={"student_id": "S1", "lesson_type": "STANDARD", "day": 1, "start": 480,
             "pickup": "HOME"},
    )

    added = next(lesson for lesson in response.json()["lessons"] if lesson["day"] == 1)
    assert added["locked"] is True


def test_add_lesson_for_unknown_student_is_404(monkeypatch):
    _solve_one_student_two_windows(monkeypatch)
    response = client.post(
        "/api/review/add",
        json={"student_id": "NOPE", "lesson_type": "STANDARD", "day": 1, "start": 480,
             "pickup": "HOME"},
    )
    assert response.status_code == 404


def test_add_lesson_with_an_unresolved_location_is_422(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address=None),  # never geocoded -- location_for returns None
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    client.post("/api/solve")
    _wait_for_solve()

    response = client.post(
        "/api/review/add",
        json={"student_id": "S1", "lesson_type": "STANDARD", "day": 0, "start": 480,
             "pickup": "HOME"},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "LOCATION_UNRESOLVED"


def test_add_lesson_without_a_solve_result_is_400():
    session.reset()
    response = client.post(
        "/api/review/add",
        json={"student_id": "S1", "lesson_type": "STANDARD", "day": 0, "start": 480,
             "pickup": "HOME"},
    )
    assert response.status_code == 400


# --- Manual-edit overrides (SPEC §6.1/§8, added 2026-12-13) -----------------------------------


def test_overlap_is_rejected_outright_with_a_readable_reason_even_when_confirmed(monkeypatch):
    # H2_OVERLAP can never be overridden (the one car can't be in two places) -- 422 both with
    # and without confirm_override, and the issue's own code is the readable H2_OVERLAP, not a
    # bare "Unprocessable Entity".
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    client.post("/api/solve")
    _wait_for_solve()
    lessons = client.get("/api/review").json()["lessons"]
    assert len(lessons) == 2
    first, second = lessons
    second_index = 1

    for confirm_override in (False, True):
        response = client.post(
            f"/api/review/lessons/{second_index}/move",
            json={
                "day": first["day"], "start": first["start"],
                "confirm_override": confirm_override,
            },
        )
        assert response.status_code == 422
        codes = {issue["code"] for issue in response.json()["detail"]}
        assert "H2_OVERLAP" in codes

    # never applied -- still the original, non-overlapping schedule
    unchanged = client.get("/api/review").json()["lessons"]
    assert {(entry["day"], entry["start"]) for entry in unchanged} == {
        (first["day"], first["start"]), (second["day"], second["start"]),
    }


def _solve_one_student_wide_window(monkeypatch, window_end=700, working_hours_end=600):
    """One student, window wider than the day's working hours -- room to move a lesson outside
    working hours while still fitting the window (isolates H6 from H1), SPEC §6.1/§8."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=window_end, places=(Place.HOME,)),),
                    home_address="address a"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(480, working_hours_end)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    client.post("/api/solve")
    _wait_for_solve()


def test_move_outside_working_hours_needs_confirmation_then_applies_with_an_override(monkeypatch):
    _solve_one_student_wide_window(monkeypatch, window_end=700, working_hours_end=600)
    lessons = client.get("/api/review").json()["lessons"]
    assert len(lessons) == 1
    index = 0

    # 620-680 fits the student's own window (480-700) but not working hours (480-600).
    rejected = client.post(
        f"/api/review/lessons/{index}/move", json={"day": 0, "start": 620},
    )
    assert rejected.status_code == 409
    codes = {issue["code"] for issue in rejected.json()["detail"]}
    assert codes == {"H6_OUTSIDE_HOURS"}
    assert client.get("/api/review").json()["lessons"][0]["start"] == 480  # not applied yet

    confirmed = client.post(
        f"/api/review/lessons/{index}/move",
        json={"day": 0, "start": 620, "confirm_override": True},
    )
    assert confirmed.status_code == 200
    lesson = confirmed.json()["lessons"][0]
    assert (lesson["day"], lesson["start"]) == (0, 620)
    assert lesson["locked"] is True
    assert lesson["override_codes"] == ["H6_OUTSIDE_HOURS"]


def test_move_outside_the_students_window_needs_confirmation_then_applies_with_an_override(
    monkeypatch,
):
    # Window 480-540 (exactly one STANDARD lesson) but working hours wide open all day --
    # isolates H1_WINDOW from H6.
    _solve_one_student_wide_window(monkeypatch, window_end=540, working_hours_end=1440)
    lessons = client.get("/api/review").json()["lessons"]
    index = 0
    assert (lessons[0]["day"], lessons[0]["start"]) == (0, 480)

    rejected = client.post(f"/api/review/lessons/{index}/move", json={"day": 0, "start": 600})
    assert rejected.status_code == 409
    codes = {issue["code"] for issue in rejected.json()["detail"]}
    assert codes == {"H1_WINDOW"}

    confirmed = client.post(
        f"/api/review/lessons/{index}/move",
        json={"day": 0, "start": 600, "confirm_override": True},
    )
    assert confirmed.status_code == 200
    lesson = confirmed.json()["lessons"][0]
    assert (lesson["day"], lesson["start"]) == (0, 600)
    assert lesson["override_codes"] == ["H1_WINDOW"]


def test_move_into_too_short_a_travel_gap_needs_confirmation_then_applies_with_an_override(
    monkeypatch,
):
    # A 15-minute transfer everywhere (over transfer_max_minutes, 10) means two back-to-back
    # lessons can never legally chain -- moving one to start exactly when the other ends leaves
    # an unchained, zero-minute gap, far short of the real 15-minute drive (H2_GAP_TOO_SHORT).
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderOverTransferMax())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=0, end=1440, places=(Place.HOME,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3,
                    windows=(Window(day=0, start=0, end=1440, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 1440)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    client.post("/api/solve")
    _wait_for_solve()

    lessons = client.get("/api/review").json()["lessons"]
    assert len(lessons) == 2
    first, second = sorted(lessons, key=lambda lesson: lesson["start"])
    second_index = next(
        i for i, lesson in enumerate(client.get("/api/review").json()["lessons"])
        if lesson["student_id"] == second["student_id"]
    )

    rejected = client.post(
        f"/api/review/lessons/{second_index}/move",
        json={"day": 0, "start": first["end"]},  # back-to-back with `first`, gap 0
    )
    assert rejected.status_code == 409
    codes = {issue["code"] for issue in rejected.json()["detail"]}
    assert "H2_GAP_TOO_SHORT" in codes

    confirmed = client.post(
        f"/api/review/lessons/{second_index}/move",
        json={"day": 0, "start": first["end"], "confirm_override": True},
    )
    assert confirmed.status_code == 200
    moved = next(
        lesson for lesson in confirmed.json()["lessons"]
        if lesson["student_id"] == second["student_id"]
    )
    assert moved["start"] == first["end"]
    assert moved["chained"] is False  # still unchained -- the leg is just confirmed, not free
    assert "H2_GAP_TOO_SHORT" in moved["override_codes"]


def test_a_confirmed_override_survives_a_resolve_and_the_final_validate_gate(monkeypatch):
    _solve_one_student_wide_window(monkeypatch, window_end=700, working_hours_end=600)
    index = 0
    confirmed = client.post(
        f"/api/review/lessons/{index}/move",
        json={"day": 0, "start": 620, "confirm_override": True},
    )
    assert confirmed.status_code == 200

    # A partial re-solve (SPEC §8) holds locked lessons exactly (H4) -- the override must not be
    # the kind of H6 violation `_split_locked_lessons_by_hours` auto-unlocks, since the
    # instructor already confirmed it, not narrowed the hours out from under it.
    resolve_response = client.post("/api/review/resolve")
    assert resolve_response.status_code == 200
    status = _wait_for_solve()
    assert status["status"] == "done"  # the final validate() gate didn't block it either

    lesson = client.get("/api/review").json()["lessons"][0]
    assert (lesson["day"], lesson["start"]) == (0, 620)
    assert lesson["override_codes"] == ["H6_OUTSIDE_HOURS"]
    assert lesson["locked"] is True


# --- Change type (SPEC §8) --------------------------------------------------------------------


def _solve_one_student_with_mall_known(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {
        normalize(MALL_DISPLAY_NAME): PlaceEntry(
            place_id="MALL1", address="", aliases=(MALL_DISPLAY_NAME,),
        ),
    }
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address a"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    client.post("/api/solve")
    _wait_for_solve()


def test_change_type_recomputes_duration_and_drop_place(monkeypatch):
    _solve_one_student_with_mall_known(monkeypatch)
    before = client.get("/api/review").json()["lessons"][0]
    # SPEC §6.3 (redefined 2026-11-26): no automatic upgrade any more -- this student's default
    # stage (STANDARD_ONLY, unconfirmed) is solved as STANDARD. The manual per-lesson type-change
    # edit (a Review-screen override, independent of the student's own stage) is exercised going
    # the other way, to DOUBLE, with the mall now known.
    assert (before["lesson_type"], before["drop"]) == ("STANDARD", "HOME")

    response = client.post(
        "/api/review/lessons/0/type",
        json={"lesson_type": "DOUBLE", "confirm_override": True},
    )

    assert response.status_code == 200
    after = response.json()["lessons"][0]
    assert after["lesson_type"] == "DOUBLE"
    assert after["drop"] == "MALL"  # A1/A2: DOUBLE picked up at home drops at the mall
    assert after["end"] - after["start"] == 80  # double_minutes, not standard_minutes


def test_change_type_to_double_without_the_mall_known_is_422(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()  # no mall in session.places here
    client.post("/api/solve")
    _wait_for_solve()

    response = client.post("/api/review/lessons/0/type", json={"lesson_type": "DOUBLE"})

    assert response.status_code == 422
    assert response.json()["detail"] == "LOCATION_UNRESOLVED"


def test_change_type_unknown_index_is_404(monkeypatch):
    _solve_one_student_with_mall_known(monkeypatch)
    response = client.post("/api/review/lessons/999/type", json={"lesson_type": "DOUBLE"})
    assert response.status_code == 404


def test_change_type_without_a_solve_result_is_400():
    session.reset()
    response = client.post("/api/review/lessons/0/type", json={"lesson_type": "DOUBLE"})
    assert response.status_code == 400


# --- Swap student (SPEC §8) -------------------------------------------------------------------


def test_swap_exchanges_students_and_rebuilds_locations(monkeypatch):
    _solve_two_students(monkeypatch)
    before = client.get("/api/review").json()["lessons"]
    assert len(before) == 2

    response = client.post("/api/review/lessons/0/swap", json={"other_index": 1})

    assert response.status_code == 200
    after = response.json()["lessons"]
    assert after[0]["student_id"] == before[1]["student_id"]
    assert after[1]["student_id"] == before[0]["student_id"]
    # each slot's own day/start/end/type is kept -- only who fills it changed
    assert (after[0]["day"], after[0]["start"], after[0]["end"]) == (
        before[0]["day"], before[0]["start"], before[0]["end"],
    )
    assert (after[1]["day"], after[1]["start"], after[1]["end"]) == (
        before[1]["day"], before[1]["start"], before[1]["end"],
    )


def _solve_school_student_and_home_student(monkeypatch):
    """A (school pickup, day 0) and B (home pickup, day 1) -- A has no overlap with B's own
    day/time and vice versa, but each one's *other* day is also declared as a usable home
    window, so a swap between them has somewhere legal to land after the fallback below."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {
        normalize("בית ספר לדוגמה"): PlaceEntry(
            place_id="SCHOOL1", address="", aliases=("בית ספר לדוגמה",),
        ),
    }
    session.parsed = ParseResult(
        students=[
            Student(id="A", name="א", row=2,
                    windows=(
                        Window(day=0, start=480, end=540, places=(Place.SCHOOL,)),
                        Window(day=1, start=480, end=540, places=(Place.HOME,)),
                    ),
                    home_address="address a", school_text="בית ספר לדוגמה"),
            Student(id="B", name="ב", row=3,
                    windows=(
                        Window(day=0, start=480, end=540, places=(Place.HOME,)),
                        Window(day=1, start=480, end=540, places=(Place.HOME,)),
                    ),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {
        0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60),
    }
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    client.post("/api/solve")
    _wait_for_solve()


def test_swap_falls_back_to_another_pickup_place_when_the_original_one_is_unresolved(monkeypatch):
    """Real production bug (2026-11-10): a swap between two already-scheduled students, each
    with a perfectly good home location, was rejected as LOCATION_UNRESOLVED just because the
    slot being exchanged happened to be a school pickup and the incoming student had never
    geocoded a school. The fix tries other A1/A2-legal pickup places for the new student before
    giving up, so this swap -- both students have a home window on the other's day -- now
    actually succeeds instead of failing on a location that was never really needed."""
    _solve_school_student_and_home_student(monkeypatch)
    lessons = client.get("/api/review").json()["lessons"]
    assert len(lessons) == 2
    school_index = next(i for i, lesson in enumerate(lessons) if lesson["pickup"] == "SCHOOL")
    home_index = next(i for i, lesson in enumerate(lessons) if lesson["pickup"] == "HOME")

    response = client.post(
        f"/api/review/lessons/{school_index}/swap", json={"other_index": home_index},
    )

    assert response.status_code == 200
    after = response.json()["lessons"]
    # the school-pickup slot's day/time/type are kept, but the new occupant (B) gets HOME
    # instead of the unresolved SCHOOL, since B never offered a school window at all
    swapped_into_schools_slot = next(
        lesson for lesson in after if lesson["day"] == lessons[school_index]["day"]
        and lesson["start"] == lessons[school_index]["start"]
    )
    assert swapped_into_schools_slot["student_id"] == lessons[home_index]["student_id"]
    assert swapped_into_schools_slot["pickup"] == "HOME"


def test_swap_with_itself_is_422(monkeypatch):
    _solve_two_students(monkeypatch)
    response = client.post("/api/review/lessons/0/swap", json={"other_index": 0})
    assert response.status_code == 422


def test_swap_unknown_index_is_404(monkeypatch):
    _solve_two_students(monkeypatch)
    response = client.post("/api/review/lessons/0/swap", json={"other_index": 999})
    assert response.status_code == 404


def test_swap_without_a_solve_result_is_400():
    session.reset()
    response = client.post("/api/review/lessons/0/swap", json={"other_index": 1})
    assert response.status_code == 400


# --- Eager geocoding on upload + status endpoint (SPEC §8, H5) -----------------------------


def test_upload_resolves_locations_eagerly(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))

    response = _upload_fixture()

    assert response.status_code == 200
    assert session.geocoding_error is None
    assert session.week_routing is not None
    assert len(session.home_resolutions) > 0  # not every fixture student has a HOME window


def test_upload_without_geocoding_still_succeeds_if_the_provider_cannot_be_created(monkeypatch):
    def explode():
        raise GeoError("NO_KEY")

    monkeypatch.setattr(main_module, "make_provider", explode)

    response = _upload_fixture()

    assert response.status_code == 200  # the upload/parse itself still works
    assert session.geocoding_error == "NO_KEY"
    assert session.week_routing is None
    assert session.home_resolutions == {}


def test_validation_locations_without_an_upload_reports_no_upload():
    session.reset()
    assert client.get("/api/validation/locations").json() == {"error": "NO_UPLOAD"}


def test_validation_locations_after_upload_shows_per_student_status(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _upload_fixture()

    body = client.get("/api/validation/locations").json()

    assert body["geocoding_error"] is None
    assert len(body["students"]) == 25
    first = body["students"][0]
    assert set(first) == {"student_id", "home", "places"}
    assert first["home"]["status"] == "verified"
    assert len(first["home"]["candidates"]) == 1  # _FakeProvider.geocode() returns one result


def test_validation_locations_shows_home_for_a_student_with_only_school_or_mall_windows(
    monkeypatch,
):
    """Home is also a drop-off (A1/A2), not only a pickup -- a student whose windows reference
    only school/mall still needs their home resolved and shown, or a bad home address for such a
    student would never surface in the repair UI at all."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _upload_fixture()

    body = client.get("/api/validation/locations").json()

    by_id = {s.id: s for s in session.parsed.students}
    for entry in body["students"]:
        student = by_id[entry["student_id"]]
        referenced = {p for w in student.windows for p in w.places}
        if referenced and Place.HOME not in referenced:
            assert entry["home"] is not None, (
                f"student {entry['student_id']} has only school/mall windows "
                "but no home status -- home is also a drop-off place"
            )


def test_validation_locations_reports_geocoding_error_from_a_bad_provider(monkeypatch):
    def explode():
        raise GeoError("NO_KEY")

    monkeypatch.setattr(main_module, "make_provider", explode)
    _upload_fixture()

    body = client.get("/api/validation/locations").json()

    assert body["geocoding_error"] == "NO_KEY"


def test_an_auth_failure_on_the_first_geocode_call_is_one_banner_not_34_flagged_students(
    monkeypatch,
):
    """Instructor report, 2026-12-19: the provider itself constructs fine (the key is present),
    but Google rejects every call (expired/unbilled/restricted key, HTTP 401/403 -> GeoError
    "AUTH") -- this must stop at the first call and be reported the same way a missing key is
    (one geocoding_error, solve blocked), never let resolve_week() carry on and fold the same
    provider-wide failure into every single student's own "ERROR" result."""
    class _AuthRejectedProvider:
        def geocode(self, text):
            raise GeoError("AUTH", 403, "PERMISSION_DENIED")

        def place_details(self, place_id):
            raise GeoError("AUTH", 403, "PERMISSION_DENIED")

    monkeypatch.setattr(main_module, "make_provider", lambda: _AuthRejectedProvider())
    _upload_fixture()

    assert session.geocoding_error == "AUTH"
    assert session.home_resolutions == {}  # no per-student ERROR flags were ever recorded
    assert session.week_routing is None

    body = client.get("/api/validation/locations").json()
    assert body["geocoding_error"] == "AUTH"
    for entry in body["students"]:
        assert entry["home"] is None  # never individually flagged

    assert client.post("/api/solve").json() == {
        "error": "GEOCODING_UNAVAILABLE", "geocoding_error": "AUTH",
    }


def test_editing_a_home_address_during_an_auth_failure_is_a_clean_502_not_a_crash(monkeypatch):
    """The single-address retry endpoints call geocode_home()/geocode_place_text() directly,
    outside resolve_week() -- they must handle the same now-possible AUTH re-raise, not crash
    with an unhandled exception."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _upload_fixture()
    student_id = session.parsed.students[0].id

    def explode(text):
        raise GeoError("AUTH", 403, "PERMISSION_DENIED")

    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    provider = main_module.make_provider()
    provider.geocode = explode
    monkeypatch.setattr(main_module, "make_provider", lambda: provider)

    response = client.post(
        f"/api/validation/locations/{student_id}/home/edit", json={"address": "some address"},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "AUTH"


def test_a_rate_limit_failure_is_also_one_banner_not_per_student_flagging(monkeypatch):
    """SPEC §9, added 2026-12-20, instructor report: a 429 must get the same one-banner
    treatment as AUTH, not be folded into 34 individual student failures either."""
    class _RateLimitedProvider:
        def geocode(self, text):
            raise GeoError("RATE_LIMIT", 429, "RESOURCE_EXHAUSTED")

        def place_details(self, place_id):
            raise GeoError("RATE_LIMIT", 429, "RESOURCE_EXHAUSTED")

    monkeypatch.setattr(main_module, "make_provider", lambda: _RateLimitedProvider())
    _upload_fixture()

    assert session.geocoding_error == "RATE_LIMIT"
    assert session.home_resolutions == {}
    assert client.post("/api/solve").json() == {
        "error": "GEOCODING_UNAVAILABLE", "geocoding_error": "RATE_LIMIT",
    }


def test_solve_after_upload_reuses_the_eagerly_built_week_routing(monkeypatch):
    """Confirms /api/solve picks up session.week_routing from upload instead of rebuilding --
    the FakeProvider here would raise if asked to geocode again after upload already did."""
    calls = {"geocode": 0}

    class _OnceProvider(_FakeProvider):
        def geocode(self, text):
            calls["geocode"] += 1
            return super().geocode(text)

    provider = _OnceProvider()
    monkeypatch.setattr(main_module, "make_provider", lambda: provider)
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))

    _upload_fixture()
    geocode_calls_at_upload = calls["geocode"]
    assert geocode_calls_at_upload > 0

    client.post("/api/validation/acknowledge")
    session.default_working_hours = {d: WorkingRange(0, 24 * 60) for d in range(5)}
    client.post(
        "/api/working-hours/friday",
        json={"enabled": True, "earliest_start": 0, "latest_end": 24 * 60},
    )
    client.post("/api/working-hours/confirm")
    client.post("/api/solve")
    _wait_for_solve()

    assert calls["geocode"] == geocode_calls_at_upload  # nothing new geocoded for the solve


# --- Location repair endpoints (SPEC §8, H5) ------------------------------------------------


def _set_session_with_home(outcome="FLAGGED", candidates=()):
    session.reset()
    session.places = {}
    student = Student(
        id="S1", name="A", row=2,
        windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
        home_address="some address",
    )
    session.parsed = ParseResult(students=[student], issues=[])
    resolution = HomeResolution(
        student_id="S1", outcome=outcome, candidates=candidates, queried_address="some address",
    )
    session.home_resolutions = {"S1": resolution}
    session.week_routing = week_routing_from_resolutions(session.home_resolutions, {})
    return resolution


def test_edit_home_address_replaces_the_resolution(monkeypatch):
    _set_session_with_home(outcome="NO_RESULT")
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))

    response = client.post(
        "/api/validation/locations/S1/home/edit", json={"address": "a better address"},
    )

    assert response.status_code == 200
    assert response.json()["students"][0]["home"]["status"] == "verified"


def test_home_status_shows_the_original_typed_address(monkeypatch):
    _set_session_with_home(outcome="OK", candidates=())
    response = client.get("/api/validation/locations")
    assert response.json()["students"][0]["home"]["typed_address"] == "some address"


def test_edit_home_address_updates_the_typed_address_to_the_edit(monkeypatch):
    _set_session_with_home(outcome="NO_RESULT")
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))

    response = client.post(
        "/api/validation/locations/S1/home/edit", json={"address": "a better address"},
    )

    assert response.json()["students"][0]["home"]["typed_address"] == "a better address"


def test_edit_home_address_unknown_student_is_404(monkeypatch):
    _set_session_with_home()
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    response = client.post(
        "/api/validation/locations/NOPE/home/edit", json={"address": "x"},
    )
    assert response.status_code == 404


def test_select_home_candidate_verifies_it():
    candidates = (
        GeoResult(lat=1.0, lng=1.0, layer="address"),
        GeoResult(lat=2.0, lng=2.0, layer="address"),
        GeoResult(lat=3.0, lng=3.0, layer="address"),
    )
    _set_session_with_home(outcome="FLAGGED", candidates=candidates)

    response = client.post(
        "/api/validation/locations/S1/home/select", json={"candidate_index": 1},
    )

    assert response.status_code == 200
    home = response.json()["students"][0]["home"]
    assert (home["status"], home["selected_index"]) == ("verified", 1)


def test_select_home_candidate_out_of_range_is_404():
    _set_session_with_home(
        outcome="FLAGGED", candidates=(GeoResult(lat=1.0, lng=1.0, layer="address"),),
    )
    response = client.post(
        "/api/validation/locations/S1/home/select", json={"candidate_index": 5},
    )
    assert response.status_code == 404


def test_select_home_candidate_rejects_a_city_level_result():
    # SPEC §8/§9: picking a locality-level "candidate" would silently place the student at the
    # city centre and corrupt every drive time -- it must be rejected, not just hidden by the UI.
    resolution = _set_session_with_home(
        outcome="FLAGGED", candidates=(GeoResult(lat=32.08, lng=34.81, layer="locality"),),
    )

    response = client.post(
        "/api/validation/locations/S1/home/select", json={"candidate_index": 0},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "CANDIDATE_NOT_PICKABLE"
    assert resolution.selected_index is None  # rejected, not silently applied


def test_select_home_candidate_rejects_a_street_without_housenumber_result():
    resolution = _set_session_with_home(
        outcome="FLAGGED", candidates=(GeoResult(lat=32.08, lng=34.81, layer="street"),),
    )

    response = client.post(
        "/api/validation/locations/S1/home/select", json={"candidate_index": 0},
    )

    assert response.status_code == 422
    assert resolution.selected_index is None


def test_home_status_exposes_precision_and_pickability_per_candidate():
    _set_session_with_home(
        outcome="FLAGGED",
        candidates=(
            GeoResult(lat=1.0, lng=1.0, layer="address"),
            GeoResult(lat=2.0, lng=2.0, layer="street"),
            GeoResult(lat=3.0, lng=3.0, layer="locality"),
        ),
    )

    response = client.get("/api/validation/locations")

    candidates = response.json()["students"][0]["home"]["candidates"]
    assert [c["pickable"] for c in candidates] == [True, False, False]
    assert candidates[0]["precision"] == "כתובת מדויקת"
    assert candidates[2]["precision"] == "רמת עיר בלבד"


def test_home_status_flags_when_every_candidate_is_city_level_only():
    _set_session_with_home(
        outcome="FLAGGED", candidates=(GeoResult(lat=1.0, lng=1.0, layer="locality"),),
    )

    response = client.get("/api/validation/locations")

    home = response.json()["students"][0]["home"]
    assert home["only_city_level"] is True


def test_home_status_only_city_level_is_false_when_a_pickable_candidate_exists():
    _set_session_with_home(
        outcome="FLAGGED",
        candidates=(
            GeoResult(lat=1.0, lng=1.0, layer="locality"),
            GeoResult(lat=2.0, lng=2.0, layer="address"),
        ),
    )

    response = client.get("/api/validation/locations")

    home = response.json()["students"][0]["home"]
    assert home["only_city_level"] is False


def test_set_home_pin_inside_the_service_area_verifies_it():
    _set_session_with_home(outcome="NO_RESULT")

    response = client.post(
        "/api/validation/locations/S1/home/pin", json={"lat": 32.07, "lng": 34.80},
    )

    assert response.status_code == 200
    home = response.json()["students"][0]["home"]
    assert (home["status"], home["pin"]) == ("pinned", [32.07, 34.80])


def test_set_home_pin_outside_the_service_area_is_422():
    _set_session_with_home(outcome="NO_RESULT")

    response = client.post(
        "/api/validation/locations/S1/home/pin", json={"lat": 31.5, "lng": 34.80},
    )

    assert response.status_code == 422
    assert client.get("/api/validation/locations").json()["students"][0]["home"]["pin"] is None


def test_override_home_verifies_it_then_can_be_unset():
    _set_session_with_home(outcome="NO_RESULT")

    on = client.post(
        "/api/validation/locations/S1/home/override", json={"overridden": True},
    )
    assert on.json()["students"][0]["home"]["status"] == "overridden"

    off = client.post(
        "/api/validation/locations/S1/home/override", json={"overridden": False},
    )
    assert off.json()["students"][0]["home"]["status"] == "failed"


def test_home_repair_on_a_student_with_no_resolution_yet_is_404():
    _set_session_with_home()
    session.home_resolutions = {}  # e.g. the student has no HOME window at all
    response = client.post(
        "/api/validation/locations/S1/home/override", json={"overridden": True},
    )
    assert response.status_code == 404


def test_repair_resyncs_week_routing_coordinates():
    _set_session_with_home(outcome="NO_RESULT")
    client.post("/api/validation/locations/S1/home/pin", json={"lat": 32.07, "lng": 34.80})
    key = session.home_resolutions["S1"].location().key
    assert key == "home:32.07000,34.80000"
    assert session.week_routing.coordinates[key] == (32.07, 34.80)


SCHOOL_PLACE_ID = "ChIJ_existing_school"


def _set_session_with_unresolved_school(text="בית ספר לא ידוע"):
    session.reset()
    existing = PlaceEntry(
        place_id=SCHOOL_PLACE_ID, address="כתובת קיימת", aliases=("שם קיים",),
    )
    session.places = {normalize("שם קיים"): existing}
    student = Student(
        id="S1", name="A", row=2,
        windows=(Window(day=0, start=480, end=600, places=(Place.SCHOOL,)),),
        school_text=text,
    )
    session.parsed = ParseResult(students=[student], issues=[])
    resolution = PlaceResolution(text=text, kind=Place.SCHOOL)
    key = normalize(text)
    session.place_resolutions = {key: resolution}
    session.week_routing = week_routing_from_resolutions({}, session.place_resolutions)
    return key


def test_map_place_to_alias_resolves_an_unresolved_school(monkeypatch, tmp_path):
    key = _set_session_with_unresolved_school()
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr(main_module, "PLACES_FILE", tmp_path / "places.json")

    response = client.post(
        "/api/validation/locations/place/alias",
        json={"text": "בית ספר לא ידוע", "place_id": SCHOOL_PLACE_ID},
    )

    assert response.status_code == 200
    places = response.json()["students"][0]["places"]
    assert places[0]["status"] == "verified"
    assert session.place_resolutions[key].place_id == SCHOOL_PLACE_ID


def test_map_place_to_alias_unknown_text_is_404():
    _set_session_with_unresolved_school()
    response = client.post(
        "/api/validation/locations/place/alias",
        json={"text": "טקסט שלא קיים בכלל", "place_id": SCHOOL_PLACE_ID},
    )
    assert response.status_code == 404


def test_map_place_to_alias_unknown_place_id_is_404(monkeypatch):
    _set_session_with_unresolved_school()
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    response = client.post(
        "/api/validation/locations/place/alias",
        json={"text": "בית ספר לא ידוע", "place_id": "no-such-place"},
    )
    assert response.status_code == 404


# --- .env loading (found during the first real browser session: uvicorn never reads .env on
# its own, so the key was present in .env but never reached the running app) ------------------


def test_main_py_env_path_points_at_the_repo_root():
    """main.py's load_dotenv() targets a path built from __file__, not the process's cwd --
    confirms that path arithmetic actually lands on the repo root (where .env lives), using
    pyproject.toml as a committed anchor so this doesn't depend on a real .env existing (CI
    has none, by design -- CLAUDE.md)."""
    from pathlib import Path

    repo_root = Path(main_module.__file__).resolve().parents[2]
    assert (repo_root / "pyproject.toml").exists()


def test_load_dotenv_sets_a_key_from_an_env_file_without_ever_printing_it(tmp_path):
    """The mechanism itself (never main.py's own call, which already ran at import time) --
    a placeholder value, read back as plain presence, never logged (CLAUDE.md)."""
    import os

    from dotenv import load_dotenv

    fake_env = tmp_path / ".env"
    fake_env.write_text("GOOGLE_MAPS_API_KEY=placeholder-for-this-test-only\n", encoding="utf-8")

    load_dotenv(fake_env)

    assert os.environ.get("GOOGLE_MAPS_API_KEY") == "placeholder-for-this-test-only"


# --- export (SPEC §10, M5) ---------------------------------------------------------------------


def test_export_without_a_solve_result_is_400():
    session.reset()
    response = client.get("/api/export")
    assert response.status_code == 400


def _solve_two_students_with_no_places(monkeypatch):
    # _set_minimal_ready_session() deliberately leaves session.places and
    # session.lesson_type_modes as-is (SPEC §5.2/§6.3: both survive a reset, remembered across
    # weeks) -- cleared here so neither an unresolvable mall-drop nor a leftover DOUBLE_ONLY
    # mode from an earlier test run can make a student unschedulable in a test that needs both
    # students scheduled as STANDARD.
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    session.places = {}
    session.lesson_type_modes = {}
    client.post("/api/solve")
    _wait_for_solve()


def test_export_updates_the_fairness_state_keyed_by_week_start(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "FAIRNESS_STATE_FILE", tmp_path / "fairness.json")
    session.fairness_state = FairnessState()
    _solve_two_students_with_no_places(monkeypatch)
    week_start = client.get("/api/working-hours").json()["week_start"]

    client.get("/api/export")

    assert session.fairness_state.last_counted_week_start == week_start
    assert session.fairness_state.consecutive_missed_weeks.get("S1") == 0
    assert session.fairness_state.consecutive_missed_weeks.get("S2") == 0


def test_exporting_the_same_week_twice_does_not_double_count(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "FAIRNESS_STATE_FILE", tmp_path / "fairness.json")
    session.fairness_state = FairnessState()
    _solve_two_students_with_no_places(monkeypatch)

    client.get("/api/export")
    first = dict(session.fairness_state.consecutive_missed_weeks)
    client.get("/api/export")

    assert session.fairness_state.consecutive_missed_weeks == first


def test_export_returns_an_xlsx_workbook_named_with_the_week_start(monkeypatch, tmp_path):
    import io

    from openpyxl import load_workbook

    monkeypatch.setattr(main_module, "FAIRNESS_STATE_FILE", tmp_path / "fairness.json")
    _solve_two_students(monkeypatch)
    week_start = client.get("/api/working-hours").json()["week_start"]

    response = client.get("/api/export")

    assert response.status_code == 200
    assert response.headers["content-type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert f"schedule_{week_start}.xlsx" in response.headers["content-disposition"]
    workbook = load_workbook(io.BytesIO(response.content))
    assert set(workbook.sheetnames) == {
        'לו"ז שבועי', "לפי תלמיד", "לא שובצו", "תצוגה להדפסה", "הודעות", "מדדי יום", "פרטי הרצה",
    }


# --- Driving tests (SPEC §6.x, added 2026-11-11) --------------------------------------------


def test_get_driving_tests_without_an_upload_reports_no_upload():
    session.reset()
    assert client.get("/api/driving-tests").json() == {"error": "NO_UPLOAD"}


def test_get_driving_tests_starts_empty_and_unconfirmed():
    _set_minimal_ready_session()
    session.driving_tests_confirmed = False
    body = client.get("/api/driving-tests").json()
    assert body == {"tests": [], "confirmed": False}


def test_add_driving_test_computes_the_block_and_shows_it():
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests",
        json={
            "day": 2, "test_start": 14 * 60,
            "students": [{"student_id": "S1"}, {"student_id": "S2"}],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["tests"]) == 1
    test = body["tests"][0]
    assert test["day"] == 2
    assert test["test_start"] == 14 * 60
    assert test["student_ids"] == ["S1", "S2"]
    assert test["student_names"] == {"S1": "A", "S2": "B"}
    assert test["block_start"] == 12 * 60 + 30
    assert test["block_end"] == 14 * 60 + 45
    assert "test_end" not in test


def test_add_driving_test_with_a_free_text_student_not_in_the_roster():
    """SPEC §6.5 (2026-11-25): a student who already knows their test day often never submits
    availability -- the instructor can type their name directly instead of picking from the
    roster. They get a synthetic ID, shown by name everywhere, never clash with a real one."""
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"name": "דני כהן"}]},
    )
    assert response.status_code == 200
    test = response.json()["tests"][0]
    assert len(test["student_ids"]) == 1
    walk_in_id = test["student_ids"][0]
    assert walk_in_id not in ("S1", "S2")
    assert test["student_names"] == {walk_in_id: "דני כהן"}
    # No availability at all to compare the block against -- never a TEST_OUTSIDE_STUDENT_WINDOW
    # warning for this student (unlike a roster student whose own window the block misses).
    assert all(w["student_id"] != walk_in_id for w in test["warnings"])


def test_add_driving_test_mixing_a_roster_student_and_a_free_text_one():
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests",
        json={
            "day": 2, "test_start": 14 * 60,
            "students": [{"student_id": "S1"}, {"name": "דני כהן"}],
        },
    )
    assert response.status_code == 200
    test = response.json()["tests"][0]
    assert "S1" in test["student_ids"]
    assert test["student_names"]["S1"] == "A"


def test_add_driving_test_rejects_a_blank_free_text_name():
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests", json={"day": 2, "test_start": 14 * 60, "students": [{"name": "   "}]},
    )
    assert response.status_code == 422


def test_free_text_test_student_is_rolled_back_when_the_test_is_rejected():
    """A free-text test student created mid-call never lingers in session memory once the call
    as a whole is rejected (here: the second slot's student_id doesn't exist)."""
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests",
        json={
            "day": 2, "test_start": 14 * 60,
            "students": [{"name": "דני כהן"}, {"student_id": "NOPE"}],
        },
    )
    assert response.status_code == 404
    assert session.walk_in_test_students == {}


def test_removing_a_driving_test_drops_its_free_text_student():
    _set_minimal_ready_session()
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"name": "דני כהן"}]},
    )
    assert len(session.walk_in_test_students) == 1
    client.delete("/api/driving-tests/0")
    assert session.walk_in_test_students == {}


def test_a_free_text_test_student_gets_no_regular_lesson_and_is_not_a_failure(monkeypatch):
    """End to end (SPEC §6.5, 2026-11-25): a free-text test student with no submitted
    availability never gets a regular lesson, is excluded from the unscheduled-failures list
    (HAS_TEST, same as a roster test student), and shows up in the export's by-student and
    messages sheets by name with their test line only."""
    import io

    from openpyxl import load_workbook

    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {
        normalize(MALL_DISPLAY_NAME): PlaceEntry(
            place_id="MALL1", address="", aliases=(MALL_DISPLAY_NAME,),
        ),
    }
    session.parsed = ParseResult(
        students=[
            Student(id="S2", name="B", row=3,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {d: WorkingRange(0, 24 * 60) for d in range(6)}
    session.working_hours_confirmed = True
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"name": "דני כהן"}]},
    )
    client.post("/api/driving-tests/confirm")
    client.post("/api/solve")
    status = _wait_for_solve()
    assert status["status"] == "done"

    review = client.get("/api/review").json()
    walk_in_id = review["driving_tests"][0]["student_ids"][0]
    assert all(lesson["student_id"] != walk_in_id for lesson in review["lessons"])
    # Present in the raw unscheduled list, same as a roster test student, but tagged HAS_TEST --
    # never a scheduling failure (SPEC §6.5).
    walk_in_entries = [item for item in review["unscheduled"] if item["student_id"] == walk_in_id]
    assert [item["reason"] for item in walk_in_entries] == ["HAS_TEST"]

    export_response = client.get("/api/export")
    assert export_response.status_code == 200
    workbook = load_workbook(io.BytesIO(export_response.content))
    by_student = {
        row[4]: row[-1]
        for row in workbook["לפי תלמיד"].iter_rows(min_row=2, values_only=True)
    }
    assert by_student["דני כהן"] == "טסט השבוע"
    messages = {
        row[0]: row[1] for row in workbook["הודעות"].iter_rows(min_row=2, values_only=True)
    }
    assert "טסט" in messages["דני כהן"]
    assert "השיעורים שלך" not in messages["דני כהן"]
    unscheduled_names = [
        row[0] for row in workbook["לא שובצו"].iter_rows(min_row=2, values_only=True)
    ]
    assert "דני כהן" not in unscheduled_names


def test_add_driving_test_unknown_student_is_404():
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "NOPE"}]},
    )
    assert response.status_code == 404


def test_add_driving_test_rejects_zero_students():
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests", json={"day": 2, "test_start": 14 * 60, "students": []},
    )
    assert response.status_code == 422


def test_add_driving_test_rejects_three_students():
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests",
        json={
            "day": 2, "test_start": 14 * 60,
            "students": [{"student_id": "S1"}, {"student_id": "S2"}, {"student_id": "S1"}],
        },
    )
    assert response.status_code == 422


def test_add_driving_test_rejects_the_same_student_twice():
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests",
        json={
            "day": 2, "test_start": 14 * 60,
            "students": [{"student_id": "S1"}, {"student_id": "S1"}],
        },
    )
    assert response.status_code == 422


def test_add_driving_test_rejects_a_student_who_already_has_one_this_week():
    _set_minimal_ready_session()
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    response = client.post(
        "/api/driving-tests",
        json={"day": 3, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "DRIVING_TEST_STUDENT_ALREADY_HAS_ONE"


def test_add_driving_test_rejects_an_overlapping_block():
    _set_minimal_ready_session()
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    response = client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60 + 30, "students": [{"student_id": "S2"}]},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "DRIVING_TEST_OVERLAPS_ANOTHER"


def test_add_driving_test_on_an_unsubmitted_day_and_time_is_not_blocked():
    # Item 5 of the instructor's walkthrough feedback: a test can be set on any day/time even
    # if no student submitted availability for it -- the mismatch is a warning, never a
    # rejection (day 2 isn't even a working day here, and S1's only window is day 0/HOME).
    _set_minimal_ready_session()
    response = client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    assert response.status_code == 200
    test = response.json()["tests"][0]
    codes = {w["code"] for w in test["warnings"]}
    assert "TEST_OUTSIDE_WORKING_HOURS" in codes
    assert "TEST_OUTSIDE_STUDENT_WINDOW" in codes


def test_add_driving_test_resets_confirmation():
    _set_minimal_ready_session()
    assert session.driving_tests_confirmed is True
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    assert session.driving_tests_confirmed is False


def test_remove_driving_test():
    _set_minimal_ready_session()
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    response = client.delete("/api/driving-tests/0")
    assert response.json()["tests"] == []


def test_remove_driving_test_out_of_range_is_404():
    _set_minimal_ready_session()
    assert client.delete("/api/driving-tests/0").status_code == 404


def test_confirm_driving_tests_with_none_added_is_the_skip_button():
    _set_minimal_ready_session()
    session.driving_tests_confirmed = False
    response = client.post("/api/driving-tests/confirm")
    assert response.json() == {"tests": [], "confirmed": True}


def test_solve_blocked_until_driving_tests_confirmed():
    _set_minimal_ready_session()
    session.driving_tests_confirmed = False
    assert client.post("/api/solve").json() == {"error": "DRIVING_TESTS_NOT_CONFIRMED"}


def test_a_new_upload_clears_driving_tests_and_their_confirmation():
    _set_minimal_ready_session()
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    client.post("/api/driving-tests/confirm")

    _upload_fixture()

    body = client.get("/api/driving-tests").json()
    assert body == {"tests": [], "confirmed": False}


# --- Internal tests (SPEC §6.7, added 2026-11-27) --------------------------------------------


def test_get_internal_tests_without_an_upload_reports_no_upload():
    session.reset()
    assert client.get("/api/internal-tests").json() == {"error": "NO_UPLOAD"}


def test_get_internal_tests_starts_empty():
    _set_minimal_ready_session()
    assert client.get("/api/internal-tests").json() == {"tests": [], "confirmed": True}


def test_set_internal_test_adds_one_with_its_options():
    _set_minimal_ready_session()
    response = client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 2, "test_start": 900}]},
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["tests"]) == 1
    test = body["tests"][0]
    assert test["student_id"] == "S1"
    assert test["student_name"] == "A"
    assert test["options"] == [{"day": 2, "test_start": 900}]


def test_set_internal_test_with_several_options():
    _set_minimal_ready_session()
    response = client.post(
        "/api/internal-tests",
        json={
            "student_id": "S1",
            "options": [{"day": 1, "test_start": 800}, {"day": 2, "test_start": 900}],
        },
    )
    assert len(response.json()["tests"][0]["options"]) == 2


def test_set_internal_test_again_for_the_same_student_replaces_it():
    _set_minimal_ready_session()
    client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 1, "test_start": 800}]},
    )
    response = client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 2, "test_start": 900}]},
    )
    body = response.json()
    assert len(body["tests"]) == 1
    assert body["tests"][0]["options"] == [{"day": 2, "test_start": 900}]


def test_set_internal_test_rejects_no_options():
    _set_minimal_ready_session()
    response = client.post("/api/internal-tests", json={"student_id": "S1", "options": []})
    assert response.status_code == 422


def test_set_internal_test_unknown_student_is_404():
    _set_minimal_ready_session()
    response = client.post(
        "/api/internal-tests",
        json={"student_id": "NOPE", "options": [{"day": 2, "test_start": 900}]},
    )
    assert response.status_code == 404


def test_set_internal_test_resets_confirmation():
    _set_minimal_ready_session()
    assert session.driving_tests_confirmed is True
    client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 2, "test_start": 900}]},
    )
    assert session.driving_tests_confirmed is False


def test_remove_internal_test():
    _set_minimal_ready_session()
    client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 2, "test_start": 900}]},
    )
    response = client.delete("/api/internal-tests/0")
    assert response.json()["tests"] == []


def test_remove_internal_test_out_of_range_is_404():
    _set_minimal_ready_session()
    assert client.delete("/api/internal-tests/0").status_code == 404


def test_a_new_upload_clears_internal_tests():
    _set_minimal_ready_session()
    client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 2, "test_start": 900}]},
    )
    _upload_fixture()
    assert client.get("/api/internal-tests").json()["tests"] == []


def _verified_meeting_point_resolution() -> PlaceResolution:
    return PlaceResolution(
        text=INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME, kind=Place.MALL,
        place_id="meeting-place-id", resolved_coordinates=(32.08, 34.78),
    )


def test_internal_test_failure_names_the_meeting_point_when_it_is_unresolved(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    _set_minimal_ready_session()
    # session.place_resolutions stays empty (session.reset()) -- the meeting point is not a
    # verified Places entry yet, same as a real install that never added it (SPEC §6.7/§8).
    client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 0, "test_start": 900}]},
    )
    session.driving_tests_confirmed = True  # re-confirm: adding one resets the shared gate

    client.post("/api/solve")
    _wait_for_solve()
    failures = client.get("/api/review").json()["internal_test_failures"]

    assert len(failures) == 1
    assert failures[0]["student_id"] == "S1"
    assert "נקודת המפגש" in failures[0]["reason"]


def test_internal_test_failure_names_the_students_home_when_the_meeting_point_is_fine(
    monkeypatch,
):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    _set_minimal_ready_session()
    session.place_resolutions = {
        normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME): _verified_meeting_point_resolution(),
    }
    # session.home_resolutions stays empty -- S1's own home was never resolved.
    client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 0, "test_start": 900}]},
    )
    session.driving_tests_confirmed = True  # re-confirm: adding one resets the shared gate

    client.post("/api/solve")
    _wait_for_solve()
    failures = client.get("/api/review").json()["internal_test_failures"]

    assert len(failures) == 1
    assert failures[0]["student_id"] == "S1"
    assert "כתובת הבית" in failures[0]["reason"]


def test_validation_locations_reports_the_meeting_point_status(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    session.place_resolutions = {
        normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME): _verified_meeting_point_resolution(),
    }

    body = client.get("/api/validation/locations").json()

    assert body["meeting_point"] is not None
    assert body["meeting_point"]["status"] == "verified"
    assert body["meeting_point"]["text"] == INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME


def test_validation_locations_meeting_point_is_none_before_any_resolution():
    _set_minimal_ready_session()
    body = client.get("/api/validation/locations").json()
    assert body["meeting_point"] is None


def test_internal_test_is_scheduled_when_the_meeting_point_is_added_after_upload(monkeypatch):
    """SPEC §6.7/§8 (regression, 2026-11-28 instructor report): a student offered an internal
    test on a day she has *no* regular window at all (H1 is exempt for an internal test's own
    time) -- so none of her own regular candidates would otherwise pull her home into this
    week's travel matrix. The meeting point is fixed via the Validation screen's own
    create-place + map-to-alias flow, *after* upload -- not pre-seeded -- exercising the exact
    sequence that broke in production: a pair simply missing from the matrix must not be read
    as "too far"."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {
        normalize(MALL_DISPLAY_NAME): PlaceEntry(
            place_id="mall-place-id", address="mall address", aliases=(MALL_DISPLAY_NAME,),
        ),
    }
    student = Student(
        id="S1", name="A", row=2,
        windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
        home_address="some address",
    )
    # A second student with a MALL window, so the mall itself is resolved the ordinary way
    # (resolve_week only resolves it when *some* window references it) -- matching a real
    # roster, where some other student's own DOUBLE/mall window almost always exists; isolates
    # this test to the travel-matrix bug specifically, not a second, separate gap (the mall
    # never being resolved at all when literally no one references it).
    other_student = Student(
        id="S2", name="B", row=3,
        windows=(Window(day=0, start=480, end=600, places=(Place.MALL,)),),
        home_address="some other address",
    )
    session.parsed = ParseResult(students=[student, other_student], issues=[])
    provider = _FakeProvider()
    homes, place_texts = resolve_week(provider, session.parsed.students, session.places)
    session.home_resolutions = homes
    session.place_resolutions = place_texts
    session.week_routing = week_routing_from_resolutions(homes, place_texts)
    session.validation_acknowledged = True
    session.default_working_hours = {d: WorkingRange(0, 24 * 60) for d in range(5)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True

    # The meeting point starts unresolved (never in session.places) -- fixed now, after
    # upload, the same way an unmatched school/mall text is fixed.
    meeting_point_key = normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME)
    assert session.place_resolutions[meeting_point_key].status == "unresolved"
    create_response = client.post(
        "/api/places",
        json={
            "place_id": "meeting-place-id", "address": "some address",
            "alias": INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME,
        },
    )
    assert create_response.status_code == 200
    map_response = client.post(
        "/api/validation/locations/place/alias",
        json={"text": INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME, "place_id": "meeting-place-id"},
    )
    assert map_response.status_code == 200
    assert session.place_resolutions[meeting_point_key].status == "verified"

    # Day 2: S1 offers no availability there at all -- the bug this regression test targets.
    add_response = client.post(
        "/api/internal-tests",
        json={"student_id": "S1", "options": [{"day": 2, "test_start": 900}]},
    )
    assert add_response.status_code == 200
    session.driving_tests_confirmed = True  # re-confirm: adding one resets the shared gate

    client.post("/api/solve")
    _wait_for_solve()
    review = client.get("/api/review").json()

    assert review["internal_test_failures"] == []
    internal_test_lessons = [
        lesson for lesson in review["lessons"] if lesson["lesson_type"] == "INTERNAL_TEST"
    ]
    assert len(internal_test_lessons) == 1
    assert internal_test_lessons[0]["student_id"] == "S1"
    assert internal_test_lessons[0]["day"] == 2


def test_internal_test_options_on_a_day_the_student_did_submit_are_still_feasible(monkeypatch):
    """SPEC §6.7/§8 (regression, 2026-11-28 instructor report, follow-up): the matrix-coverage
    fix above was checked only for a day with *no* regular window at all -- here the student
    *does* submit that day, with a SCHOOL pickup (not HOME), and offers *two* internal-test
    options on it. Both must still land in the matrix: `internal_test_pickup_drop_locations`
    (solver.py) resolves every offered option's own pickup/drop independently of whether a
    regular candidate already exists that day, so this should already hold -- this test is the
    actual proof, not just the "no window at all" case."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {
        normalize("בית ספר לדוגמה"): PlaceEntry(
            place_id="school-place-id", address="school address", aliases=("בית ספר לדוגמה",),
        ),
        normalize(MALL_DISPLAY_NAME): PlaceEntry(
            place_id="mall-place-id", address="mall address", aliases=(MALL_DISPLAY_NAME,),
        ),
    }
    student = Student(
        id="S1", name="A", row=2,
        windows=(Window(day=2, start=870, end=1200, places=(Place.SCHOOL,)),),
        home_address="some address", school_text="בית ספר לדוגמה",
    )
    # A second student with a MALL window, so the mall -- the DOUBLE-rule drop for a SCHOOL
    # pickup -- is resolved the ordinary way (same real-roster assumption as the sibling test
    # above); this test is about the day-she-submitted pairing specifically, not the separate
    # "mall never resolved at all" gap.
    other_student = Student(
        id="S2", name="B", row=3,
        windows=(Window(day=0, start=480, end=600, places=(Place.MALL,)),),
        home_address="some other address",
    )
    session.parsed = ParseResult(students=[student, other_student], issues=[])
    provider = _FakeProvider()
    homes, place_texts = resolve_week(provider, session.parsed.students, session.places)
    session.home_resolutions = homes
    session.place_resolutions = place_texts
    session.week_routing = week_routing_from_resolutions(homes, place_texts)
    session.validation_acknowledged = True
    session.default_working_hours = {d: WorkingRange(0, 24 * 60) for d in range(5)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True

    client.post(
        "/api/places",
        json={
            "place_id": "meeting-place-id", "address": "some address",
            "alias": INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME,
        },
    )
    client.post(
        "/api/validation/locations/place/alias",
        json={"text": INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME, "place_id": "meeting-place-id"},
    )
    assert session.place_resolutions[normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME)].status \
        == "verified"

    # Day 2 (Tuesday): she *did* submit this window -- two offered options inside it.
    add_response = client.post(
        "/api/internal-tests",
        json={
            "student_id": "S1",
            "options": [{"day": 2, "test_start": 900}, {"day": 2, "test_start": 980}],
        },
    )
    assert add_response.status_code == 200
    session.driving_tests_confirmed = True

    client.post("/api/solve")
    _wait_for_solve()
    review = client.get("/api/review").json()

    assert review["internal_test_failures"] == []
    internal_test_lessons = [
        lesson for lesson in review["lessons"] if lesson["lesson_type"] == "INTERNAL_TEST"
    ]
    assert len(internal_test_lessons) == 1
    assert internal_test_lessons[0]["student_id"] == "S1"
    assert internal_test_lessons[0]["pickup"] == "SCHOOL"


def _solve_with_a_driving_test(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {
        normalize(MALL_DISPLAY_NAME): PlaceEntry(
            place_id="MALL1", address="", aliases=(MALL_DISPLAY_NAME,),
        ),
    }
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=2, start=0, end=24 * 60, places=(Place.MALL,)),)),
            Student(id="S2", name="B", row=3,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {d: WorkingRange(0, 24 * 60) for d in range(6)}
    session.working_hours_confirmed = True
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    client.post("/api/driving-tests/confirm")
    client.post("/api/solve")
    _wait_for_solve()


def test_solve_succeeds_when_no_regular_window_ever_references_the_mall(monkeypatch):
    # Regression for the matrix-coverage fix in _run_solve: S1's only window is HOME, on a day
    # before their test -- no *regular* candidate anywhere ever touches the mall, so without
    # injecting a synthetic mall-referencing candidate before the matrix call, the test node's
    # own drive times would be missing and the day's circuit could become infeasible.
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {
        normalize(MALL_DISPLAY_NAME): PlaceEntry(
            place_id="MALL1", address="", aliases=(MALL_DISPLAY_NAME,),
        ),
    }
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address a"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {d: WorkingRange(0, 24 * 60) for d in range(6)}
    session.working_hours_confirmed = True
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    client.post("/api/driving-tests/confirm")

    client.post("/api/solve")
    status = _wait_for_solve()

    assert status["status"] == "done"  # not "error" -- no crash from a missing mall distance
    review = client.get("/api/review").json()
    assert any(lesson["student_id"] == "S1" for lesson in review["lessons"])  # day 0 survives


def test_solve_excludes_the_test_student_and_review_shows_the_test(monkeypatch):
    _solve_with_a_driving_test(monkeypatch)

    review = client.get("/api/review").json()
    assert all(lesson["student_id"] != "S1" for lesson in review["lessons"])
    assert any(lesson["student_id"] == "S2" for lesson in review["lessons"])
    unscheduled = {item["student_id"]: item["reason"] for item in review["unscheduled"]}
    assert unscheduled.get("S1") == "HAS_TEST"
    assert len(review["driving_tests"]) == 1
    assert review["driving_tests"][0]["student_ids"] == ["S1"]
    assert review["driving_tests"][0]["block_start"] == 13 * 60 + 10


# --- Schedule outdated (visual design pass, 2026-11-13) --------------------------------------


def test_schedule_outdated_is_false_right_after_a_solve(monkeypatch):
    _solve_two_students(monkeypatch)
    assert client.get("/api/review").json()["outdated"] is False


def test_a_change_before_any_solve_does_not_mark_outdated():
    _set_minimal_ready_session()
    session.solve_result = None
    client.post("/api/requests/S1/windows/0/toggle", json={"enabled": False})
    assert session.schedule_outdated is False


def test_toggling_a_window_after_a_solve_marks_the_schedule_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/requests/S1/windows/0/toggle", json={"enabled": False})
    assert client.get("/api/review").json()["outdated"] is True


def test_changing_lesson_type_mode_after_a_solve_marks_the_schedule_outdated(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    _solve_two_students(monkeypatch)
    client.post("/api/requests/S1/lesson-type", json={"mode": "DOUBLE_ONLY"})
    assert client.get("/api/review").json()["outdated"] is True
    # Reset to the default so this doesn't leak into a later test via the shared in-memory dict.
    client.post("/api/requests/S1/lesson-type", json={"mode": "STANDARD_ONLY"})


def test_changing_day_hours_after_a_solve_marks_the_schedule_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/working-hours/days/0", json={"earliest_start": 480, "latest_end": 1000})
    assert client.get("/api/review").json()["outdated"] is True


def test_changing_blocked_ranges_after_a_solve_marks_the_schedule_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/working-hours/blocks", json={"blocks": {"0": [{"start": 720, "end": 780}]}})
    assert client.get("/api/review").json()["outdated"] is True


def test_changing_friday_after_a_solve_marks_the_schedule_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post(
        "/api/working-hours/friday",
        json={"enabled": True, "earliest_start": 480, "latest_end": 960},
    )
    assert client.get("/api/review").json()["outdated"] is True


def test_changing_week_start_does_not_mark_the_schedule_outdated(monkeypatch):
    # week_start only affects the export's printed dates, never the schedule itself.
    _solve_two_students(monkeypatch)
    next_sunday_str = client.get("/api/working-hours").json()["week_start"]
    client.post("/api/working-hours/week-start", json={"week_start": next_sunday_str})
    assert client.get("/api/review").json()["outdated"] is False


def test_adding_a_driving_test_after_a_solve_marks_the_schedule_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    assert client.get("/api/review").json()["outdated"] is True


def test_removing_a_driving_test_after_a_solve_marks_the_schedule_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post(
        "/api/driving-tests",
        json={"day": 2, "test_start": 14 * 60, "students": [{"student_id": "S1"}]},
    )
    session.schedule_outdated = False  # reset: we're testing removal, not the add above
    client.delete("/api/driving-tests/0")
    assert client.get("/api/review").json()["outdated"] is True


def test_starting_a_fresh_solve_clears_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/requests/S1/windows/0/toggle", json={"enabled": False})
    assert client.get("/api/review").json()["outdated"] is True

    client.post("/api/solve")
    _wait_for_solve()

    assert client.get("/api/review").json()["outdated"] is False


def test_removing_a_student_after_a_solve_marks_the_schedule_outdated(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/requests/S1/remove", json={"removed": True})
    assert client.get("/api/review").json()["outdated"] is True


# --- Remove a student (SPEC §2/§7/§8, added 2026-12-16) ---------------------------------------


def test_removing_a_student_excludes_them_from_solving_and_messages(monkeypatch):
    """An explicit "הסר" (unlike toggling individual windows, or MANUALLY_REMOVED_REASON):
    the student is dropped before candidate generation entirely, so they never appear in
    `unscheduled` at all -- only in their own `removed_students` group."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    response = client.post("/api/requests/S2/remove", json={"removed": True})
    assert response.json()["removed"] is True

    client.post("/api/solve")
    _wait_for_solve()
    review = client.get("/api/review").json()
    assert "S2" not in {lesson["student_id"] for lesson in review["lessons"]}
    assert "S2" not in {item["student_id"] for item in review["unscheduled"]}
    assert review["removed_students"] == [{"id": "S2", "name": "B"}]

    messages = client.get("/api/messages").json()
    assert "S2" not in {item["student_id"] for item in messages["students"]}


def test_undoing_a_removal_restores_the_student_to_the_requests_roster(monkeypatch):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()
    client.post("/api/requests/S2/remove", json={"removed": True})

    response = client.post("/api/requests/S2/remove", json={"removed": False})
    assert response.json()["removed"] is False

    client.post("/api/solve")
    _wait_for_solve()
    review = client.get("/api/review").json()
    assert review["removed_students"] == []
    assert "S2" in {lesson["student_id"] for lesson in review["lessons"]} | {
        item["student_id"] for item in review["unscheduled"]
    }


def test_removing_a_scheduled_student_reports_their_lesson_index_for_optional_deletion(
    monkeypatch,
):
    """SPEC §2: "if the student is already in the current schedule, ask whether to remove their
    lesson too, and free the slot" -- the Requests screen uses `current_lesson_index` to offer
    that, then reuses the existing DELETE /api/review/lessons/{index} endpoint itself."""
    _solve_two_students(monkeypatch)
    review = client.get("/api/review").json()
    s1_index = next(i for i, lesson in enumerate(review["lessons"]) if lesson["student_id"] == "S1")

    response = client.post("/api/requests/S1/remove", json={"removed": True})
    assert response.json()["current_lesson_index"] == s1_index

    delete_response = client.delete(f"/api/review/lessons/{s1_index}")
    assert delete_response.status_code == 200
    assert "S1" not in {lesson["student_id"] for lesson in delete_response.json()["lessons"]}


def test_removing_a_student_never_touches_the_raw_parsed_roster(monkeypatch):
    """Removal is session-only, never the uploaded workbook (SPEC §2/CLAUDE.md) -- the raw
    roster `session.parsed` must keep the student exactly as uploaded."""
    _set_minimal_ready_session()
    client.post("/api/requests/S2/remove", json={"removed": True})
    assert any(s.id == "S2" for s in session.parsed.students)


# --- Cancelling a day: impact and the solve itself (SPEC §2/§5.1/§7, added 2026-12-16) --------


def test_cancel_impact_lists_lessons_driving_tests_and_internal_tests_on_that_day(monkeypatch):
    _solve_two_students(monkeypatch)  # S1 and S2 both land on day 0
    client.post(
        "/api/driving-tests",
        json={"day": 0, "test_start": 10 * 60, "students": [{"student_id": "S1"}]},
    )
    client.post(
        "/api/internal-tests",
        json={"student_id": "S2", "options": [{"day": 0, "test_start": 9 * 60}]},
    )

    impact = client.get("/api/working-hours/days/0/cancel-impact").json()

    assert {item["student_id"] for item in impact["lessons"]} == {"S1", "S2"}
    assert all(item["overridden"] is False for item in impact["lessons"])
    assert impact["driving_tests"][0]["student_names"] == ["A"]
    assert impact["internal_tests"][0]["student_id"] == "S2"

    # A day with nothing on it reports all-empty lists, not an error.
    assert client.get("/api/working-hours/days/3/cancel-impact").json() == {
        "lessons": [], "driving_tests": [], "internal_tests": [],
    }


def test_cancel_impact_flags_a_manually_overridden_lesson(monkeypatch):
    _solve_two_students(monkeypatch)
    lessons = tuple(
        replace(lesson, override_codes=("H6_OUTSIDE_WORKING_HOURS",))
        if lesson.student_id == "S1" else lesson
        for lesson in session.solve_result.schedule.lessons
    )
    session.solve_result = replace(session.solve_result, schedule=Schedule(lessons=lessons))

    impact = client.get("/api/working-hours/days/0/cancel-impact").json()
    by_student = {item["student_id"]: item for item in impact["lessons"]}
    assert by_student["S1"]["overridden"] is True
    assert by_student["S2"]["overridden"] is False


def test_a_student_only_available_on_a_cancelled_day_is_unscheduled_with_a_clear_reason(
    monkeypatch,
):
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    _set_minimal_ready_session()  # S1 and S2 both only offer day 0
    client.post("/api/working-hours/days/0/cancel", json={"cancelled": True})
    client.post("/api/working-hours/confirm")

    client.post("/api/solve")
    _wait_for_solve()

    review = client.get("/api/review").json()
    assert review["lessons"] == []
    by_student = {item["student_id"]: item for item in review["unscheduled"]}
    assert by_student["S1"]["reason"] == "DAY_BLOCKED_OR_OFF"
    assert "בוטל" in by_student["S1"]["detail"]


def test_cancelling_a_day_lets_other_days_students_still_schedule(monkeypatch):
    """The cancellation only closes the one day -- a student available elsewhere is unaffected."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3,
                    windows=(Window(day=1, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    client.post("/api/working-hours/days/0/cancel", json={"cancelled": True})
    client.post("/api/working-hours/confirm")

    client.post("/api/solve")
    _wait_for_solve()

    review = client.get("/api/review").json()
    assert {lesson["student_id"] for lesson in review["lessons"]} == {"S2"}
    by_student = {item["student_id"]: item for item in review["unscheduled"]}
    assert by_student["S1"]["reason"] == "DAY_BLOCKED_OR_OFF"


# --- Messages screen (SPEC §8, added 2026-12-06) ----------------------------------------------


def test_messages_without_a_solve_result_reports_no_solve_result():
    session.reset()
    assert client.get("/api/messages").json() == {"error": "NO_SOLVE_RESULT"}


def test_messages_lists_one_row_per_scheduled_student_with_a_whatsapp_link(monkeypatch):
    _solve_two_students(monkeypatch)

    body = client.get("/api/messages").json()

    assert body["total"] == 2
    assert body["sent_count"] == 0
    student_ids = {item["student_id"] for item in body["students"]}
    assert student_ids == {"S1", "S2"}
    for item in body["students"]:
        assert item["status"] == "not_sent"
        assert item["whatsapp_link"].startswith("https://wa.me/")
        assert "מה קורה" in item["message"]
        assert item["message"].splitlines()[-1] == "ניפגש :)"  # SPEC §8 (fixed 2026-12-15)


def test_marking_a_message_sent_is_reflected_in_the_counter(monkeypatch):
    _solve_two_students(monkeypatch)

    response = client.post("/api/messages/S1/sent", json={"sent": True})

    assert response.json()["sent_count"] == 1
    body = client.get("/api/messages").json()
    assert body["sent_count"] == 1
    by_id = {item["student_id"]: item for item in body["students"]}
    assert by_id["S1"]["status"] == "sent"
    assert by_id["S2"]["status"] == "not_sent"


def test_unmarking_a_sent_message_restores_not_sent(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/messages/S1/sent", json={"sent": True})

    response = client.post("/api/messages/S1/sent", json={"sent": False})

    assert response.json()["sent_count"] == 0
    by_id = {item["student_id"]: item for item in client.get("/api/messages").json()["students"]}
    assert by_id["S1"]["status"] == "not_sent"


def test_a_lesson_change_after_marking_sent_flips_the_student_to_needs_resend(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/messages/S1/sent", json={"sent": True})

    # Simulate a schedule change after the mark (e.g. a manual edit) directly, rather than via
    # the full edit/re-solve path -- what matters here is only that the message text changes.
    changed = tuple(
        replace(lesson, start=lesson.start + 10, end=lesson.end + 10)
        if lesson.student_id == "S1" else lesson
        for lesson in session.solve_result.schedule.lessons
    )
    session.solve_result = replace(
        session.solve_result, schedule=Schedule(lessons=changed),
    )

    by_id = {item["student_id"]: item for item in client.get("/api/messages").json()["students"]}
    assert by_id["S1"]["status"] == "needs_resend"


def test_marking_sent_for_an_unknown_student_is_404(monkeypatch):
    _solve_two_students(monkeypatch)
    response = client.post("/api/messages/UNKNOWN/sent", json={"sent": True})
    assert response.status_code == 404


def test_marking_sent_without_a_solve_result_is_400():
    session.reset()
    response = client.post("/api/messages/S1/sent", json={"sent": True})
    assert response.status_code == 400


# --- Messages day filter (SPEC §8, added 2026-12-16, instructor report) -----------------------


def _solve_one_student_on_two_days(monkeypatch):
    """S1 offers (and gets) a lesson on both Sunday and Monday -- the use case behind the day
    filter: a full-week "dummy" solve where the instructor only wants to pull out one real
    day's messages without the other days leaking in."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProviderNoTravel())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2,
                    windows=(
                        Window(day=0, start=480, end=600, places=(Place.HOME,)),
                        Window(day=1, start=480, end=600, places=(Place.HOME,)),
                    ),
                    home_address="address a"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    session.max_sessions_per_week["S1"] = 2
    client.post("/api/solve")
    _wait_for_solve()
    review = client.get("/api/review").json()
    assert {lesson["day"] for lesson in review["lessons"]} == {0, 1}  # both days really landed


def test_messages_with_no_day_filter_includes_every_lesson(monkeypatch):
    _solve_one_student_on_two_days(monkeypatch)
    message = client.get("/api/messages").json()["students"][0]["message"]
    assert "יום ראשון" in message
    assert "יום שני" in message


def test_messages_day_filter_includes_only_the_selected_day(monkeypatch):
    _solve_one_student_on_two_days(monkeypatch)

    sunday_only = client.get("/api/messages?days=0").json()
    assert sunday_only["total"] == 1
    sunday_message = sunday_only["students"][0]["message"]
    assert "יום ראשון" in sunday_message
    assert "יום שני" not in sunday_message

    monday_only = client.get("/api/messages?days=1").json()
    monday_message = monday_only["students"][0]["message"]
    assert "יום שני" in monday_message
    assert "יום ראשון" not in monday_message


def test_messages_day_filter_hides_students_with_nothing_on_the_selected_days(monkeypatch):
    _solve_two_students(monkeypatch)  # S1 and S2 both only have a day-0 window/lesson
    assert client.get("/api/messages?days=2").json()["students"] == []


def test_sending_one_day_does_not_mark_a_different_day_sent(monkeypatch):
    """SPEC §8: "Track it per student per day, so sending Sunday now doesn't mark them as done
    for a later send of Monday.\""""
    _solve_one_student_on_two_days(monkeypatch)

    response = client.post("/api/messages/S1/sent", json={"sent": True, "days": [0]})
    assert response.json()["students"][0]["status"] == "sent"  # Sunday-only view

    monday_only = client.get("/api/messages?days=1").json()
    assert monday_only["students"][0]["status"] == "not_sent"

    full_week = client.get("/api/messages").json()
    assert full_week["students"][0]["status"] == "needs_resend"  # only half of it is sent


def test_sending_both_days_together_marks_the_full_week_sent(monkeypatch):
    _solve_one_student_on_two_days(monkeypatch)
    client.post("/api/messages/S1/sent", json={"sent": True, "days": [0, 1]})
    assert client.get("/api/messages").json()["students"][0]["status"] == "sent"


def test_unmarking_sent_for_one_day_clears_just_that_days_own_separate_mark(monkeypatch):
    _solve_one_student_on_two_days(monkeypatch)
    client.post("/api/messages/S1/sent", json={"sent": True, "days": [0]})
    client.post("/api/messages/S1/sent", json={"sent": True, "days": [1]})

    client.post("/api/messages/S1/sent", json={"sent": False, "days": [0]})

    assert client.get("/api/messages?days=1").json()["students"][0]["status"] == "sent"
    assert client.get("/api/messages?days=0").json()["students"][0]["status"] == "not_sent"


# --- "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16) ------------------------------------------


def test_lock_day_locks_every_lesson_on_that_day(monkeypatch):
    _solve_two_students(monkeypatch)  # S1, S2 both scheduled on day 0

    response = client.post("/api/review/days/0/lock", json={"locked": True})

    assert response.status_code == 200
    body = response.json()
    assert all(lesson["locked"] for lesson in body["lessons"])
    assert body["locked_days"] == [0]
    assert client.get("/api/review").json()["locked_days"] == [0]


def test_unlock_day_clears_every_lesson_on_that_day(monkeypatch):
    _solve_two_students(monkeypatch)
    client.post("/api/review/days/0/lock", json={"locked": True})

    response = client.post("/api/review/days/0/lock", json={"locked": False})

    assert all(not lesson["locked"] for lesson in response.json()["lessons"])
    assert response.json()["locked_days"] == []


def test_lock_day_out_of_range_is_404(monkeypatch):
    _solve_two_students(monkeypatch)
    assert client.post("/api/review/days/99/lock", json={"locked": True}).status_code == 404


def test_lock_day_without_a_solve_result_is_400():
    session.reset()
    assert client.post("/api/review/days/0/lock", json={"locked": True}).status_code == 400


def _set_two_day_two_student_session(monkeypatch):
    """S1 (phone 0500000001) only offers day 0; S2 (phone 0500000002) only offers day 1 -- so
    locking day 0 and re-solving has a genuinely separate, still-unlocked day to fill."""
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2, phone="0500000001",
                    windows=(Window(day=0, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3, phone="0500000002",
                    windows=(Window(day=1, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True


def test_lock_day_then_resolve_keeps_it_exactly_and_still_fills_the_other_day(monkeypatch):
    _set_two_day_two_student_session(monkeypatch)
    client.post("/api/solve")
    _wait_for_solve()
    before = {
        lesson["student_id"]: (lesson["day"], lesson["start"])
        for lesson in client.get("/api/review").json()["lessons"]
    }
    assert set(before) == {"S1", "S2"}

    client.post("/api/review/days/0/lock", json={"locked": True})
    client.post("/api/review/resolve")
    status = _wait_for_solve()

    assert status["status"] == "done"
    after = client.get("/api/review").json()["lessons"]
    s1 = next(lesson for lesson in after if lesson["student_id"] == "S1")
    assert (s1["day"], s1["start"]) == before["S1"]
    assert s1["locked"] is True
    assert any(lesson["student_id"] == "S2" for lesson in after)  # the unlocked day still fills


def test_clear_week_lock_removes_locked_days_and_disk_record(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "WEEK_LOCK_FILE", tmp_path / "week_lock.json")
    _solve_two_students(monkeypatch)
    client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    client.post("/api/review/days/0/lock", json={"locked": True})
    assert (tmp_path / "week_lock.json").exists()

    response = client.post("/api/review/week-lock/clear")

    assert response.json()["locked_days"] == []
    assert not (tmp_path / "week_lock.json").exists()


def _week_routing_fixed_homes_and_mall():
    """Like `build_location_for` (routing.py), but with fixed coordinates and no provider call
    of its own -- `location_for` must register each location's coordinates as a side effect
    (`week.coordinates`), since `build_travel_minutes` (always called by a real solve, win or
    lose) looks them up from there to build its matrix-rect request."""
    week = WeekRouting()

    def location_for(student: Student, place: Place) -> Location:
        location = (
            Location(Place.MALL, key="shared:mall") if place == Place.MALL
            else Location(place, key=f"home:{student.id}")
        )
        week.coordinates[location.key] = (32.0, 34.8)
        return location

    week.location_for = location_for
    return week


def _reupload_two_students(student_ids, phones, windows, names=None):
    """Mimics a newer Base44 export for the same week, with possibly different student IDs --
    `_resolve_locations_eagerly` isn't called (no real provider needed): week_routing is set
    directly, matching the style already used by the day-metrics tests above."""
    if names is None:
        names = ("A", "B", "C")[:len(student_ids)]
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id=sid, name=name, row=i + 2, phone=phone, windows=win,
                    home_address=f"address {name}")
            for i, (sid, name, phone, win) in enumerate(
                zip(student_ids, names, phones, windows, strict=True),
            )
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    session.week_routing = _week_routing_fixed_homes_and_mall()


def test_locked_day_survives_a_restart_and_a_reupload_with_new_student_ids(monkeypatch, tmp_path):
    """SPEC §8: lock -> restart -> re-upload with changed availability. A newer export reuses
    neither S1's nor S2's old ID, but keeps their phones -- the locked lesson must re-attach by
    phone and land back on the same day/time on the very next solve, even though S1's own
    newly-submitted window no longer covers it (flagged, not dropped)."""
    monkeypatch.setattr(main_module, "WEEK_LOCK_FILE", tmp_path / "week_lock.json")
    _set_two_day_two_student_session(monkeypatch)
    client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    client.post("/api/solve")
    _wait_for_solve()
    locked = next(
        lesson for lesson in client.get("/api/review").json()["lessons"]
        if lesson["student_id"] == "S1"
    )
    client.post("/api/review/days/0/lock", json={"locked": True})

    # Simulate a backend restart (all in-memory session state gone) followed by a newer upload
    # for the same week -- new IDs, same phones; S1's own new window no longer covers 08:00.
    session.reset()
    _reupload_two_students(
        student_ids=["NEW-S1", "NEW-S2"], phones=["0500000001", "0500000002"],
        windows=[
            (Window(day=0, start=700, end=800, places=(Place.HOME,)),),
            (Window(day=1, start=480, end=600, places=(Place.HOME,)),),
        ],
    )

    response = client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    report = response.json()["week_lock_report"]
    assert "A" in report["matched"]
    assert "A" in report["availability_changed"]  # new window (700-800) no longer covers 08:00

    client.post("/api/solve")
    status = _wait_for_solve()
    assert status["status"] == "done"
    after = client.get("/api/review").json()["lessons"]
    restored = next(lesson for lesson in after if lesson["student_id"] == "NEW-S1")
    assert (restored["day"], restored["start"]) == (locked["day"], locked["start"])
    assert restored["locked"] is True
    assert any(lesson["student_id"] == "NEW-S2" for lesson in after)


def test_a_different_week_start_never_reattaches_last_weeks_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "WEEK_LOCK_FILE", tmp_path / "week_lock.json")
    _set_two_day_two_student_session(monkeypatch)
    client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    client.post("/api/solve")
    _wait_for_solve()
    client.post("/api/review/days/0/lock", json={"locked": True})

    session.reset()
    _reupload_two_students(
        student_ids=["S1", "S2"], phones=["0500000001", "0500000002"],
        windows=[
            (Window(day=0, start=480, end=600, places=(Place.HOME,)),),
            (Window(day=1, start=480, end=600, places=(Place.HOME,)),),
        ],
    )

    response = client.post("/api/working-hours/week-start", json={"week_start": "2026-12-27"})

    assert response.json()["week_lock_report"] is None
    assert session.locked_days == set()
    assert session.pending_locked_lessons == ()


def test_a_student_missing_from_the_reupload_with_a_mall_lesson_is_restored_anyway(
    monkeypatch, tmp_path,
):
    """A MALL-based lesson needs no address to re-resolve -- so a student entirely absent from
    the newer export can still keep it (SPEC §8: "warn, don't drop the lesson"), unlike a
    HOME-based one (see the unrestorable test below)."""
    monkeypatch.setattr(main_module, "WEEK_LOCK_FILE", tmp_path / "week_lock.json")
    monkeypatch.setattr(main_module, "make_provider", lambda: _FakeProvider())
    session.reset()
    session.places = {}
    session.parsed = ParseResult(
        students=[
            Student(id="S1", name="A", row=2, phone="0500000001",
                    windows=(Window(day=0, start=480, end=600, places=(Place.MALL,)),),
                    home_address="address a"),
            Student(id="S2", name="B", row=3, phone="0500000002",
                    windows=(Window(day=1, start=480, end=600, places=(Place.HOME,)),),
                    home_address="address b"),
        ],
        issues=[],
    )
    session.validation_acknowledged = True
    session.default_working_hours = {0: WorkingRange(0, 24 * 60), 1: WorkingRange(0, 24 * 60)}
    session.working_hours_confirmed = True
    session.driving_tests_confirmed = True
    session.week_routing = _week_routing_fixed_homes_and_mall()
    client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    client.post("/api/solve")
    _wait_for_solve()
    locked = next(
        lesson for lesson in client.get("/api/review").json()["lessons"]
        if lesson["student_id"] == "S1"
    )
    client.post("/api/review/days/0/lock", json={"locked": True})

    # A newer export with S1 gone entirely (didn't resubmit -- already has a locked lesson).
    session.reset()
    _reupload_two_students(
        student_ids=["S2"], phones=["0500000002"], names=["B"],
        windows=[(Window(day=1, start=480, end=600, places=(Place.HOME,)),)],
    )

    response = client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    report = response.json()["week_lock_report"]
    assert "A" in report["missing_restored"]

    client.post("/api/solve")
    status = _wait_for_solve()
    assert status["status"] == "done"
    after = client.get("/api/review").json()["lessons"]
    restored = next(
        lesson for lesson in after
        if lesson["day"] == locked["day"] and lesson["start"] == locked["start"]
    )
    assert restored["pickup"] == "MALL" and restored["locked"] is True


def test_a_student_missing_from_the_reupload_with_a_home_lesson_is_unrestorable(
    monkeypatch, tmp_path,
):
    """Unlike the MALL case above: there is no address left to re-geocode for a HOME-based
    lesson once the student themself is gone from the new export -- CLAUDE.md's "home addresses
    are never persisted" means this one really can only be reported, never kept."""
    monkeypatch.setattr(main_module, "WEEK_LOCK_FILE", tmp_path / "week_lock.json")
    _set_two_day_two_student_session(monkeypatch)
    client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    client.post("/api/solve")
    _wait_for_solve()
    client.post("/api/review/days/0/lock", json={"locked": True})

    session.reset()
    _reupload_two_students(
        student_ids=["S2"], phones=["0500000002"], names=["B"],
        windows=[(Window(day=1, start=480, end=600, places=(Place.HOME,)),)],
    )

    response = client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    report = response.json()["week_lock_report"]
    assert "A" in report["missing_unrestorable"]
    assert session.pending_locked_lessons == ()  # S1's lesson genuinely dropped from this run


def test_sent_message_marks_survive_a_restart_and_reupload_for_the_same_week(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "WEEK_LOCK_FILE", tmp_path / "week_lock.json")
    _set_two_day_two_student_session(monkeypatch)
    client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    client.post("/api/solve")
    _wait_for_solve()
    client.post("/api/messages/S1/sent", json={"sent": True})

    session.reset()
    _reupload_two_students(
        student_ids=["NEW-S1", "NEW-S2"], phones=["0500000001", "0500000002"],
        windows=[
            (Window(day=0, start=480, end=600, places=(Place.HOME,)),),
            (Window(day=1, start=480, end=600, places=(Place.HOME,)),),
        ],
    )
    client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    client.post("/api/solve")
    _wait_for_solve()

    assert client.get("/api/messages").json()["students"][0]["status"] == "sent"


def test_week_lock_file_holds_no_address_or_lesson_type_pii_beyond_phone_and_name(
    monkeypatch, tmp_path,
):
    path = tmp_path / "week_lock.json"
    monkeypatch.setattr(main_module, "WEEK_LOCK_FILE", path)
    _solve_two_students(monkeypatch)
    client.post("/api/working-hours/week-start", json={"week_start": "2026-12-20"})
    client.post("/api/review/days/0/lock", json={"locked": True})

    record = load_week_lock(path)
    assert record.week_start == "2026-12-20"
    assert record.locked_days == (0,)
    for item in record.locked_lessons:
        assert item.pickup in ("HOME", "MALL", "SCHOOL")
        assert item.drop in ("HOME", "MALL", "SCHOOL")


