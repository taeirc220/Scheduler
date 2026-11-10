# Driving Lesson Scheduler — Specification (v0.1)

Status: draft. Items marked **[A#]** are assumptions to confirm (see §13). Everything else was decided with the product owner.

## 1. Purpose and scope

A driving instructor's students submit weekly availability on an existing website (built on Base44, **not modified or connected by this project**). Each week the instructor exports an Excel file. This tool takes that file and produces the best possible lesson schedule for the coming week: as many lessons as possible, with realistic driving between lessons. The instructor reviews and edits the result, then exports it.

In scope for v1: upload → validate → set requests → solve → review/edit → export.
Out of scope for v1: sending schedules to students ("publish"), any direct connection to the website, multiple instructors or cars, live traffic. See §12.

## 2. Users and workflow

One user: the instructor (Hebrew speaker, non-technical). One car, one instructor.

1. Uploads the weekly `.xlsx`.
2. **Validation screen:** sees parsing problems, missing/failed addresses, unknown schools (matched to the Places list by alias, §5.2), and the full list of everything the parser dropped or excluded (§4). Also flags, informationally (not blocking): any window shorter than the shortest configured lesson type (`min(standard_minutes, double_minutes)`, default 60 minutes) -- it parses fine but could never host a lesson. Fixes what he can in place. **Solve stays blocked until he acknowledges that list.**
3. **Requests screen:** a review table, one row per student -- name, special-requests free text (highlighted, with an "only with requests" filter), and an availability summary by day. The instructor sets no lesson count or type (§6.3: the solver decides both). Expanding a row reveals a **per-window toggle** to turn individual windows off (e.g. to apply "only Wednesday" or "not Monday" from a request the solver can't read on its own); a turned-off window produces no candidates, same as if it were never offered. Turning a window back on restores it. (Soft preferences, such as "prefer starting from the mall," are a future upgrade -- see §12 "Later (not v1)" -- this toggle is a hard on/off, nothing weighted.)
4. **Working hours:** default Sunday-Thursday hours apply automatically; he enters only this week's blocked ranges (starting empty) and, if he wants to work Friday, toggles it on and enters Friday's hours (pre-filled from the last time it was used). **Solve stays blocked until he confirms them.**
5. Picks the week start date (Sunday), reviews settings, presses **Solve**.
6. **Review screen:** weekly calendar plus a list of unscheduled requests with reasons. Manual edits are checked live against the rules. He can lock lessons and re-solve the rest.
7. Exports (Excel + printable view).

The uploaded file is the single source of truth. There is no permanent student list inside the tool: the roster changes every week.

## 3. Domain rules

### 3.1 Lesson types

One lesson unit = 40 minutes.

| Type | Hebrew label | Duration | Route |
|---|---|---|---|
| `STANDARD` ("1.5 lesson") | שיעור וחצי | 60 min | Drop-off = pickup place: home → home, mall → mall, school → home **[A1]** |
| `DOUBLE` | שיעור כפול | 80 min | Pickup at home, mall, or school; drop-off at the *opposite* one for home/mall, or at the mall for school: home → mall, mall → home, school → **mall** **[A2]** |

Durations are settings, not constants.

### 3.2 Places

- `HOME`: the student's home (from the export's home-address column).
- `MALL`: קניון איילון, a single fixed place from the Places list.
- `SCHOOL`: from the student's school text, resolved through the Places list (§5.2). Used only when a student offers a school window. A school window can host either lesson type: `STANDARD` drops at home, `DOUBLE` at the mall (§3.1, A1/A2) — not school → school.

### 3.3 Terminology used by the export

Location tags in availability cells: `בית` = HOME, `קניון איילון` = MALL, `בית הספר` = SCHOOL. A window can carry several tags, e.g. `07:00-17:15 (בית, קניון איילון)`, meaning "pickup at either place". Each (window, tag) pair is an independent **option**.

## 4. Input contract (Excel)

Read the **first sheet**, whatever its name. Find columns **by header text, not position**. Ignore unknown columns.

| Header | Required | Notes |
|---|---|---|
| `שם התלמיד` | yes | Display only; never used as a key |
| `יום ראשון` … `יום שישי` | yes | Six day columns; empty cell = unavailable. Monday is a normal day |
| `מזהה תלמיד` | yes | Stable unique key. If missing/duplicate → validation error |
| `בקשות מיוחדות` | no | Free text, shown to the instructor |
| `אימייל` | no | Needed only for future publishing |
| `טלפון` | no | Needed only for future publishing |
| `כתובת בית` | no | Format `רחוב מספר, עיר`. Without it, the student's HOME options are unusable |
| `בית ספר` | no | Free text, e.g. `תיכון קלעי, גבעתיים`; inconsistent spelling is expected |

**Availability cell format.** Zero or more windows separated by a line break or whitespace. Each window is `HH:MM-HH:MM (tag[, tag])`. Suggested pattern:
`(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*\(([^)]*)\)`.

**Window meaning (decided):** a lesson's own time (its pickup through its own end, §6.1 H2) must fall inside a window that lists the lesson's pickup place. A 60-minute lesson needs a window of at least 60 minutes. **Exception — chained passenger leg (confirmed, Q11):** when a lesson is chained, the previous student's physical drop-off happens during the *next* lesson's first leg (H2), which may run past the previous student's own availability window; only their own lesson time, up to the moment the next pickup is reached, has to fall inside their window.

**Normalisation:** merge overlapping or touching windows of the same student, day, and place. Blocked hours are already excluded by the website (students cannot select them); the instructor's own weekly working hours are a separate, required input (§5.1 `working_hours`) enforced by H6 (§6.1).

**Validation errors and warnings:** unknown tag; end ≤ start; unparseable text remaining in a cell; duplicate or missing student ID; student with no windows (warning, listed as "no availability"); missing or ungeocodable address (warning if the student has HOME options); unresolved school (warning if the student has SCHOOL options).

**Parser behaviour (decided in M1).**

- *Structure:* the header row is the first non-empty row. Headers match after trimming, collapsing whitespace, and removing invisible direction marks and non-breaking spaces. A missing required column (`MISSING_COLUMN`), an empty sheet (`EMPTY_SHEET`) or an unreadable file (`FILE_UNREADABLE`) is an error and yields no students. A duplicate header uses the first column and warns (`DUPLICATE_COLUMN`). Fully blank rows are skipped.
- *Bad content is dropped, not fatal:* only the offending window or tag is removed and reported; the rest of the row and file are kept. Errors block solving in the UI; warnings do not.
- *No silent drops (rule):* every item the parser drops or excludes (a student row, a window, a tag, unparseable text, an ignored duplicate column) must be listed on the validation screen, and **Solve stays blocked until the instructor acknowledges that list**. No student may be excluded silently. Each such issue carries a `dropped` kind (`student`, `window`, `tag`, `text`, `column`) so the UI can build the list; the parser tests assert that every input row is either kept or named by an issue. File-level failures (`FILE_UNREADABLE`, `EMPTY_SHEET`, `MISSING_COLUMN`) drop the whole file and are reported as such.
- *Cell tolerance:* windows may be separated by any whitespace or line break (`\n`, `\r\n`, `\r`); an en/em dash is accepted for `-`; invisible direction marks are ignored; the tag list is split on commas and each tag must match `בית`, `קניון איילון` or `בית הספר` exactly (never by substring); repeated tags in one window are collapsed.
- *Clock times:* minutes 00–59, hours 00–24, and `24:00` only as an end time; otherwise `BAD_TIME`. End not after start is `END_BEFORE_START`. Unknown tag: `UNKNOWN_TAG` (that tag only). No tags: `EMPTY_TAG`. Leftover text or a non-text cell: `UNPARSEABLE_TEXT`.
- *IDs:* trimmed, case-sensitive; numeric cells become plain text (`1001.0` → `1001`). A missing ID (`MISSING_ID`) excludes the row; every row of a duplicated ID is excluded (`DUPLICATE_ID`).
- *Counts:* "windows" and "options" (25 / 74 / 84 on the fixture) are raw counts as parsed, before merging. Merging (above) is a separate step used by the solver (`Student.options`); it changes nothing on the fixture.
- *Warnings from the parser:* `NO_AVAILABILITY`, `MISSING_ADDRESS` (has HOME options, no address), `MISSING_SCHOOL` (has SCHOOL options, no school text). An *ungeocodable* address and an *unresolved* school need the geocoder and the Places list, so they are raised later, not by the parser.
- *Geocode results that fail our checks are flagged:* a home address whose geocoding is not exact, or whose result is in the wrong city or street or outside the service area (§9), is listed on the validation screen with its reason (`GRANULARITY_*`, `PARTIAL_MATCH`, `LAYER_*`, `HOUSENUMBER_MISMATCH`, `NO_HOUSENUMBER`, `WRONG_CITY`, `WRONG_STREET`, `OUTSIDE_AREA`, `NO_RESULT`, `NOT_COMPARABLE`). The same holds for a school or the mall that cannot be verified. **Solve stays blocked until the instructor has dealt with each flagged result: fixed it (edits the address, or picks a candidate), set a pin, explicitly overridden it for a specific option, or acknowledged it.** Acknowledging only unblocks Solve; it does **not** make the location schedulable. Under H5 (§6.1), an acknowledged flagged location stays unverified and its options are excluded (reason `LOCATION_UNVERIFIED`) unless the instructor fixes it, pins it, or overrides that one option (§8). A flagged geocode is never used silently.
- *Privacy:* issues carry only row, column and student ID, plus a short code detail. Never names, contact details, addresses or the text of unparseable cells.

The export has **no calendar dates**, only weekdays. The instructor picks the week's Sunday in the tool (default: the next Sunday).

**Reference fixture:** `tests/fixtures/sample_week_anonymized.xlsx` parses to exactly 25 students, 74 windows, 84 window-location options. This is a required parser test.

## 5. Settings and Places

### 5.1 Settings (per run, with defaults)

| Setting | Default | Meaning |
|---|---|---|
| `standard_minutes` | 60 | Length of `STANDARD` |
| `double_minutes` | 80 | Length of `DOUBLE` |
| `time_step_minutes` | 5 | Start times fall on this grid |
| `transfer_target_minutes` | 7 | Soft target for a **chained** lesson's first leg (H2, §6.1); going over it is penalised (§6.2). Confirmed by the instructor (Q1, Q2) |
| `transfer_max_minutes` | 10 | Hard cap on a chained lesson's first leg (H2). Over this, the pair cannot be chained. Unchained transfers (driving alone) have no target or cap beyond the basic drive-time gap — minimising total alone-driving time is an objective instead (§6.2). Configurable; confirmed default (Q2, Q9) |
| `pickup_buffer_minutes` | 0 | Extra time added to every **unchained** transfer. Confirmed 0 (Q3) |
| `travel_time_scale` | 1.0 | Multiplies every drive time from the routing provider (before rounding up to whole minutes). Shown in the review screen beside the transfer times, so the instructor always sees what was assumed. Calibrated against his real driving with `scripts/transfer_times.py`, which prints each student's 3 shortest transfers on the fixture; `transfer_target_minutes`/`transfer_max_minutes` are calibrated the same way |
| `solver_time_limit_seconds` | 60 | Solver budget, shared between stage 1 (§6.2) and stage 2 |

There is no per-student request count or type any more (§6.3): the instructor enters no lesson preferences at all, beyond the per-window on/off toggle (§2).
| `working_hours` | derived | **Redefined 2026-11-10.** Per day: an **earliest start** and a **latest start** for a lesson (defaults 07:00/19:00, Sunday-Thursday, a setting carried over week to week and editable per day), plus this run's **blocked ranges** (day + time range, entered per run and starting empty each week) that a lesson's full interval must never overlap, independent of the earliest/latest-start bounds. A lesson may **end** after `latest_start` — only its **start** is bounded by it (the deliberate asymmetry with H1, §6.1: the student's own window still bounds the lesson's end). Friday has no default — it's off unless the per-run Friday toggle is on, in which case the instructor enters Friday's earliest/latest start (pre-filled from the last time it was used), also with its own blocked ranges. A day missing from the result is a day off. The instructor confirms the per-day hours, blocks, and Friday (if used) before Solve (§2); any change to any of them requires reconfirming. Enforced by H6 (§6.1) |

### 5.2 Places list (persistent, non-personal)

Holds the mall (fixed address) and schools, one entry per real place: address, the **Google place ID**, and **a list of aliases** -- every spelling the export has used for it, not a single normalised name. A school text that doesn't match any existing place's aliases is flagged on the validation screen (M4); the instructor either matches it to an existing place (which adds that spelling as a new alias) or adds a new place. **Only schools actually used in a window need resolving** -- but "used" includes being a *drop-off*, not only a pickup: a school or mall picked up at implies a home drop-off for most lesson types (A1/A2), so a student's home must be resolved whenever they have any window at all, not only when a window itself is tagged "home" (confirmed missing on real data before this was caught: a student with only school/mall windows had their home silently never geocoded). Home addresses are never persisted.

Aliases exist because the same school routinely appears under several spellings in one export: with or without its city as a suffix, with or without a `תיכון` prefix, or with an incidental parenthetical note -- confirmed on real data (M3.5's real-export analysis: 10 distinct raw strings were 5 real schools, with 1-3 spellings each). A single normalised-name lookup (lowercasing, trimming punctuation) does not collapse these, since the difference is extra *words*, not formatting -- hence a list of known aliases per place rather than a normalisation function.

**Storage limits from Google's terms.** Google's policy, under "Exceptions from caching restrictions", says: *"The place ID, used to uniquely identify a place, is exempt from the caching restrictions. You can therefore store place ID values indefinitely."* Other Google content, such as coordinates, is subject to the caching restrictions in Google's Service Specific Terms (not retrieved by the M1 spike, so the exact duration is unverified). So the list stores place IDs, and **coordinates are fetched fresh for each run and held in memory only** (a Place Details or geocode-by-place-ID call per listed place, about 11 per run; its SKU and quota to be verified when built). Non-Google fields such as the typed name may be stored. If a provider other than Google is ever used for places, its own terms decide what may be stored.

## 6. Scheduling rules

### 6.1 Hard constraints

- **H1 Window fit:** each lesson lies entirely inside a window that lists its pickup place, on a `time_step_minutes` grid.
- **H2 One car:** lessons on a day never overlap. Each pair of consecutive lessons `i` then `j` is either **chained** or **unchained** (the solver picks freely per pair, confirmed Q1):
  - *Chained:* lesson `i` ends at `pickup_j`, and lesson `j` starts there with no gap (`start_j = end_i`). Lesson `j`'s first leg takes student `i` to `drop_i` (as defined by lesson `i`'s type, §3.1), with student `j` driving. This leg, `drive(pickup_j → drop_i)`, is part of lesson `j`'s time. It must be at most `transfer_max_minutes` (hard, default 10); going over `transfer_target_minutes` (soft, default 7) is penalised (§6.2).
  - *Unchained (driving alone):* lesson `i` ends at `drop_i`, and the instructor drives alone to `pickup_j`: `start_j ≥ end_i + drive(drop_i → pickup_j) + pickup_buffer`. No target or cap applies beyond this gap; minimising total alone-driving time is an objective instead (§6.2).
  
  All drive times come from the routing provider (§9), scaled by `travel_time_scale`.
- **H3 Per student:** at most one lesson per student per day (confirmed by the instructor, Q7) — this includes a `DOUBLE`, which counts as one lesson. No other cap: the solver may give a student up to one lesson per distinct day they offer any availability (§6.3).
- **H4 Locked lessons** (set by the instructor) are fixed and respected on re-solve.
- **H5 Verified location:** an option is schedulable only if its place has a *verified* location — geocoded and passing the quality gates (§9), or manually pinned by the instructor (lat/lng set directly; a pin must pass the same service-area sanity check as a geocoded result, §9, before it counts as verified). An acknowledged-but-flagged location is **not** schedulable on its own: it is treated like "no usable location" until the instructor fixes it (edits the address, picks a candidate, or sets a pin) or explicitly overrides it for that one option. Editing a place's address or school text clears any existing verified status and pin for that place; it must be verified again before use. A per-option override is recorded in the run log (§10) and marked on the affected lesson in the review screen; an option excluded as unverified appears in the unscheduled report (§7, §10) with reason `LOCATION_UNVERIFIED`.
- **H6 Working hours (redefined 2026-11-10):** every lesson, including a chained lesson's first leg, must **start** inside that day's `[earliest_start, latest_start]` (`working_hours`, §5.1) — it may **end** after `latest_start`. A deliberate asymmetry with H1: the *instructor's* day is bounded by when a lesson can start, but a *student's* own window (H1) still bounds when their lesson must end. The lesson's full interval must also never overlap one of that day's explicit blocked ranges, regardless of the start/end bounds. The instructor's own alone-driving between lessons, and a student's trip home after their own lesson, are **not** checked against working hours — only the lesson time itself is.
- No transfer constraint applies before a day's first lesson or after its last (A5, confirmed by the instructor, Q8).

### 6.2 Objectives (in priority order)

The solver decides both how many lessons a student gets and which type each one is (§6.3) -- there is no instructor-set count or type to optimise around. Two stages:

**Stage 1** (`STANDARD`-only candidates, one per distinct available day, H3):

1. **Fairness** (replaces the old firsts-then-extras pair): maximise the number of students with ≥1 lesson, **strictly** before maximising the number with ≥2, strictly before ≥3, and so on, up to the largest distinct-day count anyone actually offers. Implemented as one combined linear objective, not one CP-SAT tier per k: a per-student "staircase" of booleans `y[s,1] ≥ y[s,2] ≥ ... ≥ y[s,k]` with `sum_k y[s,k] ≤` that student's own scheduled count, weighted by `w_k = (N+1)^(K-k)` (`N` = number of students, `K` = the largest k any student could reach) so that even every student reaching level `k` can never outweigh one student reaching level `k-1`. Budget: at most 60% of `solver_time_limit_seconds` (`_FAIRNESS_BUDGET_SHARE`), which also guarantees the next tier at least 40% (above the instructor's 25% floor) without a separate cap.
2. Minimise total time spent driving alone (unchained transfers, H2).
3. Minimise chain legs that exceed `transfer_target_minutes` (H2); chain legs can't exceed `transfer_max_minutes` at all, since that's hard.
4. Minimise idle gaps between consecutive lessons (compact days).
5. Deterministic tie-breaking: same input and settings always give the same schedule.

