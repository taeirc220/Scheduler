"""Parser tests for SPEC §4 (input contract).

Fixture-based tests use the anonymised sample week. Malformed-input tests build small
workbooks in memory so every case is explicit.
"""

from io import BytesIO
from pathlib import Path

import openpyxl
import pytest

from scheduler.models import Place
from scheduler.parser import parse_workbook

FIXTURE = Path(__file__).parent / "fixtures" / "sample_week_anonymized.xlsx"

DAYS = ["יום ראשון", "יום שני", "יום שלישי", "יום רביעי", "יום חמישי", "יום שישי"]
DEFAULT_HEADER = ["שם התלמיד", *DAYS, "בקשות מיוחדות", "מזהה תלמיד", "אימייל", "כתובת בית",
                  "בית ספר", "טלפון"]


def student_row(sid="S1", sunday=None, name="Test Student", **extra):
    """A row matching DEFAULT_HEADER; `extra` overrides by header text."""
    values = {"שם התלמיד": name, "מזהה תלמיד": sid, "יום ראשון": sunday,
              "כתובת בית": "הרצל 1, רמת גן", "בית ספר": "תיכון קלעי, גבעתיים"}
    values.update(extra)
    return [values.get(h) for h in DEFAULT_HEADER]


def workbook_bytes(rows, header=None, extra_sheets=None, first_sheet_title="Sheet1"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = first_sheet_title
    ws.append(DEFAULT_HEADER if header is None else header)
    for row in rows:
        ws.append(row)
    for title, sheet_rows in (extra_sheets or {}).items():
        other = wb.create_sheet(title)
        for row in sheet_rows:
            other.append(row)
    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def parse(rows, **kwargs):
    return parse_workbook(workbook_bytes(rows, **kwargs))


def codes(result, severity=None):
    return [i.code for i in result.issues if severity is None or i.severity == severity]


# --- Reference fixture ------------------------------------------------------------------


def test_fixture_parses_to_25_students_74_windows_84_options():
    result = parse_workbook(FIXTURE)
    assert len(result.students) == 25
    assert result.window_count == 74
    assert result.option_count == 84


def test_fixture_option_counts_per_place():
    result = parse_workbook(FIXTURE)
    per_place = {place: 0 for place in Place}
    for student in result.students:
        for window in student.windows:
            for place in window.places:
                per_place[place] += 1
    assert per_place == {Place.HOME: 55, Place.MALL: 25, Place.SCHOOL: 4}


def test_fixture_has_no_errors_and_merging_changes_nothing():
    result = parse_workbook(FIXTURE)
    assert result.errors == []
    assert sum(len(s.options) for s in result.students) == 84


def test_fixture_accepts_path_string_and_bytes():
    from_bytes = parse_workbook(FIXTURE.read_bytes())
    from_str = parse_workbook(str(FIXTURE))
    assert from_bytes.window_count == from_str.window_count == 74


# --- Availability cell parsing ----------------------------------------------------------


def test_single_window_with_two_places():
    result = parse([student_row(sunday="07:00-17:15 (בית, קניון איילון)")])
    (window,) = result.students[0].windows
    assert (window.day, window.start, window.end) == (0, 7 * 60, 17 * 60 + 15)
    assert window.places == (Place.HOME, Place.MALL)


def test_school_tag_is_not_confused_with_home_prefix():
    result = parse([student_row(sunday="08:00-10:00 (בית הספר)")])
    assert result.students[0].windows[0].places == (Place.SCHOOL,)


def test_each_day_column_maps_to_its_weekday_index():
    cells = {day: f"0{i + 8}:00-1{i}:00 (בית)" for i, day in enumerate(DAYS)}
    result = parse([student_row(**cells)])
    assert [w.day for w in result.students[0].windows] == [0, 1, 2, 3, 4, 5]


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r", " ", "  ", " "])
def test_windows_separated_by_any_line_break_or_whitespace(separator):
    cell = f"08:00-10:00 (בית){separator}12:00-14:00 (קניון איילון)"
    result = parse([student_row(sunday=cell)])
    assert result.errors == []
    assert [(w.start, w.end) for w in result.students[0].windows] == [(480, 600), (720, 840)]


def test_windows_line_endings_inside_multiline_cell():
    cell = "08:00-10:00 (בית)\r\n12:00-14:00 (בית)\r\n16:00-18:00 (בית)"
    result = parse([student_row(sunday=cell)])
    assert result.errors == []
    assert len(result.students[0].windows) == 3


def test_invisible_rtl_marks_and_en_dash_are_tolerated():
    cell = "‏08:00–‏10:00 (‏בית‏)"
    result = parse([student_row(sunday=cell)])
    assert result.errors == []
    assert result.students[0].windows[0].places == (Place.HOME,)


def test_whitespace_variants_inside_window_and_tags():
    result = parse([student_row(sunday="8:00 - 10:00 ( בית ,  קניון   איילון )")])
    assert result.errors == []
    assert result.students[0].windows[0].places == (Place.HOME, Place.MALL)


def test_repeated_tag_in_one_window_is_collapsed():
    result = parse([student_row(sunday="08:00-10:00 (בית, בית)")])
    assert result.students[0].windows[0].places == (Place.HOME,)
    assert result.option_count == 1


def test_midnight_end_time_is_allowed():
    result = parse([student_row(sunday="22:00-24:00 (בית)")])
    assert result.errors == []
    assert result.students[0].windows[0].end == 24 * 60


# --- Malformed availability -------------------------------------------------------------


def test_unknown_tag_is_an_error_and_valid_tags_survive():
    result = parse([student_row(sunday="08:00-10:00 (בית, חניון)")])
    assert codes(result, "error") == ["UNKNOWN_TAG"]
    assert result.students[0].windows[0].places == (Place.HOME,)


def test_window_with_only_unknown_tag_is_dropped():
    result = parse([student_row(sunday="08:00-10:00 (חניון)")])
    assert codes(result, "error") == ["UNKNOWN_TAG"]
    assert result.students[0].windows == ()
    assert "NO_AVAILABILITY" in codes(result, "warning")


def test_empty_tag_list_is_an_error():
    result = parse([student_row(sunday="08:00-10:00 ()")])
    assert codes(result, "error") == ["EMPTY_TAG"]
    assert result.students[0].windows == ()


@pytest.mark.parametrize("cell", ["10:00-08:00 (בית)", "09:00-09:00 (בית)"])
def test_end_not_after_start_is_an_error_and_window_dropped(cell):
    result = parse([student_row(sunday=cell)])
    assert codes(result, "error") == ["END_BEFORE_START"]
    assert result.students[0].windows == ()


@pytest.mark.parametrize("cell", ["25:00-26:00 (בית)", "08:75-10:00 (בית)", "08:00-24:30 (בית)"])
def test_impossible_clock_time_is_an_error(cell):
    result = parse([student_row(sunday=cell)])
    assert codes(result, "error") == ["BAD_TIME"]
    assert result.students[0].windows == ()


def test_bad_window_does_not_discard_good_windows_in_same_cell():
    cell = "10:00-08:00 (בית)\n12:00-14:00 (בית)"
    result = parse([student_row(sunday=cell)])
    assert codes(result, "error") == ["END_BEFORE_START"]
    assert [(w.start, w.end) for w in result.students[0].windows] == [(720, 840)]


def test_leftover_text_is_an_error_but_valid_windows_are_kept():
    result = parse([student_row(sunday="08:00-10:00 (בית) SECRET-NOTE 12:00-14:00 (בית)")])
    assert codes(result, "error") == ["UNPARSEABLE_TEXT"]
    assert len(result.students[0].windows) == 2


def test_window_without_parentheses_is_unparseable():
    result = parse([student_row(sunday="08:00-10:00 בית")])
    assert codes(result, "error") == ["UNPARSEABLE_TEXT"]
    assert result.students[0].windows == ()


def test_non_text_availability_cell_is_unparseable():
    result = parse([student_row(sunday=12345)])
    assert codes(result, "error") == ["UNPARSEABLE_TEXT"]


def test_issue_locates_the_problem_by_row_column_and_student_id():
    result = parse([student_row("S1"), student_row("S2", **{"יום שלישי": "10:00-08:00 (בית)"})])
    (issue,) = result.errors
    assert (issue.row, issue.column, issue.student_id) == (3, "יום שלישי", "S2")


# --- Student IDs ------------------------------------------------------------------------


def test_missing_id_excludes_the_row():
    result = parse([student_row("S1", "08:00-10:00 (בית)"), student_row(None, "08:00-10:00 (בית)")])
    assert [s.id for s in result.students] == ["S1"]
    (issue,) = result.errors
    assert (issue.code, issue.row) == ("MISSING_ID", 3)


def test_blank_string_id_counts_as_missing():
    result = parse([student_row("   ", "08:00-10:00 (בית)")])
    assert result.students == []
    assert codes(result, "error") == ["MISSING_ID"]


def test_duplicate_id_excludes_every_row_with_that_id():
    rows = [student_row("S1"), student_row("S2"), student_row("S1")]
    result = parse(rows)
    assert [s.id for s in result.students] == ["S2"]
    assert codes(result, "error") == ["DUPLICATE_ID", "DUPLICATE_ID"]
    assert sorted(i.row for i in result.errors) == [2, 4]


def test_numeric_ids_are_normalised_to_plain_text():
    result = parse([student_row(1001.0), student_row(1002)])
    assert [s.id for s in result.students] == ["1001", "1002"]


def test_ids_are_trimmed_and_compared_case_sensitively():
    result = parse([student_row(" s1 "), student_row("S1")])
    assert [s.id for s in result.students] == ["s1", "S1"]


# --- Workbook structure -----------------------------------------------------------------


def test_only_first_sheet_is_read_whatever_its_name():
    other = [DEFAULT_HEADER, student_row("OTHER1"), student_row("OTHER2")]
    data = workbook_bytes([student_row("S1")], extra_sheets={"Summary": other},
                          first_sheet_title="Anything at all")
    result = parse_workbook(data)
    assert [s.id for s in result.students] == ["S1"]


def test_extra_sheets_with_junk_do_not_matter():
    data = workbook_bytes([student_row("S1")], extra_sheets={"notes": [["x", "y"], [1, 2]]})
    assert parse_workbook(data).errors == []


def test_columns_in_a_different_order_and_unknown_columns_ignored():
    header = ["אימייל", "מזהה תלמיד", "עמודה מיותרת", "יום שישי", "שם התלמיד", "יום ראשון",
              "יום שני", "יום שלישי", "יום רביעי", "יום חמישי", "כתובת בית"]
    rows = [["a@example.com", "S9", "junk", "09:00-11:00 (קניון איילון)", "Someone",
             "08:00-10:00 (בית)", None, None, None, None, "ביאליק 1, רמת גן"]]
    result = parse(rows, header=header)
    (student,) = result.students
    assert result.errors == []
    assert student.id == "S9"
    assert student.home_address == "ביאליק 1, רמת גן"
    assert [(w.day, w.places) for w in student.windows] == [(0, (Place.HOME,)),
                                                              (5, (Place.MALL,))]


def test_header_text_is_matched_after_trimming_and_invisible_marks():
    header = [f"‏ {h} " for h in DEFAULT_HEADER]
    result = parse([student_row("S1", "08:00-10:00 (בית)")], header=header)
    assert result.errors == []
    assert result.students[0].windows


def test_blank_rows_above_the_header_and_between_students_are_skipped():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append([])
    ws.append(DEFAULT_HEADER)
    ws.append(student_row("S1", "08:00-10:00 (בית)"))
    ws.append([])
    ws.append(student_row("S2", "08:00-10:00 (בית)"))
    buffer = BytesIO()
    wb.save(buffer)
    result = parse_workbook(buffer.getvalue())
    assert [s.id for s in result.students] == ["S1", "S2"]
    assert result.errors == []


@pytest.mark.parametrize("missing", ["מזהה תלמיד", "שם התלמיד", "יום שני"])
def test_missing_required_column_is_a_file_level_error(missing):
    header = [h for h in DEFAULT_HEADER if h != missing]
    row = dict(zip(DEFAULT_HEADER, student_row("S1", "08:00-10:00 (בית)"), strict=True))
    result = parse([[row[h] for h in header]], header=header)
    assert result.students == []
    (issue,) = result.errors
    assert (issue.code, issue.column) == ("MISSING_COLUMN", missing)


def test_optional_columns_may_be_absent():
    optional = {"בקשות מיוחדות", "אימייל", "טלפון", "כתובת בית", "בית ספר"}
    header = [h for h in DEFAULT_HEADER if h not in optional]
    row = dict(zip(DEFAULT_HEADER, student_row("S1", "08:00-10:00 (קניון איילון)"), strict=True))
    result = parse([[row[h] for h in header]], header=header)
    assert result.errors == []
    assert result.students[0].email is None


def test_duplicate_header_uses_first_column_and_warns():
    header = [*DEFAULT_HEADER, "מזהה תלמיד"]
    rows = [[*student_row("S1", "08:00-10:00 (בית)"), "OTHER"]]
    result = parse(rows, header=header)
    assert result.students[0].id == "S1"
    assert codes(result, "warning") == ["DUPLICATE_COLUMN"]


def test_empty_sheet_is_an_error():
    wb = openpyxl.Workbook()
    buffer = BytesIO()
    wb.save(buffer)
    result = parse_workbook(buffer.getvalue())
    assert codes(result, "error") == ["EMPTY_SHEET"]


@pytest.mark.parametrize("garbage", [b"", b"not an excel file", b"PK\x03\x04truncated"])
def test_unreadable_file_reports_an_error_instead_of_raising(garbage):
    result = parse_workbook(garbage)
    assert codes(result, "error") == ["FILE_UNREADABLE"]
    assert result.students == []


# --- Warnings ---------------------------------------------------------------------------


def test_student_without_windows_gets_a_warning_and_is_kept():
    result = parse([student_row("S1")])
    assert [s.id for s in result.students] == ["S1"]
    assert codes(result) == ["NO_AVAILABILITY"]
    assert result.errors == []


def test_missing_address_warns_only_when_student_has_home_options():
    home = student_row("S1", "08:00-10:00 (בית)", **{"כתובת בית": None})
    mall_only = student_row("S2", "08:00-10:00 (קניון איילון)", **{"כתובת בית": None})
    result = parse([home, mall_only])
    assert [(i.code, i.student_id) for i in result.warnings] == [("MISSING_ADDRESS", "S1")]


def test_missing_school_text_warns_only_when_student_has_school_options():
    school = student_row("S1", "08:00-10:00 (בית הספר)", **{"בית ספר": None})
    home_only = student_row("S2", "08:00-10:00 (בית)", **{"בית ספר": None})
    result = parse([school, home_only])
    assert [(i.code, i.student_id) for i in result.warnings] == [("MISSING_SCHOOL", "S1")]


def test_optional_text_fields_are_trimmed_and_blank_becomes_none():
    result = parse([student_row("S1", "08:00-10:00 (בית)", **{"כתובת בית": "  הרצל 1, רמת גן ",
                                                              "בקשות מיוחדות": "   "})])
    student = result.students[0]
    assert student.home_address == "הרצל 1, רמת גן"
    assert student.special_requests is None


# --- Normalisation (merge) --------------------------------------------------------------


def test_overlapping_and_touching_windows_of_same_place_merge():
    cell = "08:00-10:00 (בית)\n09:30-11:00 (בית)\n11:00-12:00 (בית)\n14:00-15:00 (בית)"
    result = parse([student_row(sunday=cell)])
    options = result.students[0].options
    assert [(o.place, o.start, o.end) for o in options] == [(Place.HOME, 480, 720),
                                                              (Place.HOME, 840, 900)]
    assert result.window_count == 4  # raw windows are kept as parsed


def test_windows_of_different_places_do_not_merge():
    cell = "08:00-10:00 (בית)\n09:00-11:00 (קניון איילון)"
    options = parse([student_row(sunday=cell)]).students[0].options
    assert sorted((o.place.value, o.start, o.end) for o in options) == [
        ("HOME", 480, 600), ("MALL", 540, 660)]


def test_multi_place_window_merges_per_place():
    cell = "08:00-10:00 (בית, קניון איילון)\n09:00-11:00 (בית)"
    options = parse([student_row(sunday=cell)]).students[0].options
    assert sorted((o.place.value, o.start, o.end) for o in options) == [
        ("HOME", 480, 660), ("MALL", 480, 600)]


def test_windows_on_different_days_do_not_merge():
    result = parse([student_row(sunday="08:00-10:00 (בית)", **{"יום שני": "09:00-11:00 (בית)"})])
    assert len(result.students[0].options) == 2


# --- Privacy ----------------------------------------------------------------------------


def test_issues_never_contain_personal_details():
    row = student_row("S1", "10:00-08:00 (חניון) LEFTOVER-TEXT",
                      name="Secret Name", **{"אימייל": "secret@mail.test",
                                              "טלפון": "054-9999999",
                                              "כתובת בית": "רחוב סודי 99, עיר"})
    bad = student_row(None, name="Other Secret", **{"אימייל": "other@mail.test"})
    result = parse([row, bad])
    assert result.issues
    text = " ".join(repr(i) for i in result.issues)
    for secret in ("Secret Name", "Other Secret", "secret@mail.test", "other@mail.test",
                   "054-9999999", "רחוב סודי", "LEFTOVER-TEXT"):
        assert secret not in text


# --- No silent drops (SPEC §4) ----------------------------------------------------------


def dropped(result):
    return [(i.code, i.dropped) for i in result.issues if i.dropped]


def test_dropped_kind_is_set_for_every_dropping_issue():
    rows = [
        student_row("S1", "10:00-08:00 (בית)"),
        student_row("S2", "08:00-10:00 (חניון)"),
        student_row("S3", "08:00-10:00 (בית, חניון)"),
        student_row("S4", "08:00-10:00 ()"),
        student_row("S5", "25:00-26:00 (בית)"),
        student_row("S6", "08:00-10:00 (בית) leftover"),
        student_row("S7", sunday=42),
        student_row(None),
        student_row("S8"),
        student_row("S8"),
    ]
    result = parse(rows)
    assert sorted(dropped(result)) == sorted([
        ("END_BEFORE_START", "window"),
        ("UNKNOWN_TAG", "window"),  # the only tag was unknown, so the whole window is lost
        ("UNKNOWN_TAG", "tag"),  # other tags survive
        ("EMPTY_TAG", "window"),
        ("BAD_TIME", "window"),
        ("UNPARSEABLE_TEXT", "text"),
        ("UNPARSEABLE_TEXT", "text"),
        ("MISSING_ID", "student"),
        ("DUPLICATE_ID", "student"),
        ("DUPLICATE_ID", "student"),
    ])


def test_duplicate_column_is_reported_as_a_dropped_column():
    header = [*DEFAULT_HEADER, "מזהה תלמיד"]
    result = parse([[*student_row("S1"), "OTHER"]], header=header)
    assert dropped(result) == [("DUPLICATE_COLUMN", "column")]


def test_warnings_that_drop_nothing_have_no_dropped_kind():
    result = parse([student_row("S1")])
    assert result.warnings and dropped(result) == []


def test_every_input_row_is_kept_or_named_by_an_issue():
    rows = [
        student_row("S1", "08:00-10:00 (בית)"),
        student_row(None, "08:00-10:00 (בית)"),
        student_row("S2"),
        student_row("S2"),
        student_row("S3", "garbage"),
        student_row("S4"),
    ]
    result = parse(rows)
    kept = {s.row for s in result.students}
    excluded = {i.row for i in result.issues if i.dropped == "student"}
    assert kept | excluded == set(range(2, 2 + len(rows)))
    assert kept.isdisjoint(excluded)


def test_the_fixture_drops_nothing():
    assert dropped(parse_workbook(FIXTURE)) == []
