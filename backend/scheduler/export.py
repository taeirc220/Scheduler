"""The Excel export (SPEC §10, M5): the one artifact the instructor actually sends students --
everything upstream (parsing, solving, review) only ever produces an in-memory schedule.
`build_workbook` is pure (every input explicit, no session reads) so it can be tested without
the API; `main.py`'s `/api/export` endpoint is the only caller that touches `session`.
"""

import io
from datetime import date, timedelta

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.page import PageMargins
from openpyxl.worksheet.pagebreak import Break
from openpyxl.worksheet.worksheet import Worksheet

from scheduler.day_metrics import WeekMetrics, compute_week_metrics
from scheduler.models import (
    DAY_HEADERS,
    DrivingTest,
    InternalTest,
    Lesson,
    LessonType,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    SolveResult,
    Student,
)
from scheduler.places import PlaceEntry
from scheduler.routing import INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME, HomeResolution
from scheduler.rules import TravelMinutes, internal_test_option_for_lesson, transfer_info

# Bare day names (no "יום" prefix -- that's its own column), Sunday first, matching DAY_HEADERS'
# own order (SPEC §4).
_DAY_NAMES = ("ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי")

# Added 2026-11-30: light, readable row fills marking driving-test and internal-test rows,
# consistent across every sheet that lists lessons by row (weekly, by-student, print view).
_DRIVING_TEST_FILL = PatternFill(start_color="FFFFF2CC", end_color="FFFFF2CC", fill_type="solid")
_INTERNAL_TEST_FILL = PatternFill(start_color="FFE6D9F2", end_color="FFE6D9F2", fill_type="solid")


def _apply_row_fill(
    sheet: Worksheet, row: int, min_col: int, max_col: int, fill: PatternFill,
) -> None:
    for col in range(min_col, max_col + 1):
        sheet.cell(row=row, column=col).fill = fill


def _write_test_legend(sheet: Worksheet, start_column: int) -> None:
    """A small legend (SPEC §10, added 2026-11-30) naming what the two row colors mean --
    both swatches in the header row itself (never a row of their own), a couple of columns past
    the real table, so they can't shift the data rows' own row numbers or be mistaken for one."""
    driving_cell = sheet.cell(row=1, column=start_column, value="טסט נהיגה")
    driving_cell.fill = _DRIVING_TEST_FILL
    internal_cell = sheet.cell(row=1, column=start_column + 2, value="שיעור כפול + טסט פנימי")
    internal_cell.fill = _INTERNAL_TEST_FILL


_PLACE_FALLBACK = {Place.HOME: "בית", Place.MALL: "קניון איילון", Place.SCHOOL: "בית הספר"}
_LESSON_TYPE_LABELS = {
    "STANDARD": "שיעור וחצי", "DOUBLE": "שיעור כפול", "INTERNAL_TEST": "שיעור כפול + טסט פנימי",
}


def _driving_test_label(student_ids: tuple[str, ...] | list[str]) -> str:
    """A driving-test block's own display label (SPEC §6.5, added 2026-12-04, instructor
    report): names the 1-2 real pre-test lessons riding along with the test itself, distinct
    from "טסט פנימי" (`_LESSON_TYPE_LABELS["INTERNAL_TEST"]`), an unrelated feature."""
    return "טסט + שיעור בודד" if len(student_ids) == 1 else "טסט + 2 שיעורים בודדים"