**Stage 2** (small, circuit-free model; each day's order and each pair's chained/unchained nature are kept exactly as stage 1 decided them -- only upgrading a lesson to `DOUBLE` and re-timing the day is free here):

1. Maximise total lesson **value**: `STANDARD` = 3, `DOUBLE` = 4 (the billing-unit ratio 1.5 : 2, §3, scaled ×2 for integer CP-SAT coefficients -- equal to maximising total teaching minutes).
2. Minimise total time spent driving alone.
3. Minimise chain legs that exceed `transfer_target_minutes`.

A single combined weighted objective across every tier (both stages) was rejected for the same reason M3's design doc already gives for stage 1 alone: the coefficients needed to guarantee strict priority span too many orders of magnitude, risking both overflow and a much slower solve.

Note: a `DOUBLE` lesson ending at the mall (`drop_i` = mall) chains naturally into a lesson whose pickup is also the mall, giving a zero-minute chain leg, so mall chaining should emerge naturally.

**Measured** (2026-11-08, `scripts/`-style spike, not yet a tracked script): on both the 25-student fixture and the real 32-student week, stage 1's fairness tier alone could not be *proven* optimal within its budget share on either dataset (symmetry from zero-cost-tie structure, not model error -- confirmed by porting the same model with index-named variables and reproducing the identical result across independent, differently-hash-seeded processes). Decomposing the zero-travel upper bound per day (days are independent once travel is 0) still left most days unproven within a 120s/day budget, but the *feasible* count it found matched a separately-run single-model zero-travel search exactly (46 fixture, 36 real week) -- two independent searches converging on the same number is reasonable evidence it's close to the true ceiling, though not a formal proof. Against that ceiling, the real (travel-constrained) stage 1 result reached 42/46 (91%) on the fixture and 35/36 (97%) on the real week. Hour-band capacity-vs-demand analysis (one instructor, no travel, lessons/week a band can physically hold vs. how many (student, day) windows overlap it) showed real, demand-side congestion on the real week specifically in the 15:00-20:00 band (58 overlaps against a capacity of 25) -- so the thin 2nd-lesson coverage there is a mix of genuine availability clustering and solver headroom, not purely the latter. Stage 2 is cheap by construction and reached `OPTIMAL` on all its tiers in both measurements. Full final-design numbers against the integrated production solver (both datasets, `validate()` errors/warnings, utilisation): `docs/solver-redesign-measurements.md`.

