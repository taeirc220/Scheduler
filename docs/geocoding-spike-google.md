# M1 geocoding spike, part 2: Google Maps Platform

Run on 2026-09-21 on the anonymised fixture (25 homes, 9 school texts, the mall). Script:
`scripts/google_spike.py`. Rules and thresholds were fixed and committed before the first
Google call (commit `4253540`, SPEC §9). Part 1 (ORS) is in `docs/geocoding-spike.md`.
Per-address results, the pairs to check and the non-exact home list are in the git-ignored
`spike_output/google/`; this report has totals and failure categories only.

## Verdict

| Question | Answer |
|---|---|
| Is Google a much better geocoder than ORS? | **Yes.** 19 of 25 homes exact, against 2 of 25 verified for ORS. |
| Does it reach the earlier bar (23 of 25 homes, 7 of 9 schools)? | **No.** Homes 19 of 25; schools 6 of 9 (Places). See what the shortfall is made of. |
| Are Google's and ORS's drive times close (the gate you fixed)? | **No.** Google is about 1.85 times slower on the same routes. |
| Single provider? | **Not decided by the gate.** It depends on which speed matches your real driving. Five pairs to check are listed below. My lean is Google for both. |

## Exactness mapping used (fixed before running)

A home is **exact** only if all hold: `granularity` is `ROOFTOP` or `RANGE_INTERPOLATED`;
`partialMatch` is false; the result types include `street_address`, `premise` or `subpremise`;
a `street_number` component equals the requested number; and the same checks as for ORS pass
(inside the Ramat Gan/Givatayim area box, street and city match, now in Hebrew). Everything at
street or city level, any partial match, and any missing or different number is FLAGGED. A
wrong city, wrong street or a point outside the area is WRONG. Google's v4 API uses the same
precision names as before; it omits `partialMatch` when it is false.

## Homes (25 addresses, Geocoding API v4, Hebrew)

| | Exact | Flagged | Wrong |
|---|---|---|---|
| As scored by the checker fixed in advance | 17 | 0 | 8 |
| After two checker fixes (below) | **19** | **1** | **5** |

The two fixes, both made **after** seeing results, and neither loosens a bar:

1. **Hebrew spelling variants.** Two "wrong street" verdicts were the same street spelled with
   and without a yod (ויצמן / וייצמן, שינקין / שיינקין); Google had returned the right street at
   ROOFTOP. Street, city and school-name matching now ignores the letters י and ו when at least
   three letters remain. A regression test confirms a different street at interpolated precision
   (הלמי"ד vs הלפיד) still fails.
2. **City-level results are flagged, not "wrong street".** One address came back as the city
   only (APPROXIMATE, locality). By the mapping stated above that is FLAGGED. A city-level result
   in the wrong city is still WRONG.

What the 6 non-exact homes are (after the fixes):

- **2 exact-looking rooftop matches in the wrong city** (Tel Aviv, for addresses given as Ramat
  Gan). Google does not restrict the city, so a same-named street elsewhere matches at ROOFTOP.
- **2 street-level matches in other cities** (Holon, Tel Aviv), which the area check rejects.
- **1 different street at interpolated precision** (a street with a similar name).
- **1 city-level result** (the street was not found), flagged.

So **3 of the 5 wrong results carry an exact-looking precision**. Exactness alone is not enough;
the street, city and area checks are what caught them, and they must stay.

Because the fixture is anonymised, some of these 6 addresses may not exist at all. That cannot be
told from here. `non_exact_homes.md` has a Google Maps search link for each, so you can check;
if they do not exist, 19 of 25 may be the ceiling for this fixture rather than a Google failure.

## Schools and the mall

| Method | Schools OK (of 9) | Mall |
|---|---|---|
| Geocoding API | 1 | flagged (name not in the result) |
| Places text search | **6** (5 before the spelling fix) | OK |

Google's Geocoding API returns street addresses, not named places, so it rarely fits a school
name. Places text search works much better. The 3 schools it left flagged:

- **one text with only generic words** (ישיבה תיכונית רמת גן): the right place was found but a
  name cannot be checked automatically;
- **תיכון גורדון** (used in a window): Google returned a place with an English name (a primary
  school), so it cannot be verified and needs a manual pick;
- **תיכון חדש**: Google returned a school with a different name.

The results are the ones to spot-check with the map links printed by the script. Places used
10 of the 20 daily calls; the request asked only for the fields needed (Pro tier: 5,000 free per
month, then $32 per 1,000).

## Drive times: Google vs ORS on the same 20 points (380 ordered pairs)

| Measure | Result | Gate |
|---|---|---|
| Median absolute difference | 3.54 min | at most 1.0 |
| 90th percentile | 6.19 min | at most 2.0 |
| Pairs disagreeing on "transfer at most 7 min" | 45.3% | at most 5% |
| Largest difference | 9.6 min | |
| Mean bias | Google slower by 3.65 min | |
| Unroutable pairs | 0 (both) | |

**Not close on any of the three criteria.** (The first run, on 18 points, gave the same picture:
median 3.70, P90 6.30, 48.7%.)

The difference is a uniform scale, not noise:

- **Same routes:** the median distance ratio is 1.00.
- **Different speeds:** Google implies about **16 km/h**, ORS about **30 km/h** (duration ratio
  median 1.85, range 0.93 to 3.91).
- **Same shape:** the correlation is 0.90.

Diagnostic only (not the gate): dividing Google's times by the median ratio would leave a
median gap of about 0.5 min (measured on the first, 18-point run). So the providers agree on which trips are long or short; they
disagree on how fast the car moves. ORS uses posted speed limits with no junction delays;
Google's no-traffic setting still gives urban speeds well below them. Response times were similar
(0.28 s and 0.38 s for 400 elements).

### Pairs for you to check

Open each in Google Maps (set a departure time such as a weekday afternoon) and compare with the
two numbers. The links are in `spike_output/google/pairs.md`.

| Pair | Why chosen | Google | ORS |
|---|---|---|---|
| mall to S001 | the two disagree on the 7-minute rule | 10.0 min | 5.3 min |
| mall to S022 | largest difference | 20.8 min | 11.2 min |
| S009 to S002 | shortest (about 50 m apart) | 0.1 min | 0.1 min |
| S001 to S003 | typical | 8.8 min | 3.3 min |
| S010 to S012 | long | 13.8 min | 6.9 min |

Only the four real trips matter; S009 to S002 is a sanity check.

## Quotas and cost

Used today: 35 of 300 geocode requests, 10 of 20 Places requests, 724 of 3,000 matrix elements
(a 26-point request needs 676 and is split into two requests, since one may not exceed 625
elements). All inside Google's free tiers as read from its pricing page (updated 2026-09-17):
10,000 free geocodes and 10,000 free matrix elements a month in the lower tier. **Unverified:**
which tier the no-traffic matrix setting bills under; even the Pro tier's 5,000 free elements
would cover this comfortably. No 4xx, 429 or quota error occurred.

## Terms (no further fetch attempts, as instructed)

Policy adopted: if Google's matrix is close to ORS's, use Google for both; results are never
shown on a non-Google map. The matrix was not close, so that policy does not apply yet.

What was verified word for word:

- Geocoding policy page: *"Geocoding API results displayed on a map must be shown on a Google
  Map, and attribution is required when displaying data without a Google Map."*
- Caching, on both the Geocoding and the Places policy pages, under "Exceptions from caching
  restrictions": *"The place ID, used to uniquely identify a place, is exempt from the caching
  restrictions. You can therefore store place ID values indefinitely."*
- An **archived** (19 July 2018) Service Specific Terms, section 3.3: *"No use with a non-Google
  map. Customer must not use Google Maps Content from the Geocoding API in conjunction with a
  non-Google map."* This is not the current text.

The current Service Specific Terms clause on caching other content (such as coordinates) could
not be retrieved. SPEC §5.2 therefore stores place IDs only and fetches coordinates fresh for each
run. Using Google's coordinates as input to ORS routing, if it comes to that, is the grey area
described earlier: no map is shown, but I cannot rule out the "in conjunction with a non-Google
map" reading. Using Google for both avoids the question.

## Recommendation

1. **Geocoding: Google.** It located 19 of 25 homes exactly and 6 of 9 schools, where ORS managed
   2 and 5. It still returns confident wrong answers for a few addresses, so keep the exactness
   mapping and the street, city and area checks, and the flag-and-block rule in SPEC §4.
2. **Routing: decide after your check of the five pairs.**
   - If your real driving times are close to **Google's**, use **Google for both**. One provider,
     one key, no terms question.
   - If they are close to **ORS's**, the plan is Google geocoding with ORS routing, which needs
     your decision on the terms question, since Google is then not "close" to ORS.
3. **My lean is Google for both.** Under-estimating transfer time makes a schedule that cannot be
   driven (late lessons); over-estimating only costs some utilisation. ORS's median of 30 km/h
   looks optimistic for streets this dense. This is provisional on your check.
4. **Open items:** verify the Place Details (or geocode-by-place-ID) SKU and quota before building
   the Places list; confirm whether the fixture's 6 non-exact addresses exist; and the three
   schools still needing a manual pick (one is used in a window).

## Changes made after seeing results (disclosed)

- The two checker fixes described above (spelling variants; city-level results flagged).
- `educational_institution` added to the accepted school place types (Google labels a yeshiva
  that way); it did not change any count, since that text has no distinctive name to verify.
- Scale diagnostics and the non-exact home list were added to the script. The gate itself
  (median, P90, 7-minute disagreement) is unchanged.
- The matrix was re-run on the final point set of 20 (mall and 19 exact homes), using 400 more
  matrix elements.