# Mirrors frontend/src/reasonLabels.ts exactly (SPEC §7) -- duplicated, not shared, since one is
# TypeScript and one is Python.
_REASON_LABELS = {
    "NO_AVAILABILITY": "לא הציע זמינות כלל",
    "WINDOW_TOO_SHORT": "כל החלונות שהציע קצרים מכדי להכיל שיעור",
    "ADDRESS_MISSING_OR_FAILED": "כתובת הבית חסרה או לא אומתה",
    "PLACE_UNRESOLVED": "מקום (קניון או בית ספר) לא זוהה ברשימת המקומות",
    "LOCATION_UNVERIFIED": "מיקום לא אומת",
    "OUTSIDE_WORKING_HOURS": "כל האפשרויות יוצאות משעות העבודה",
    "NO_FREE_SLOT": "לא נשאר מקום פנוי בשעות שהגיש/ה",
    # SPEC §6.2 (2026-11-16): the cost-aware objective's own version of NO_FREE_SLOT -- a legal
    # slot existed, but its driving/waiting/lateness cost outweighed the lesson's own value.
    "NOT_WORTH_THE_COST": "נמצאה אפשרות, אבל הנסיעה וההמתנה שהיא גוררת לא הצדיקו את השיעור הזה",
    # SPEC §8 (added 2026-11-30): set only by accepting a long-break suggestion on the Review
    # screen -- a manual removal, never a solver decision.
    "REMOVED_TO_COMPACT_DAY": "הוסר כדי לקבץ את היום",
}
_DETAIL_LABELS = {"mall": "קניון", "school": "בית ספר"}

_WEEKLY_HEADER = (
    "תאריך", "יום", "שעת התחלה", "שעת סיום", "תלמיד/ה", "סוג שיעור", "איסוף", "הורדה",
    "מחובר/החלפה במקום/נפרד", "הסעת התלמיד הקודם (דק')", "נסיעה לבד לפני האיסוף (דק')",
)

# Three handover states (SPEC §6.1/H2, added 2026-11-25): mirrors rules.py's TRANSFER_CHAINED/
# TRANSFER_HANDOVER/TRANSFER_SOLO.
_TRANSFER_LABELS = {"CHAINED": "מחובר", "HANDOVER": "החלפה במקום", "SOLO": "נפרד"}


def _format_time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _place_display(location: Location, places_by_id: dict[str, PlaceEntry]) -> str:
    """The specific place a pickup/drop-off means to the instructor (not just its type):
    a school's own name, the mall's name, or "בית" for a home -- never the student's actual
    home address (CLAUDE.md: home addresses are never persisted, and aren't shown here either,
    even transiently in an exported file)."""
    if location.place == Place.HOME:
        return _PLACE_FALLBACK[Place.HOME]
    place_id = location.key.split(":", 1)[1]
    entry = places_by_id.get(place_id)
    if entry is not None and entry.aliases:
        return entry.aliases[0]
    return _PLACE_FALLBACK[location.place]


def _highlight_long_solo_drive(cell, value: float | str, settings: Settings) -> None:
    """SPEC §10 (added 2026-11-26): a solo drive longer than long_solo_drive_minutes is
    highlighted in red -- display only, never a rule."""
    if isinstance(value, (int, float)) and value > settings.long_solo_drive_minutes:
        cell.font = Font(color="FFCC0000", bold=True)


def _transfer_columns(
    prev: Lesson | None, curr: Lesson, settings: Settings, travel_minutes: TravelMinutes,
) -> tuple[str, float | str, float | str]:
    """The three display columns for one consecutive pair (SPEC §6.1/H2, added 2026-11-25),
    replacing the old single, ambiguous "זמן מעבר" figure (which showed 0 for a same-place
    handover exactly as it would for a true zero-distance solo drive). Empty strings, not
    `None`, so openpyxl writes a blank cell rather than the literal word "None". `prev=None`
    (a day's first lesson) has nothing to show at all."""
    if prev is None:
        return "", "", ""
    kind, chained_minutes, solo_minutes = transfer_info(prev, curr, settings, travel_minutes)
    label = _TRANSFER_LABELS[kind]
    return (
        label,
        chained_minutes if chained_minutes is not None else "",
        solo_minutes if solo_minutes is not None else "",
    )


def _by_day_sorted(schedule: Schedule) -> dict[int, list[Lesson]]:
    """Maps day -> lessons sorted by start time. Returned as a dict ordered by day (0 = Sunday
    first), not by first appearance in `schedule.lessons`, so callers that iterate `.values()`
    get the sheet in chronological order without having to re-sort the keys themselves."""
    by_day: dict[int, list[Lesson]] = {}
    for lesson in schedule.lessons:
        by_day.setdefault(lesson.day, []).append(lesson)
    return {
        day: sorted(by_day[day], key=lambda lesson: lesson.start) for day in sorted(by_day)
    }


