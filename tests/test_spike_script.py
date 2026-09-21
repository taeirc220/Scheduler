"""End-to-end run of scripts/geocode_spike.py against a fake ORS server (no network, no key)."""

import importlib.util
import json
import re
import zlib
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from scheduler.geo import OrsProvider
from scheduler.geo_quality import split_address
from scheduler.parser import parse_workbook

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("geocode_spike",
                                              ROOT / "scripts" / "geocode_spike.py")
spike = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(spike)

KEY = "spike-test-key-DO-NOT-LEAK"


def fake_ors(matrix_limit=None):
    """Perfect geocoder: echoes the request back as a Hebrew address/venue in Ramat Gan."""
    calls = {"geocode": 0, "matrix": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == KEY
        if request.url.path.startswith("/geocode"):
            calls["geocode"] += 1
            params = request.url.params
            if "text" in params:
                text, city = params["text"], None
                address, city = split_address(text)
            else:
                address, city = params["address"], params["locality"]
            number = re.search(r"(\d+)\S*$", address)
            street = re.sub(r"\s*\d+\S*$", "", address)
            spread = zlib.crc32(address.encode()) % 40
            props = {"label": f"{address}, {city or 'רמת גן'}", "confidence": 0.95,
                     "match_type": "exact", "layer": "address" if number else "venue",
                     "street": street if number else None,
                     "housenumber": number.group(1) if number else None,
                     "locality": city or "רמת גן", "name": address}
            feature = {"geometry": {"coordinates": [34.80 + spread / 1000, 32.05 + spread / 1000]},
                       "properties": props}
            return httpx.Response(200, json={"features": [feature]},
                                  headers={"x-ratelimit-limit": "1000",
                                           "x-ratelimit-remaining": "900"})
        calls["matrix"] += 1
        n = len(json.loads(request.content)["locations"])
        if matrix_limit and n * n > matrix_limit:
            return httpx.Response(400, json={"error": {"code": 6004, "message": "too big"}})
        durations = [[0 if i == j else 300 + i + j for j in range(n)] for i in range(n)]
        return httpx.Response(200, json={"durations": durations, "distances": durations,
                                         "sources": [{"snapped_distance": 5.0}] * n},
                              headers={"x-ratelimit-remaining": "498", "x-ratelimit-limit": "500"})

    return handler, calls


def run(tmp_path, capsys, *, matrix_limit=None, argv=()):
    handler, calls = fake_ors(matrix_limit)
    provider = OrsProvider(KEY, client=httpx.Client(transport=httpx.MockTransport(handler)),
                           cache_dir=tmp_path / "cache", min_interval=0)
    summary = spike.main(list(argv), provider=provider, out_dir=tmp_path / "out")
    return summary, calls, capsys.readouterr().out


def test_dry_run_makes_no_calls_and_needs_no_key(capsys):
    summary = spike.main(["--dry-run"])
    assert summary == {"planned_geocode_calls": (25 + 9 + 1) * 2}
    assert "25 homes" in capsys.readouterr().out


def test_full_run_against_a_perfect_geocoder_passes_every_criterion(tmp_path, capsys):
    summary, calls, _ = run(tmp_path, capsys)
    assert calls["geocode"] == 70
    assert calls["matrix"] == 2  # the real one plus the over-size probe
    for mode in spike.MODES:
        assert summary["homes"][mode]["outcomes"]["OK"] == 25
        assert summary["homes"][mode]["street_city_verified"] == 25
    assert summary["homes_pass"] is True
    assert summary["schools_pass"] is True
    assert summary["schools_used_in_a_window"] < 9
    assert summary["matrix"]["points"] == 26
    assert summary["matrix"]["unroutable_pairs"] == 0
    assert summary["quota_used_today"] == {"geocode": 70, "matrix": 2}


def test_rerun_is_served_entirely_from_the_cache(tmp_path, capsys):
    run(tmp_path, capsys)
    _, calls, _ = run(tmp_path, capsys)
    assert calls == {"geocode": 0, "matrix": 0}


def test_console_output_has_no_home_addresses_and_no_key(tmp_path, capsys):
    _, _, printed = run(tmp_path, capsys)
    homes = [s.home_address for s in parse_workbook(spike.FIXTURE).students]
    streets = {split_address(h)[0] for h in homes}
    assert not any(street in printed for street in streets)
    assert KEY not in printed


def test_per_address_results_go_to_the_output_folder_with_google_links(tmp_path, capsys):
    run(tmp_path, capsys)
    data = json.loads((tmp_path / "out" / "results.json").read_text(encoding="utf-8"))
    homes = data["records"]["homes"]["free_text"]
    assert len(homes) == 25
    assert all(h["google"].startswith("https://www.google.com/maps/search/?api=1&query=")
               for h in homes)
    assert KEY not in json.dumps(data)


def test_probe_result_is_reported_when_the_server_rejects_it(tmp_path, capsys):
    summary, _, _ = run(tmp_path, capsys, matrix_limit=2500)
    probe = summary["matrix"]["probe"]
    assert probe["accepted"] is False and probe["api_code"] == 6004
    assert summary["matrix"]["worst_case"]["limit_used"] == 2500
    assert summary["matrix"]["worst_case"]["calls_needed"] == 2  # 70 rows / 35 rows per call


def test_no_probe_flag_skips_the_second_matrix_call(tmp_path, capsys):
    _, calls, _ = run(tmp_path, capsys, argv=["--no-probe"])
    assert calls["matrix"] == 1


def test_best_mode_prefers_more_verified_then_fewer_flagged_then_free_text():
    def summary(verified, flagged):
        return {"street_city_verified": verified, "outcomes": {"FLAGGED": flagged}}

    metric = lambda s: s["street_city_verified"]  # noqa: E731
    assert spike.best_mode({"free_text": summary(20, 0), "structured": summary(22, 5)},
                           metric) == "structured"
    assert spike.best_mode({"free_text": summary(20, 3), "structured": summary(20, 1)},
                           metric) == "structured"
    assert spike.best_mode({"free_text": summary(20, 1), "structured": summary(20, 1)},
                           metric) == "free_text"


def test_school_text_is_split_into_name_and_city():
    assert spike.school_parts("תיכון קלעי, גבעתיים") == ("תיכון קלעי", "גבעתיים")
    assert spike.school_parts("תיכון חדש רמת גן") == ("תיכון חדש", "רמת גן")
    assert spike.school_parts("בית ספר") == ("בית ספר", None)


def test_quota_shortfall_aborts_before_any_call(tmp_path, capsys):
    handler, calls = fake_ors()
    provider = OrsProvider(KEY, client=httpx.Client(transport=httpx.MockTransport(handler)),
                           cache_dir=tmp_path / "cache", min_interval=0)
    today = datetime.now(UTC).date().isoformat()
    (tmp_path / "cache" / "quota.json").write_text(json.dumps({"date": today, "geocode": 950}))
    with pytest.raises(SystemExit):
        spike.main([], provider=provider, out_dir=tmp_path / "out")
    assert calls["geocode"] == 0
