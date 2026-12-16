"""Disk persistence for "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16, instructor report): a day
the instructor locked, and the "נשלח" message marks alongside it, surviving a backend restart and
a *newer* Base44 export re-uploaded for the *same* week -- the instructor's own real use case is
committing to Sunday now and coming back later to fill the rest of the week, often against a
fresher export.

Nothing stored here is a home address or any routing detail (CLAUDE.md: addresses are never
persisted) -- only phone/name (needed to re-match a locked lesson to the newer export, since a
student's own ID is not guaranteed to stay identical between two exports of the same week), day/
time/lesson-type/place-*kind* (HOME/MALL/SCHOOL, never a specific address), and sent-message text.
Same real-data home, and the same privacy profile, as the roster upload itself already kept at
C:\\SchedulerData -- never inside the repo tree.
"""

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from scheduler.models import Student


def _normalize_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = "".join(ch for ch in phone if ch.isdigit())
    return digits or None


def _normalize_name(name: str | None) -> str | None:
    if not name:
        return None
    collapsed = " ".join(name.split()).strip().lower()
    return collapsed or None


@dataclass(frozen=True)
class LockedLessonRecord:
    """One locked lesson's shape, enough to rebuild a `Lesson` against whatever roster is
    uploaded next -- `pickup`/`drop` are `Place` values (HOME/MALL/SCHOOL), never an address."""

    phone: str | None
    name: str
    day: int
    start: int
    end: int
    lesson_type: str
    pickup: str
    drop: str
    chained: bool
    override_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SentMessageRecord:
    phone: str | None
    name: str
    day: int
    text: str


@dataclass(frozen=True)
class WeekLockRecord:
    week_start: str  # ISO date (always a Sunday)
    locked_days: tuple[int, ...] = ()
    locked_lessons: tuple[LockedLessonRecord, ...] = ()
    sent_messages: tuple[SentMessageRecord, ...] = ()


def load_week_lock(path: str | Path) -> WeekLockRecord | None:
    """`None` if there's nothing on disk yet, or the file doesn't parse -- a corrupt/missing
    lock file must never block an upload; it just means nothing gets re-attached."""
    file = Path(path)
    if not file.exists():
        return None
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    try:
        return WeekLockRecord(
            week_start=raw["week_start"],
            locked_days=tuple(raw.get("locked_days", ())),
            locked_lessons=tuple(
                LockedLessonRecord(
                    phone=item.get("phone"), name=item["name"], day=item["day"],
                    start=item["start"], end=item["end"], lesson_type=item["lesson_type"],
                    pickup=item["pickup"], drop=item["drop"], chained=item["chained"],
                    override_codes=tuple(item.get("override_codes", ())),
                )
                for item in raw.get("locked_lessons", ())
            ),
            sent_messages=tuple(
                SentMessageRecord(
                    phone=item.get("phone"), name=item["name"], day=item["day"], text=item["text"],
                )
                for item in raw.get("sent_messages", ())
            ),
        )
    except (KeyError, TypeError):
        return None


def save_week_lock(path: str | Path, record: WeekLockRecord) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "week_start": record.week_start,
        "locked_days": list(record.locked_days),
        "locked_lessons": [asdict(item) for item in record.locked_lessons],
        "sent_messages": [asdict(item) for item in record.sent_messages],
    }
    file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def clear_week_lock(path: str | Path) -> None:
    """"התחל שבוע חדש": forgets the locked week entirely, on disk."""
    Path(path).unlink(missing_ok=True)


@dataclass
class StudentLookup:
    """Built once per match attempt from the newly uploaded roster -- an ambiguous phone or
    name (shared by two or more students) is excluded from its own lookup rather than guessing,
    so a locked lesson with a genuinely ambiguous match falls through to "missing" instead of
    silently attaching to the wrong person."""

    by_phone: dict[str, Student] = field(default_factory=dict)
    by_name: dict[str, Student] = field(default_factory=dict)
    phone_dupes: set[str] = field(default_factory=set)
    name_dupes: set[str] = field(default_factory=set)


def build_student_lookup(students: list[Student]) -> StudentLookup:
    lookup = StudentLookup()
    for student in students:
        phone = _normalize_phone(student.phone)
        if phone:
            if phone in lookup.by_phone:
                lookup.phone_dupes.add(phone)
            lookup.by_phone[phone] = student
        name = _normalize_name(student.name)
        if name:
            if name in lookup.by_name:
                lookup.name_dupes.add(name)
            lookup.by_name[name] = student
    return lookup


def match_student(phone: str | None, name: str, lookup: StudentLookup) -> Student | None:
    """Phone first, name as a fallback (instructor report: a student's own ID can differ
    between two exports of the same week, but phone/name usually don't)."""
    normalized_phone = _normalize_phone(phone)
    if normalized_phone and normalized_phone not in lookup.phone_dupes:
        student = lookup.by_phone.get(normalized_phone)
        if student is not None:
            return student
    normalized_name = _normalize_name(name)
    if normalized_name and normalized_name not in lookup.name_dupes:
        return lookup.by_name.get(normalized_name)
    return None
