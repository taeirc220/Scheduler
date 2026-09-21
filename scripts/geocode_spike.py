"""M1 geocoding spike (SPEC §9): OpenRouteService on the anonymised fixture.

Usage:  python scripts/geocode_spike.py [--dry-run] [--no-probe] [--cache-only-geocoding]

Needs ORS_API_KEY in the environment or in a git-ignored .env at the repo root.

What it does, all restricted to Israel and inside the daily quota (observed on this key:
about 100 geocoding and 50 matrix calls; responses are cached in .cache/geo, so re-runs
cost nothing and a run stopped by the cap resumes where it left off):
  1. Geocodes every home address and school text, plus the mall, in the two requested modes
     (free-text, structured) and two diagnostic ones, and classifies each result (see
     scheduler.geo_quality).
  2. Makes one matrix call (mall + geocoded homes) and one over-size probe.

Flags: --dry-run, --no-probe, --cache-only-geocoding (never call the geocoder; matrix stays live).

Console output contains totals and failure categories only. Per-address results, with a
Google Maps link each, go to spike_output/ (git-ignored).
"""

import argparse
import json
import math
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from scheduler.geo import GeoError, OrsProvider  # noqa: E402
from scheduler.geo_quality import (  # noqa: E402
    AREA_LAT,
    AREA_LNG,
    CITIES,
    classify_home,
    classify_school,
    google_maps_link,
    split_address,
)
from scheduler.models import Place  # noqa: E402
from scheduler.parser import parse_workbook  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "sample_week_anonymized.xlsx"
MALL_TEXT = "קניון איילון, רמת גן"
MODES = ("free_text", "structured")  # the comparison that was asked for
# Diagnostics added after the first run showed structured search falling back to "Israel"
# (Hebrew city name) and free-text returning same-named streets in other cities.
EXTRA_MODES = ("free_text_area", "structured_latin")
HOME_MODES = MODES + EXTRA_MODES
VENUE_MODES = (*MODES, "free_text_area")  # structured search takes addresses, not venue names
LATIN_CITY = {"רמת גן": "Ramat Gan", "גבעתיים": "Giv‘atayim"}
# min_lon, min_lat, max_lon, max_lat
AREA_RECT = (AREA_LNG[0], AREA_LAT[0], AREA_LNG[1], AREA_LAT[1])
ABORT = {"QUOTA_LOCAL", "RATE_LIMIT", "AUTH", "NO_KEY"}  # never push on after these
HOME_PASS = 23  # of 25: street and city correct
SCHOOL_PASS = 7  # of 9
DOCUMENTED_MATRIX_PAIRS = 2500  # from ORS's services page; the probe checks it
PROBE_POINTS = 51  # 51 x 51 = 2,601 pairs, just over the documented limit
WORST_CASE_POINTS = 70  # 60 students' homes + mall + about 9 schools


def school_parts(text: str) -> tuple[str, str | None]:
    """Split a school text into (name, city); the city may be embedded without a comma."""
    city = next((c for c in CITIES if c in text), None)
    name = text.replace(city, " ") if city else text
    return name.strip(" ,"), city


def collect(fixture: Path):
    parsed = parse_workbook(fixture)
    homes = [(s.id, s.home_address) for s in parsed.students if s.home_address]
    schools = sorted({s.school_text for s in parsed.students if s.school_text})
    needed = {s.school_text for s in parsed.students
              if s.school_text and any(Place.SCHOOL in w.places for w in s.windows)}
    return homes, schools, needed


def lookup(provider: OrsProvider, mode: str, text: str, *, structured: tuple[str, str] | None):
    """One geocode call. Returns (results | None, error category | None, hit network, seconds)."""
    before = provider.quota.used("geocode")
    started = time.monotonic()
    results = error = None
    try:
        if mode.startswith("structured"):
            if structured is None:
                error = "NO_CITY"
            else:
                results = provider.geocode_structured(*structured)
        elif mode == "free_text_area":
            results = provider.geocode(text, rect=AREA_RECT)
        else:
            results = provider.geocode(text)
    except GeoError as caught:
        if caught.category in ABORT:
            raise
        error = caught.category
    network = provider.quota.used("geocode") > before
    return results, error, network, time.monotonic() - started


