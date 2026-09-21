"""End-to-end run of scripts/geocode_spike.py against a fake ORS server (no network, no key)."""

import importlib.util
import json
import re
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


def fake_ors(matrix_limit=None, homes_found=True):
    """Perfect geocoder: echoes the request back as a Hebrew address/venue in Ramat Gan."""
    calls = {"geocode": 0, "matrix": 0}
    slots: dict[str, int] = {}  # one distinct point per distinct address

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
            if number and not homes_found:
                return httpx.Response(200, json={"features": []})
            spread = slots.setdefault(address, len(slots))
            props = {"label": f"{address}, {city or 'רמת גן'}", "confidence": 0.95,
                     "match_type": "exact", "layer": "address" if number else "venue",
                     "street": street if number else None,
                     "housenumber": number.group(1) if number else None,
                     "locality": city or "רמת גן", "name": address}
            point = [34.78 + spread * 0.0015, 32.04 + spread * 0.0015]
            feature = {"geometry": {"coordinates": point}, "properties": props}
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


def make_provider(handler, tmp_path, **kwargs):
    """A provider on the fake server with caps large enough for the full 130-call plan."""
    kwargs.setdefault("geocode_cap", 1000)
    kwargs.setdefault("matrix_cap", 500)
    return OrsProvider(KEY, client=httpx.Client(transport=httpx.MockTransport(handler)),
                       cache_dir=tmp_path / "cache", min_interval=0, **kwargs)


def run(tmp_path, capsys, *, matrix_limit=None, argv=()):
    handler, calls = fake_ors(matrix_limit)
    provider = make_provider(handler, tmp_path)
    summary = spike.main(list(argv), provider=provider, out_dir=tmp_path / "out")
    return summary, calls, capsys.readouterr().out


def test_dry_run_makes_no_calls_and_needs_no_key(capsys):
    summary = spike.main(["--dry-run"])
    assert summary == {"planned_geocode_calls": 25 * 4 + (9 + 1) * 3}
    assert "25 homes" in capsys.readouterr().out


def test_full_run_against_a_perfect_geocoder_passes_every_criterion(tmp_path, capsys):
    summary, calls, _ = run(tmp_path, capsys)
    assert calls["geocode"] == 130
    assert calls["matrix"] == 2  # the real one plus the over-size probe
    assert set(summary["homes"]) == set(spike.HOME_MODES)
    for mode in spike.HOME_MODES:
        assert summary["homes"][mode]["outcomes"]["OK"] == 25
        assert summary["homes"][mode]["street_city_verified"] == 25
    assert all(summary["homes_pass_by_mode"].values())
    assert all(summary["schools_pass_by_mode"].values())
    assert summary["schools_used_in_a_window"] < 9
    assert summary["matrix"]["points"] == 26  # the mall and 25 homes
    assert summary["matrix"]["unroutable_pairs"] == 0
    assert summary["quota_used_today"] == {"geocode": 130, "matrix": 2}


def test_the_two_requested_modes_come_first_and_extras_are_labelled(tmp_path, capsys):
    summary, _, _ = run(tmp_path, capsys)
    assert list(summary["homes"])[:2] == ["free_text", "structured"]
    assert summary["extra_modes"] == ["free_text_area", "structured_latin"]


def test_area_and_latin_variants_send_the_expected_parameters(tmp_path, capsys):
    seen = []
    handler, _ = fake_ors()

    def spy(request):
        seen.append(request)
        return handler(request)

    provider = make_provider(spy, tmp_path)
    spike.main(["--no-probe"], provider=provider, out_dir=tmp_path / "out")
    with_rect = [r for r in seen if "boundary.rect.min_lon" in r.url.params]
    latin = [r for r in seen if r.url.params.get("locality") in ("Ramat Gan", "Giv‘atayim")]
    assert len(with_rect) == 35  # 25 homes + 9 schools + the mall
    assert len(latin) == 25
    assert all(r.url.params["boundary.country"] == "IL" for r in seen
               if r.url.path.startswith("/geocode"))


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


