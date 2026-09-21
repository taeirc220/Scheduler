"""scripts/google_spike.py: comparison maths and an end-to-end run against fake servers."""

import importlib.util
import json
import re
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from scheduler.geo import OrsProvider
from scheduler.geo_quality import split_address
from scheduler.google import GoogleProvider
from scheduler.parser import parse_workbook

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("google_spike",
                                              ROOT / "scripts" / "google_spike.py")
spike = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(spike)

GOOGLE_KEY = "google-spike-key-DO-NOT-LEAK"
ORS_KEY = "ors-spike-key-DO-NOT-LEAK"


# --- Pre-registered criteria (fixed before the first Google call) ------------------------


def test_closeness_criteria_are_the_ones_fixed_before_running():
    assert spike.MEDIAN_MAX_MIN == 1.0
    assert spike.P90_MAX_MIN == 2.0
    assert spike.DISAGREE_MAX == 0.05
    assert spike.TRANSFER_MIN == 7
    assert spike.NEAR_MIN == 12


def test_transfer_limit_rounds_durations_up_to_whole_minutes():
    assert spike.transfer_ok(420) is True  # exactly 7:00
    assert spike.transfer_ok(421) is False  # 7:01 rounds up to 8
    assert spike.transfer_ok(60) is True


def test_percentile_uses_nearest_rank():
    assert spike.percentile(list(range(1, 11)), 0.9) == 9
    assert spike.percentile([5], 0.9) == 5
    assert spike.percentile([3, 1, 2], 0.5) == 2


# --- compare_matrices -------------------------------------------------------------------


def matrix(n, value=300, **cells):
    """n x n seconds matrix, zero diagonal; `cells` sets (i, j) as name 'c_i_j'."""
    rows = [[0 if i == j else value for j in range(n)] for i in range(n)]
    for key, seconds in cells.items():
        _, i, j = key.split("_")
        rows[int(i)][int(j)] = seconds
    return rows


def test_identical_matrices_are_close():
    stats = spike.compare_matrices(matrix(3), matrix(3))
    assert stats["pairs"] == 6 and stats["unroutable_pairs"] == 0
    assert (stats["median_abs_min"], stats["p90_abs_min"], stats["max_abs_min"]) == (0, 0, 0)
    assert stats["mean_bias_min"] == 0 and stats["disagree_share_all"] == 0
    assert stats["close"] is True


def test_a_constant_offset_fails_the_median_criterion_and_shows_as_bias():
    google = [[0 if i == j else 390 for j in range(3)] for i in range(3)]  # 1.5 min slower
    stats = spike.compare_matrices(google, matrix(3))
    assert stats["median_abs_min"] == 1.5 and stats["mean_bias_min"] == 1.5
    assert stats["criteria"] == {"median": False, "p90": True, "disagree": True}
    assert stats["close"] is False


def test_a_small_offset_within_the_limits_is_close():
    google = [[0 if i == j else 330 for j in range(3)] for i in range(3)]  # 0.5 min slower
    assert spike.compare_matrices(google, matrix(3))["close"] is True


def test_p90_criterion_fails_on_a_few_large_differences_even_with_a_small_median():
    n = 5  # 20 pairs; make 4 of them 3 minutes apart (20% > the 10% a P90 tolerates)
    google = matrix(n, c_0_1=480, c_0_2=480, c_0_3=480, c_0_4=480)
    stats = spike.compare_matrices(google, matrix(n))
    assert stats["median_abs_min"] == 0
    assert stats["p90_abs_min"] == 3.0
    assert stats["criteria"]["p90"] is False and stats["close"] is False


def test_disagreement_on_the_seven_minute_rule_is_counted_over_all_pairs():
    google = matrix(3, c_0_1=421)  # 7:01 -> 8 min, over the limit
    ors = matrix(3, c_0_1=420)  # exactly 7:00, within it
    stats = spike.compare_matrices(google, ors)
    assert stats["disagree_pairs"] == 1
    assert stats["disagree_share_all"] == pytest.approx(1 / 6)
    assert stats["criteria"]["disagree"] is False and stats["close"] is False


