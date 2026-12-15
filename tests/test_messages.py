"""Tests for the shared per-student message text, phone normalisation and WhatsApp link
building (SPEC §8/§10, added 2026-12-06) -- used by both the Messages screen and the export's
own "הודעות" sheet."""

from datetime import date
from urllib.parse import unquote

from scheduler.messages import (
    build_student_message,
    first_name,
    normalize_israeli_phone,
    whatsapp_link,
)
from scheduler.models import (
    DayHours,
    DrivingTest,
    Lesson,
    LessonType,
    Location,
    Place,
    Settings,
    Student,
)


def _settings(**overrides):
    base = {"working_hours": {day: DayHours(0, 24 * 60) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


def _student(student_id, name, phone=None):
    return Student(id=student_id, name=name, row=2, windows=(), phone=phone)


def _home(student_id):
    return Location(Place.HOME, f"home:{student_id}", verified=True)


# --- first_name ------------------------------------------------------------------------------


def test_first_name_takes_the_first_word():
    assert first_name("אגמון כהן") == "אגמון"


def test_first_name_falls_back_to_the_full_name_when_it_has_one_word():
    assert first_name("אגמון") == "אגמון"


# --- normalize_israeli_phone ------------------------------------------------------------------


def test_normalize_israeli_phone_converts_a_leading_zero_to_972():
    assert normalize_israeli_phone("050-1234567") == "972501234567"


def test_normalize_israeli_phone_strips_non_digit_characters():
    assert normalize_israeli_phone("052 123 4567") == "972521234567"


def test_normalize_israeli_phone_accepts_an_already_international_number():
    assert normalize_israeli_phone("972501234567") == "972501234567"


def test_normalize_israeli_phone_returns_none_for_nothing_usable():
    assert normalize_israeli_phone(None) is None
    assert normalize_israeli_phone("") is None
    assert normalize_israeli_phone("abc") is None
    assert normalize_israeli_phone("123") is None


# --- whatsapp_link ----------------------------------------------------------------------------


def test_whatsapp_link_uses_the_normalized_number_when_a_phone_is_on_file():
    link = whatsapp_link("050-1234567", "הודעה")
    assert link.startswith("https://wa.me/972501234567?text=")
    assert unquote(link.split("text=", 1)[1]) == "הודעה"


def test_whatsapp_link_falls_back_to_a_contact_picker_with_no_number():
    link = whatsapp_link(None, "הודעה")
    assert link.startswith("https://wa.me/?text=")


def test_whatsapp_link_falls_back_when_the_phone_cannot_be_normalized():
    link = whatsapp_link("abc", "הודעה")
    assert link.startswith("https://wa.me/?text=")


# --- build_student_message ---------------------------------------------------------------------


def test_build_student_message_returns_none_with_no_lessons_and_no_test():
    student = _student("S1", "אגמון כהן")
    message = build_student_message(
        student, [], None, None, _settings(), date(2026, 12, 6), {},
    )
    assert message is None


def test_build_student_message_opening_and_closing_lines():
    student = _student("S1", "אגמון כהן")
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    message = build_student_message(
        student, [lesson], None, None, _settings(), date(2026, 12, 6), {},
    )
    lines = message.split("\n")
    assert lines[0] == "מה קורה אגמון?"
    assert lines[-1] == "ניפגש :)"  # SPEC §8 (fixed 2026-12-15): was misspelled "נפגש"


def test_build_student_message_test_line_uses_the_mall_and_block_start():
    student = _student("S1", "דנה")
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    message = build_student_message(student, [], test, None, _settings(), date(2026, 12, 6), {})
    assert "קניון איילון" in message
    assert "ניפגש :)" in message.split("\n")[-1]


def test_build_student_message_regular_lesson_names_both_ends_even_when_equal():
    # SPEC §8 (redone 2026-12-15, instructor report): "מ-<pickup> וסיום ב-<drop-off>", both
    # ends always shown, even when pickup and drop-off are the same place.
    student = _student("S1", "אגמון כהן")
    lesson = Lesson(
        student_id="S1", day=0, start=480, end=540, lesson_type=LessonType.STANDARD,
        pickup=_home("S1"), drop=_home("S1"),
    )
    message = build_student_message(
        student, [lesson], None, None, _settings(), date(2026, 12, 6), {},
    )
    assert "מ-בית וסיום ב-בית" in message


def test_build_student_message_driving_test_uses_the_mall_for_both_ends():
    student = _student("S1", "דנה")
    test = DrivingTest(day=2, test_start=14 * 60, student_ids=("S1",))
    message = build_student_message(student, [], test, None, _settings(), date(2026, 12, 6), {})
    assert "מ-קניון איילון וסיום ב-קניון איילון" in message
