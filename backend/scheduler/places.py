"""The Places list (SPEC §5.2): persistent, non-personal places -- the mall and schools.

Only the place ID may be stored indefinitely (Google's "Exceptions from caching restrictions");
coordinates are fetched fresh each run and held in memory only (`routing.py`). This module is
just the data shape and its JSON round-trip -- the review-screen workflow to search, pick a
candidate and write an entry back (§8) belongs to M4, not here.
"""

import json
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class PlaceEntry:
    """One resolved, non-personal place. `normalized_name` is how `routing.py` looks an entry up
    from a student's free-text school field; `address` and `name_as_typed` are kept only for the
    instructor's own reference, never used to re-derive coordinates (those come fresh from
    `place_id` via Google Place Details)."""

    name_as_typed: str
    normalized_name: str
    address: str
    place_id: str


def load_places(path: str | Path) -> dict[str, PlaceEntry]:
    """Every entry, keyed by `normalized_name`. An empty dict if the file doesn't exist yet."""
    file = Path(path)
    if not file.exists():
        return {}
    raw = json.loads(file.read_text(encoding="utf-8"))
    return {
        entry["normalized_name"]: PlaceEntry(**entry)
        for entry in raw
    }


def save_places(path: str | Path, entries: dict[str, PlaceEntry]) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        json.dumps([asdict(entry) for entry in entries.values()], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
