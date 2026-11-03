"""The Places list (SPEC §5.2): persistent, non-personal places -- the mall and schools.

Only the place ID may be stored indefinitely (Google's "Exceptions from caching restrictions");
coordinates are fetched fresh each run and held in memory only (`routing.py`). Each place holds
a list of aliases, not one normalised name: the same school routinely appears under several
spellings in one export (with/without its city, with/without a "תיכון" prefix, or with an
incidental note) -- confirmed on real data (M3.5's real-export analysis: 10 distinct raw strings
were 5 real schools). This module is the data shape, its JSON round-trip, and the two edits the
validation screen needs (match an unresolved text to an existing place, or add a new one) -- the
screen itself (search, pick a candidate) belongs to M4's frontend, not here.
"""

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from scheduler.geo_quality import normalize


@dataclass(frozen=True)
class PlaceEntry:
    """One resolved, non-personal place. `aliases` are every spelling seen for it so far, as
    typed (kept for the instructor's own reference, and matched via `normalize()`); `address`
    is reference-only too -- coordinates always come fresh from `place_id` via Place Details,
    never re-derived from stored text."""

    place_id: str
    address: str
    aliases: tuple[str, ...]


def _entries(places: dict[str, PlaceEntry]) -> list[PlaceEntry]:
    """The distinct places behind a lookup dict, deduped by place_id -- `places` has one key
    per normalized alias, so the same entry is usually reachable through several keys."""
    return list({entry.place_id: entry for entry in places.values()}.values())


def _index(entries: list[PlaceEntry]) -> dict[str, PlaceEntry]:
    """A lookup from every entry's every normalized alias back to that entry."""
    return {
        normalize(alias): entry
        for entry in entries
        for alias in entry.aliases
    }


def load_places(path: str | Path) -> dict[str, PlaceEntry]:
    """Every entry, indexed by each of its normalized aliases. An empty dict if the file
    doesn't exist yet."""
    file = Path(path)
    if not file.exists():
        return {}
    raw = json.loads(file.read_text(encoding="utf-8"))
    entries = [
        PlaceEntry(place_id=e["place_id"], address=e["address"], aliases=tuple(e["aliases"]))
        for e in raw
    ]
    return _index(entries)


def save_places(path: str | Path, places: dict[str, PlaceEntry]) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        json.dumps([asdict(e) for e in _entries(places)], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def add_alias(places: dict[str, PlaceEntry], place_id: str, alias: str) -> dict[str, PlaceEntry]:
    """SPEC §5.2/§8: the validation screen matched an unresolved school text to an existing
    place -- `alias` is added to it (if not already there, by normalized form) and nothing
    else changes. Raises `KeyError` if `place_id` isn't in the list."""
    entries = _entries(places)
    updated = []
    found = False
    for entry in entries:
        if entry.place_id == place_id:
            found = True
            if normalize(alias) not in {normalize(a) for a in entry.aliases}:
                entry = replace(entry, aliases=(*entry.aliases, alias))
        updated.append(entry)
    if not found:
        raise KeyError(place_id)
    return _index(updated)


def add_place(
    places: dict[str, PlaceEntry], place_id: str, address: str, alias: str,
) -> dict[str, PlaceEntry]:
    """SPEC §5.2/§8: a school (or the mall) not yet in the list at all, added with its first
    alias -- the text the instructor matched it from. Raises `ValueError` if `place_id` is
    already in the list -- that's `add_alias`'s job, not a second entry for the same place."""
    if any(entry.place_id == place_id for entry in places.values()):
        raise ValueError(f"{place_id} is already in the Places list")
    return _index([*_entries(places), PlaceEntry(place_id=place_id, address=address,
                                                  aliases=(alias,))])
