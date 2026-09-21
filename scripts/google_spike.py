"""M1 geocoding spike, part 2: Google Maps Platform (SPEC §9).

Usage:  python scripts/google_spike.py [--dry-run] [--probe-only]

Needs GOOGLE_MAPS_API_KEY (and ORS_API_KEY for the comparison) in the environment or in a
git-ignored .env at the repo root. Never prints or logs a key.

What it does, inside the daily caps enforced by the client (300 geocode requests, 20 Places
requests, 3,000 matrix elements; cached responses are free, so re-runs cost nothing):
  1. Geocodes the 25 homes, 9 schools and the mall with Google's Geocoding API (Hebrew), and
     looks up the 9 schools and the mall with Places text search. Each result is judged by
     scheduler.geo_quality, with the exactness mapping fixed before running (SPEC §9).
  2. Runs Google's route matrix and ORS's matrix on the same points and compares them against
     criteria fixed before running (below).

Console output has totals and failure categories only. Per-address home results, and the
directions links for the pairs to check by hand, go to spike_output/ (git-ignored).
"""

import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

import geocode_spike as base  # noqa: E402

from scheduler.geo import GeoError, OrsProvider  # noqa: E402
from scheduler.geo_quality import (  # noqa: E402
    MALL_TYPES,
    SCHOOL_TYPES,
    classify_home,
    classify_school,
)
from scheduler.google import GoogleProvider  # noqa: E402

# Closeness of Google's and ORS's drive times, fixed before the first Google call. All ordered
# pairs of points are compared with free-flow settings on both sides.
MEDIAN_MAX_MIN = 1.0  # median absolute difference, minutes
P90_MAX_MIN = 2.0  # 90th percentile of the absolute difference, minutes
DISAGREE_MAX = 0.05  # share of pairs where the providers disagree on "transfer <= 7 min"
TRANSFER_MIN = 7  # target transfer; durations are rounded UP to whole minutes first
NEAR_MIN = 12  # "near" pairs (reported separately, not the gate): either time <= 12 min

AREA_RECT = base.AREA_RECT


# --- Comparison ---------------------------------------------------------------------------


def transfer_ok(seconds: float) -> bool:
    return math.ceil(seconds / 60) <= TRANSFER_MIN


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    rank = max(1, math.ceil(round(p * len(ordered), 9)))
    return ordered[rank - 1]


def compare_matrices(google: list[list[float | None]], ors: list[list[float | None]]) -> dict:
    n = len(google)
    diffs: list[float] = []
    signed: list[float] = []
    disagree = near = near_disagree = unroutable = 0
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            g, o = google[i][j], ors[i][j]
            if g is None or o is None:
                unroutable += 1
                continue
            signed.append((g - o) / 60)
            diffs.append(abs(g - o) / 60)
            differs = transfer_ok(g) != transfer_ok(o)
            disagree += differs
            if min(g, o) / 60 <= NEAR_MIN:
                near += 1
                near_disagree += differs
    pairs = len(diffs)
    if pairs == 0:
        return {"pairs": 0, "unroutable_pairs": unroutable, "close": False, "criteria": {}}
    median, p90 = statistics.median(diffs), percentile(diffs, 0.9)
    share = disagree / pairs
    criteria = {"median": median <= MEDIAN_MAX_MIN, "p90": p90 <= P90_MAX_MIN,
                "disagree": share <= DISAGREE_MAX}
    return {
        "pairs": pairs, "unroutable_pairs": unroutable,
        "median_abs_min": round(median, 3), "p90_abs_min": round(p90, 3),
        "max_abs_min": round(max(diffs), 3), "mean_bias_min": round(statistics.fmean(signed), 3),
        "disagree_pairs": disagree, "disagree_share_all": share,
        "near_pairs": near, "disagree_share_near": (near_disagree / near) if near else None,
        "criteria": criteria, "close": all(criteria.values()),
    }


