"""End-to-end check for scripts/compare_manual_schedule.py: no network (a fake GeoProvider
stands in for Google/ORS), small time budget. Uses the anonymized fixture, never real data."""

import sys
from datetime import date
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

import compare_manual_schedule as cms  # noqa: E402

from scheduler.geo import GeoResult, MatrixResult  # noqa: E402
from scheduler.geo_quality import Verdict  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "sample_week_anonymized.xlsx"

# S001's own window (from the fixture): day 3 (Wednesday), 08:00-13:30, HOME only. 2026-11-04 is
# a Wednesday in the same week as the real availability file this tool was built to check
# (זמינות_2026-11-01.xlsx, a Sunday) -- any Wednesday works equally well for this test.
_WEDNESDAY = date(2026, 11, 4)


class _FakeProvider:
    """geocode()/place_details()/matrix_rect(): no network, deterministic."""

    def geocode(self, text):
        return [GeoResult(lat=32.0, lng=34.8)]

    def place_details(self, place_id):
        return GeoResult(lat=32.0, lng=34.8, place_id=place_id)

    def matrix_rect(self, origins, destinations):
        durations = [[60.0 for _ in destinations] for _ in origins]
        return MatrixResult(
            durations_s=durations, distances_m=None,
            snapped_m=[None] * len(origins), elapsed_s=0.0,
        )

    def matrix(self, points):
        raise NotImplementedError


def _write_manual_schedule(path: Path, rows: list[tuple]) -> None:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(cms.HEADER)
    for row in rows:
        sheet.append(row)
    workbook.save(path)


def test_a_legal_manual_schedule_has_no_issues_and_reruns_the_hint(tmp_path, monkeypatch):
    # The fake provider's geocode result carries none of the real precision fields
    # classify_home() would normally judge -- force "OK" the same way test_main.py does for
    # its own fake-provider solves.
    monkeypatch.setattr("scheduler.routing.classify_home", lambda address, results: Verdict("OK"))
    manual_path = tmp_path / "manual.xlsx"
    _write_manual_schedule(manual_path, [
        (_WEDNESDAY.isoformat(), "08:00", "09:00", "תלמיד 01", "שיעור וחצי", "בית", "בית"),
    ])

    result = cms.main(
        ["--roster", str(FIXTURE), "--manual", str(manual_path), "--time-limit", "5"],
        provider=_FakeProvider(), places={},
    )

    assert result["issues"] == []
    assert result["skipped"] == []
    assert result["manual_stats"].total_lessons == 1
    assert result["manual_stats"].standard_count == 1
    assert result["hint_result"] is not None  # clean schedule -- the hinted rerun did happen


def test_a_schedule_breaking_the_students_window_is_reported(tmp_path):
    manual_path = tmp_path / "manual.xlsx"
    # S001's only day-3 window starts at 08:00 -- 06:00-07:00 falls entirely outside it.
    _write_manual_schedule(manual_path, [
        (_WEDNESDAY.isoformat(), "06:00", "07:00", "תלמיד 01", "שיעור וחצי", "בית", "בית"),
    ])

    result = cms.main(
        ["--roster", str(FIXTURE), "--manual", str(manual_path), "--time-limit", "5"],
        provider=_FakeProvider(), places={},
    )

    codes = {issue.code for issue in result["issues"]}
    assert "H1_WINDOW" in codes
    assert result["hint_result"] is None  # rule violations -- no hint rerun


def test_an_unknown_student_name_is_skipped_not_crashed(tmp_path):
    manual_path = tmp_path / "manual.xlsx"
    _write_manual_schedule(manual_path, [
        (_WEDNESDAY.isoformat(), "08:00", "09:00", "לא קיים בכלל", "שיעור וחצי", "בית", "בית"),
    ])

    result = cms.main(
        ["--roster", str(FIXTURE), "--manual", str(manual_path), "--time-limit", "5"],
        provider=_FakeProvider(), places={},
    )

    assert len(result["skipped"]) == 1
    assert "not found" in result["skipped"][0]
    assert result["manual_stats"].total_lessons == 0


def test_reads_manual_schedule_rows_from_a_filled_template(tmp_path):
    manual_path = tmp_path / "manual.xlsx"
    _write_manual_schedule(manual_path, [
        (_WEDNESDAY.isoformat(), "08:00", "09:00", "תלמיד 01", "שיעור וחצי", "בית", "בית"),
        (_WEDNESDAY.isoformat(), "09:00", "10:20", "תלמיד 01", "שיעור כפול", "בית", "קניון איילון"),
    ])

    rows = cms.read_manual_schedule(manual_path)

    assert len(rows) == 2
    assert rows[0].day == 3  # Wednesday
    assert rows[0].start == 480
    assert rows[1].lesson_type_text == "שיעור כפול"


def test_missing_column_in_manual_schedule_raises_a_clear_error(tmp_path):
    manual_path = tmp_path / "manual.xlsx"
    workbook = openpyxl.Workbook()
    workbook.active.append(("תאריך", "שעת התחלה"))  # missing columns
    workbook.save(manual_path)

    with pytest.raises(ValueError, match="missing column"):
        cms.read_manual_schedule(manual_path)


def test_a_lesson_outside_submitted_availability_is_a_late_addition(tmp_path):
    manual_path = tmp_path / "manual.xlsx"
    # S001's only day-3 window starts at 08:00 -- 06:00-07:00 falls entirely outside it, so
    # this is a late addition, not a rule violation to flag via validate().
    _write_manual_schedule(manual_path, [
        (_WEDNESDAY.isoformat(), "06:00", "07:00", "תלמיד 01", "שיעור וחצי", "בית", "בית"),
    ])

    result = cms.main(
        ["--roster", str(FIXTURE), "--manual", str(manual_path), "--time-limit", "5"],
        provider=_FakeProvider(), places={},
    )

    assert len(result["late_additions"]) == 1
    assert result["manual_stats"].total_lessons == 0  # excluded from the count comparison
