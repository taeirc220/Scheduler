# Decision: Google for geocoding and routing (provisional)

Date: 2026-09-21. Status: **provisional**. Part B of `docs/instructor-questions.md` is answered
(`docs/instructor-answers.md`); Part A (5 real drive-time pairs, to compare with Google's times) is
deferred until real-data testing, which must happen before the solver runs on real data — the
provider decision stays provisional until then. Full reports: `docs/geocoding-spike.md` (ORS),
`docs/geocoding-spike-google.md`.

**Note (2026-09-23):** the fixture's 25 home addresses are synthetic, generated for testing, and
may not correspond to real, existing addresses (§ "What was tested" below already flags this for
the accuracy numbers). The same applies to the 5 sample pairs originally listed here for manual
checking: because their endpoints are fictional addresses, they cannot be treated as evidence
about real-world drive times either, and have been replaced. The instructor's real-world check
now uses 5 real public-place pairs the instructor knows from regular driving
(`docs/instructor-questions.md`), not the fixture points. The geocoding **exactness** numbers
below (homes/schools found) still stand as a measurement of the providers on this fixture, but
should not be read as a measurement of accuracy on the instructor's actual student addresses.

## What was tested

Both providers on the anonymised fixture: 25 home addresses, 9 school texts, the mall. Then each
provider's drive-time matrix on the same points. The acceptance rules and the closeness gate
were fixed and committed before the first Google call (`4253540`).

## The numbers

| | ORS | Google |
|---|---|---|
| Homes exact (street, city, house number) | 2 of 25 | **19 of 25** |
| Schools resolved (bar: 7 of 9) | 5 of 9 | **6 of 9** (Places text search) |
| Homes: bar set in advance | 23 of 25, **not met** | 23 of 25, **not met** |
| Confident answers that were wrong | 8 of 10 "exact, confidence 1.0" | 3 of 5 wrong results looked exact |
| Drive time on the same routes | about 30 km/h | about 16 km/h |

Drive times, 380 pairs: median difference 3.5 min (gate 1.0), 90th percentile 6.2 min (gate
2.0), 45% disagreement on the 7-minute rule (gate 5%). **Not close**, but the routes are the
same (distance ratio 1.00) and the two correlate at 0.90: Google is uniformly about 1.85 times
slower.

**Both bars set in advance were missed** (homes 19 of 25, schools 6 of 9). The fixture's
addresses are synthetic and may not all exist, so how much of the shortfall is Google's cannot be
measured on this fixture; it will show on the instructor's real addresses.

## Decision

Google for both. It is the only geocoder here that finds most addresses, one provider means one
key and one quota, and it avoids mixing Google results with non-Google routing. The ORS client
stays behind the same interface but is not in the default path. The speed difference is handled
by `travel_time_scale` (SPEC §5.1), not by a second provider: if real driving matches ORS,
setting it to about 0.54 gives ORS-like times.

## Risks

- **Times too slow or too fast.** Too slow costs lessons; too fast makes an undrivable schedule.
  Mitigation: the instructor's check, `scripts/transfer_times.py`, and the visible scale.
- **Wrong addresses that look exact.** Kept out by the street, city and area checks. A flagged
  result is never schedulable just because it was acknowledged: it needs a fix (edited address or
  picked candidate), a pin inside the service area, or an explicit per-option override (SPEC §4,
  §6.1 H5, §8). In the fixture about a quarter
  of homes needed attention, which is real weekly work for the instructor.
- **Vendor.** A billing account with a card is required; usage is far inside the free tiers and
  capped locally (300 geocodes, 20 Places, 3,000 matrix elements a day).

## Unverified terms and billing

- The **current** Service Specific Terms clause on caching coordinates and other content: not
  retrieved. Verified only: place IDs may be stored indefinitely ("Exceptions from caching
  restrictions"). The design stores place IDs and fetches coordinates per run.
- The current "no use with a non-Google map" clause: only the archived 2018 §3.3 was seen. The
  tool shows no map at all, and using Google for both avoids the question.
- Which tier bills the no-traffic matrix.
- **Place Details (New) spike (2026-11-01, M3.5, 3 real calls against the mall and one real
  school place ID already resolved in the M1 spike cache):** `GET
  https://places.googleapis.com/v1/places/{place_id}` with field mask `id,location` (the key in
  the `X-Goog-Api-Key` header, never the URL) returns exactly `{"id": ..., "location":
  {"latitude": ..., "longitude": ...}}` — the field mask works as documented, no extra fields
  came back. No rate-limit or quota headers were present in the response (same as geocode and
  Places text search in the M1 spike), so the daily cap stays enforced only by `google.py`'s own
  local counter. **Still unverified: which SKU/billing tier this call falls under** — the
  response carries no billing information, so this can only be confirmed from the Google Cloud
  Console's own usage/billing report once the project has real call volume; `place_details()` is
  billed locally against the same `places` daily cap (20/day) as Places text search until shown
  otherwise.

## What would change the decision

- Google fails often on the instructor's **real** student addresses: add a second
  geocoder or rely on candidate picking, and re-plan the weekly workload.
- The current terms **forbid** the design (for example the caching or map clause): move
  routing to ORS with a geocoder whose terms allow it.
- Google's free tiers, billing or quotas change materially.
- The check shows real times far from both providers: recalibrate `travel_time_scale` first.
