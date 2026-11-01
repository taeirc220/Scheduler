"""Tests for the Places list's JSON round-trip (SPEC §5.2)."""

import json

from scheduler.places import PlaceEntry, load_places, save_places

MALL = PlaceEntry(
    name_as_typed="קניון איילון", normalized_name="קניון איילון",
    address="דרך בר יהודה, רמת גן", place_id="ChIJ_mall_fake_id",
)
SCHOOL = PlaceEntry(
    name_as_typed="תיכון בליך", normalized_name="בליך",
    address="סמטת ברוך, רמת גן", place_id="ChIJ_school_fake_id",
)


def test_load_missing_file_is_an_empty_dict(tmp_path):
    assert load_places(tmp_path / "places.json") == {}


def test_round_trip(tmp_path):
    path = tmp_path / "places.json"
    save_places(path, {MALL.normalized_name: MALL, SCHOOL.normalized_name: SCHOOL})

    loaded = load_places(path)

    assert loaded == {MALL.normalized_name: MALL, SCHOOL.normalized_name: SCHOOL}


def test_saved_file_holds_only_non_personal_fields(tmp_path):
    path = tmp_path / "places.json"
    save_places(path, {MALL.normalized_name: MALL})

    raw = json.loads(path.read_text(encoding="utf-8"))

    assert raw == [{
        "name_as_typed": "קניון איילון", "normalized_name": "קניון איילון",
        "address": "דרך בר יהודה, רמת גן", "place_id": "ChIJ_mall_fake_id",
    }]


def test_save_creates_parent_directories(tmp_path):
    path = tmp_path / "nested" / "dir" / "places.json"
    save_places(path, {MALL.normalized_name: MALL})

    assert path.exists()


def test_load_overwritten_file_reflects_the_latest_save(tmp_path):
    path = tmp_path / "places.json"
    save_places(path, {MALL.normalized_name: MALL})
    save_places(path, {SCHOOL.normalized_name: SCHOOL})

    assert load_places(path) == {SCHOOL.normalized_name: SCHOOL}