### 6.3 Lesson count and type (decided by the solver)

The instructor sets no per-student lesson count or type. The solver gives every student up to one lesson per distinct day they offer any availability (H3), and picks `STANDARD` or `DOUBLE` per lesson (stage 2, §6.2) under the existing A1/A2 pickup/drop rules -- both are always structurally legal from any pickup place, so the choice is purely about value and fit, never legality. The per-window on/off toggle (§2) is unaffected: a disabled window still produces no candidates of either type.

### 6.4 Confirmed not needed

The instructor confirmed these don't need a rule or setting: a mandatory break (breaks are already blocked out in his availability submissions, Q4); a daily lesson or driving-hour cap (none, Q5); a separate fixed-working-hours setting beyond the weekly `working_hours` input (Q6, Q10 — §5.1, H6); and priority for students with an upcoming driving test (he handles those manually, Q9).

## 7. Solver requirements

- Exact optimisation with a time limit. Recommended: Google OR-Tools CP-SAT (Python). The problem is small (about 25–60 students, 6 days). Claude Code may choose another formulation if it justifies it.
- Return a status: `OPTIMAL` or `FEASIBLE` with the optimality gap. Show it in the UI.
- Support **partial re-solve**: locked lessons stay fixed, the rest is re-optimised.
- **Unscheduled means a student with zero scheduled lessons** (§6.3: there's no per-type request to fall short of any more). For every unscheduled student, give a reason code: `NO_AVAILABILITY`, `WINDOW_TOO_SHORT` (too short for either type), `ADDRESS_MISSING_OR_FAILED` (a home address specifically: missing, or the geocode lookup itself failed or found nothing), `PLACE_UNRESOLVED` (a Places-list place -- the mall or a school, §5.2 -- isn't in the list yet, or its coordinates lookup failed; `detail` says which kind, `"mall"` or `"school"`, since the fix differs: add/alias a place vs. fix a home address), `LOCATION_UNVERIFIED` (H5: flagged and neither fixed nor overridden), `OUTSIDE_WORKING_HOURS` (H6: a candidate fit the student's window but none of the instructor's working hours), `NO_FREE_SLOT` (all feasible slots conflict with higher-value lessons). Checked in this order, across both lesson types — `NO_FREE_SLOT` is the catch-all once every more specific reason is ruled out for both. (`PLACE_UNRESOLVED` replaces an earlier `SCHOOL_UNRESOLVED`-only code, which mislabelled a failed *mall* lookup as `ADDRESS_MISSING_OR_FAILED` -- found during the first real-data run, 2026-11-05. `MORE_REQUESTS_THAN_DAYS` existed when the instructor set a per-student request count; removed with that input, §6.3.)
- **The rules module is the single source of truth.** A pure `validate(schedule, input, settings)` function checks every hard constraint. The solver's output, the manual edits in the UI, and the tests all use it. No rule is implemented anywhere else.

