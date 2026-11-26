"""Remembered per-student lesson-type stage (SPEC §5.1/§6.3), across weeks.

ID-only, non-personal (a student ID and a STANDARD_ONLY/TRANSITIONING/DOUBLE_ONLY enum value --
never a name, address, or anything else about the student), so it's allowed to persist to disk
the same way the Places list does (CLAUDE.md: addresses are never persisted; this isn't one). The
instructor's own description of how he actually works: a student starts on STANDARD_ONLY and
moves to DOUBLE_ONLY (today, via "מעבר לכפול"/TRANSITIONING first) around their 15th lesson, so
this setting describes a weeks-long stage, not a one-off choice to re-make every run.
"""

import json
from pathlib import Path

from scheduler.models import LessonTypeMode

# A stage that existed before "automatic" was removed (SPEC §6.3, 2026-11-26) -- migrated to
# STANDARD_ONLY, the new default, on load, rather than discarded.
_RETIRED_AUTO_VALUE = "AUTO"


def load_lesson_type_modes(path: str | Path) -> dict[str, LessonTypeMode]:
    """Every remembered student_id -> mode. An empty dict if the file doesn't exist yet. A
    retired `AUTO` entry (saved before 2026-11-26) migrates to `STANDARD_ONLY`; any other entry
    that doesn't parse is skipped on its own, not discarded wholesale -- a corrupt preferences
    file should never block the app or lose every other student's own remembered choice."""
    file = Path(path)
    if not file.exists():
        return {}
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    modes: dict[str, LessonTypeMode] = {}
    for student_id, value in raw.items():
        if value == _RETIRED_AUTO_VALUE:
            modes[student_id] = LessonTypeMode.STANDARD_ONLY
            continue
        try:
            modes[student_id] = LessonTypeMode(value)
        except ValueError:
            continue
    return modes


def save_lesson_type_modes(path: str | Path, modes: dict[str, LessonTypeMode]) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        json.dumps({sid: mode.value for sid, mode in modes.items()}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
