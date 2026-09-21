"""Excel input parser (SPEC §4).

Reads the first sheet, finds columns by header text, and turns availability cells into
windows. Problems are reported as issues; the parser never raises on bad content, and
issue messages never contain names, contact details, addresses or cell text.
"""

import re
from io import BytesIO
from os import PathLike
from typing import BinaryIO

import openpyxl

from scheduler.models import (
    DAY_HEADERS,
    Issue,
    ParseResult,
    Place,
    Severity,
    Student,
    Window,
)

COL_NAME = "שם התלמיד"
COL_ID = "מזהה תלמיד"
COL_REQUESTS = "בקשות מיוחדות"
COL_EMAIL = "אימייל"
COL_PHONE = "טלפון"
COL_ADDRESS = "כתובת בית"
COL_SCHOOL = "בית ספר"

REQUIRED_HEADERS = (COL_NAME, *DAY_HEADERS, COL_ID)
KNOWN_HEADERS = (*REQUIRED_HEADERS, COL_REQUESTS, COL_EMAIL, COL_PHONE, COL_ADDRESS, COL_SCHOOL)

TAGS = {"בית": Place.HOME, "קניון איילון": Place.MALL, "בית הספר": Place.SCHOOL}

# Invisible direction marks and BOM that Excel exports and copy-paste can leave in text.
_INVISIBLE = dict.fromkeys(map(ord, "‎‏‪‫‬‭‮"
                               "⁦⁧⁨⁩﻿"))

_WINDOW = re.compile(r"(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})\s*\(([^)]*)\)")

_MAX_TAG_ECHO = 30


def _clean(text: str) -> str:
    return text.translate(_INVISIBLE).replace(" ", " ")


def _header_key(value: object) -> str:
    return " ".join(_clean(str(value)).split())


def _text(value: object) -> str | None:
    """Optional text field: trimmed, blank becomes None."""
    if value is None:
        return None
    return _clean(str(value)).strip() or None


def _student_id(value: object) -> str | None:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return _text(value)


def _clock(hours: str, minutes: str) -> int | None:
    h, m = int(hours), int(minutes)
    if m > 59 or h > 24 or (h == 24 and m != 0):
        return None
    return h * 60 + m


def _load_first_sheet(source: str | PathLike | bytes | BinaryIO):
    if isinstance(source, bytes):
        source = BytesIO(source)
    workbook = openpyxl.load_workbook(source, data_only=True)
    return workbook.worksheets[0]


def parse_workbook(source: str | PathLike | bytes | BinaryIO) -> ParseResult:
    try:
        sheet = _load_first_sheet(source)
        rows = [(number, list(row)) for number, row in
                enumerate(sheet.iter_rows(values_only=True), start=1)]
    except Exception:  # openpyxl raises many types for corrupt files; never echo their text
        return ParseResult([], [Issue(Severity.ERROR, "FILE_UNREADABLE")])

    rows = [(n, r) for n, r in rows if any(c is not None and str(c).strip() for c in r)]
    if not rows:
        return ParseResult([], [Issue(Severity.ERROR, "EMPTY_SHEET")])

    issues: list[Issue] = []
    header_row, *data_rows = rows
    columns: dict[str, int] = {}
    for index, value in enumerate(header_row[1]):
        if value is None:
            continue
        key = _header_key(value)
        if key in columns and key in KNOWN_HEADERS:
            issues.append(Issue(Severity.WARNING, "DUPLICATE_COLUMN", header_row[0], key,
                                dropped="column"))
        else:
            columns.setdefault(key, index)

    missing = [h for h in REQUIRED_HEADERS if h not in columns]
    if missing:
        issues += [Issue(Severity.ERROR, "MISSING_COLUMN", header_row[0], h) for h in missing]
        return ParseResult([], issues)

    def cell(row: list, header: str):
        index = columns.get(header)
        return row[index] if index is not None and index < len(row) else None

    keyed: list[tuple[int, str, list]] = []
    for number, row in data_rows:
        student_id = _student_id(cell(row, COL_ID))
        if student_id is None:
            issues.append(Issue(Severity.ERROR, "MISSING_ID", number, COL_ID, dropped="student"))
        else:
            keyed.append((number, student_id, row))

    seen: dict[str, int] = {}
    for _, student_id, _ in keyed:
        seen[student_id] = seen.get(student_id, 0) + 1
    duplicates = {sid for sid, count in seen.items() if count > 1}

    students: list[Student] = []
    for number, student_id, row in keyed:
        if student_id in duplicates:
            issues.append(Issue(Severity.ERROR, "DUPLICATE_ID", number, COL_ID, student_id,
                                dropped="student"))
            continue
        students.append(_parse_student(number, student_id, row, cell, issues))
    return ParseResult(students, issues)


def _parse_student(number, student_id, row, cell, issues) -> Student:
    windows: list[Window] = []
    for day, header in enumerate(DAY_HEADERS):
        windows += _parse_availability(cell(row, header), day, header, number, student_id, issues)

    student = Student(
        id=student_id,
        name=_text(cell(row, COL_NAME)) or "",
        row=number,
        windows=tuple(windows),
        special_requests=_text(cell(row, COL_REQUESTS)),
        email=_text(cell(row, COL_EMAIL)),
        phone=_text(cell(row, COL_PHONE)),
        home_address=_text(cell(row, COL_ADDRESS)),
        school_text=_text(cell(row, COL_SCHOOL)),
    )

    places = {p for w in student.windows for p in w.places}
    if not student.windows:
        issues.append(Issue(Severity.WARNING, "NO_AVAILABILITY", number, student_id=student_id))
    if Place.HOME in places and student.home_address is None:
        issues.append(Issue(Severity.WARNING, "MISSING_ADDRESS", number, COL_ADDRESS, student_id))
    if Place.SCHOOL in places and student.school_text is None:
        issues.append(Issue(Severity.WARNING, "MISSING_SCHOOL", number, COL_SCHOOL, student_id))
    return student


def _parse_availability(value, day, header, number, student_id, issues) -> list[Window]:
    if value is None:
        return []

    def problem(code: str, detail: str = "", dropped: str | None = None) -> None:
        issues.append(Issue(Severity.ERROR, code, number, header, student_id, detail, dropped))

    if not isinstance(value, str):
        problem("UNPARSEABLE_TEXT", "not a text cell", "text")
        return []

    text = _clean(value)
    if _WINDOW.sub(" ", text).strip():
        # Report only that something was left over, never the text itself
        problem("UNPARSEABLE_TEXT", "text outside the HH:MM-HH:MM (place) format", "text")

    windows: list[Window] = []
    for match in _WINDOW.finditer(text):
        start = _clock(match[1], match[2])
        end = _clock(match[3], match[4])
        if start is None or end is None:
            problem("BAD_TIME", dropped="window")
            continue
        if end <= start:
            problem("END_BEFORE_START", dropped="window")
            continue

        places: list[Place] = []
        unknown: list[str] = []
        raw_tags = [" ".join(tag.split()) for tag in match[5].split(",")]
        for tag in filter(None, raw_tags):
            place = TAGS.get(tag)
            if place is None:
                unknown.append(tag[:_MAX_TAG_ECHO])
            elif place not in places:
                places.append(place)
        if not any(raw_tags):
            problem("EMPTY_TAG", dropped="window")
        # An unknown tag costs only that tag, unless it was the window's last option
        for tag in unknown:
            problem("UNKNOWN_TAG", tag, "tag" if places else "window")
        if places:
            windows.append(Window(day, start, end, tuple(places)))
    return windows
