# M1 geocoding spike: OpenRouteService

Run on 2026-09-21 against the anonymised fixture (25 homes, 9 school texts, the mall), provider
OpenRouteService (ORS) only, restricted to Israel. Script: `scripts/geocode_spike.py`.
Per-address home results, each with a Google Maps link, are in the git-ignored
`spike_output/results.json`; this report has totals and failure categories only.

## Verdict

**ORS geocoding fails both acceptance bars. ORS routing (the matrix) works well.**

| Bar | Required | Result (best of the requested modes) |
|---|---|---|
| Homes: street and city correct | at least 23 of 25 | **2 of 25** (free-text); 0 of 25 (structured) |
| Homes: never silently wrong | none | see "Silent errors" below |
| Schools resolved | at least 7 of 9 | **5 of 9**; 1 of the 2 schools actually used in a window is wrong |

Recommendation: **a different geocoder is needed, and Google is the candidate to test next**
(section "Recommendation"). Keep ORS for the drive-time matrix.

## What "correct" means here

Each home result is judged on its top candidate, with thresholds fixed before the run:

- **OK**: address-level, exact match, confidence at least 0.8, inside the Ramat Gan/Givatayim
  area box, and the returned street and city match the request.
- **FLAGGED**: consistent with the request but weaker (city centre only, low confidence, ...).
  Never counted as correct.
- **WRONG**: outside the area, wrong city, or wrong street.
- **NO_RESULT**: nothing returned.

"Street and city verified" counts results whose street and city were checked and matched. A
Google spot-check by the instructor is still needed for the OK ones; the checker is not proof.

## Homes (25 addresses per mode)

| Mode | Street+city verified | OK | FLAGGED | WRONG | No result / not run |
|---|---|---|---|---|---|
| free-text (asked for) | 2 | 2 | 12 | 9 | 2 |
| structured, Hebrew city (asked for) | 0 | 0 | 0 | 25 | 0 |
| free-text limited to the service-area rectangle (extra) | 3 | 3 | 12 | 8 | 2 |
| structured, Latin city name (extra, **5 of 25 run**, see below) | 1 | 1 | 4 | 0 | 20 not run |

Failure categories:

- **City centre only (12 of 25, free-text and area modes).** The geocoder found the city but not
  the street: layer `locality`, match type `fallback`, confidence 0.6. Unusable for routing.
- **Same street name in another city (9 in free-text: 5 outside the area, 4 inside it).** 8 of
  these 9 are reported as an **exact address match with confidence 1.0** in a different city
  (for example a Haifa-area or Ashdod-area street with the same name). Of the 10 free-text
  results that claimed an exact address at confidence 1.0, only 2 were right. The confidence
  value cannot be trusted; only the area and city checks caught them.
- **Wrong city inside the area rectangle (8 in area mode).** Restricting the search to the
  Ramat Gan/Givatayim rectangle removes the far-away matches but not same-named streets in
  neighbouring cities that fall inside it.
- **Structured search, Hebrew city name: all 25 fell back to the whole country** (layer
  `country`, confidence 0.1). ORS labels cities in Latin script, so a Hebrew `locality` matches
  nothing. With the Latin city name the 5 addresses tried gave 1 verified and 4 city-centre-only
  results, so it is not a fix.
- **No result (2 of 25).**

Median response time about 0.8 s per geocoding call.

### Silent errors

Nothing the checker classified as WRONG can be silently wrong, by construction. The risk is
in the OK results (2 in free-text, 3 in area mode): they must be spot-checked against Google
before anyone relies on them. In this run a confidence threshold of 0.8 alone would have
accepted all 9 wrong free-text results.

## Schools and mall (free-text mode, the best of the three run)

Only 2 of the 9 school texts are used in an actual availability window (the ones with a
`בית הספר` tag). Those are marked **used**.