## 8. Review and editing

- Weekly calendar (Sunday–Friday) showing per lesson: student, type, pickup, drop-off, and whether it follows a **chained** or **unchained** transfer from the previous lesson, with the leg/transfer length in minutes (H2, §6.1).
- Chain legs over `transfer_target_minutes` are highlighted; violations of hard rules block the edit with a plain Hebrew explanation.
- Edits: move, change type, swap student, delete, add a lesson from the unscheduled list, lock/unlock.
- Each student's special-requests text is visible in their lesson card and in the requests screen.
- **Flagged geocode results (home, school, mall).** For each flagged item the instructor can (a) edit the address or name text and retry the lookup, (b) pick one of up to 3 Google candidates, each shown with its address, precision and a map link, or (c) **set a pin** — enter or drop coordinates directly on a map; the pin must fall inside the configured service area (§9) to count as verified, same as a geocoded result. The place ID of a chosen school or mall candidate is saved to the Places list (§5.2); a chosen home candidate or a pin is used for this run only and is never stored. Editing a place's address or name text clears its verified status and any existing pin; it must be verified again (H5, §6.1). **No result is ever accepted silently:** anything weaker than exact stays flagged and unschedulable (H5) until the instructor edits, picks, sets a pin, or **explicitly overrides that one option** for this run — an override distinct from acknowledging the dropped-items list (§4), recorded in the run log (§10) and shown on the affected lesson in the review screen. The choice made (fixed, picked, pinned, or overridden) is shown in the review screen.
- The acknowledged list of dropped or excluded items (§4) stays reachable from the review screen, and excluded students are shown next to the unscheduled requests, so nobody disappears from the schedule without a visible reason.
- Save/restore the working state as a downloadable project file (`.json`) so the instructor can continue later without server-side storage.

**Planned visual design pass (not yet scheduled).** Found testing the Solve/Review screens
against the real week (2026-11-09); recorded here so they aren't lost, not yet actioned:

- **Address repair is unclear to a non-technical user.** Next to each option, say in plain
  Hebrew what happens: pick the suggestion (recommended if street and number match), override
  (the student is scheduled, but drive times may be inaccurate), skip (this student won't be
  scheduled). Show the address as typed next to the suggestion. Pinning by latitude/longitude is
  unusable for the instructor: replace it with a map click, or remove it.
- The review screen shows the long student ID next to every name again; it should be a tooltip
  only (as on the other screens).
- **"סטטוס: חלקי" reads as a failure.** Replace it with plain Hebrew (e.g. the schedule is
  valid; the search stopped before proving no better one exists), or hide it unless something
  needs attention.
- The review table is cluttered: move/swap/lock/delete controls on every row. Consider showing
  them only when a row is selected.
- Show idle gaps between lessons per day, so the instructor can spot long breaks.

## 9. Geocoding and routing

- Interface: `geocode(text) → (lat, lng) | failure` and `travel_minutes(a, b)` via a matrix call. Implement behind an abstraction so the provider can change.
- Candidates: OpenRouteService (free tier) and Google Maps (free monthly quota). **M1 was a spike:** both were run on the anonymised fixture's addresses and the schools. **Decision (provisional): Google for both geocoding and routing** (see `docs/decision-provider.md`). The ORS client stays behind the same provider interface (`scheduler.providers.make_provider`) but is out of the default path: it is used only when named explicitly or via `GEO_PROVIDER=ors`.
- Drive times are typical free-flow times (no live traffic); `pickup_buffer_minutes` covers slack.
- Cache lookups in memory for the session. Persist only non-personal places (mall, schools).
- API keys live in environment variables, server-side only (`GOOGLE_MAPS_API_KEY` and `ORS_API_KEY`; a git-ignored `.env` for local use). Each key goes only in its provider's header — `X-Goog-Api-Key` for Google, `Authorization` for ORS — never in a URL, and is never printed or logged. Errors expose a category (and ORS's numeric error code), never URLs, headers or query text, so an address cannot leak through an error.
- Stay inside the provider's daily quota: the client counts calls before making them and refuses past the cap. Observed on the ORS key used for the spike (2026-09-21): geocoding returned `403 "Quota exceeded"` on the 101st request of the day, and the matrix rate-limit header said 50, so the client's defaults are 100 geocoding and 50 matrix calls per day, not the 1,000 and 500 the Standard plan is said to allow. A 429 is never retried.
- **M1 spike result (`docs/geocoding-spike.md`):** ORS geocoding failed both bars (homes 2 of 25 street-and-city verified, schools 5 of 9); its confidence score is unreliable (only 2 of 10 "exact, confidence 1.0" address matches were right). Its matrix works (2 calls per 70-point solve). ORS was therefore not chosen; see the Google result and decision below.
- Results are judged, not trusted (`geo_quality`): a home result is OK only if it is address-level, confidence ≥ 0.8, exact, inside the Ramat Gan/Givatayim area, and its street and city match the request. Anything weaker is FLAGGED for the instructor; a wrong street/city or a point outside the area is WRONG.
- **Google spike (part 2), rules fixed before the first Google call:**
  - *Provider policy:* if Google's matrix is close to ORS's, **use Google for both geocoding and routing** (one provider). Results are never shown on a non-Google map. ORS is kept only if Google's routing is not close.
  - *Client:* Geocoding API **v4** (`geocode.googleapis.com`), Places API (New) text search, and the Routes API `computeRouteMatrix` (free-flow, `TRAFFIC_UNAWARE`). All take the key in the `X-Goog-Api-Key` header. The older geocoding endpoint takes the key only as a URL parameter and is not used. Local daily caps, enforced by the persisted counter on top of Google's console caps: 300 geocode requests, 20 Places requests, 3,000 matrix elements (origins × destinations; at most 625 per request, and a matrix that would pass the cap is refused whole).
  - *Places request:* field mask `places.id,places.displayName,places.formattedAddress,places.location,places.types` only (Pro tier at the time of writing: 5,000 free per month, then $32 per 1,000).
  - *Exactness mapping ("house-number level"):* a home is exact only if `granularity` is `ROOFTOP` or `RANGE_INTERPOLATED`, `partialMatch` is false, the result types include `street_address`, `premise` or `subpremise`, a `street_number` component equals the requested number, and the same checks as ORS pass (inside the area box; street and city match, now in Hebrew). Everything else is flagged (street or city level, partial match, missing or different number); wrong city, wrong street or outside the area is WRONG. A school or the mall from the Geocoding API needs the same granularity and no partial match; from Places it needs the distinctive name in the display name, the right city, the area box and a school (or shopping-mall) place type.
  - *Closeness gate (Google vs ORS matrix, all ordered pairs of the same points):* median absolute difference ≤ 1.0 min, 90th percentile ≤ 2.0 min, and the share of pairs where the two disagree on "transfer ≤ 7 min" ≤ 5% (durations rounded up to whole minutes first). The share over near pairs (either time ≤ 12 min) is reported but is not the gate.
  - **Google spike result (`docs/geocoding-spike-google.md`):** Google geocoding is far better than ORS (homes 19 of 25 exact against 2 of 25; schools 6 of 9 via Places text search) but still below the 23 and 7 bars; 3 of its 5 wrong home results looked exact (rooftop or interpolated in the wrong city or street), so the street, city and area checks stay mandatory. The matrices are **not close** (median 3.5 min, P90 6.2 min, 45% disagreement on the 7-minute rule): same routes, but Google implies about 16 km/h and ORS about 30 km/h. **Both bars set in advance were missed: homes 19 of 25 (bar 23) and schools 6 of 9 (bar 7).** The fixture addresses are synthetic and may not all exist, so part of the shortfall may not be the provider's; checking them against reality is not meaningful, and accuracy on real addresses will only be known from real weeks. **Decision:** Google for both geocoding and routing, provisional. Part B of `docs/instructor-questions.md` is answered (`docs/instructor-answers.md`); Part A (5 real drive-time pairs) is **skipped for now, by the instructor's own decision** (2026-11-03, `docs/instructor-answers.md`), not merely deferred -- the provider decision stays provisional and `travel_time_scale` stays at its current configured value, unrecalibrated. Recorded as a known risk to revisit after the first real week, not a blocker before then. If real times turn out to be near ORS's, the response is `travel_time_scale` (§5.1), not a second provider.