def scale_diagnostics(google_s, ors_s, google_m, ors_m) -> dict:
    """Is the difference noise or a uniform scale? Reported alongside the gate, never instead
    of it: duration ratio, distance ratio, implied speeds and correlation."""
    n = len(google_s)
    pairs = [(i, j) for i in range(n) for j in range(n) if i != j
             and google_s[i][j] and ors_s[i][j]]
    if not pairs:
        return {}
    ratios = [google_s[i][j] / ors_s[i][j] for i, j in pairs]
    have_distance = google_m is not None and ors_m is not None
    speeds = distance_ratio = None
    if have_distance:
        usable = [(i, j) for i, j in pairs if google_m[i][j] and ors_m[i][j]]
        if usable:
            distance_ratio = round(statistics.median(google_m[i][j] / ors_m[i][j]
                                                     for i, j in usable), 3)
            speeds = {
                "google": round(statistics.median(google_m[i][j] / 1000 / (google_s[i][j] / 3600)
                                                  for i, j in usable), 1),
                "ors": round(statistics.median(ors_m[i][j] / 1000 / (ors_s[i][j] / 3600)
                                               for i, j in usable), 1)}
    g_all, o_all = [google_s[i][j] for i, j in pairs], [ors_s[i][j] for i, j in pairs]
    try:
        correlation = round(statistics.correlation(g_all, o_all), 3)
    except statistics.StatisticsError:  # constant input
        correlation = None
    return {
        "duration_ratio": {"min": round(min(ratios), 3),
                           "median": round(statistics.median(ratios), 3),
                           "max": round(max(ratios), 3)},
        "distance_ratio_median": distance_ratio, "speed_kmh_median": speeds,
        "correlation": correlation,
    }


def failure_lines(homes: list[dict]) -> list[str]:
    """One line per home that is not exact, with a Google Maps search link for its requested
    address so the instructor can check whether the address exists at all."""
    return [f"- {r['key']} ({r['outcome']}: {', '.join(r['reasons'])}). "
            f"[Search the requested address](https://www.google.com/maps/search/?api=1&query="
            f"{quote(r['text'], safe='')})"
            for r in homes if r["outcome"] != "OK"]


def pick_pairs(google: list[list[float | None]], ors: list[list[float | None]],
               labels: list[str]) -> list[dict]:
    """Up to five distinct ordered pairs for a manual check: the shortest, a typical one, a
    long one, the largest disagreement, and a 7-minute-rule disagreement if any exists."""
    n = len(labels)
    rows = [(i, j, google[i][j], ors[i][j]) for i in range(n) for j in range(n)
            if i != j and google[i][j] is not None and ors[i][j] is not None]
    if not rows:
        return []

    def mean(row):
        return (row[2] + row[3]) / 2

    averages = [mean(r) for r in rows]
    typical, long_ = statistics.median(averages), percentile(averages, 0.9)
    disagreeing = [r for r in rows if transfer_ok(r[2]) != transfer_ok(r[3])]
    rankings = [  # the disagreement first: it is the pair most worth checking by hand
        ("threshold_disagreement", sorted(disagreeing, key=lambda r: (r[0], r[1]))),
        ("largest_difference", sorted(rows, key=lambda r: (-abs(r[2] - r[3]), r[0], r[1]))),
        ("shortest", sorted(rows, key=lambda r: (mean(r), r[0], r[1]))),
        ("typical", sorted(rows, key=lambda r: (abs(mean(r) - typical), r[0], r[1]))),
        ("long", sorted(rows, key=lambda r: (abs(mean(r) - long_), r[0], r[1]))),
    ]
    picked: list[dict] = []
    used: set[tuple[int, int]] = set()
    for why, candidates in rankings:
        row = next((r for r in candidates if (r[0], r[1]) not in used), None)
        if row is None:
            continue
        used.add((row[0], row[1]))
        picked.append({"from": labels[row[0]], "to": labels[row[1]], "from_index": row[0],
                       "to_index": row[1], "google_min": round(row[2] / 60, 1),
                       "ors_min": round(row[3] / 60, 1), "why": why})
    return picked


def directions_link(origin: tuple[float, float], destination: tuple[float, float]) -> str:
    return (f"https://www.google.com/maps/dir/?api=1&origin={origin[0]},{origin[1]}"
            f"&destination={destination[0]},{destination[1]}&travelmode=driving")


# --- Lookups ------------------------------------------------------------------------------


def lookup(google: GoogleProvider, kind: str, text: str):
    """One Google call. Returns (results | None, error category | None, hit network, seconds)."""
    before = google.quota.used(kind)
    started = time.monotonic()
    results = error = None
    try:
        if kind == "places":
            results = google.places_text_search(text, rect=AREA_RECT)
        else:
            results = google.geocode(text)
    except GeoError as caught:
        if caught.category in base.ABORT:
            raise
        error = caught.category
    return results, error, google.quota.used(kind) > before, time.monotonic() - started