def _weekly_row(
    lesson: Lesson, transfer_columns: tuple[str, float | str, float | str], week_start: date,
    students_by_id: dict[str, Student], places_by_id: dict[str, PlaceEntry],
    internal_tests_by_student: dict[str, InternalTest] | None = None,
    settings: Settings | None = None, meeting_point: Location | None = None,
    travel_minutes: TravelMinutes | None = None,
) -> tuple:
    student = students_by_id.get(lesson.student_id)
    name = student.name if student is not None else lesson.student_id
    type_label = _LESSON_TYPE_LABELS[lesson.lesson_type.value]
    if internal_tests_by_student is not None and settings is not None:
        type_label += _internal_test_detail(
            lesson, internal_tests_by_student, settings, meeting_point, travel_minutes,
        )
    return (
        week_start + timedelta(days=lesson.day),
        DAY_HEADERS[lesson.day].removeprefix("יום "),
        _format_time(lesson.start),
        _format_time(lesson.end),
        name,
        type_label,
        _place_display(lesson.pickup, places_by_id),
        _place_display(lesson.drop, places_by_id),
        *transfer_columns,
    )


_HAS_TEST_NOTE = "טסט השבוע"

# The meeting point's short form for an inline detail (the full display name already carries
# the city, too long to repeat on every session row) -- "טבנקין 37" out of "טבנקين 37, תל אביב".
_MEETING_POINT_SHORT = INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME.split(",")[0]


def _internal_test_detail(
    lesson: Lesson, internal_tests_by_student: dict[str, InternalTest], settings: Settings,
    meeting_point: Location | None, travel_minutes: TravelMinutes | None,
) -> str:
    """The internal test's own fixed time, e.g. "טסט ב-15:00, טבנקין 37" (SPEC §6.7, added
    2026-11-30) -- the session row's own start/end is the whole block (pre-test lessons plus the
    test plus the drive back), not the test's own moment, so without this the instructor would
    have to re-derive the test time by hand on every sheet that lists it."""
    if lesson.lesson_type != LessonType.INTERNAL_TEST:
        return ""
    internal_test = internal_tests_by_student.get(lesson.student_id)
    if internal_test is None or travel_minutes is None:
        return ""
    option = internal_test_option_for_lesson(
        internal_test, lesson, settings, meeting_point, travel_minutes,
    )
    if option is None:
        return ""
    return f" (טסט ב-{_format_time(option.test_start)}, {_MEETING_POINT_SHORT})"


def _test_row(
    test: DrivingTest, settings: Settings, week_start: date, students_by_id: dict[str, Student],
) -> tuple:
    """A driving-test block as one weekly-sheet row (SPEC §6.x), both students named together
    -- never split into two rows, since it's one physical event, not two lessons."""
    names = ", ".join(
        students_by_id[sid].name if sid in students_by_id else sid for sid in test.student_ids
    )
    mall = _PLACE_FALLBACK[Place.MALL]
    return (
        week_start + timedelta(days=test.day),
        DAY_HEADERS[test.day].removeprefix("יום "),
        _format_time(test.block_start(settings)),
        _format_time(test.block_end(settings)),
        names,
        _driving_test_label(test.student_ids),
        mall,
        mall,
        "נפרד",
        "",
        "",
    )