| School text | Result | Matched place | Check |
|---|---|---|---|
| אהל שם, רמת גן | WRONG | אהל שם, Haifa | [map](https://www.google.com/maps/search/?api=1&query=32.797625,34.982366) |
| אולפנת הרא"ה, רמת גן | WRONG | אולפנת צביה, HM | [map](https://www.google.com/maps/search/?api=1&query=31.888273,34.814561) |
| ישיבה תיכונית רמת גן | NO RESULT | none | none |
| תיכון בליך, רמת גן (**used**) | OK | תיכון בליך, Ramat Gan | [map](https://www.google.com/maps/search/?api=1&query=32.055829,34.817515) |
| תיכון גורדון, גבעתיים (**used**) | WRONG | תיכון חוגים, Haifa | [map](https://www.google.com/maps/search/?api=1&query=32.800995,34.991145) |
| תיכון חדש רמת גן | OK | תיכון חדש, רמת גן | [map](https://www.google.com/maps/search/?api=1&query=32.068027,34.821281) |
| תיכון קלעי, גבעתיים | OK | קלעי, Giv‘atayim | [map](https://www.google.com/maps/search/?api=1&query=32.078137,34.809131) |
| תיכון שמעון בן צבי (שב"צ), גבעתיים | OK | שמעון בן צבי, Giv‘atayim | [map](https://www.google.com/maps/search/?api=1&query=32.064776,34.81322) |
| תיכון תלמה ילין, גבעתיים | OK | תלמה ילין/בורוכוב, Giv‘atayim | [map](https://www.google.com/maps/search/?api=1&query=32.077945,34.802974) |
| **Mall: קניון איילון, רמת גן** | OK | קניון איילון, Ramat Gan | [map](https://www.google.com/maps/search/?api=1&query=32.099079,34.825456) |

- 5 of 9 schools are OK (bar: 7). The other 4 go to the Places list by hand, as planned; one of
  them (תיכון גורדון) is used in a window, so it needs that manual step.
- The 5 OK schools were matched by name inside the area box. Their city could only be confirmed
  where ORS returned a Latin city name; please spot-check them with the links.
- Structured search returned the whole country for all 9 schools and the mall.
- The mall resolved in free-text mode. **Please confirm the mall link**; its address is not in
  the spec.

## Routing matrix (works)

One call with the mall and the 3 homes that had street or address results inside the area
(4 points, 16 pairs; the run could not reach the planned 26 points because so few homes were
located), then a size probe.

| Item | Result |
|---|---|
| Response time | 0.3 s for 4 points |
| Unroutable pairs | 0 |
| Snapping | largest point-to-road distance 11.5 m |
| Drive times | 1.1 to 7.5 min, median 4.4; home to mall median 6.1, mall to home 4.9; largest asymmetry 1.7 min |
| Size probe | **51 points (2,601 pairs) accepted**; ORS's page documents 2,500, so the true limit is at least 2,601 |
| Worst case (60 students, 70 points, 4,900 pairs) | **2 calls per solve** (about 37 source rows per call) |
| One location | rejected (error 6003), so at least 2 points are needed |

The 4-point sample is small, but the times are plausible for these two cities and consistent with
the spec's 7-minute transfer target.

## Quotas: different from what was assumed

- **Geocoding: ORS returned `403 "Quota exceeded"` on the 101st request of the day**, after
  exactly 100 successful calls. The assumed 1,000/day does not apply to this key. I could not
  read ORS's plans page to confirm the tier. The client's default cap is now 100.
- **Matrix: the rate-limit header reported `limit: 50`**, counting down by one per call (49, 48,
  47), not the assumed 500. The default cap is now 50. Two calls per solve fit.
- Consequence: every weekly run must geocode each home afresh (home addresses are never
  stored), so about 25 to 60 calls per run, one solve per day at most. That is tight but workable
  with a geocoder of this size of quota, and fine with one that has a monthly quota.
- No 429 was ever received; the run stopped on the 403.

## Decisions made after seeing data (disclosed)

Thresholds (confidence 0.8, the area box, street and city must match) were **not** changed.
Three things were:

1. **A ranking bug in my "best mode" rule.** It broke ties toward fewer FLAGGED results and so
   preferred a mode returning only WRONG results. Fixed (verified, then usable, then fewer
   flagged), with a regression test. It affected only which mode fed the matrix, never a
   pass or fail.
2. **City check extended to Latin spellings** of the two cities (ORS names cities in Latin).
   This raised verified free-text results from 0 to 2 and turned 4 in-area "exact" matches into
   detected wrong-city errors. It can only confirm or reject a city, never loosen a bar.
3. **Two extra diagnostic modes** (area rectangle, Latin city for structured search), reported
   separately from the two modes asked for.

## What is incomplete

The daily quota ran out partway through the extra modes: 20 of 25 homes in the Latin structured
mode and the 10 school/mall lookups in area mode were not run (recorded as `NOT_CACHED`). Nothing
seen suggests they would change the verdict. To finish, re-run
`python scripts/geocode_spike.py` after the quota resets; cached calls are free, so it needs
about 30 new calls.

## Recommendation

1. **ORS cannot be the geocoder.** At best 3 of 25 homes were verified against a bar of 23, and
   its confidence score is wrong most often exactly when it says 1.0. Its Israeli street coverage
   is the problem, not the query form. Because the tool would silently mis-locate students,
   a weak geocoder is worse than none.
2. **Is Google needed? Yes, or another geocoder with real Israeli street coverage.** Google is
   the strongest candidate; it should be run through the same spike (`geocode_spike.py`
   generalises to a second provider) before any decision. Two things need your decision first:
   - Google's free tier needs a billing account (card) on file, which CLAUDE.md says to ask
     about; and
   - its current free monthly quota must be checked, though 25 to 60 lookups a week is very small.
3. **Keep ORS for routing.** The matrix is fast, complete and accurate enough, and needs 2 calls
   per solve. A hybrid (Google geocoding, ORS matrix) fits the provider abstraction in SPEC §9.
4. **Fallback that costs nothing:** the instructor confirms or corrects any address the geocoder
   flags on the validation screen (already in the design), and the Places list keeps schools.
   That cannot replace a geocoder for 25 to 60 weekly homes.
