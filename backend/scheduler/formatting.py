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