def _write_header(sheet: Worksheet, header: tuple) -> None:
    sheet.append(header)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    sheet.sheet_view.rightToLeft = True
    sheet.freeze_panes = "A2"
    for index, title in enumerate(header, start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = max(
            12, min(40, len(str(title)) + 4),
        )


def _weekly_sheet(
    workbook: Workbook, schedule: Schedule, settings: Settings, travel_minutes: TravelMinutes,
    week_start: date, students_by_id: dict[str, Student], places_by_id: dict[str, PlaceEntry],
    driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
) -> None:
    sheet = workbook.active
    sheet.title = "לו\"ז שבועי"
    _write_header(sheet, _WEEKLY_HEADER)
    _write_test_legend(sheet, start_column=len(_WEEKLY_HEADER) + 2)
    internal_tests_by_student = {test.student_id: test for test in internal_tests}
    # Each driving test's leg calculation stays within its own day's *lessons* only (unaffected
    # by a test landing in between) -- the test row itself is merged in afterward, purely by
    # chronological position, not treated as a neighbour for any lesson's own leg.
    rows: list[tuple[int, int, tuple, str]] = []
    for lessons in _by_day_sorted(schedule).values():
        for index, lesson in enumerate(lessons):
            prev = lessons[index - 1] if index > 0 else None
            transfer_columns = _transfer_columns(prev, lesson, settings, travel_minutes)
            row = _weekly_row(
                lesson, transfer_columns, week_start, students_by_id, places_by_id,
                internal_tests_by_student, settings, internal_test_meeting_point, travel_minutes,
            )
            kind = "internal" if lesson.lesson_type == LessonType.INTERNAL_TEST else ""
            rows.append((lesson.day, lesson.start, row, kind))
    for test in driving_tests:
        rows.append((
            test.day, test.block_start(settings),
            _test_row(test, settings, week_start, students_by_id), "driving",
        ))
    rows.sort(key=lambda entry: (entry[0], entry[1]))
    for _day, _start, row, kind in rows:
        sheet.append(row)
        _highlight_long_solo_drive(sheet.cell(row=sheet.max_row, column=11), row[-1], settings)
        if kind == "driving":
            _apply_row_fill(sheet, sheet.max_row, 1, len(_WEEKLY_HEADER), _DRIVING_TEST_FILL)
        elif kind == "internal":
            _apply_row_fill(sheet, sheet.max_row, 1, len(_WEEKLY_HEADER), _INTERNAL_TEST_FILL)
    for row in sheet.iter_rows(min_row=2, min_col=1, max_col=1):
        row[0].number_format = "DD/MM/YYYY"


def _by_student_sheet(
    workbook: Workbook, schedule: Schedule, settings: Settings, travel_minutes: TravelMinutes,
    unscheduled_by_student: dict[str, str], week_start: date, students: list[Student],
    places_by_id: dict[str, PlaceEntry], test_student_ids: frozenset[str] = frozenset(),
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
) -> None:
    sheet = workbook.create_sheet("לפי תלמיד")
    _write_header(sheet, (*_WEEKLY_HEADER, "הערה"))
    internal_tests_by_student = {test.student_id: test for test in internal_tests}

    by_day = _by_day_sorted(schedule)
    transfer_by_lesson: dict[int, tuple[str, float | str, float | str]] = {}
    for lessons in by_day.values():
        for index, lesson in enumerate(lessons):
            prev = lessons[index - 1] if index > 0 else None
            transfer_by_lesson[id(lesson)] = _transfer_columns(
                prev, lesson, settings, travel_minutes,
            )
    students_by_id = {s.id: s for s in students}

    rows: list[tuple] = []
    for student in sorted(students, key=lambda s: s.name):
        lessons = sorted(
            (lesson for lesson in schedule.lessons if lesson.student_id == student.id),
            key=lambda lesson: (lesson.day, lesson.start),
        )
        if not lessons:
            # SPEC §6.x: a test student with no regular lessons this week isn't a scheduling
            # failure -- "טסט השבוע", never the generic "not scheduled" note.
            note = (
                _HAS_TEST_NOTE if student.id in test_student_ids
                else f"לא שובץ: {unscheduled_by_student.get(student.id, '')}"
            )
            rows.append((None, "", "", "", student.name, "", "", "", "", "", "", note, False))
            continue
        for lesson in lessons:
            row = _weekly_row(
                lesson, transfer_by_lesson[id(lesson)], week_start, students_by_id, places_by_id,
                internal_tests_by_student, settings, internal_test_meeting_point, travel_minutes,
            )
            rows.append((
                *row, "", lesson.lesson_type == LessonType.INTERNAL_TEST,
            ))
    for row in rows:
        *row, is_internal_test = row
        sheet.append(tuple(row))
        _highlight_long_solo_drive(sheet.cell(row=sheet.max_row, column=11), row[10], settings)
        if is_internal_test:
            _apply_row_fill(sheet, sheet.max_row, 1, len(_WEEKLY_HEADER) + 1, _INTERNAL_TEST_FILL)
    for row in sheet.iter_rows(min_row=2, min_col=1, max_col=1):
        if row[0].value is not None:
            row[0].number_format = "DD/MM/YYYY"


def _unscheduled_sheet(
    workbook: Workbook, result: SolveResult, students_by_id: dict[str, Student],
) -> None:
    sheet = workbook.create_sheet("לא שובצו")
    _write_header(sheet, ("תלמיד/ה", "סיבה", "פירוט"))
    # SPEC §6.x: a driving-test student with no regular lessons is never a failure to list
    # here -- they're shown as "טסט השבוע" elsewhere (the weekly sheet's own row, and the
    # by-student sheet's note), not alongside a genuine scheduling problem.
    failures = [item for item in result.unscheduled if item.reason != "HAS_TEST"]
    if not failures:
        sheet.append(("", "כל התלמידים שובצו", ""))
        return
    name_and_reason: list[str] = []
    for item in failures:
        student = students_by_id.get(item.student_id)
        name = student.name if student is not None else item.student_id
        reason = _REASON_LABELS.get(item.reason, item.reason)
        detail = _DETAIL_LABELS.get(item.detail, item.detail)
        sheet.append((name, reason, detail))
        name_and_reason.append(f"{name} ({reason})")

    # SPEC §6.6: a prominent note above the header, naming everyone -- not just a row buried in
    # the table below, which the instructor could otherwise miss.
    names = ", ".join(name_and_reason)
    sheet.insert_rows(1)
    note_cell = sheet.cell(row=1, column=1, value=f"{len(failures)} תלמידים ללא שיעור: {names}")
    note_cell.font = Font(bold=True)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=3)
    sheet.freeze_panes = "A3"


