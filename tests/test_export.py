"""Tests for the Excel export (SPEC §10, M5)."""

import io
from datetime import date
from pathlib import Path

from openpyxl import load_workbook

from scheduler.export import build_workbook
from scheduler.models import (
    DayHours,
    DrivingTest,
    InternalTest,
    InternalTestOption,
    Lesson,
    LessonType,
    Location,
    ParseResult,
    Place,
    Schedule,
    Settings,
    SolveResult,
    Student,
    Unscheduled,
    Window,
)
from scheduler.parser import parse_workbook
from scheduler.places import PlaceEntry
from scheduler.routing import HomeResolution
from scheduler.solver import build_candidates, solve

FIXTURE = Path(__file__).parent / "fixtures" / "sample_week_anonymized.xlsx"


def _settings(**overrides):
    base = {"working_hours": {day: DayHours(0, 24 * 60) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _student(student_id, name, windows):
    return Student(id=student_id, name=name, row=2, windows=tuple(windows))


def _home(student_id):
    return Location(Place.HOME, f"home:{student_id}", verified=True)


def _fixed_travel(minutes):
    return lambda origin, destination: minutes


def _workbook_sheets(data: bytes) -> dict:
    wb = load_workbook(io.BytesIO(data))
    return {name: wb[name] for name in wb.sheetnames}


def _rows(sheet, skip_header=True):
    rows = list(sheet.iter_rows(values_only=True))
    return rows[1:] if skip_header else rows


def _unscheduled_failure_rows(sheet):
    """Like `_rows`, but for "לא שובצו" when it has real failures: row 1 is the SPEC §6.6
    summary note, row 2 the header, then (SPEC §7/§8, redone 2026-12-13) one bold group-header
    row per reason (only column 1 set) followed by its own data rows -- group headers are
    filtered out here since most callers only care about the per-student rows."""
    rows = list(sheet.iter_rows(values_only=True))[2:]
    return [row for row in rows if row[1] is not None]


def _basic_export(
    lessons, students, unscheduled=(), places=None, home_resolutions=None, driving_tests=(),
    settings=None, travel_minutes=None, internal_tests=(), internal_test_meeting_point=None,
    test_blocks=(), removed_students=(),
):
    parsed = ParseResult(students=students, issues=[])
    result = SolveResult(
        schedule=Schedule(tuple(lessons)), status="FEASIBLE", objective_gap=0.1,
        unscheduled=tuple(unscheduled), tiers_completed=3, deterministic_time_used=10.0,
        possibly_nonreproducible=False,
    )
    data = build_workbook(
        parsed, result, settings or _settings(), travel_minutes or _fixed_travel(5),
        date(2026, 11, 15), places or {}, home_resolutions or {}, 10.0, 20.0,
        "2026-11-15T09:00:00", driving_tests, internal_tests, internal_test_meeting_point,
        test_blocks=test_blocks, removed_students=removed_students,
    )
    return _workbook_sheets(data)


# --- sheet structure ----------------------------------------------------------------------------


def test_all_sheets_are_right_to_left():
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export([lesson], [student])
    assert sheets  # sanity: at least one sheet
    for sheet in sheets.values():
        assert sheet.sheet_view.rightToLeft is True


def test_sheet_names_match_spec():
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export([lesson], [student])
    assert set(sheets) == {
        'לו"ז שבועי', "לפי תלמיד", "לא שובצו", "תצוגה להדפסה", "הודעות", "מדדי יום", "פרטי הרצה",
    }


# --- weekly sheet --------------------------------------------------------------------------------


def test_weekly_sheet_has_the_right_date_and_fields():
    student = _student("S1", "דנה כהן", [Window(0, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"), chained=False,
    )
    sheets = _basic_export([lesson], [student])
    rows = _rows(sheets['לו"ז שבועי'])
    assert len(rows) == 1
    row = rows[0]
    assert row[0].date() == date(2026, 11, 15)  # day 0 == week_start itself
    assert row[1] == "ראשון"
    assert row[2] == "08:00"
    assert row[3] == "09:00"
    assert row[4] == "דנה כהן"
    assert row[5] == "שיעור וחצי"
    assert row[6] == "בית"
    assert row[7] == "בית"
    assert row[8] is None  # first lesson of the day: no previous to transfer from
    assert row[9] is None
    assert row[10] is None


def test_weekly_sheet_date_offsets_by_day():
    student = _student("S1", "דנה", [Window(2, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=2, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export([lesson], [student])
    rows = _rows(sheets['לו"ז שבועי'])
    assert rows[0][0].date() == date(2026, 11, 17)  # week_start + 2 days
    assert rows[0][1] == "שלישי"


def test_weekly_sheet_leg_minutes_chained_vs_unchained():
    student_a = _student("A", "א", [Window(0, 480, 540, (Place.HOME,))])
    student_b = _student("B", "ב", [Window(0, 480, 600, (Place.HOME,))])
    first = Lesson(
        student_id="A", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("A"), drop=_home("A"), chained=False,
    )
    chained_next = Lesson(
        student_id="B", day=0, start=540, end=600, lesson_type=LessonType.STANDARD,
        pickup=_home("B"), drop=_home("B"), chained=True,
    )
    sheets = _basic_export([first, chained_next], [student_a, student_b])
    rows = _rows(sheets['לו"ז שבועי'])
    assert rows[0][8] is None  # first lesson of the day
    assert rows[1][8] == "מחובר"
    assert rows[1][9] == 5  # _fixed_travel(5): the chain leg is 5 minutes
    assert rows[1][10] is None  # chained -- nothing in the solo-drive column


def test_weekly_sheet_highlights_a_long_solo_drive_in_red():
    """SPEC §10 (added 2026-11-26): a solo drive over long_solo_drive_minutes (default 14) is
    highlighted in red -- display only, never a rule."""
    student_a = _student("A", "א", [Window(0, 480, 540, (Place.HOME,))])
    student_b = _student("B", "ב", [Window(0, 480, 600, (Place.HOME,))])
    first = Lesson(
        student_id="A", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("A"), drop=_home("A"),
    )
    second = Lesson(
        student_id="B", day=0, start=560, end=620, lesson_type=LessonType.STANDARD,
        pickup=_home("B"), drop=_home("B"),
    )
    sheets = _basic_export(
        [first, second], [student_a, student_b], travel_minutes=_fixed_travel(15),
    )
    sheet = sheets['לו"ז שבועי']
    solo_cell = sheet.cell(row=3, column=11)  # row 2 is the first lesson, row 3 the second
    assert solo_cell.value == 15
    assert solo_cell.font.color.rgb == "FFCC0000"
    assert solo_cell.font.bold is True


def test_weekly_sheet_does_not_highlight_a_solo_drive_at_the_threshold():
    student_a = _student("A", "א", [Window(0, 480, 540, (Place.HOME,))])
    student_b = _student("B", "ב", [Window(0, 480, 600, (Place.HOME,))])
    first = Lesson(
        student_id="A", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("A"), drop=_home("A"),
    )
    second = Lesson(
        student_id="B", day=0, start=554, end=614, lesson_type=LessonType.STANDARD,
        pickup=_home("B"), drop=_home("B"),
    )
    sheets = _basic_export(
        [first, second], [student_a, student_b], travel_minutes=_fixed_travel(14),
    )
    sheet = sheets['לו"ז שבועי']
    solo_cell = sheet.cell(row=3, column=11)
    assert solo_cell.value == 14
    assert solo_cell.font.bold is not True
    assert solo_cell.font.color is None or solo_cell.font.color.rgb != "FFCC0000"


# --- by-student sheet ----------------------------------------------------------------------------


def test_by_student_sheet_marks_zero_lesson_students():
    scheduled = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    unscheduled_student = _student("S2", "יוסי", [Window(0, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export(
        [lesson], [scheduled, unscheduled_student],
        unscheduled=[Unscheduled(student_id="S2", reason="NO_FREE_SLOT")],
    )
    rows = _rows(sheets["לפי תלמיד"])
    by_name = {row[4]: row for row in rows}
    assert "לא שובץ" in by_name["יוסי"][-1]
    assert by_name["דנה"][-1] is None  # a scheduled student's row has no note


def test_by_student_sheet_sorted_by_name_then_chronological():
    s_b = _student(
        "B", "ב", [Window(0, 480, 540, (Place.HOME,)), Window(1, 480, 540, (Place.HOME,))],
    )
    s_a = _student("A", "א", [Window(0, 480, 540, (Place.HOME,))])
    lessons = [
        Lesson(student_id="B", day=1, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("B"), drop=_home("B")),
        Lesson(student_id="B", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("B"), drop=_home("B")),
        Lesson(student_id="A", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("A"), drop=_home("A")),
    ]
    sheets = _basic_export(lessons, [s_b, s_a])
    rows = _rows(sheets["לפי תלמיד"])
    names_and_days = [(row[4], row[1]) for row in rows]
    assert names_and_days == [("א", "ראשון"), ("ב", "ראשון"), ("ב", "שני")]


def test_weekly_sheet_is_sorted_by_day_not_by_first_appearance():
    student = _student(
        "S1", "דנה",
        [Window(d, 480, 540, (Place.HOME,)) for d in range(6)],
    )
    # Lessons appended out of day order (day 4, then 3, then 1, then 0, then 2) --
    # the sheet must still read Sunday..Friday.
    lessons = [
        Lesson(student_id="S1", day=4, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
        Lesson(student_id="S1", day=3, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
        Lesson(student_id="S1", day=1, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
        Lesson(student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
        Lesson(student_id="S1", day=2, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
    ]
    sheets = _basic_export(lessons, [student])
    rows = _rows(sheets['לו"ז שבועי'])
    assert [row[1] for row in rows] == ["ראשון", "שני", "שלישי", "רביעי", "חמישי"]


# --- unscheduled sheet ---------------------------------------------------------------------------


def test_unscheduled_sheet_shows_a_single_row_when_everyone_is_scheduled():
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export([lesson], [student], unscheduled=[])
    rows = _rows(sheets["לא שובצו"])
    assert rows == [(None, "כל התלמידים שובצו", None)]


def test_unscheduled_sheet_translates_reason_and_detail():
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.SCHOOL,))])
    sheets = _basic_export(
        [], [student],
        unscheduled=[Unscheduled(student_id="S1", reason="PLACE_UNRESOLVED", detail="school")],
    )
    rows = _unscheduled_failure_rows(sheets["לא שובצו"])
    assert rows == [("דנה", "מקום (קניון או בית ספר) לא זוהה ברשימת המקומות", "בית ספר")]


def test_unscheduled_sheet_translates_not_worth_the_cost():
    # SPEC §6.2: the cost-aware objective's own reason must get plain Hebrew in the export too,
    # not fall back to the raw code (the gap this test guards against).
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    sheets = _basic_export(
        [], [student], unscheduled=[Unscheduled(student_id="S1", reason="NOT_WORTH_THE_COST")],
    )
    rows = _unscheduled_failure_rows(sheets["לא שובצו"])
    assert rows[0][1] == (
        "נמצאה אפשרות, אבל הנסיעה וההמתנה שהיא גוררת לא הצדיקו את השיעור הזה"
    )


def test_unscheduled_sheet_has_a_bold_summary_note_above_the_header_when_there_are_failures():
    student = _student("S1", "דנה", [])
    sheets = _basic_export(
        [], [student], unscheduled=[Unscheduled(student_id="S1", reason="NO_AVAILABILITY")],
    )
    sheet = sheets["לא שובצו"]
    note_cell = sheet.cell(row=1, column=1)
    assert "1" in note_cell.value
    assert "דנה" in note_cell.value
    assert note_cell.font.bold is True


def test_unscheduled_sheet_has_no_summary_note_when_everyone_is_scheduled():
    sheets = _basic_export([], [_student("S1", "דנה", [])])
    sheet = sheets["לא שובצו"]
    assert sheet.cell(row=1, column=1).value == "תלמיד/ה"  # the ordinary header, not a note


def test_unscheduled_sheet_groups_by_reason_with_a_count_per_group():
    # SPEC §7/§8 (redone 2026-12-13): grouped by reason, a bold header naming the group and its
    # count, in the solver's own cascade order.
    students = [_student(f"S{i}", f"student{i}", []) for i in range(1, 4)]
    unscheduled = [
        Unscheduled(student_id="S1", reason="NO_FREE_SLOT"),
        Unscheduled(student_id="S2", reason="NO_FREE_SLOT"),
        Unscheduled(student_id="S3", reason="OUTSIDE_WORKING_HOURS"),
    ]
    sheets = _basic_export([], students, unscheduled=unscheduled)
    rows = list(sheets["לא שובצו"].iter_rows(values_only=True))[2:]
    # OUTSIDE_WORKING_HOURS is checked before NO_FREE_SLOT in the solver's own cascade order
    # (SPEC §7) -- groups follow that order too, regardless of each group's own size.
    assert rows[0][0] == "מחוץ לשעות העבודה (1)"
    assert rows[0][1] is None
    assert rows[1][0] == "student3"
    assert rows[2][0] == 'החלון תפוס ע"י שיעורים אחרים (2)'
    assert rows[3][0] == "student1" and rows[4][0] == "student2"


def test_unscheduled_sheet_puts_manually_removed_in_its_own_collapsed_group():
    # SPEC §7/§8 (added 2026-12-13): an intentional exclusion (every window turned off on the
    # Requests screen), not a real failure -- its own section, never counted in the summary
    # note or among the real failures above it, collapsed by default (Excel outline group).
    students = [_student("S1", "דנה", []), _student("S2", "יוסי", [])]
    unscheduled = [
        Unscheduled(student_id="S1", reason="NO_AVAILABILITY"),
        Unscheduled(student_id="S2", reason="MANUALLY_REMOVED"),
    ]
    sheets = _basic_export([], students, unscheduled=unscheduled)
    sheet = sheets["לא שובצו"]
    note_cell = sheet.cell(row=1, column=1)
    assert "1" in note_cell.value and "דנה" in note_cell.value and "יוסי" not in note_cell.value
    rows = list(sheet.iter_rows(values_only=True))[2:]
    removed_header_row = next(
        r for r, row in enumerate(rows, start=3) if row[0] == "הוצאו ידנית מהשיבוץ (1)"
    )
    assert sheet.cell(row=removed_header_row, column=1).font.italic is True
    student_row = removed_header_row + 1
    assert sheet.cell(row=student_row, column=1).value == "יוסי"
    assert sheet.row_dimensions[student_row].hidden is True


def test_unscheduled_sheet_puts_explicitly_removed_students_in_their_own_collapsed_group():
    # SPEC §2/§7/§8 (added 2026-12-16): an explicit "הסר" on the Requests screen -- never part
    # of `result.unscheduled` at all, so this is sourced straight from `removed_students`, not
    # a reason code. Distinct group/label from MANUALLY_REMOVED, same collapsed treatment.
    students = [_student("S1", "דנה", [])]
    removed = [_student("S2", "יוסי", [])]
    unscheduled = [Unscheduled(student_id="S1", reason="NO_AVAILABILITY")]
    sheets = _basic_export([], students, unscheduled=unscheduled, removed_students=removed)
    sheet = sheets["לא שובצו"]
    note_cell = sheet.cell(row=1, column=1)
    assert "דנה" in note_cell.value and "יוסי" not in note_cell.value
    rows = list(sheet.iter_rows(values_only=True))[2:]
    removed_header_row = next(
        r for r, row in enumerate(rows, start=3) if row[0] == "הוסרו ידנית (1)"
    )
    assert sheet.cell(row=removed_header_row, column=1).font.italic is True
    student_row = removed_header_row + 1
    assert sheet.cell(row=student_row, column=1).value == "יוסי"
    assert sheet.row_dimensions[student_row].hidden is True


def test_unscheduled_sheet_shows_only_removed_students_group_when_everyone_else_scheduled():
    students = [_student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])]
    removed = [_student("S2", "יוסי", [])]
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export([lesson], students, removed_students=removed)
    note_cell = sheets["לא שובצו"].cell(row=1, column=1)
    assert note_cell.value == "כל התלמידים שובצו"  # removed students never count as a failure


# --- place display (not just the type) -----------------------------------------------------------


def test_pickup_drop_show_the_specific_place_name():
    student = _student("S1", "דנה", [Window(0, 480, 600, (Place.SCHOOL,))])
    school = Location(Place.SCHOOL, "place:school1", verified=True)
    mall = Location(Place.MALL, "place:mall1", verified=True)
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=560, lesson_type=LessonType.DOUBLE,
        pickup=school, drop=mall,
    )
    places = {
        "school1": PlaceEntry(place_id="school1", address="x", aliases=("תיכון עירוני",)),
        "mall1": PlaceEntry(place_id="mall1", address="y", aliases=("קניון איילון",)),
    }
    sheets = _basic_export([lesson], [student], places=places)
    rows = _rows(sheets['לו"ז שבועי'])
    assert rows[0][6] == "תיכון עירוני"
    assert rows[0][7] == "קניון איילון"


def test_unknown_place_falls_back_to_its_type_label():
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.MALL,))])
    mall = Location(Place.MALL, "place:unknown", verified=True)
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=mall, drop=mall,
    )
    sheets = _basic_export([lesson], [student], places={})
    rows = _rows(sheets['לו"ז שבועי'])
    assert rows[0][6] == "קניון איילון"


# --- messages sheet -------------------------------------------------------------------------------


def test_messages_sheet_lists_every_lesson_for_a_scheduled_student_only():
    scheduled = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    unscheduled_student = _student("S2", "יוסי", [Window(0, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export(
        [lesson], [scheduled, unscheduled_student],
        unscheduled=[Unscheduled(student_id="S2", reason="NO_FREE_SLOT")],
    )
    rows = _rows(sheets["הודעות"])
    assert len(rows) == 1  # only the scheduled student gets a message
    name, message, link = rows[0]
    assert name == "דנה"
    assert "דנה" in message
    assert "08:00-09:00" in message
    assert "שיעור וחצי" in message
    assert link.startswith("https://wa.me/")


def test_messages_sheet_names_the_end_place_when_it_differs_from_pickup():
    student = _student("S1", "דנה", [Window(0, 480, 560, (Place.HOME,))])
    mall = Location(Place.MALL, "place:mall1", verified=True)
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=560, lesson_type=LessonType.DOUBLE,
        pickup=_home("S1"), drop=mall,
    )
    sheets = _basic_export([lesson], [student])
    _, message, _ = _rows(sheets["הודעות"])[0]
    assert "מ-בית וסיום ב-קניון איילון" in message


def test_messages_sheet_names_the_end_place_even_when_it_matches_pickup():
    # SPEC §8 (redone 2026-12-15, instructor report): always both ends now, even when they're
    # the same place -- an omitted drop-off used to be ambiguous (same as pickup, or left out?).
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export([lesson], [student])
    _, message, _ = _rows(sheets["הודעות"])[0]
    assert "מ-בית וסיום ב-בית" in message


# --- run details sheet ----------------------------------------------------------------------------


def test_run_details_sheet_reports_overrides_and_status():
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    sheets = _basic_export(
        [], [student],
        home_resolutions={"S1": HomeResolution(student_id="S1", outcome="WRONG", overridden=True)},
    )
    rows = dict(_rows(sheets["פרטי הרצה"], skip_header=False))
    assert rows["תאריך תחילת השבוע"] == "15/11/2026"
    assert rows["סטטוס פתרון"] == "תקין"
    assert rows["שלבים שהושלמו"] == "3 מתוך 5"
    assert rows["כתובות שאושרו באופן חריג (מיקום לא מאומת)"] == "דנה"


# --- print view --------------------------------------------------------------------------------


def test_print_view_is_landscape_with_a_page_break_between_days():
    student = _student(
        "S1", "דנה", [Window(0, 480, 540, (Place.HOME,)), Window(1, 480, 540, (Place.HOME,))],
    )
    lessons = [
        Lesson(student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
        Lesson(student_id="S1", day=1, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
    ]
    sheets = _basic_export(lessons, [student])
    sheet = sheets["תצוגה להדפסה"]
    assert sheet.page_setup.orientation == "landscape"
    assert len(sheet.row_breaks.brk) == 1  # one break, between the two days


def test_print_view_has_exactly_the_first_8_columns_in_order():
    # SPEC §10 (redone 2026-12-15, instructor report): only the first 8 columns of the print
    # view's own table -- the two minute-figure columns at the end are dropped, everything
    # before them (including the transfer *kind* label) stays, same order.
    student = _student("S1", "דנה", [Window(0, 480, 540, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export([lesson], [student])
    sheet = sheets["תצוגה להדפסה"]
    header = [sheet.cell(row=1, column=col).value for col in range(1, 9)]
    assert header == [
        "יום", "שעת התחלה", "שעת סיום", "תלמיד/ה", "סוג שיעור", "איסוף", "הורדה",
        "מחובר/החלפה במקום/נפרד",
    ]


def test_print_view_is_a4_and_fits_to_page_width():
    sheets = _basic_export([], [_student("S1", "דנה", [])])
    sheet = sheets["תצוגה להדפסה"]
    assert str(sheet.page_setup.paperSize) == sheet.PAPERSIZE_A4
    assert sheet.page_setup.fitToWidth == 1
    assert sheet.sheet_properties.pageSetUpPr.fitToPage is True


def test_print_view_header_row_is_filled_yellow():
    sheets = _basic_export([], [_student("S1", "דנה", [])])
    sheet = sheets["תצוגה להדפסה"]
    assert sheet.cell(row=1, column=1).fill.fgColor.rgb == "FFFFE066"


def test_print_view_gives_each_day_its_own_pastel_fill():
    student = _student(
        "S1", "דנה", [Window(0, 480, 540, (Place.HOME,)), Window(1, 480, 540, (Place.HOME,))],
    )
    lessons = [
        Lesson(student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
        Lesson(student_id="S1", day=1, start=480, end=540, lesson_type=LessonType.STANDARD,
               pickup=_home("S1"), drop=_home("S1")),
    ]
    sheets = _basic_export(lessons, [student])
    sheet = sheets["תצוגה להדפסה"]
    sunday_fill = sheet.cell(row=2, column=1).fill.fgColor.rgb
    monday_fill = sheet.cell(row=3, column=1).fill.fgColor.rgb
    assert sunday_fill != monday_fill
    assert sunday_fill != "00000000" and monday_fill != "00000000"


def test_print_view_cells_have_a_border():
    sheets = _basic_export([], [_student("S1", "דנה", [])])
    sheet = sheets["תצוגה להדפסה"]
    assert sheet.cell(row=1, column=1).border.bottom.style == "thin"


# --- fixture integration ------------------------------------------------------------------------


def test_fixture_end_to_end_export_has_no_crashes_and_covers_every_student():
    """One integration test against the real anonymised fixture (matches the other modules'
    own pattern): parse -> solve -> export, with no network (a fixed travel_minutes double).
    A small subset of students, like `test_fixture_solve_is_fast_and_validate_clean` in
    test_solver.py -- export correctness doesn't need the full roster or solve quality, just a
    real-shaped schedule to format."""
    full = parse_workbook(FIXTURE)
    parsed = ParseResult(students=full.students[:8], issues=full.issues)
    locations = {
        (s.id, place): Location(place, f"{place.value}:{s.id}", verified=True)
        for s in parsed.students for place in (Place.HOME, Place.MALL, Place.SCHOOL)
    }

    def location_for(student, place):
        return locations.get((student.id, place))

    settings = _settings(working_hours={day: DayHours(7 * 60, 21 * 60) for day in range(6)})
    candidates = build_candidates(parsed, settings, location_for)
    assert candidates  # sanity: the fixture does produce candidates
    result = solve(parsed, settings, _fixed_travel(7), location_for)

    data = build_workbook(
        parsed, result, settings, _fixed_travel(7), date(2026, 11, 15), {}, {},
        result.deterministic_time_used, 30.0, "2026-11-15T09:00:00",
    )
    sheets = _workbook_sheets(data)
    weekly_names = {row[4] for row in _rows(sheets['לו"ז שבועי'])}
    student_names = {s.name for s in parsed.students if s.name}
    assert weekly_names <= student_names
    by_student_names = {row[4] for row in _rows(sheets["לפי תלמיד"])}
    assert by_student_names == student_names


# --- driving tests (SPEC §6.x, added 2026-11-11) --------------------------------------------


def test_weekly_sheet_shows_a_test_row_with_both_students_named():
    student1 = _student("S1", "דנה", [])
    student2 = _student("S2", "עומר", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1", "S2"))

    sheets = _basic_export([], [student1, student2], driving_tests=(test,))

    rows = _rows(sheets['לו"ז שבועי'])
    assert len(rows) == 1
    row = rows[0]
    assert row[4] == "דנה, עומר"
    assert row[5] == "טסט + 2 שיעורים בודדים"
    assert row[6] == "קניון איילון"
    assert row[7] == "קניון איילון"
    assert row[8] == "נפרד"


def test_weekly_sheet_places_the_test_row_chronologically_among_lessons():
    student1 = _student("S1", "דנה", [])
    student2 = _student("S2", "עומר", [])
    morning = Lesson(
        student_id="S1", day=2, start=8 * 60, end=9 * 60, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S2",))

    sheets = _basic_export([morning], [student1, student2], driving_tests=(test,))

    rows = _rows(sheets['לו"ז שבועי'])
    assert [row[4] for row in rows] == ["דנה", "עומר"]  # morning lesson first, then the test


def test_test_student_with_no_lessons_is_not_in_the_unscheduled_sheet():
    student = _student("S1", "דנה", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    unscheduled = [Unscheduled(student_id="S1", reason="HAS_TEST")]

    sheets = _basic_export(
        [], [student], unscheduled=unscheduled, driving_tests=(test,),
    )

    rows = _rows(sheets["לא שובצו"])
    assert [row[1] for row in rows] == ["כל התלמידים שובצו"]


def test_a_real_scheduling_failure_still_appears_in_the_unscheduled_sheet_alongside_a_test():
    tested = _student("S1", "דנה", [])
    failed = _student("S2", "עומר", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    unscheduled = [
        Unscheduled(student_id="S1", reason="HAS_TEST"),
        Unscheduled(student_id="S2", reason="NO_AVAILABILITY"),
    ]

    sheets = _basic_export(
        [], [tested, failed], unscheduled=unscheduled, driving_tests=(test,),
    )

    rows = _unscheduled_failure_rows(sheets["לא שובצו"])
    assert [row[0] for row in rows] == ["עומר"]  # only the real failure, not the test student


def test_by_student_sheet_shows_test_note_for_a_test_student_with_no_lessons():
    student = _student("S1", "דנה", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    unscheduled = [Unscheduled(student_id="S1", reason="HAS_TEST")]

    sheets = _basic_export(
        [], [student], unscheduled=unscheduled, driving_tests=(test,),
    )

    rows = _rows(sheets["לפי תלמיד"])
    assert rows[0][4] == "דנה"
    assert rows[0][-1] == "טסט השבוע"


def test_by_student_sheet_keeps_the_ordinary_note_for_a_real_failure():
    student = _student("S1", "דנה", [])
    unscheduled = [Unscheduled(student_id="S1", reason="NO_AVAILABILITY")]

    sheets = _basic_export([], [student], unscheduled=unscheduled)

    rows = _rows(sheets["לפי תלמיד"])
    assert "טסט השבוע" not in rows[0][-1]
    assert "לא שובץ" in rows[0][-1]


def test_messages_sheet_includes_a_test_line_for_a_test_student_with_no_lessons():
    student = _student("S1", "דנה", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))

    sheets = _basic_export([], [student], driving_tests=(test,))

    rows = _rows(sheets["הודעות"])
    assert len(rows) == 1
    message = rows[0][1]
    assert "טסט + שיעור בודד ביום שלישי" in message
    assert "14:00" in message
    assert "מ-קניון איילון וסיום ב-קניון איילון (איסוף ב-13:10)" in message


def test_messages_sheet_includes_both_lessons_and_the_test_line_for_the_same_student():
    student = _student("S1", "דנה", [])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))

    sheets = _basic_export([lesson], [student], driving_tests=(test,))

    message = _rows(sheets["הודעות"])[0][1]
    assert "השיעורים שלך השבוע" in message
    assert "טסט + שיעור בודד ביום שלישי" in message


def test_messages_sheet_omits_the_weekly_lessons_line_for_a_test_only_student():
    student = _student("S1", "דנה", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))

    sheets = _basic_export([], [student], driving_tests=(test,))

    message = _rows(sheets["הודעות"])[0][1]
    assert "השיעורים שלך השבוע" not in message


def test_weekly_sheet_colors_a_driving_test_row_yellow_and_shows_a_legend():
    student = _student("S1", "דנה", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))

    sheets = _basic_export([], [student], driving_tests=(test,))

    sheet = sheets['לו"ז שבועי']
    test_row_cell = sheet.cell(row=2, column=5)  # row 1 is the header; row 2 is the test row
    assert test_row_cell.fill.fgColor.rgb == "FFFFF2CC"
    legend_texts = {
        cell.value for row in sheet.iter_rows(min_row=1, max_row=1) for cell in row
        if cell.value
    }
    assert "טסט נהיגה" in legend_texts
    assert "שיעור כפול + טסט פנימי" in legend_texts


def test_weekly_sheet_colors_an_internal_test_lesson_row_purple():
    student = _student("S1", "דנה", [])
    lesson = Lesson(
        student_id="S1", day=2, start=1420, end=1520, lesson_type=LessonType.INTERNAL_TEST,
        pickup=_home("S1"), drop=Location(Place.MALL, "place:mall1"),
    )
    sheets = _basic_export([lesson], [student])
    sheet = sheets['לו"ז שבועי']
    assert sheet.cell(row=2, column=5).fill.fgColor.rgb == "FFE6D9F2"


def test_print_view_includes_a_driving_test_row_colored_yellow():
    student = _student("S1", "דנה", [])
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))

    sheets = _basic_export([], [student], driving_tests=(test,))

    sheet = sheets["תצוגה להדפסה"]
    rows = _rows(sheet)
    assert len(rows) == 1
    assert rows[0][3] == "דנה"
    assert sheet.cell(row=2, column=4).fill.fgColor.rgb == "FFFFF2CC"


# --- Internal tests (SPEC §6.7, added 2026-11-27) --------------------------------------------


def test_messages_sheet_shows_the_fixed_test_time_for_an_internal_test_lesson():
    student = _student("S1", "דנה", [])
    # 14:30-16:10 (100 min), test at 15:30 -- falls inside the session (pre=60, post=40, both
    # above the _fixed_travel(5) minimum), the real case this was fixed for (SPEC §6.7/§8).
    lesson = Lesson(
        student_id="S1", day=2, start=870, end=970, lesson_type=LessonType.INTERNAL_TEST,
        pickup=_home("S1"), drop=Location(Place.MALL, "place:mall1"),
    )
    meeting_point = Location(Place.MALL, "place:meeting")
    internal_test = InternalTest(
        "S1", (InternalTestOption(day=2, test_start=930),),
    )

    sheets = _basic_export(
        [lesson], [student], internal_tests=(internal_test,),
        internal_test_meeting_point=meeting_point,
    )

    message = _rows(sheets["הודעות"])[0][1]
    assert "שיעור כפול + טסט פנימי ביום שלישי" in message
    assert "15:30" in message  # the test's own fixed start, not the session's 14:30/16:10
    assert "14:30" not in message
    assert "16:10" not in message
    assert "מ-טבנקין 37, תל אביב וסיום ב-טבנקין 37, תל אביב" in message


def test_internal_test_lesson_shows_the_fixed_test_time_on_the_weekly_and_print_rows():
    student = _student("S1", "דנה", [])
    lesson = Lesson(
        student_id="S1", day=2, start=870, end=970, lesson_type=LessonType.INTERNAL_TEST,
        pickup=_home("S1"), drop=Location(Place.MALL, "place:mall1"),
    )
    meeting_point = Location(Place.MALL, "place:meeting")
    internal_test = InternalTest("S1", (InternalTestOption(day=2, test_start=930),))

    sheets = _basic_export(
        [lesson], [student], internal_tests=(internal_test,),
        internal_test_meeting_point=meeting_point, travel_minutes=_fixed_travel(5),
    )

    weekly_type = _rows(sheets['לו"ז שבועי'])[0][5]
    assert "15:30" in weekly_type
    assert "טבנקין" in weekly_type
    print_type = _rows(sheets["תצוגה להדפסה"])[0][4]
    assert "15:30" in print_type


def test_internal_test_lesson_gets_its_own_label_on_other_sheets():
    student = _student("S1", "דנה", [])
    lesson = Lesson(
        student_id="S1", day=2, start=1420, end=1520, lesson_type=LessonType.INTERNAL_TEST,
        pickup=_home("S1"), drop=Location(Place.MALL, "place:mall1"),
    )
    sheets = _basic_export([lesson], [student])
    rows = _rows(sheets["לו\"ז שבועי"])
    assert any("שיעור כפול + טסט פנימי" in str(cell) for row in rows for cell in row)


# --- Per-day metrics sheet (SPEC §6.2 item 3, added 2026-11-16) -----------------------------


def test_day_metrics_sheet_reports_first_start_last_end_and_teaching_minutes():
    student = _student("S1", "דנה", [Window(0, 480, 600, (Place.HOME,))])
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    sheets = _basic_export([lesson], [student])

    rows = _rows(sheets["מדדי יום"])
    assert rows[0][0] == "ראשון"
    assert rows[0][1] == "08:00"
    assert rows[0][2] == "09:00"
    assert rows[0][3] == 60  # teaching minutes
    assert rows[-1][0] == "סך הכל"
    assert rows[-1][3] == 60


def test_day_metrics_sheet_is_empty_but_present_with_no_lessons():
    sheets = _basic_export([], [])
    rows = _rows(sheets["מדדי יום"])
    assert rows == [("סך הכל", None, None, 0, 0, 0, None)]


def test_day_metrics_sheet_credits_a_driving_test_blocks_teaching_minutes():
    """Fixed 2026-12-06 (instructor report): `result.schedule.lessons` never contains a
    driving-test block -- the solver strips it before returning -- so the day-metrics sheet
    must be given it back via `test_blocks`, same as the live Review screen already gets it,
    or the block's pre-test lessons get read as a plain idle gap instead of teaching time."""
    student1 = _student("S1", "דנה", [Window(0, 480, 600, (Place.MALL,))])
    student2 = _student("S2", "נועה", [Window(0, 480, 600, (Place.MALL,))])
    mall = Location(Place.MALL, "place:mall1")
    real_lesson = Lesson(
        student_id="S3", day=0, start=560, end=600, lesson_type=LessonType.STANDARD,
        pickup=_home("S3"), drop=_home("S3"),
    )
    test_block = Lesson(
        student_id="__test__", day=0, start=480, end=560, lesson_type=LessonType.TEST,
        pickup=mall, drop=mall, test_session_count=2,
    )
    sheets = _basic_export(
        [real_lesson], [student1, student2],
        test_blocks=(test_block,),
    )
    rows = _rows(sheets["מדדי יום"])
    assert rows[0][0] == "ראשון"
    assert rows[0][1] == "08:00"  # the test block's own start, not the real lesson's
    assert rows[0][3] == 40 + 40 + 40  # the test block's two students' lessons, plus the real one
