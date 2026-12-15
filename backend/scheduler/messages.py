"""The per-student WhatsApp message text (SPEC §8/§10): one function, used by both the
Messages screen (main.py's /api/messages) and the export's own "הודעות" sheet (export.py), so
the two can never drift apart. Phone numbers are session-only input (scheduler.models.Student
.phone, from the roster's optional "טלפון" column) -- never persisted to disk and never logged,
same as every other personal field (CLAUDE.md)."""

import re
from datetime import date, timedelta
from urllib.parse import quote

from scheduler.formatting import (
    DAY_NAMES,
    LESSON_TYPE_LABELS,
    PLACE_FALLBACK,
    driving_test_label,
    format_time,
    place_display,
)
from scheduler.models import (
    DrivingTest,
    InternalTest,
    Lesson,
    LessonType,
    Location,
    Place,
    Settings,
    Student,
)
from scheduler.places import PlaceEntry
from scheduler.routing import INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME
from scheduler.rules import TravelMinutes, internal_test_option_for_lesson


def first_name(name: str) -> str:
    """The opening line's "{שם פרטי}" (SPEC §8, added 2026-12-06, instructor report): the first
    word of the student's name as entered in the roster, falling back to the full name when it
    has only one word."""
    parts = name.split()
    return parts[0] if parts else name


def normalize_israeli_phone(phone: str | None) -> str | None:
    """Converts a raw roster phone number (e.g. "050-1234567") to the digits-only
    international form wa.me needs (e.g. "972501234567"). Returns None when there's nothing
    usable, so the caller falls back to a contact-picker link with no number pre-filled."""
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if not digits:
        return None
    if digits.startswith("0"):
        digits = "972" + digits[1:]
    return digits if len(digits) >= 11 else None


def whatsapp_link(phone: str | None, message: str) -> str:
    """SPEC §8 (added 2026-12-06): a direct chat link (https://wa.me/<number>?text=...) when a
    usable phone number is on file, else a contact-picker link (https://wa.me/?text=...) so the
    instructor picks the student himself."""
    text = quote(message)
    normalized = normalize_israeli_phone(phone)
    return f"https://wa.me/{normalized}?text={text}" if normalized else f"https://wa.me/?text={text}"


def build_student_message(
    student: Student,
    lessons: list[Lesson],
    test: DrivingTest | None,
    internal_test: InternalTest | None,
    settings: Settings,
    week_start: date,
    places_by_id: dict[str, PlaceEntry],
    travel_minutes: TravelMinutes | None = None,
    meeting_point: Location | None = None,
) -> str | None:
    """A ready-to-send Hebrew WhatsApp message listing a student's lessons this week (SPEC §8/
    §10) -- the instructor sends it manually (SPEC §8's Q14 decision: v1 never sends anything
    itself). Returns None for a student with no lesson and no driving test this week, who gets
    no message at all. A driving-test student's message gets a test line too (SPEC §6.x), even
    on a week where that's the only thing in it."""
    if not lessons and test is None:
        return None
    lines = [f"מה קורה {first_name(student.name)}?"]
    if lessons:
        lines.append("השיעורים שלך השבוע:")
    for lesson in lessons:
        lesson_date = (week_start + timedelta(days=lesson.day)).strftime("%d/%m")
        if lesson.lesson_type == LessonType.INTERNAL_TEST:
            # SPEC §6.7/§8 (fixed 2026-11-29, instructor report): the exact test time, not the
            # session's own start/end -- disambiguated by each offered option's own feasible
            # start window (internal_test_option_for_lesson, solver.py), not just matching by
            # day, which is ambiguous whenever 2+ options share a day.
            option = (
                internal_test_option_for_lesson(
                    internal_test, lesson, settings, meeting_point, travel_minutes,
                ) if internal_test is not None and travel_minutes is not None else None
            )
            test_time = format_time(option.test_start) if option is not None else ""
            # SPEC §8 (redone 2026-12-15, instructor report): an internal test's own fixed
            # point (the meeting point, not the lesson's real pickup/drop -- those are a
            # scheduling detail, not where the student actually experiences this session) for
            # both ends of the new unified pickup/drop phrase, same as a driving test's own
            # fixed point below -- the old separate "נקודת מפגש:" label is now redundant with it.
            meeting = INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME
            lines.append(
                f"שיעור כפול + טסט פנימי ביום {DAY_NAMES[lesson.day]} ({lesson_date}) "
                f"ב-{test_time}, מ-{meeting} וסיום ב-{meeting}",
            )
            continue
        pickup_display = place_display(lesson.pickup, places_by_id)
        drop_display = place_display(lesson.drop, places_by_id)
        # SPEC §8 (redone 2026-12-15, instructor report): always both ends, even when pickup
        # and drop-off are the same place -- the student should never have to guess whether an
        # omitted drop-off meant "same as pickup" or was simply left out.
        lines.append(
            f"יום {DAY_NAMES[lesson.day]} ({lesson_date}), "
            f"{format_time(lesson.start)}-{format_time(lesson.end)}: "
            f"{LESSON_TYPE_LABELS[lesson.lesson_type.value]}, "
            f"מ-{pickup_display} וסיום ב-{drop_display}",
        )
    if test is not None:
        test_date = (week_start + timedelta(days=test.day)).strftime("%d/%m")
        block_start_text = format_time(test.block_start(settings))
        # SPEC §6.5/§8: a driving-test block is mall-anchored on both ends (pickup before the
        # test, drop back after) -- its own fixed point, same as the internal test's above.
        mall = PLACE_FALLBACK[Place.MALL]
        lines.append(
            f"{driving_test_label(test.student_ids)} ביום {DAY_NAMES[test.day]} "
            f"({test_date}) ב-{format_time(test.test_start)}, "
            f"מ-{mall} וסיום ב-{mall} (איסוף ב-{block_start_text})",
        )
    lines.append("ניפגש :)")
    return "\n".join(lines)