def _messages_sheet(
    workbook: Workbook, schedule: Schedule, settings: Settings, week_start: date,
    students: list[Student], places_by_id: dict[str, PlaceEntry],
    driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
    travel_minutes: TravelMinutes | None = None,
    meeting_point: Location | None = None,
) -> None:
    """A ready-to-copy Hebrew message per student listing their lessons this week -- the
    instructor sends these manually (SPEC §8's Q14 decision: v1 never sends anything itself).
    A driving-test student's message gets a test line too (SPEC §6.x), even on a week where
    that's the only thing in it."""
    sheet = workbook.create_sheet("הודעות")
    _write_header(sheet, ("תלמיד/ה", "הודעה"))
    sheet.column_dimensions["B"].width = 60
    by_day = _by_day_sorted(schedule)
    tests_by_student: dict[str, DrivingTest] = {
        sid: test for test in driving_tests for sid in test.student_ids
    }
    internal_tests_by_student: dict[str, InternalTest] = {
        test.student_id: test for test in internal_tests
    }
    for student in sorted(students, key=lambda s: s.name):
        lessons = sorted(
            (
                lesson for day_lessons in by_day.values() for lesson in day_lessons
                if lesson.student_id == student.id
            ),
            key=lambda lesson: (lesson.day, lesson.start),
        )
        test = tests_by_student.get(student.id)
        if not lessons and test is None:
            continue
        lines = [f"שלום {student.name},"]
        if lessons:
            lines.append("השיעורים שלך השבוע:")
        for lesson in lessons:
            lesson_date = (week_start + timedelta(days=lesson.day)).strftime("%d/%m")
            if lesson.lesson_type == LessonType.INTERNAL_TEST:
                # SPEC §6.7/§8 (fixed 2026-11-29, instructor report): the exact test time, not
                # the session's own start/end -- disambiguated by each offered option's own
                # feasible start window (internal_test_option_for_lesson, solver.py), not just
                # matching by day, which is ambiguous whenever 2+ options share a day.
                internal_test = internal_tests_by_student.get(student.id)
                option = (
                    internal_test_option_for_lesson(
                        internal_test, lesson, settings, meeting_point, travel_minutes,
                    ) if internal_test is not None and travel_minutes is not None else None
                )
                test_time = _format_time(option.test_start) if option is not None else ""
                lines.append(
                    f"שיעור כפול + טסט פנימי ביום {_DAY_NAMES[lesson.day]} ({lesson_date}) "
                    f"ב-{test_time}, נקודת מפגש: {INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME}",
                )
                continue
            pickup_display = _place_display(lesson.pickup, places_by_id)
            drop_display = _place_display(lesson.drop, places_by_id)
            place_text = f"איסוף מ{pickup_display}"
            if drop_display != pickup_display:
                place_text += f", סיום ב{drop_display}"
            lines.append(
                f"יום {_DAY_NAMES[lesson.day]} ({lesson_date}), "
                f"{_format_time(lesson.start)}-{_format_time(lesson.end)}: "
                f"{_LESSON_TYPE_LABELS[lesson.lesson_type.value]}, "
                f"{place_text}",
            )
        if test is not None:
            test_date = (week_start + timedelta(days=test.day)).strftime("%d/%m")
            block_start_text = _format_time(test.block_start(settings))
            lines.append(
                f"{_driving_test_label(test.student_ids)} ביום {_DAY_NAMES[test.day]} "
                f"({test_date}) ב-{_format_time(test.test_start)}, "
                f"איסוף מ{_PLACE_FALLBACK[Place.MALL]} ב-{block_start_text}",
            )
        lines.append("בהצלחה!")
        message = "\n".join(lines)
        sheet.append((student.name, message))
        sheet.cell(row=sheet.max_row, column=2).alignment = Alignment(wrap_text=True)