- **Spike exception to the caching rule:** the M1 spike script caches API responses on disk in the git-ignored `.cache/` and writes per-address results to the git-ignored `spike_output/`, because the fixture is fake. The production provider defaults to no disk cache, and home addresses are still never persisted there.

## 10. Outputs

Excel workbook, Hebrew, RTL:
- `לו״ז שבועי`: date, day, start, end, student, type, pickup, drop-off, chained/unchained and the leg/transfer minutes. For a chained lesson, the "drop-off" shown is still the student's own drop-off place (H2, §6.1); they are physically dropped off during the *next* lesson's first leg, not at their own lesson's end.
- `לפי תלמיד`: one row per student with their lessons.
- `לא שובצו`: unscheduled requests with reasons.
- `פרטי הרצה`: week start, settings, solver status, timestamp, any per-option unverified-location overrides (H5, §6.1, §8), the solve's deterministic time alongside its wall-clock time (the former is the stable, comparable number; the latter varies with machine load and is recorded for reference only), and whether the result is possibly non-reproducible (§11) because a tier's wall-clock safety net, not its deterministic budget, is what stopped it.

Plus a print-friendly daily view. Later: per-student message text (see §12).

## 11. Non-functional requirements

- **Language:** UI and outputs in Hebrew, RTL. Code, comments, and commits in English.
- **Privacy:** uploads processed in memory and not stored by default; no names, emails, phones, or addresses in logs. Addresses are sent to the geocoding provider, so disclose this. Real student data never enters the repository.
- **Hosting (v1 decision, 2026-11-03):** runs locally on the developer's own PC, bound to `localhost` only -- not reachable from the network. The developer (not the instructor) enters the instructor's inputs each week and sends him the resulting export; the instructor never opens the app directly. Because of this: **no login and no HTTPS for v1** (there is no network boundary to defend -- the whole app, browser included, runs on one machine under one person's control), and the background solve job (M4's layer 3, §12) runs **in-process** (a thread or asyncio task in the same server process), not a separate worker -- there is no multi-user or multi-process concern to justify one yet. **Revisit after a few real weeks**: once the instructor is meant to use it directly, or it moves off this one PC, login + HTTPS become required again (as originally specified) and the in-process job should move to a real background worker so a server restart can't silently drop it.
- **Cost:** free tiers only by default; ask before adding anything with a recurring cost.
- **Performance:** solve within the time limit; UI responsive with 60 students.
- **Determinism:** fixed seed; reproducible results. The time budget itself is two-layered: `max_deterministic_time` (CP-SAT's own stable unit) is the primary, reproducible limit per objective tier; a secondary `max_time_in_seconds` safety net, set to 10x that tier's deterministic allocation, only fires under genuinely pathological wall-clock slowdown (measured normal variance on the dev machine: 2.5-7.8x). If that secondary limit, not the primary one, is what stopped a tier, `SolveResult.possibly_nonreproducible` is set, and the run log (§10) and UI flag the result as possibly not reproducing exactly on a re-run.

### Recommended stack (may be revised with justification)

Python 3.12, FastAPI, OR-Tools; React + TypeScript (Vite) frontend with RTL support; openpyxl for Excel; pytest; Docker. Hosting beyond v1's local-only run (see "Hosting" above) decided later, once revisited (needs a Python-capable host with a free or cheap tier). A single local `make dev` must run everything.

## 12. Milestones and acceptance criteria

| # | Milestone | Done when |
|---|---|---|
| M0 | Repo, tooling, fixtures | Repo builds; `tests/fixtures/sample_week_anonymized.xlsx` in place; CI runs tests |
| M1 | Parser + geo spike | Fixture parses to 25 / 74 / 84; malformed-input tests pass; geocoding spike report written; provider chosen |
| M2 | Rules + validator | Every H-constraint has passing unit tests, including: 30-minute window cannot host a 60-minute lesson; double lesson direction; transfer gap enforced |
| M3 | Solver | On the fixture: always passes `validate`; beats a simple greedy baseline (which is also implemented for comparison); finishes within the time limit; deterministic; unscheduled reasons correct on hand-made scenarios |
| M3.5 | Routing integration | Real geocoding and matrix calls (§9) replace the solver's `travel_minutes` test seam; only locations that can ever be a drop or pickup point on some day enter a request at all (not a blind full matrix), batched once per week rather than once per day (measured smaller than both a full matrix and a strict per-day batching, SPEC scope note); the week's `WeekRouting` is built once and reused across re-solves within the week with zero further provider calls; stays inside the 3,000-matrix-element daily quota (§9) at both 25 and 60 students |
| M4 | UI (upload → validation → requests → solve → review/edit) | The full flow works on the fixture; edits are validated live; Hebrew RTL verified; solve runs as a background job the review screen polls, under an absolute wall-clock ceiling, so the instructor is never blocked on a single long request (see M4 scope note below) |
| M5 | Export | Workbook and print view generated and correct |
| M6 | Hardening + deploy | Login, no PII in logs, no data stored, deployed and used for one real week alongside the instructor's manual planning |

**Status (2026-11-01).** **M0 done:** the repo is pushed to a private GitHub repo, CI runs green, and local tests pass from `C:\Scheduler`. **M1 closed**: the fixture parses to 25 / 74 / 84 and the malformed-input tests pass (`tests/test_parser.py`); the geocoding spike reports are written (`docs/geocoding-spike.md`, `docs/geocoding-spike-google.md`); the provider is chosen, provisionally: Google for both. Part B of the instructor's question sheet is answered (`docs/instructor-answers.md`); Part A (5 real drive-time pairs) is skipped for now by the instructor's own decision, not deferred pending a step -- the provider decision stays provisional and `travel_time_scale` stays unrecalibrated, recorded as a known risk to revisit after the first real week (`docs/decision-provider.md`, `docs/instructor-answers.md`). Not met, and not hidden: the geocoding bars set in advance (homes 19 of 25 against 23, schools 6 of 9 against 7), on a fixture whose addresses are synthetic and may not all exist. **M2 closed**: `backend/scheduler/rules.py` implements `validate()` for every hard constraint (lesson shape, H1, H2 overlap/chained/unchained, H3, H4, H5, H6), each with passing unit tests (`tests/test_rules.py`), including SPEC's own required examples (a 30-minute window can't host a 60-minute lesson; both `DOUBLE` directions; the transfer gap enforced) plus one integration test against the real anonymised fixture. The two follow-up edge cases are answered too: a chained passenger leg may end after its student's own window (Q11, §4), and what a school-tagged option means (Q12): `STANDARD` drops at home, `DOUBLE` at the mall, not school → school (A1/A2) — applied to the lesson-shape check, candidate generation and the greedy baseline alike. `STANDARD` picked up at the mall (mall → mall) is confirmed too, unchanged from the original default. **M3 closed**: `backend/scheduler/solver.py`'s `solve()` is the production path -- exact CP-SAT optimisation, staged lexicographically across all five §6.2 objective tiers (a single combined weighted objective was rejected: the coefficients needed for strict tier priority span about 14 orders of magnitude, risking both overflow and a much slower solve). Candidate generation respects A1/A2 and H5; a per-day `AddCircuit` handles H2 (overlap, chained and unchained, the solver's free per-pair choice); H3/H4/H6 are direct constraints. Deterministic by construction: fixed seed, one search worker, and `max_deterministic_time` rather than wall-clock seconds, so a solve cut short by the time limit still reproduces exactly (tested). Every unscheduled request carries SPEC's own reason code, most specific first. `backend/scheduler/greedy.py` is a simple deterministic baseline, kept only for comparison and never called by the real API; CP-SAT meets or beats it on the fixture. Partial re-solve (locked lessons held exactly, the rest re-optimised) is tested. `tests/test_solver.py` and `tests/test_greedy.py` cover all of this, including hand-verifiable optimal cases and one integration run against the real fixture. Open before launch: the Place Details SKU and quota; the current Google terms clauses on caching and on non-Google maps; which tier bills the no-traffic matrix. **The six solver-strength improvements that followed M3's close are done** (arc pruning, strict firsts/extras tiering, the linearized chained-AND-adjacent AND, graceful per-tier cutoff with hints and relaxed prior-tier constraints, a reserved tier-1 budget share, the `MORE_REQUESTS_THAN_DAYS` reason code, and the two-layer deterministic/wall-clock time budget with `possibly_nonreproducible`). **M3.5 closed**: `backend/scheduler/places.py` holds the Places list's data shape (place ID plus non-personal fields only, §5.2); `GoogleProvider.place_details()` fetches a listed place's coordinates fresh each run (verified against the real API, response shape and field mask confirmed, billing SKU still open, `docs/decision-provider.md`); `backend/scheduler/routing.py` turns all of this into the real `LocationFor`/`TravelMinutes` the solver already expected -- `resolve_home_location` geocodes and judges a home against §9's quality gates, `resolve_school_location`/`resolve_mall_location` read an already-confirmed Places-list entry, and `build_location_for` resolves each lazily and caches it, so a school or the mall shared by many students is only looked up once. `WeekRouting` bundles one week's resolved locations and drive times, built once (`build_location_for` + `build_travel_minutes`) and reused across any number of re-solves with zero further provider calls (tested directly). The matrix call is batched once for the whole week rather than once per day: measured on the real fixture, a strict per-day rectangle used *more* elements than a blind full matrix (766-798 vs. 484, since locations recur across several days and are re-billed each time); a week-wide rectangle used 462 -- fewer than the full matrix. A fixture-based integration test runs the whole pipeline (geocode → candidates → matrix → solve) behind a mocked provider, no network. Open before launch: the Place Details billing tier (same as M3's own open items); Part A calibration (5 real drive-time pairs) is skipped for now, by the instructor's own decision -- recorded as a known risk to revisit after the first real week, not a blocker before M3.5 closing or before M4. **M4 done:** all six screens exist (upload, validation, requests, working hours, solve, review/edit) and the full flow has been verified against the real week through the browser, including edits. **M5 closed (2026-11-10):** `backend/scheduler/export.py`'s `build_workbook()` (pure, no session reads) produces the Excel workbook SPEC §10 asks for -- `לו"ז שבועי`, `לפי תלמיד` (zero-lesson students included, marked `לא שובץ` with the reason), `לא שובצו`, a landscape print view with a page break per day, a `הודעות` sheet (a ready-to-copy Hebrew message per scheduled student), and `פרטי הרצה`; every sheet is RTL, and pickup/drop show the specific place (a school's own name, not just its type). A week-start date (SPEC §2 step 5) was added to close a real gap: nothing tracked it before now, and the weekly sheet needs a real date per lesson. `GET /api/export` streams the workbook straight to the browser, built fresh every request -- nothing is cached or written to disk server-side; the Review screen's export button names the download itself from the week start. Tests: `tests/test_export.py` (14, including one fixture-based integration test) plus the new endpoint/week-start tests in `tests/test_main.py`.

**M3.5 scope note (matrix element estimate, measured).** The matrix cap is 3,000 elements/day (§9). Candidate pairs are still derived per day (`routing.candidate_location_pairs`, H2 same-day adjacency): a location that is never a drop or pickup point on any day never enters a request at all. But the provider *call* is batched once per week, not once per day: a strict per-day rectangle (origins = that day's drop points, destinations = its pickup points, requested separately for each day) was measured on the real fixture at 766-798 elements -- *more* than a blind full matrix over every distinct location (484, for 22 locations: 25 students, but only those with a verified home/school/mall actually in play), because the same locations recur across several different days and each day's different destination set almost never lets a recurring location be skipped. Batching once for the whole week instead (origins = the union of every day's needed drop points, destinations = the union of every day's needed pickup points) measured 462 elements on the fixture -- fewer than the full matrix, at the cost of occasionally pricing in a pair that, it turns out, is never actually needed on any single day. At 60 students, assuming the same ratios, a week-wide rectangle should land in the same low-thousands range comfortably under the cap, but this should be re-measured once real weekly data is available, same as the provider decision itself (§9). If a roster's own distinct-location count would still exceed the cap even deduped: (a) the week-wide `WeekRouting` is already built once and reused across re-solves (not per solve), so this is a once-per-week cost, not a repeated one; (b) if still over, batch the matrix calls across the day's quota and refuse/flag whatever doesn't fit, reusing §9's existing "refuses past the cap" policy; (c) longer term, persist the non-personal place-to-place matrix (mall/schools only — §6's "home addresses are never persisted" rule already allows this) across weeks, so only home-involving pairs need refreshing each week.

**Tracked solver improvement (not yet needed, revisit if real-week runtime or quality becomes a problem).** Resolving real schools/mall addresses (M3.5's first real-data run) roughly doubled per-day candidate counts on a 32-student real week (50 → 110, since a student can now legally pick up at home, mall *and* school on the same day, not just home) -- but because `AddCircuit`'s per-day arcs scale ~O(n²) in that day's candidate count, this produced a **3.5x-9x increase in per-day arcs** (e.g. day 2: 5→15 candidates, 25→225 possible arcs; day 0: 7→20 candidates, 49→400), not a proportional one. Tier 1 (firsts) went from ~8s to 48s deterministic on that run, and the solve stopped completing only 5 of 6 tiers instead of 6. Measured root cause: 32 of that week's 75 (student, day) pairs now have 2-3 distinct legal pickup places on the same day, none of which add real scheduling freedom (H3 still allows only one lesson a day), just more ways to represent the same choice in the model.

Two fixes were considered:
- **Pruning arcs between two candidates of the same student on the same day** (H3 already makes both scheduled=1 impossible, so such an arc can never be used) -- implemented and measured (2026-11-05): fixture det 12.32s → 13.70s (worse), real week 62.00s → 62.01s (no change). **Reverted, not kept.** Same-student pairs turned out to be a small minority of the arc growth; most of the new O(n²) arcs are between *different* students' candidates, which this prune doesn't touch.
- **Pruning by window containment across different pickup places** -- rejected without implementing: a candidate at a different place isn't dominated by another even if its window is a subset, because the *place* changes chaining and alone-driving drive times, not just timing.
- **Collapsing same-student-same-day candidates in the circuit itself** (one outer "scheduled today" choice per (student, day) with an inner place selection, instead of 2-3 full circuit nodes each pairing with every other candidate that day) -- not implemented. This is the one that actually targets the dominant driver (total per-day candidate count, not just same-student pairs), but needs restructuring `_build_model`'s per-day loop, not a local prune. Revisit if a real week's runtime or schedule quality becomes a problem in practice; a cheap stopgap in the meantime is simply raising `solver_time_limit_seconds` for a roster this size.

**M4 scope note (layer 3 of the solver's time budget, §11).** Solve runs as a background job that the review screen polls, not a single blocking HTTP request — already needed anyway once solves can take tens of seconds. The job enforces an absolute wall-clock ceiling (a config value, independent of the per-tier `max_time_in_seconds` safety net in §11, since only an external supervisor can bound a process that is itself stalled or suspended, not just slow). Each completed tier's schedule is saved as soon as that tier finishes, so a killed job still returns the last completed tier's valid schedule with `tiers_completed`, not nothing. For v1 (local-only, §11's Hosting decision), the job itself runs **in-process** (a thread/task in the same server process, not a separate worker) -- there's one user and one machine, so the only thing layer 3 needs to guard against here is a pathologically slow or stuck solve, not a crashed or multi-tenant server; moving it to a real background worker is part of revisiting hosting later.

**Open decisions: closed (Q14).** The schedule reaches students from the instructor, manually -- M4's output is for the instructor only (screen + export); nothing in v1 sends anything to a student directly. Student-facing delivery stays a future upgrade (see "Later (not v1)" below), not part of M4's scope.

**Status (2026-11-08): solver-decided lesson count/type (§6.2/§6.3 redesign) done.** `backend/scheduler/solver.py`'s `solve()` is now two stages: stage 1 (STANDARD-only candidates, the combined fairness tier, then alone-driving/chain-overage/idle/tie-break, same per-day `AddCircuit` machinery as before) and stage 2 (a small circuit-free model deciding DOUBLE upgrades and re-timing each day, maximising value then minimising alone-driving/chain-overage). `Request`, per-student count/type, `priority_multiplier`, and `MORE_REQUESTS_THAN_DAYS` are removed; `Unscheduled` is now per-student (zero lessons), not per-type. Measured clean (`validate()`: 0 errors on both the fixture and the real week) and close to the zero-travel ceiling (91%/97%); full numbers and the viability caveat (the fairness tier doesn't reach proven optimality, a search-symmetry issue, not a model bug) in `docs/solver-redesign-measurements.md`. Also fixed and regression-tested: a real, previously-shipped cross-process determinism bug (naming a CP-SAT variable from a raw string instead of an index made the search sensitive to Python's hash-seed randomization) -- see `tests/test_solver.py`'s `test_deterministic_across_processes_with_different_hash_seeds`. UI: the Requests screen is now a read/toggle-only review table (no count/type controls); Working hours is default-week-minus-blocked-ranges with a Friday toggle; a time range renders as one `dir="ltr"` run so RTL bidi reordering can't flip it. The Solve and Review screens themselves are not yet built (next).

**Later (not v1):** publish button sending each student their personal schedule (email first, e.g. Resend; WhatsApp click-to-chat links; calendar `.ics` attachments; send test to the instructor first; re-send only affected students; reply-to the instructor); direct connection to the website; per-student privacy rules for shared drop-offs; cross-week fairness (needs stored history); traffic-aware times; **soft per-student scheduling preferences** (e.g. "prefer starting from the mall," "prefer mornings") as solver nudges, distinct from the hard per-window on/off toggle (§2) already in M4.

## 13. Assumptions to confirm

| ID | Assumption |
|---|---|
| A1 | A `STANDARD` lesson drops off at its pickup place: home → home, mall → mall, school → home — **confirmed in full**: home/mall by the instructor, school → home as his correction (Q12), replacing the earlier school → school guess |
| A2 | For `DOUBLE`, the pickup may be home, mall, or school; the drop-off is the opposite place for home/mall (confirmed), or the mall for school — **confirmed**, the instructor's correction (Q12). A chained lesson's leg always runs to that drop-off place, whichever one it is |
| A3 | Superseded by `transfer_target_minutes` (7, soft) and `transfer_max_minutes` (10, hard) on a chained leg (H2, §6.1); unchained transfers have no target or cap beyond the basic drive-time gap — **confirmed** (Q1, Q2, Q9) |
| A4 | One lesson per student per day; the solver decides count (up to one per distinct available day) and type, no instructor-set request — **confirmed** (Q7), **superseded 2026-11-08**: originally "the default request is one `STANDARD` lesson," since requests existed at the time |
| A5 | No transfer constraint before the day's first lesson or after its last — **confirmed** (Q8) |
| A6 | **Superseded 2026-11-08** by §6.2's combined fairness tier (students with ≥1 lesson strictly before ≥2, strictly before ≥3, ...) -- the original weighted first/extra objective (first = 3, extra = 1) could only approximate Q7's priority; the fairness tier makes it exact |
| A7 | Free-flow drive times, no traffic |
| A8 | One instructor, one car |
| A9 | Lessons start on a 5-minute grid — **confirmed** (Q15): keep `time_step_minutes` at 5 |
