"""Tests for the FastAPI app's session endpoints (SPEC §2, M4 step 2): upload and validation.
No real geocoding/solve wiring here yet -- those are later steps."""

from pathlib import Path

from fastapi.testclient import TestClient

from scheduler.main import app
from scheduler.session import session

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
            "severity", "code", "row", "column", "student_id", "detail", "dropped",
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


def test_requests_default_to_one_standard_lesson_and_every_window_enabled():
    _upload_fixture()
    body = client.get("/api/requests").json()
    first = next(s for s in body["students"] if s["id"] == "S001")
    assert first["lesson_types"] == ["STANDARD"]
    assert first["windows"]
    assert all(w["enabled"] for w in first["windows"])


def test_requests_list_matches_upload_order_not_alphabetised():
    _upload_fixture()
    body = client.get("/api/requests").json()
    assert [s["id"] for s in body["students"]] == [s.id for s in session.parsed.students]


def test_set_requests_changes_count_and_type():
    _upload_fixture()
    response = client.post("/api/requests/S001", json={"lesson_types": ["STANDARD", "DOUBLE"]})
    assert response.json()["lesson_types"] == ["STANDARD", "DOUBLE"]
    assert client.get("/api/requests").json()["students"][0]["lesson_types"] == [
        "STANDARD", "DOUBLE",
    ]


def test_set_requests_rejects_more_than_three():
    _upload_fixture()
    response = client.post(
        "/api/requests/S001", json={"lesson_types": ["STANDARD"] * 4},
    )
    assert response.status_code == 422


def test_set_requests_for_an_unknown_student_is_404():
    _upload_fixture()
    response = client.post("/api/requests/NOPE", json={"lesson_types": ["STANDARD"]})
    assert response.status_code == 404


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


def test_a_new_upload_clears_requests_and_window_toggles():
    _upload_fixture()
    client.post("/api/requests/S001", json={"lesson_types": ["DOUBLE"]})
    client.post("/api/requests/S001/windows/0/toggle", json={"enabled": False})

    _upload_fixture()  # fresh "next week" upload

    body = client.get("/api/requests").json()
    first = next(s for s in body["students"] if s["id"] == "S001")
    assert first["lesson_types"] == ["STANDARD"]
    assert all(w["enabled"] for w in first["windows"])


def test_working_hours_start_empty_and_unconfirmed():
    session.reset()
    body = client.get("/api/working-hours").json()
    assert body == {"working_hours": {}, "confirmed": False}


def test_set_working_hours_stores_ranges_per_day():
    session.reset()
    response = client.post(
        "/api/working-hours",
        json={"working_hours": {"0": [{"start": 480, "end": 720}], "5": []}},
    )
    body = response.json()
    assert body["working_hours"]["0"] == [{"start": 480, "end": 720}]
    assert body["working_hours"]["5"] == []
    assert body["confirmed"] is False


def test_set_working_hours_rejects_end_before_start():
    response = client.post(
        "/api/working-hours",
        json={"working_hours": {"0": [{"start": 720, "end": 480}]}},
    )
    assert response.status_code == 422


def test_set_working_hours_rejects_an_out_of_range_day():
    response = client.post(
        "/api/working-hours",
        json={"working_hours": {"6": [{"start": 480, "end": 720}]}},
    )
    assert response.status_code == 422


def test_confirm_working_hours():
    client.post("/api/working-hours", json={"working_hours": {"0": [{"start": 480, "end": 720}]}})
    response = client.post("/api/working-hours/confirm")
    assert response.json()["confirmed"] is True
    assert client.get("/api/working-hours").json()["confirmed"] is True


def test_changing_working_hours_after_confirming_requires_reconfirmation():
    client.post("/api/working-hours", json={"working_hours": {"0": [{"start": 480, "end": 720}]}})
    client.post("/api/working-hours/confirm")

    response = client.post(
        "/api/working-hours", json={"working_hours": {"0": [{"start": 480, "end": 600}]}},
    )

    assert response.json()["confirmed"] is False


def test_working_hours_survive_a_fresh_upload_but_confirmation_does_not():
    client.post("/api/working-hours", json={"working_hours": {"0": [{"start": 480, "end": 720}]}})
    client.post("/api/working-hours/confirm")

    _upload_fixture()  # a fresh "next week" upload

    body = client.get("/api/working-hours").json()
    assert body["working_hours"]["0"] == [{"start": 480, "end": 720}]  # pre-filled, kept
    assert body["confirmed"] is False  # but must be reconfirmed