_PRINT_HEADER = (
    "שעת התחלה", "שעת סיום", "תלמיד/ה", "סוג שיעור", "איסוף", "הורדה",
    "מחובר/החלפה במקום/נפרד", "הסעת התלמיד הקודם (דק')", "נסיעה לבד לפני האיסוף (דק')",
)


def _print_view_sheet(
    workbook: Workbook, schedule: Schedule, settings: Settings, travel_minutes: TravelMinutes,
    week_start: date, students_by_id: dict[str, Student], places_by_id: dict[str, PlaceEntry],
    driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
) -> None:
    """A print-friendly daily view (SPEC §10): one page per day, landscape, the header row
    repeated on every printed page -- for the instructor to print and carry, not to scroll.
    Driving-test blocks are merged into each day's own rows in chronological order (added
    2026-11-30), same as the weekly sheet, so the printed page matches what's on screen."""
    sheet = workbook.create_sheet("תצוגה להדפסה")
    sheet.sheet_view.rightToLeft = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_margins = PageMargins(left=0.5, right=0.5, top=0.5, bottom=0.5)
    sheet.print_title_rows = "1:1"

    internal_tests_by_student = {test.student_id: test for test in internal_tests}
    by_day = _by_day_sorted(schedule)
    tests_by_day: dict[int, list[DrivingTest]] = {}
    for test in driving_tests:
        tests_by_day.setdefault(test.day, []).append(test)
    days = sorted(set(by_day) | set(tests_by_day))
    sheet.append(("יום", *_PRINT_HEADER))
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    sheet.freeze_panes = "A2"
    _write_test_legend(sheet, start_column=len(_PRINT_HEADER) + 3)

    for day in days:
        lessons = by_day.get(day, [])
        entries: list[tuple[int, tuple, str, float | str]] = []
        for index, lesson in enumerate(lessons):
            prev = lessons[index - 1] if index > 0 else None
            transfer_columns = _transfer_columns(prev, lesson, settings, travel_minutes)
            student = students_by_id.get(lesson.student_id)
            name = student.name if student is not None else lesson.student_id
            type_label = _LESSON_TYPE_LABELS[lesson.lesson_type.value] + _internal_test_detail(
                lesson, internal_tests_by_student, settings, internal_test_meeting_point,
                travel_minutes,
            )
            row = (
                _format_time(lesson.start), _format_time(lesson.end), name, type_label,
                _place_display(lesson.pickup, places_by_id),
                _place_display(lesson.drop, places_by_id),
                *transfer_columns,
            )
            kind = "internal" if lesson.lesson_type == LessonType.INTERNAL_TEST else ""
            entries.append((lesson.start, row, kind, transfer_columns[-1]))
        for test in tests_by_day.get(day, []):
            names = ", ".join(
                students_by_id[sid].name if sid in students_by_id else sid
                for sid in test.student_ids
            )
            mall = _PLACE_FALLBACK[Place.MALL]
            row = (
                _format_time(test.block_start(settings)), _format_time(test.block_end(settings)),
                names, _driving_test_label(test.student_ids), mall, mall, "נפרד", "", "",
            )
            entries.append((test.block_start(settings), row, "driving", ""))
        entries.sort(key=lambda entry: entry[0])

        day_date = (week_start + timedelta(days=day)).strftime("%d/%m/%Y")
        day_label = f"יום {_DAY_NAMES[day]} ({day_date})"
        for index, (_start, row, kind, solo_minutes) in enumerate(entries):
            sheet.append((day_label if index == 0 else "", *row))
            if kind != "driving":
                _highlight_long_solo_drive(
                    sheet.cell(row=sheet.max_row, column=10), solo_minutes, settings,
                )
            if kind == "driving":
                _apply_row_fill(
                    sheet, sheet.max_row, 1, len(_PRINT_HEADER) + 1, _DRIVING_TEST_FILL,
                )
            elif kind == "internal":
                _apply_row_fill(
                    sheet, sheet.max_row, 1, len(_PRINT_HEADER) + 1, _INTERNAL_TEST_FILL,
                )
        if day != days[-1]:
            sheet.row_breaks.append(Break(id=sheet.max_row))


