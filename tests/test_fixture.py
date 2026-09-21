"""Guards the anonymised fixture that later parser/solver tests depend on.

The full parse contract (25 students / 74 windows / 84 options) is tested in M1.
This only checks the file is present, readable, and contains no obvious real data.
"""

import re
from pathlib import Path

import openpyxl

FIXTURE = Path(__file__).parent / "fixtures" / "sample_week_anonymized.xlsx"


def _rows():
    sheet = openpyxl.load_workbook(FIXTURE, read_only=True).worksheets[0]
    rows = list(sheet.iter_rows(values_only=True))
    header, data = rows[0], rows[1:]
    return header, data


def _column(name):
    header, data = _rows()
    index = header.index(name)
    return [row[index] for row in data]


def test_fixture_has_25_students():
    _, data = _rows()
    assert len(data) == 25


def test_fixture_required_headers_present():
    header, _ = _rows()
    required = {"שם התלמיד", "יום ראשון", "יום שישי", "מזהה תלמיד"}
    assert required <= set(header)


def test_fixture_contact_details_are_fake():
    assert all(re.fullmatch(r"student\d+@example\.com", e) for e in _column("אימייל"))
    assert all(re.fullmatch(r"050-00000\d\d", p) for p in _column("טלפון"))
    assert all(re.fullmatch(r"תלמיד \d+", n) for n in _column("שם התלמיד"))