def _point(row: dict) -> tuple[float, float] | None:
    return base._top(row)


# --- Run ----------------------------------------------------------------------------------


def main(argv=None, *, google: GoogleProvider | None = None, ors: OrsProvider | None = None,
         fixture: Path = base.FIXTURE, out_dir: Path | None = None) -> dict:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="show the plan; no API calls")
    parser.add_argument("--probe-only", action="store_true",
                        help="make a single geocode call to check the key, then stop")
    args = parser.parse_args(argv)
    out_dir = out_dir or ROOT / "spike_output" / "google"

    homes, schools, needed = base.collect(fixture)
    planned = {"geocode": len(homes) + len(schools) + 1, "places": len(schools) + 1,
               "matrix_elements_max": (len(homes) + 1) ** 2}
    print(f"Plan: {len(homes)} homes, {len(schools)} school texts ({len(needed)} used in a "
          f"window) and 1 mall -> up to {planned['geocode']} geocode calls, "
          f"{planned['places']} Places calls and {planned['matrix_elements_max']} matrix "
          f"elements (cache hits are free).")
    if args.dry_run:
        return {"planned": planned}

    if google is None:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        try:
            google = GoogleProvider.from_env(cache_dir=ROOT / ".cache" / "google")
            if not args.probe_only:
                ors = ors or OrsProvider.from_env(cache_dir=ROOT / ".cache" / "geo")
        except GeoError as caught:
            raise SystemExit(f"Cannot start: {caught.category}. Check the keys in .env") from None

    if args.probe_only:
        return _probe(google, homes[0])

    records: dict[str, list[dict]] = {}
    try:
        records["homes"] = [
            base.record(sid, text, "google_geocode", lambda r, t=text: classify_home(t, r),
                        lookup(google, "geocode", text)) for sid, text in homes]
        records["schools_geocoding"] = [
            base.record(text, text, "google_geocode", lambda r, t=text: classify_school(t, r),
                        lookup(google, "geocode", text)) for text in schools]
        records["mall_geocoding"] = [
            base.record("mall", base.MALL_TEXT, "google_geocode",
                        lambda r: classify_school(base.MALL_TEXT, r),
                        lookup(google, "geocode", base.MALL_TEXT))]
        records["schools_places"] = [
            base.record(text, text, "google_places",
                        lambda r, t=text: classify_school(t, r, types=SCHOOL_TYPES),
                        lookup(google, "places", text)) for text in schools]
        records["mall_places"] = [
            base.record("mall", base.MALL_TEXT, "google_places",
                        lambda r: classify_school(base.MALL_TEXT, r, types=MALL_TYPES),
                        lookup(google, "places", base.MALL_TEXT))]
    except GeoError as caught:
        raise SystemExit(f"Aborted: {caught.category}; re-running resumes from the cache") from None

    for key in ("schools_geocoding", "schools_places"):
        for row in records[key]:
            row["used_in_window"] = row["text"] in needed

    summary: dict = {
        "homes": {**base.summarize(records["homes"]),
                  "exact_house_number_level": sum(r["outcome"] == "OK" for r in records["homes"])},
        "schools_geocoding": base.summarize(records["schools_geocoding"]),
        "schools_places": base.summarize(records["schools_places"]),
        "mall": {"geocoding": records["mall_geocoding"][0]["outcome"],
                 "places": records["mall_places"][0]["outcome"]},
        "schools_used_in_a_window": len(needed),
    }

    labels, points = _matrix_points(records)
    comparison, pairs, matrix_info = None, [], {}
    if len(points) >= 2:
        try:
            g = google.matrix(points)
            o = ors.matrix(points)
        except GeoError as caught:
            raise SystemExit(f"Aborted in the matrix: {caught.category}"
                             f"{'/' + caught.api_status if caught.api_status else ''}") from None
        comparison = compare_matrices(g.durations_s, o.durations_s)
        comparison["scale"] = scale_diagnostics(g.durations_s, o.durations_s,
                                                g.distances_m, o.distances_m)
        pairs = pick_pairs(g.durations_s, o.durations_s, labels)
        matrix_info = {
            "points": len(points), "google_elapsed_seconds": round(g.elapsed_s, 2),
            "ors_elapsed_seconds": round(o.elapsed_s, 2),
            "google_unroutable_pairs": len(g.unroutable), "ors_unroutable_pairs": len(o.unroutable),
            "ors_snapped_max_m": max((s for s in o.snapped_m if s is not None), default=None),
        }
    summary["matrix"] = matrix_info
    summary["comparison"] = comparison
    summary["provider_recommendation"] = (
        "no_matrix" if comparison is None else "google_for_both" if comparison["close"]
        else "not_close")
    summary["quota_used_today"] = {"geocode": google.quota.used("geocode"),
                                   "places": google.quota.used("places"),
                                   "matrix_elements": google.quota.used("matrix")}

    _write_outputs(out_dir, summary, records, labels, points, pairs)
    _print_report(summary, records, pairs, out_dir)
    return summary


