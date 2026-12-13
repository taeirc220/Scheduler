"""Hebrew display formatting shared by the export workbook (export.py) and the per-student
message text (messages.py) -- moved out of export.py so messages.py can use the same day names/
place/lesson-type labels without export.py and messages.py importing each other."""

from scheduler.models import Location, Place
from scheduler.places import PlaceEntry

# Bare day names (no "יום" prefix -- that's its own column), Sunday first, matching DAY_HEADERS'
# own order (SPEC §4).
DAY_NAMES = ("ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי")

PLACE_FALLBACK = {Place.HOME: "בית", Place.MALL: "קניון איילון", Place.SCHOOL: "בית הספר"}
LESSON_TYPE_LABELS = {
    "STANDARD": "שיעור וחצי", "DOUBLE": "שיעור כפול", "INTERNAL_TEST": "שיעור כפול + טסט פנימי",
}

# Short Hebrew labels for a manual-edit override's rule codes (SPEC §6.1/§8, added 2026-12-13),
# shown in the exported workbook next to an overridden lesson -- rules.OVERRIDABLE_CODES' own
# set, not every code validate() can produce (H2_OVERLAP and the structural checks can never be
# overridden, so they never reach here). An unknown code falls back to the code itself, same as
# the frontend's own ruleIssueLabels.ts.
OVERRIDE_CODE_LABELS = {
    "H1_WINDOW": "מחוץ לחלון הזמינות",
    "H2_TRAVEL_UNKNOWN": "זמן נסיעה לא ידוע",
    "H2_GAP_TOO_SHORT": "אין מספיק זמן נסיעה",
    "H2_CHAIN_LEG_TOO_LONG": "קטע חיבור ארוך מדי",
    "H6_OUTSIDE_HOURS": "מחוץ לשעות העבודה",
    "H7_TOO_MANY_SESSIONS": "יותר מדי שיעורים ביום זה",
    "H7_TOO_MANY_EXCEPTION_DAYS": "יותר מיום חריג אחד השבוע",
    "H8_TOO_MANY_SESSIONS_FOR_STUDENT": "מעבר למקסימום המפגשים השבועי",
    "H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK": "שלושה שיעורים ברצף בלי הפסקה",
    "H11_LESSON_TYPE_STAGE": "סוג שיעור לא תואם לשלב",
}


def override_note(override_codes: tuple[str, ...]) -> str:
    """"" (nothing) for a lesson with no override, else " (שובץ ידנית בחריגה: ...)" -- appended
    straight onto a lesson's own type-label cell, the same way an internal test's fixed time
    already is (see `_internal_test_detail`), so the workbook needs no extra column."""
    if not override_codes:
        return ""
    labels = ", ".join(OVERRIDE_CODE_LABELS.get(code, code) for code in override_codes)
    return f" (שובץ ידנית בחריגה: {labels})"


def driving_test_label(student_ids: tuple[str, ...] | list[str]) -> str:
    """A driving-test block's own display label (SPEC §6.5, added 2026-12-04, instructor
    report): names the 1-2 real pre-test lessons riding along with the test itself, distinct
    from "טסט פנימי" (`LESSON_TYPE_LABELS["INTERNAL_TEST"]`), an unrelated feature."""
    return "טסט + שיעור בודד" if len(student_ids) == 1 else "טסט + 2 שיעורים בודדים"


def format_time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def place_display(location: Location, places_by_id: dict[str, PlaceEntry]) -> str:
    """The specific place a pickup/drop-off means to the instructor (not just its type):
    a school's own name, the mall's name, or "בית" for a home -- never the student's actual
    home address (CLAUDE.md: home addresses are never persisted, and aren't shown here either,
    even transiently in an exported file or message)."""
    if location.place == Place.HOME:
        return PLACE_FALLBACK[Place.HOME]
    place_id = location.key.split(":", 1)[1]
    entry = places_by_id.get(place_id)
    if entry is not None and entry.aliases:
        return entry.aliases[0]
    return PLACE_FALLBACK[location.place]