_STATUS_LABELS = {"OPTIMAL": "אופטימלי (הוכח שאין טוב יותר)", "FEASIBLE": "תקין"}


def _day_metrics_sheet(workbook: Workbook, metrics: WeekMetrics) -> None:
    """Per-day compactness metrics (SPEC §6.2 item 3, added 2026-11-16): first lesson start,
    last lesson end, teaching minutes, idle minutes, minutes driving alone, and the share of
    the day spent teaching -- so the instructor can judge a schedule directly, under either
    objective mode, not just by eyeballing the weekly sheet."""
    sheet = workbook.create_sheet("מדדי יום")
    _write_header(sheet, (
        "יום", "תחילת היום", "סיום היום", "דקות הוראה", "דקות המתנה", "דקות נסיעה לבד",
        "אחוז הוראה מהיום",
    ))
    for day in metrics.days:
        share = f"{round(day.teaching_share * 100)}%" if day.teaching_share is not None else ""
        sheet.append((
            DAY_HEADERS[day.day].removeprefix("יום "), _format_time(day.first_start),
            _format_time(day.last_end), day.teaching_minutes, day.idle_minutes,
            day.solo_drive_minutes, share,
        ))
    sheet.append((
        "סך הכל", "", "", metrics.total_teaching_minutes, metrics.total_idle_minutes,
        metrics.total_solo_drive_minutes, "",
    ))
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)


