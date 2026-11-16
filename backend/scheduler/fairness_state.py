"""Cross-week fairness state for the cost-aware objective (SPEC §6.2, added 2026-11-16).

ID-only, non-personal (a student ID and a missed-week count -- never a name, address, or
anything else about the student), the same basis `lesson_type_prefs.py` persists on. Tracks how
many consecutive weeks each student has had zero lessons, so a student who's structurally
expensive to reach doesn't become a permanent write-off: their value is boosted a little more
for each consecutive week missed (`Settings.fairness_boost_per_missed_week`, capped at
`fairness_boost_max`), until they're scheduled again, which resets them to zero.

Updated once per week, at export (`main.py`), keyed by week_start so re-exporting the same week
never counts it twice.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class FairnessState:
    last_counted_week_start: str | None = None
    consecutive_missed_weeks: dict[str, int] = field(default_factory=dict)


def load_fairness_state(path: str | Path) -> FairnessState:
    """An empty, fresh state if the file doesn't exist yet, or if it doesn't parse -- a corrupt
    state file should never block a solve, just lose the remembered rotation history (SPEC
    §6.2: every student simply starts back at no boost, not an error)."""
    file = Path(path)
    if not file.exists():
        return FairnessState()
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
        raw_counts = raw.get("consecutive_missed_weeks", {})
        return FairnessState(
            last_counted_week_start=raw.get("last_counted_week_start"),
            consecutive_missed_weeks={
                str(sid): int(count) for sid, count in raw_counts.items()
            },
        )
    except (json.JSONDecodeError, ValueError, AttributeError, TypeError):
        return FairnessState()


def save_fairness_state(path: str | Path, state: FairnessState) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        json.dumps(
            {
                "last_counted_week_start": state.last_counted_week_start,
                "consecutive_missed_weeks": state.consecutive_missed_weeks,
            },
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )


def boost_for(state: FairnessState, fairness_boost_per_missed_week: float) -> dict[str, float]:
    """Each student's current boost (SPEC §6.2's `fairness_boost_per_missed_week`), unclamped --
    `_build_stage1_model`/`_solve_stage2` clamp to `fairness_boost_max` themselves, since that's
    a solve-time setting, not part of the persisted state."""
    return {
        sid: count * fairness_boost_per_missed_week
        for sid, count in state.consecutive_missed_weeks.items()
    }


def update_after_export(
    state: FairnessState, week_start: str, all_student_ids: set[str],
    scheduled_student_ids: set[str],
) -> FairnessState:
    """Advances the rotation state for `week_start` -- a no-op (returns `state` unchanged) if
    that week was already counted, so re-exporting the same week's workbook never double-counts
    it. Every known student not in `scheduled_student_ids` gets +1 consecutive missed week;
    every scheduled one resets to 0. A student seen for the first time starts from 0 (i.e. only
    accrues a boost once they've actually missed a week, never retroactively)."""
    if state.last_counted_week_start == week_start:
        return state
    updated = dict(state.consecutive_missed_weeks)
    for sid in all_student_ids:
        if sid in scheduled_student_ids:
            updated[sid] = 0
        else:
            updated[sid] = updated.get(sid, 0) + 1
    return FairnessState(last_counted_week_start=week_start, consecutive_missed_weeks=updated)