def test_near_pair_share_is_reported_separately_from_the_gate():
    n = 12  # 132 pairs, all 30 min apart except one short pair that disagrees
    google = matrix(n, value=1800, c_0_1=421)
    ors = matrix(n, value=1800, c_0_1=420)
    stats = spike.compare_matrices(google, ors)
    assert stats["disagree_share_all"] == pytest.approx(1 / 132)
    assert stats["near_pairs"] == 1 and stats["disagree_share_near"] == 1.0
    assert stats["close"] is True  # the gate is the all-pairs share, as fixed in advance


def test_pairs_without_a_time_from_either_provider_are_excluded_and_counted():
    google = matrix(3)
    google[0][2] = None
    ors = matrix(3)
    ors[1][0] = None
    stats = spike.compare_matrices(google, ors)
    assert stats["pairs"] == 4 and stats["unroutable_pairs"] == 2


# --- Pairs for the instructor to check ---------------------------------------------------


def test_pick_pairs_gives_three_to_five_distinct_pairs_with_reasons():
    labels = ["mall", "S001", "S002", "S003"]
    google = [[0, 200, 400, 900], [210, 0, 300, 700], [410, 320, 0, 500], [880, 690, 520, 0]]
    ors = [[0, 190, 380, 850], [200, 0, 280, 660], [400, 300, 0, 480], [900, 700, 500, 0]]
    picked = spike.pick_pairs(google, ors, labels)
    assert 3 <= len(picked) <= 5
    keys = [(p["from"], p["to"]) for p in picked]
    assert len(set(keys)) == len(keys)
    assert all(p["from"] in labels and p["to"] in labels and p["from"] != p["to"] for p in picked)
    reasons = " ".join(p["why"] for p in picked)
    assert "shortest" in reasons and "largest_difference" in reasons
    assert all({"google_min", "ors_min"} <= set(p) for p in picked)


def test_pick_pairs_includes_a_seven_minute_disagreement_when_there_is_one():
    labels = ["a", "b", "c"]
    google = matrix(3, c_0_1=421)
    ors = matrix(3, c_0_1=420)
    picked = spike.pick_pairs(google, ors, labels)
    assert any("disagreement" in p["why"] and (p["from"], p["to"]) == ("a", "b") for p in picked)


def test_directions_link_uses_coordinates_and_driving_mode():
    assert spike.directions_link((32.07, 34.81), (32.08, 34.82)) == (
        "https://www.google.com/maps/dir/?api=1&origin=32.07,34.81"
        "&destination=32.08,34.82&travelmode=driving")


# --- End-to-end against fake servers ----------------------------------------------------


