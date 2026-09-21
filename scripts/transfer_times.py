"""Each student's shortest transfer times on the fixture, for calibrating with the instructor.

Usage:  python scripts/transfer_times.py [--scale 1.0] [--top 3] [--max-transfer 7]

A transfer is the drive from one lesson's drop-off to the next pickup. After a STANDARD lesson
the drop-off is the student's home, so a student's transfers are the drive times from their
home to other students' homes; the drive to and from the mall (for double lessons) is shown
too. Times come from Google's matrix (no traffic), multiplied by travel_time_scale (SPEC §5.1).

Prints student IDs and minutes only, never addresses. Students whose home could not be located
exactly are listed, not dropped: fix them on the validation screen first. Needs
GOOGLE_MAPS_API_KEY in .env; lookups already in .cache/google are free.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

import google_spike as spike  # noqa: E402

from scheduler.geo import GeoError  # noqa: E402
from scheduler.geo_quality import MALL_TYPES, classify_home, classify_school  # noqa: E402
from scheduler.google import GoogleProvider  # noqa: E402
from scheduler.providers import make_provider  # noqa: E402

MALL = "mall"


def shortest_transfers(labels: list[str], durations_s: list[list[float | None]], *,
                       scale: float = 1.0, k: int = 3) -> list[dict]:
    """For each home (every label except "mall"): its k shortest drives to other homes, in
    minutes after multiplying by `scale`, plus the drives to and from the mall."""
    mall = labels.index(MALL) if MALL in labels else None

    def minutes(i: int, j: int) -> float | None:
        seconds = durations_s[i][j]
        return None if seconds is None else seconds * scale / 60

    rows = []
    for i, student in enumerate(labels):
        if i == mall:
            continue
        others = [(labels[j], minutes(i, j)) for j in range(len(labels))
                  if j not in (i, mall) and minutes(i, j) is not None]
        others.sort(key=lambda item: (item[1], item[0]))
        rows.append({
            "student": student, "shortest": others[:k],
            "to_mall": None if mall is None else minutes(i, mall),
            "from_mall": None if mall is None else minutes(mall, i),
        })
    return rows


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def main(argv=None, *, provider: GoogleProvider | None = None,
         fixture: Path = spike.base.FIXTURE) -> dict:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scale", type=float, default=1.0,
                        help="travel_time_scale: multiplies every drive time")
    parser.add_argument("--top", type=int, default=3, help="transfers listed per student")
    parser.add_argument("--max-transfer", type=float, default=7.0,
                        help="mark transfers within this many minutes with *")
    args = parser.parse_args(argv)

    if provider is None:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        try:
            provider = make_provider(cache_dir=ROOT / ".cache" / "google")
        except GeoError as caught:
            raise SystemExit(f"Cannot start: {caught.category}. Check the key in .env") from None
    if not isinstance(provider, GoogleProvider):
        raise SystemExit("This tool needs the Google provider (the default)")

    homes, _, _ = spike.base.collect(fixture)
    try:
        home_records = [
            spike.base.record(sid, text, "google_geocode",
                              lambda r, t=text: classify_home(t, r),
                              spike.lookup(provider, "geocode", text)) for sid, text in homes]
        mall_records = [spike.base.record(
            "mall", spike.base.MALL_TEXT, "google_places",
            lambda r: classify_school(spike.base.MALL_TEXT, r, types=MALL_TYPES),
            spike.lookup(provider, "places", spike.base.MALL_TEXT))]
        labels, points = spike._matrix_points({"homes": home_records, "mall_places": mall_records,
                                               "mall_geocoding": []})
        if len(points) < 2:
            raise SystemExit("Not enough exactly located places to compute transfers")
        matrix = provider.matrix(points)
    except GeoError as caught:
        raise SystemExit(f"Aborted: {caught.category}; re-running resumes from the cache") from None

    located = set(labels)
    not_located = [sid for sid, _ in homes if sid not in located]
    rows = shortest_transfers(labels, matrix.durations_s, scale=args.scale, k=args.top)

    print(f"travel_time_scale = {args.scale} (times below are already multiplied); "
          f"* = within {args.max_transfer:g} min")
    print(f"Shortest {args.top} transfers per student (drive from their home to another "
          f"student's home), minutes:")
    for row in rows:
        cells = "  ".join(f"{other} {minutes:.1f}{'*' if minutes <= args.max_transfer else ' '}"
                          for other, minutes in row["shortest"])
        print(f"{row['student']}  {cells}   | mall: to {_fmt(row['to_mall'])}, "
              f"from {_fmt(row['from_mall'])}")
    if not_located:
        print(f"\n{len(not_located)} not located exactly (fix on the validation screen): "
              f"{', '.join(not_located)}")
    return {"rows": rows, "not_located": not_located, "scale": args.scale}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
