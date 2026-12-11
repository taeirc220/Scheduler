"""Fit-check (SPEC §7, added 2026-12-11, instructor report): for one unscheduled student in the
currently loaded session, asks the live backend whether a slot genuinely exists for them --
everything already scheduled locked exactly as solved (H4), that student alone hard-constrained
to be scheduled, every other rule in §6 still enforced -- or whether no slot exists even when
nothing else competes for it. A thin CLI wrapper around GET /api/review/unscheduled/{id}/fit-
check; all the actual logic (`solver.fit_check`) lives in the backend, reused by the Review
screen's own "what if" feature. Needs a backend already running with a solved session loaded --
it does not upload, solve, or change anything itself.

Usage:  python scripts/fit_check.py S1 [--base-url http://localhost:8000]
"""

import argparse
import sys

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("student_id", help="the unscheduled student's ID, as shown on Review")
    parser.add_argument("--base-url", default="http://localhost:8000")
    args = parser.parse_args()

    url = f"{args.base_url}/api/review/unscheduled/{args.student_id}/fit-check"
    response = httpx.get(url, timeout=30.0)
    response.raise_for_status()
    body = response.json()

    if "error" in body:
        print(f"{args.student_id}: {body['error']}")
        return 1

    if body["fits"]:
        print(
            f"{args.student_id}: a slot exists on its own -- the schedule just didn't pick "
            f"them (reason shown on Review: {body['reason']})",
        )
    else:
        detail = f" -- {body['detail']}" if body["detail"] else ""
        print(f"{args.student_id}: no slot exists even alone ({body['reason']}{detail})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