def _run_details_sheet(
    workbook: Workbook, result: SolveResult, settings: Settings, week_start: date,
    deterministic_time_used: float, wall_seconds: float | None,
    home_resolutions: dict[str, HomeResolution], students_by_id: dict[str, Student],
    generated_at: str,
) -> None:
    sheet = workbook.create_sheet("פרטי הרצה")
    _write_header(sheet, ("פרט", "ערך"))
    sheet.column_dimensions["A"].width = 40
    sheet.column_dimensions["B"].width = 50

    overridden_names = [
        students_by_id[sid].name
        for sid, resolution in home_resolutions.items()
        if resolution.status == "overridden" and sid in students_by_id
    ]

    rows: list[tuple[str, object]] = [
        ("תאריך תחילת השבוע", week_start.strftime("%d/%m/%Y")),
        ("סטטוס פתרון", _STATUS_LABELS.get(result.status, result.status)),
        ("שלבים שהושלמו", f"{result.tiers_completed} מתוך {result.tiers_total}"),
        ("זמן דטרמיניסטי (שניות)", round(deterministic_time_used, 2)),
        ("זמן שעון (שניות)", round(wall_seconds, 1) if wall_seconds is not None else "לא נמדד"),
        (
            "ייתכן שאינו משתכפל בדיוק בהרצה חוזרת",
            "כן" if result.possibly_nonreproducible else "לא",
        ),
        ("משך שיעור וחצי (דק')", settings.standard_minutes),
        ("משך שיעור כפול (דק')", settings.double_minutes),
        ("זמן מעבר מקסימלי (דק')", settings.transfer_max_minutes),
        ("זמן מעבר רצוי (דק')", settings.transfer_target_minutes),
        ("חציצת איסוף (דק')", settings.pickup_buffer_minutes),
        (
            "כתובות שאושרו באופן חריג (מיקום לא מאומת)",
            ", ".join(overridden_names) if overridden_names else "אין",
        ),
        ("חותמת זמן", generated_at),
    ]
    for row in rows:
        sheet.append(row)


def build_workbook(
    parsed: ParseResult,
    result: SolveResult,
    settings: Settings,
    travel_minutes: TravelMinutes,
    week_start: date,
    places: dict[str, PlaceEntry],
    home_resolutions: dict[str, HomeResolution],
    deterministic_time_used: float,
    wall_seconds: float | None,
    generated_at: str,
    driving_tests: tuple[DrivingTest, ...] = (),
    internal_tests: tuple[InternalTest, ...] = (),
    internal_test_meeting_point: Location | None = None,
    test_blocks: tuple[Lesson, ...] = (),
) -> bytes:
    """The full export workbook (SPEC §10): one sheet per artifact, all RTL. Pure function --
    every input explicit, so this is testable without a running session.

    `test_blocks` (fixed 2026-12-06, instructor report): `result.schedule.lessons` never
    contains a driving-test block -- the solver strips it out once solving is done, same as
    `main._driving_test_blocks`'s own docstring explains -- so the day-metrics sheet must be
    given those blocks back explicitly, the same merge `main.py` already does for the live
    Review screen, or a test's pre-test teaching minutes are read as a plain idle gap instead."""
    students_by_id = {s.id: s for s in parsed.students}
    places_by_id = {entry.place_id: entry for entry in places.values()}
    unscheduled_by_student = {
        item.student_id: _REASON_LABELS.get(item.reason, item.reason)
        for item in result.unscheduled
    }
    test_student_ids = frozenset(sid for test in driving_tests for sid in test.student_ids)

    workbook = Workbook()
    _weekly_sheet(
        workbook, result.schedule, settings, travel_minutes, week_start, students_by_id,
        places_by_id, driving_tests, internal_tests, internal_test_meeting_point,
    )
    _by_student_sheet(
        workbook, result.schedule, settings, travel_minutes, unscheduled_by_student, week_start,
        parsed.students, places_by_id, test_student_ids, internal_tests,
        internal_test_meeting_point,
    )
    _unscheduled_sheet(workbook, result, students_by_id)
    _print_view_sheet(
        workbook, result.schedule, settings, travel_minutes, week_start, students_by_id,
        places_by_id, driving_tests, internal_tests, internal_test_meeting_point,
    )
    _messages_sheet(
        workbook, result.schedule, settings, week_start, parsed.students, places_by_id,
        driving_tests, internal_tests, travel_minutes, internal_test_meeting_point,
    )
    _day_metrics_sheet(
        workbook,
        compute_week_metrics(
            Schedule(lessons=result.schedule.lessons + test_blocks), settings, travel_minutes,
        ),
    )
    _run_details_sheet(
        workbook, result, settings, week_start, deterministic_time_used, wall_seconds,
        home_resolutions, students_by_id, generated_at,
    )

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