def test_matrix_falls_back_to_school_venues_when_no_home_was_found(tmp_path, capsys):
    handler, _ = fake_ors(homes_found=False)
    provider = make_provider(handler, tmp_path)
    summary = spike.main(["--no-probe"], provider=provider, out_dir=tmp_path / "out")
    # the mall and 8 schools: the text made only of generic words cannot be auto-verified
    assert summary["matrix"]["points"] == 9
    assert "error" not in summary["matrix"]
    assert summary["matrix"]["composition"] == {"mall": 1, "homes": 0, "schools": 8}


def test_no_probe_flag_skips_the_second_matrix_call(tmp_path, capsys):
    _, calls, _ = run(tmp_path, capsys, argv=["--no-probe"])
    assert calls["matrix"] == 1


def _mode(verified, ok, flagged):
    return {"street_city_verified": verified, "outcomes": {"OK": ok, "FLAGGED": flagged}}


def _verified(summary):
    return summary["street_city_verified"]


def test_best_mode_ranks_by_verified_results_first():
    modes = {"a": _mode(20, 20, 0), "b": _mode(22, 22, 5)}
    assert spike.best_mode(modes, _verified) == "b"


def test_best_mode_never_rewards_wrong_results_over_flagged_ones():
    """Regression: with 0 verified each, a mode of only WRONG results (no OK, no FLAGGED)
    once beat a mode with usable-but-unverified results because it had fewer FLAGGED."""
    only_wrong = _mode(0, 0, 0)
    usable = _mode(0, 0, 18)
    for modes in ({"free_text": usable, "structured": only_wrong},
                  {"structured": only_wrong, "free_text": usable}):
        assert spike.best_mode(modes, _verified) == "free_text"


def test_best_mode_then_prefers_more_usable_then_fewer_flagged_then_first_listed():
    assert spike.best_mode({"a": _mode(5, 5, 9), "b": _mode(5, 8, 9)}, _verified) == "b"  # 17 > 14
    assert spike.best_mode({"a": _mode(5, 5, 9), "b": _mode(5, 10, 4)}, _verified) == "b"  # 14 = 14
    assert spike.best_mode({"a": _mode(5, 5, 4), "b": _mode(5, 5, 4)}, _verified) == "a"


def test_school_text_is_split_into_name_and_city():
    assert spike.school_parts("תיכון קלעי, גבעתיים") == ("תיכון קלעי", "גבעתיים")
    assert spike.school_parts("תיכון חדש רמת גן") == ("תיכון חדש", "רמת גן")
    assert spike.school_parts("בית ספר") == ("בית ספר", None)


def test_run_stops_gracefully_at_the_daily_cap_and_resumes_from_the_cache(tmp_path, capsys):
    handler, calls = fake_ors()
    provider = make_provider(handler, tmp_path)
    today = datetime.now(UTC).date().isoformat()
    (tmp_path / "cache" / "quota.json").write_text(json.dumps({"date": today, "geocode": 950}))
    with pytest.raises(SystemExit) as stopped:
        spike.main([], provider=provider, out_dir=tmp_path / "out")
    assert "QUOTA_LOCAL" in str(stopped.value)
    assert calls["geocode"] == 50  # exactly what was left

    # "Tomorrow": the quota is fresh and only the missing calls are made
    (tmp_path / "cache" / "quota.json").unlink()
    provider = make_provider(handler, tmp_path)  # a new process reads the (now fresh) file
    summary = spike.main(["--no-probe"], provider=provider, out_dir=tmp_path / "out")
    assert calls["geocode"] == 130
    assert summary["quota_used_today"]["geocode"] == 80


def test_cache_only_geocoding_makes_no_geocode_calls_and_reports_missing_entries(
        tmp_path, capsys):
    handler, calls = fake_ors()
    provider = make_provider(handler, tmp_path)
    summary = spike.main(["--cache-only-geocoding", "--no-probe"], provider=provider,
                         out_dir=tmp_path / "out")
    assert calls["geocode"] == 0
    assert summary["homes"]["free_text"]["outcomes"]["ERROR"] == 25
    assert summary["homes"]["free_text"]["reasons"] == {"NOT_CACHED": 25}
    assert summary["matrix"]["error"] == "MALL_UNRESOLVED"