def record(key, text, mode, classify, looked_up) -> dict:
    results, error, network, seconds = looked_up
    verdict = classify(results or [])
    if error:
        verdict.outcome, verdict.reasons = "ERROR", [error]
    top = results[0] if results else None
    return {
        "key": key, "text": text, "mode": mode, "outcome": verdict.outcome,
        "reasons": verdict.reasons, "correct": verdict.street_and_city_correct,
        "network": network, "seconds": seconds,
        "top": None if top is None else {
            "lat": top.lat, "lng": top.lng, "label": top.label, "confidence": top.confidence,
            "match_type": top.match_type, "layer": top.layer,
            "granularity": top.granularity, "partial_match": top.partial_match},
        "google": None if top is None else google_maps_link(top.lat, top.lng),
    }


def summarize(records: list[dict]) -> dict:
    confidences = [r["top"]["confidence"] for r in records
                   if r["top"] and r["top"]["confidence"] is not None]
    timings = [r["seconds"] for r in records if r["network"]]
    outcomes = Counter(r["outcome"] for r in records)
    return {
        "n": len(records),
        "outcomes": {k: outcomes.get(k, 0)
                     for k in ("OK", "FLAGGED", "WRONG", "NO_RESULT", "ERROR")},
        "street_city_verified": sum(1 for r in records if r["correct"] is True),
        "unverifiable": sum(1 for r in records
                            if r["correct"] is None and r["outcome"] in ("OK", "FLAGGED")),
        "reasons": dict(Counter(x for r in records for x in r["reasons"])),
        "confidence_min": min(confidences, default=None),
        "confidence_median": statistics.median(confidences) if confidences else None,
        "network_calls": len(timings),
        "median_call_seconds": round(statistics.median(timings), 2) if timings else None,
    }


def best_mode(summaries: dict, metric) -> str:
    """Most verified results, then most usable ones (OK + FLAGGED), then fewest flagged, then
    the first listed. The usable-count step matters: an earlier rule that went straight to
    "fewest flagged" rewarded a mode for returning only WRONG results."""
    def rank(mode: str):
        outcomes = summaries[mode]["outcomes"]
        return (metric(summaries[mode]), outcomes["OK"] + outcomes["FLAGGED"],
                -outcomes["FLAGGED"])
    return max(summaries, key=rank)  # max keeps the first of equal candidates


def matrix_points(records: dict, best_home: str, mall: tuple[float, float] | None,
                  best_school: str) -> tuple[list[tuple[float, float]], dict]:
    """The mall plus every home located to a street or address inside the area. Only if that
    leaves fewer than two points are OK school venues added, so the call can still be made."""
    if mall is None:
        return [], {"mall": 0, "homes": 0, "schools": 0}
    homes: list[tuple[float, float]] = []
    for row in records["homes"][best_home]:
        point = _top(row)
        if (point and row["outcome"] in ("OK", "FLAGGED")
                and row["top"]["layer"] in ("address", "street")
                and point not in homes and point != mall):
            homes.append(point)
    schools: list[tuple[float, float]] = []
    if len(homes) + 1 < 2:
        for row in records["schools"][best_school]:
            point = _top(row)
            if row["outcome"] == "OK" and point and point != mall and point not in schools:
                schools.append(point)
    composition = {"mall": 1, "homes": len(homes), "schools": len(schools)}
    return [mall, *homes, *schools], composition


