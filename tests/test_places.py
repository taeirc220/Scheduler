"""Tests for the Places list (SPEC §5.2): aliases, JSON round-trip, matching and new places."""

import json

from scheduler.geo_quality import normalize
from scheduler.places import PlaceEntry, add_alias, add_place, load_places, save_places

MALL = PlaceEntry(place_id="ChIJ_mall_fake_id", address="דרך בר יהודה, רמת גן",
                   aliases=("קניון איילון",))
SCHOOL = PlaceEntry(place_id="ChIJ_school_fake_id", address="סמטת ברוך, רמת גן",
                     aliases=("בליך", "תיכון בליך"))


def _as_lookup(*entries: PlaceEntry) -> dict[str, PlaceEntry]:
    places: dict[str, PlaceEntry] = {}
    for entry in entries:
        for alias in entry.aliases:
            places[normalize(alias)] = entry
    return places


def test_load_missing_file_is_an_empty_dict(tmp_path):
    assert load_places(tmp_path / "places.json") == {}


def test_round_trip(tmp_path):
    path = tmp_path / "places.json"
    save_places(path, _as_lookup(MALL, SCHOOL))

    loaded = load_places(path)

    assert loaded["קניון איילון"] == MALL
    assert loaded["בליך"] == SCHOOL
    assert loaded["תיכון בליך"] == SCHOOL  # second alias resolves to the same entry


def test_saved_file_holds_only_non_personal_fields(tmp_path):
    path = tmp_path / "places.json"
    save_places(path, _as_lookup(MALL))

    raw = json.loads(path.read_text(encoding="utf-8"))

    assert raw == [{
        "place_id": "ChIJ_mall_fake_id", "address": "דרך בר יהודה, רמת גן",
        "aliases": ["קניון איילון"],
    }]


def test_save_does_not_duplicate_an_entry_reachable_by_several_aliases(tmp_path):
    path = tmp_path / "places.json"
    save_places(path, _as_lookup(SCHOOL))  # SCHOOL has 2 aliases -> 2 dict keys, same object

    raw = json.loads(path.read_text(encoding="utf-8"))

    assert len(raw) == 1


def test_save_creates_parent_directories(tmp_path):
    path = tmp_path / "nested" / "dir" / "places.json"
    save_places(path, _as_lookup(MALL))

    assert path.exists()


def test_load_overwritten_file_reflects_the_latest_save(tmp_path):
    path = tmp_path / "places.json"
    save_places(path, _as_lookup(MALL))
    save_places(path, _as_lookup(SCHOOL))

    loaded = load_places(path)
    assert "קניון איילון" not in loaded
    assert loaded["בליך"] == SCHOOL


def test_add_alias_adds_a_new_spelling_to_an_existing_place():
    places = _as_lookup(SCHOOL)
    updated = add_alias(places, SCHOOL.place_id, "תיכון בליך, רמת גן")

    assert normalize("תיכון בליך, רמת גן") in updated
    # the OTHER existing aliases still resolve to the (now updated) same entry
    assert updated["בליך"].aliases == ("בליך", "תיכון בליך", "תיכון בליך, רמת גן")
    assert updated["תיכון בליך"] == updated["בליך"]


def test_add_alias_is_idempotent_for_an_alias_already_present():
    places = _as_lookup(SCHOOL)
    updated = add_alias(places, SCHOOL.place_id, "בליך")  # already there

    assert updated["בליך"].aliases == SCHOOL.aliases


def test_add_alias_for_an_unknown_place_id_raises():
    places = _as_lookup(SCHOOL)
    try:
        add_alias(places, "no-such-place", "x")
        raised = False
    except KeyError:
        raised = True
    assert raised


def test_add_place_adds_a_brand_new_entry():
    places = _as_lookup(MALL)
    updated = add_place(places, "ChIJ_new", "כתובת חדשה", "בית ספר חדש")

    assert updated["בית ספר חדש"].place_id == "ChIJ_new"
    assert updated["קניון איילון"] == MALL  # the existing place is untouched


def test_add_place_rejects_a_place_id_already_in_the_list():
    places = _as_lookup(MALL)
    try:
        add_place(places, MALL.place_id, "כתובת אחרת", "שם אחר")
        raised = False
    except ValueError:
        raised = True
    assert raised
