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