def matrix_report(provider: OrsProvider, points: list[tuple[float, float]], probe: bool,
                  composition: dict) -> dict:
    report: dict = {"points": len(points), "pairs": len(points) ** 2,
                    "composition": composition}
    if len(points) < 2:
        return {**report, "error": "TOO_FEW_POINTS"}
    before_used = provider.quota.used("matrix")
    try:
        matrix = provider.matrix(points)
    except GeoError as caught:
        return {**report, "error": caught.category, "api_code": caught.api_code}
    report["network_call"] = provider.quota.used("matrix") > before_used
    report["elapsed_seconds"] = round(matrix.elapsed_s, 2)
    report["unroutable_pairs"] = len(matrix.unroutable)
    snapped = [s for s in matrix.snapped_m if s is not None]
    report["snapped_over_250m"] = sum(1 for s in snapped if s > 250)
    report["snapped_max_m"] = round(max(snapped), 1) if snapped else None

    minutes = [[None if v is None else v / 60 for v in row] for row in matrix.durations_s]
    n = len(points)
    off_diag = [minutes[i][j] for i in range(n) for j in range(n)
                if i != j and minutes[i][j] is not None]
    home_pairs = [minutes[i][j] for i in range(1, n) for j in range(1, n)
                  if i != j and minutes[i][j] is not None]
    to_mall = [minutes[i][0] for i in range(1, n) if minutes[i][0] is not None]
    from_mall = [minutes[0][j] for j in range(1, n) if minutes[0][j] is not None]
    asym = [abs(minutes[i][j] - minutes[j][i]) for i in range(n) for j in range(i + 1, n)
            if minutes[i][j] is not None and minutes[j][i] is not None]
    report["drive_minutes"] = {
        "min": round(min(off_diag), 1) if off_diag else None,
        "median": round(statistics.median(off_diag), 1) if off_diag else None,
        "max": round(max(off_diag), 1) if off_diag else None,
        "home_pairs_within_7_min": (round(sum(1 for m in home_pairs if m <= 7) / len(home_pairs), 2)
                                    if home_pairs else None),
        "median_home_to_mall": round(statistics.median(to_mall), 1) if to_mall else None,
        "median_mall_to_home": round(statistics.median(from_mall), 1) if from_mall else None,
        "max_asymmetry": round(max(asym), 1) if asym else None,
    }
    report["rate_limit_headers"] = dict(provider.last_rate_limit)

    limit = DOCUMENTED_MATRIX_PAIRS
    if probe:
        cycled = [points[i % n] for i in range(PROBE_POINTS)]
        try:
            provider.matrix(cycled)
            report["probe"] = {"points": PROBE_POINTS, "pairs": PROBE_POINTS ** 2, "accepted": True}
            limit = max(limit, PROBE_POINTS ** 2)
        except GeoError as caught:
            report["probe"] = {"points": PROBE_POINTS, "pairs": PROBE_POINTS ** 2,
                               "accepted": False, "error": caught.category,
                               "api_code": caught.api_code}
    rows_per_call = max(1, limit // WORST_CASE_POINTS)
    report["worst_case"] = {
        "points": WORST_CASE_POINTS, "pairs": WORST_CASE_POINTS ** 2, "limit_used": limit,
        "calls_needed": math.ceil(WORST_CASE_POINTS / rows_per_call)}
    return report


def main(argv=None, *, provider: OrsProvider | None = None, fixture: Path = FIXTURE,
         out_dir: Path | None = None) -> dict:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="show the plan; no API calls")
    parser.add_argument("--no-probe", action="store_true", help="skip the over-size matrix probe")
    parser.add_argument("--cache-only-geocoding", action="store_true",
                        help="geocode from the cache only (matrix stays live); missing entries "
                             "are reported as NOT_CACHED")
    args = parser.parse_args(argv)
    out_dir = out_dir or ROOT / "spike_output"

    homes, schools, needed = collect(fixture)
    planned = len(homes) * len(HOME_MODES) + (len(schools) + 1) * len(VENUE_MODES)
    print(f"Plan: {len(homes)} homes x {len(HOME_MODES)} modes, {len(schools)} school texts "
          f"({len(needed)} used in a window) and 1 mall x {len(VENUE_MODES)} modes -> up to "
          f"{planned} geocode calls and {1 if args.no_probe else 2} matrix calls "
          f"(cache hits are free).")
    if args.dry_run:
        return {"planned_geocode_calls": planned}

    if provider is None:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        try:
            provider = OrsProvider.from_env(cache_dir=ROOT / ".cache" / "geo")
        except GeoError as caught:
            raise SystemExit(f"Cannot start: {caught.category}. Set ORS_API_KEY in .env") from None
    if args.cache_only_geocoding:
        provider.cache_only.add("geocode")

    records: dict[str, dict[str, list[dict]]] = {"homes": {}, "schools": {}, "mall": {}}
    try:
        for mode in HOME_MODES:
            latin = mode == "structured_latin"
            records["homes"][mode] = [
                record(sid, text, mode, lambda r, t=text: classify_home(t, r),
                       lookup(provider, mode, text, structured=_structured_home(text, latin)))
                for sid, text in homes]
        for mode in VENUE_MODES:
            records["schools"][mode] = [
                record(text, text, mode, lambda r, t=text: classify_school(t, r),
                       lookup(provider, mode, text, structured=_structured_school(text)))
                for text in schools]
            records["mall"][mode] = [
                record("mall", MALL_TEXT, mode, lambda r: classify_school(MALL_TEXT, r),
                       lookup(provider, mode, MALL_TEXT, structured=_structured_school(MALL_TEXT)))]
    except GeoError as caught:
        raise SystemExit(f"Aborted: {caught.category}; re-running resumes from the cache") from None

    for rows in records["schools"].values():
        for row in rows:
            row["used_in_window"] = row["text"] in needed

    home_sum = {m: summarize(records["homes"][m]) for m in HOME_MODES}
    school_sum = {m: summarize(records["schools"][m]) for m in VENUE_MODES}
    best_home = best_mode(home_sum, lambda s: s["street_city_verified"])
    best_school = best_mode(school_sum, lambda s: s["outcomes"]["OK"])

    mall_rows = [records["mall"][m][0] for m in (best_school, *VENUE_MODES)]
    mall_top = next((_top(r) for r in mall_rows if r["outcome"] in ("OK", "FLAGGED")), None)
    points, composition = matrix_points(records, best_home, mall_top, best_school)
    matrix = ({"error": "MALL_UNRESOLVED"} if mall_top is None
              else matrix_report(provider, points, not args.no_probe, composition))

    summary = {
        "extra_modes": list(EXTRA_MODES),
        "homes": home_sum, "best_home_mode": best_home,
        "homes_pass_by_mode": {m: s["street_city_verified"] >= HOME_PASS
                               for m, s in home_sum.items()},
        "schools": school_sum, "best_school_mode": best_school,
        "schools_pass_by_mode": {m: s["outcomes"]["OK"] >= SCHOOL_PASS
                                 for m, s in school_sum.items()},
        "schools_used_in_a_window": len(needed),
        "mall": {m: (records["mall"][m][0]["outcome"], records["mall"][m][0]["reasons"])
                 for m in VENUE_MODES},
        "matrix": matrix,
        "quota_used_today": {"geocode": provider.quota.used("geocode"),
                             "matrix": provider.quota.used("matrix")},
        "rate_limit_headers": dict(provider.last_rate_limit),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(
        json.dumps({"summary": summary, "records": records}, ensure_ascii=False, indent=2),
        encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\nSchools and mall (mode {best_school}; spot-check each link):")
    for row in records["schools"][best_school] + records["mall"][best_school]:
        top = row["top"] or {}
        print(f"- {row['text']} | {row['outcome']} {','.join(row['reasons'])} | "
              f"{top.get('label', '-')} | conf {top.get('confidence')} | {row['google']}")
    print(f"\nPer-address home results with Google links: {out_dir / 'results.json'} (git-ignored)")
    return summary


def _structured_home(text: str, latin: bool = False) -> tuple[str, str] | None:
    street, city = split_address(text)
    if not city:
        return None
    return (street, LATIN_CITY.get(city, city) if latin else city)


def _structured_school(text: str) -> tuple[str, str] | None:
    name, city = school_parts(text)
    return (name, city) if city else None


def _top(row: dict) -> tuple[float, float] | None:
    top = row["top"]
    return (top["lat"], top["lng"]) if top else None


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
