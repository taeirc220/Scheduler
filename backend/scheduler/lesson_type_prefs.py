"""Remembered per-student lesson-type preference (SPEC §5.1/§6.3), across weeks.

ID-only, non-personal (a student ID and an AUTO/STANDARD_ONLY/DOUBLE_ONLY enum value -- never a
name, address, or anything else about the student), so it's allowed to persist to disk the same
way the Places list does (CLAUDE.md: addresses are never persisted; this isn't one). The
instructor's own description of how he actually works: a student starts on STANDARD_ONLY and
moves to DOUBLE_ONLY around their 15th lesson, so this setting describes a weeks-long stage, not
a one-off choice to re-make every run.
"""

import json
from pathlib import Path

from scheduler.models import LessonTypeMode


def load_lesson_type_modes(path: str | Path) -> dict[str, LessonTypeMode]:
    """Every remembered student_id -> mode. An empty dict if the file doesn't exist yet, or if
    any entry doesn't parse -- a corrupt preferences file should never block the app, just lose
    the remembered choices (the instructor sees everyone back at AUTO, not an error page)."""
    file = Path(path)
    if not file.exists():
        return {}
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
        return {student_id: LessonTypeMode(value) for student_id, value in raw.items()}
    except (json.JSONDecodeError, ValueError, AttributeError):
        return {}


def save_lesson_type_modes(path: str | Path, modes: dict[str, LessonTypeMode]) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        json.dumps({sid: mode.value for sid, mode in modes.items()}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
