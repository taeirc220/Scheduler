"""Monthly Routes matrix element counter (SPEC §9, added 2026-12-20, instructor report: Google
billed 11,389 elements against the 10,000/month free cap, with no local visibility into it until
the bill arrived).

Purely a running integer total keyed by calendar month, non-personal (SPEC §5.2's own bar for
disk persistence) -- no address, no student ID, no place text, just a count. Reset implicitly by
month: a new month's first write starts back at zero rather than carrying over.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# Google's own free-tier cap for Routes Compute Route Matrix Essentials, at the time of writing.
FREE_MONTHLY_CAP = 10_000


@dataclass
class MatrixUsage:
    month: str  # "YYYY-MM"
    elements: int = 0


def _current_month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def load_matrix_usage(path: str | Path) -> MatrixUsage:
    """This month's running total -- zero (not last month's leftover count) if the file doesn't
    exist, doesn't parse, or was last written in an earlier month."""
    month = _current_month()
    file = Path(path)
    if not file.exists():
        return MatrixUsage(month=month)
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
        if raw.get("month") != month:
            return MatrixUsage(month=month)
        return MatrixUsage(month=month, elements=int(raw.get("elements", 0)))
    except (json.JSONDecodeError, ValueError, AttributeError, TypeError):
        return MatrixUsage(month=month)


def save_matrix_usage(path: str | Path, usage: MatrixUsage) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        json.dumps({"month": usage.month, "elements": usage.elements}, ensure_ascii=False),
        encoding="utf-8",
    )


def record_matrix_elements(path: str | Path, count: int) -> MatrixUsage:
    """Adds `count` new elements to this month's running total and saves it -- a no-op write if
    `count` is 0 (a solve that needed no new matrix call at all, e.g. a pure re-solve against an
    unchanged week, shouldn't touch the file)."""
    usage = load_matrix_usage(path)
    if count <= 0:
        return usage
    updated = MatrixUsage(month=usage.month, elements=usage.elements + count)
    save_matrix_usage(path, updated)
    return updated