def _probe(google: GoogleProvider, home: tuple[str, str]) -> dict:
    sid, text = home
    row = base.record(sid, text, "google_geocode", lambda r: classify_home(text, r),
                      lookup(google, "geocode", text))
    if row["outcome"] == "ERROR":
        raise SystemExit(f"Probe failed: {row['reasons']}")
    top = row["top"] or {}
    probe = {"outcome": row["outcome"], "reasons": row["reasons"], "layer": top.get("layer"),
             "granularity": top.get("granularity"), "partial_match": top.get("partial_match"),
             "seconds": round(row["seconds"], 2)}
    print(json.dumps({"probe": probe}, ensure_ascii=False, indent=2))
    return {"probe": probe}


def _matrix_points(records: dict) -> tuple[list[str], list[tuple[float, float]]]:
    """The mall plus every home Google placed at a street or address inside the area."""
    mall_rows = records["mall_places"] + records["mall_geocoding"]
    mall = next((_point(r) for r in mall_rows if r["outcome"] in ("OK", "FLAGGED")), None)
    if mall is None:
        return [], []
    labels, points = ["mall"], [mall]
    for row in records["homes"]:
        point = _point(row)
        if (point and row["outcome"] in ("OK", "FLAGGED")
                and row["top"]["layer"] in ("address", "street") and point not in points):
            labels.append(row["key"])
            points.append(point)
    return labels, points


def _write_outputs(out_dir: Path, summary: dict, records: dict, labels: list[str],
                   points: list[tuple[float, float]], pairs: list[dict]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    detail = [{**p, "link": directions_link(points[p["from_index"]], points[p["to_index"]])}
              for p in pairs]
    (out_dir / "results.json").write_text(json.dumps(
        {"summary": summary, "records": records, "pairs": detail,
         "points": [{"label": label, "lat": lat, "lng": lng}
                    for label, (lat, lng) in zip(labels, points, strict=True)]},
        ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# Pairs to check by hand (fixture data; this folder is git-ignored)", ""]
    for p in detail:
        lines.append(f"- {p['from']} to {p['to']} ({p['why']}): Google {p['google_min']} min, "
                     f"ORS {p['ors_min']} min. [Directions in Google Maps]({p['link']})")
    (out_dir / "pairs.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    failures = ["# Homes that are not exact (fixture data; this folder is git-ignored)", "",
                *failure_lines(records["homes"])]
    (out_dir / "non_exact_homes.md").write_text("\n".join(failures) + "\n", encoding="utf-8")


def _print_report(summary: dict, records: dict, pairs: list[dict], out_dir: Path) -> None:
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\nSchools and mall (Places result first; spot-check each link):")
    geocoded = {r["text"]: r for r in records["schools_geocoding"] + records["mall_geocoding"]}
    for row in records["schools_places"] + records["mall_places"]:
        top = row["top"] or {}
        other = geocoded.get(row["text"], {})
        print(f"- {row['text']} | places: {row['outcome']} {','.join(row['reasons'])} | "
              f"geocoding: {other.get('outcome')} {','.join(other.get('reasons', []))} | "
              f"{top.get('label', '-')} | {row['google']}")
    print("\nPairs to check by hand (links are in the ignored file):")
    for p in pairs:
        print(f"- {p['from']} to {p['to']} ({p['why']}): Google {p['google_min']} min, "
              f"ORS {p['ors_min']} min")
    print(f"\nPer-address results and links: {out_dir} (git-ignored)")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