def fake_servers(ors_factor=1.0):
    """A Google server (geocode v4, Places, Routes) and an ORS matrix server that agree on a
    coordinate-based drive time; ORS's is multiplied by `ors_factor`."""
    calls = {"geocode": 0, "places": 0, "routes": 0, "routes_elements": 0, "ors": 0}
    slots: dict[str, int] = {}

    def point(text):
        index = slots.setdefault(text, len(slots))
        return 32.04 + index * 0.0015, 34.78 + index * 0.0015

    def seconds(a, b):
        return 60 + int(20000 * (abs(a[0] - b[0]) + abs(a[1] - b[1])))

    def google(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Goog-Api-Key"] == GOOGLE_KEY
        assert GOOGLE_KEY not in str(request.url)
        host = request.url.host
        if host == "geocode.googleapis.com":
            calls["geocode"] += 1
            text = unquote(request.url.path).removeprefix("/v4/geocode/address/")
            address, city = split_address(text)
            city = city or "רמת גן"
            number = re.search(r"(\d+)\S*$", address)
            street = re.sub(r"\s*\d+\S*$", "", address)
            lat, lng = point(text)
            components = [{"longText": city, "shortText": city, "types": ["locality"]}]
            if number:
                components += [{"longText": number.group(1), "types": ["street_number"]},
                               {"longText": street, "types": ["route"]}]
                types, label = ["premise", "street_address"], f"{address}, {city}, ישראל"
            else:
                types, label = ["school", "establishment"], f"{address}, {city}, ישראל"
            result = {"location": {"latitude": lat, "longitude": lng}, "granularity": "ROOFTOP",
                      "partialMatch": False, "formattedAddress": label,
                      "addressComponents": components, "types": types, "placeId": "P" + str(lat)}
            return httpx.Response(200, json={"results": [result]})
        if host == "places.googleapis.com":
            calls["places"] += 1
            text = json.loads(request.content)["textQuery"]
            name, city = split_address(text)
            city = city or "רמת גן"
            lat, lng = point(text)
            kind = "shopping_mall" if "קניון" in text else "school"
            return httpx.Response(200, json={"places": [{
                "id": "P" + str(lat), "displayName": {"text": name, "languageCode": "he"},
                "formattedAddress": f"{name}, {city}, ישראל",
                "location": {"latitude": lat, "longitude": lng}, "types": [kind]}]})
        assert host == "routes.googleapis.com"
        calls["routes"] += 1
        body = json.loads(request.content)

        def coords(waypoint):
            latlng = waypoint["waypoint"]["location"]["latLng"]
            return latlng["latitude"], latlng["longitude"]

        elements = []
        for oi, origin in enumerate(body["origins"]):
            for di, destination in enumerate(body["destinations"]):
                calls["routes_elements"] += 1
                value = 0 if origin == destination else seconds(coords(origin), coords(destination))
                elements.append({"originIndex": oi, "destinationIndex": di,
                                 "duration": f"{value}s", "distanceMeters": 1000,
                                 "condition": "ROUTE_EXISTS"})
        return httpx.Response(200, json=elements)

    def ors(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == ORS_KEY
        calls["ors"] += 1
        locations = json.loads(request.content)["locations"]
        durations = [[0 if i == j else seconds((a[1], a[0]), (b[1], b[0])) * ors_factor
                      for j, b in enumerate(locations)] for i, a in enumerate(locations)]
        return httpx.Response(200, json={"durations": durations, "distances": durations,
                                         "sources": [{"snapped_distance": 4.0}] * len(locations)})

    return google, ors, calls


def providers(tmp_path, ors_factor=1.0, **google_kwargs):
    google_handler, ors_handler, calls = fake_servers(ors_factor)
    google = GoogleProvider(GOOGLE_KEY, client=httpx.Client(
        transport=httpx.MockTransport(google_handler)), cache_dir=tmp_path / "google",
        min_interval=0, **google_kwargs)
    ors = OrsProvider(ORS_KEY, client=httpx.Client(transport=httpx.MockTransport(ors_handler)),
                      cache_dir=tmp_path / "ors", min_interval=0)
    return google, ors, calls


def run(tmp_path, capsys, argv=(), ors_factor=1.0, **google_kwargs):
    google, ors, calls = providers(tmp_path, ors_factor, **google_kwargs)
    summary = spike.main(list(argv), google=google, ors=ors, out_dir=tmp_path / "out")
    return summary, calls, capsys.readouterr().out


def test_dry_run_makes_no_calls_and_needs_no_key(capsys):
    summary = spike.main(["--dry-run"])
    assert summary["planned"] == {"geocode": 35, "places": 10, "matrix_elements_max": 676}
    assert "25 homes" in capsys.readouterr().out


def test_probe_only_makes_exactly_one_geocode_call_and_nothing_else(tmp_path, capsys):
    summary, calls, printed = run(tmp_path, capsys, ["--probe-only"])
    assert calls == {"geocode": 1, "places": 0, "routes": 0, "routes_elements": 0, "ors": 0}
    assert summary["probe"]["granularity"] == "ROOFTOP"
    assert summary["probe"]["outcome"] == "OK"
    homes = [s.home_address for s in parse_workbook(spike.base.FIXTURE).students]
    assert not any(split_address(h)[0] in printed for h in homes)


def test_full_run_with_a_perfect_google_reports_all_exact_and_the_two_are_close(tmp_path, capsys):
    summary, calls, _ = run(tmp_path, capsys)
    assert calls["geocode"] == 35 and calls["places"] == 10
    assert calls["routes"] == 2 and calls["routes_elements"] == 676  # 26 points, 2 chunks
    assert calls["ors"] == 1
    assert summary["homes"]["outcomes"]["OK"] == 25
    assert summary["homes"]["exact_house_number_level"] == 25
    # the generic-words-only school text cannot be auto-verified, so 8 of 9 are OK
    assert summary["schools_geocoding"]["outcomes"]["OK"] == 8
    assert summary["schools_places"]["outcomes"]["OK"] == 8
    assert summary["mall"]["places"] == "OK"
    assert summary["comparison"]["pairs"] == 26 * 25
    assert summary["comparison"]["close"] is True
    assert summary["provider_recommendation"] == "google_for_both"
    assert summary["quota_used_today"] == {"geocode": 35, "places": 10, "matrix_elements": 676}


def test_when_ors_is_not_close_google_for_both_is_not_recommended(tmp_path, capsys):
    summary, _, _ = run(tmp_path, capsys, ors_factor=1.5)
    assert summary["comparison"]["close"] is False
    assert summary["provider_recommendation"] == "not_close"


def test_a_rerun_is_served_entirely_from_the_cache(tmp_path, capsys):
    run(tmp_path, capsys)
    _, calls, _ = run(tmp_path, capsys)
    assert calls == {"geocode": 0, "places": 0, "routes": 0, "routes_elements": 0, "ors": 0}


def test_run_stops_at_the_places_cap_with_a_clear_message(tmp_path, capsys):
    google, ors, calls = providers(tmp_path, places_cap=5)
    with pytest.raises(SystemExit) as stopped:
        spike.main([], google=google, ors=ors, out_dir=tmp_path / "out")
    assert "QUOTA_LOCAL" in str(stopped.value)
    assert calls["places"] == 5 and calls["routes"] == 0


def test_console_has_no_home_addresses_or_keys_and_details_go_to_the_output_folder(
        tmp_path, capsys):
    _, _, printed = run(tmp_path, capsys)
    homes = [s.home_address for s in parse_workbook(spike.base.FIXTURE).students]
    assert not any(split_address(h)[0] in printed for h in homes)
    assert GOOGLE_KEY not in printed and ORS_KEY not in printed

    out = tmp_path / "out"
    data = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert len(data["records"]["homes"]) == 25
    assert GOOGLE_KEY not in json.dumps(data) and ORS_KEY not in json.dumps(data)
    pairs = (out / "pairs.md").read_text(encoding="utf-8")
    assert "https://www.google.com/maps/dir/?api=1&origin=" in pairs
    assert 3 <= pairs.count("travelmode=driving") <= 5
    assert "https://www.google.com/maps/dir/" not in printed  # links stay in the ignored file


# --- Scale diagnostics and the failures list ---------------------------------------------


def test_scale_diagnostics_show_a_uniform_slowdown_as_a_ratio_not_as_noise():
    n = 3
    ors_s = [[0 if i == j else 100 * (i + j + 1) for j in range(n)] for i in range(n)]
    google_s = [[2 * v for v in row] for row in ors_s]
    dist = [[0 if i == j else 1000 * (i + j + 1) for j in range(n)] for i in range(n)]
    stats = spike.scale_diagnostics(google_s, ors_s, dist, dist)
    assert stats["duration_ratio"] == {"min": 2.0, "median": 2.0, "max": 2.0}
    assert stats["distance_ratio_median"] == 1.0
    assert stats["speed_kmh_median"] == {"google": 18.0, "ors": 36.0}
    assert stats["correlation"] == pytest.approx(1.0)


def test_scale_diagnostics_tolerate_missing_distances():
    m = [[0, 300], [300, 0]]
    stats = spike.scale_diagnostics(m, m, None, None)
    assert stats["duration_ratio"]["median"] == 1.0
    assert stats["distance_ratio_median"] is None and stats["speed_kmh_median"] is None


def test_failures_list_names_every_home_that_is_not_exact_with_a_search_link():
    records = [
        {"key": "S001", "text": "ביאליק 42, רמת גן", "outcome": "OK", "reasons": []},
        {"key": "S002", "text": "נגבה 31, רמת גן", "outcome": "WRONG", "reasons": ["WRONG_CITY"]},
        {"key": "S003", "text": "פבין 10, רמת גן", "outcome": "FLAGGED",
         "reasons": ["LAYER_locality"]},
    ]
    lines = spike.failure_lines(records)
    assert len(lines) == 2
    assert lines[0].startswith("- S002 (WRONG: WRONG_CITY)")
    assert "https://www.google.com/maps/search/?api=1&query=" in lines[0]
    assert "S001" not in " ".join(lines)


def test_full_run_writes_scale_diagnostics_and_a_failures_file_to_the_output_folder(
        tmp_path, capsys):
    summary, _, printed = run(tmp_path, capsys)
    assert summary["comparison"]["scale"]["duration_ratio"]["median"] == 1.0
    assert (tmp_path / "out" / "non_exact_homes.md").exists()
    assert "google.com/maps/search" not in printed.split("Schools and mall")[0]
