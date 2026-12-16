# Driving Lesson Scheduler

A web tool for a driving instructor. He uploads the weekly student-availability Excel export, and the tool builds the best lesson schedule for the week (max lessons, realistic driving between lessons). He reviews, edits, and exports it.

**Read `SPEC.md` first. It is the source of truth.** If a decision changes, update `SPEC.md` in the same change. Items marked [A#] in the spec are unconfirmed assumptions: if one blocks you, ask instead of guessing.

## Layout (create in M0, keep this section current)

```
backend/scheduler/   Python 3.12, FastAPI, OR-Tools. Now: main.py, models.py, parser.py,
                     session.py (in-memory Session + its two disk-persisted, non-personal
                     stores: PLACES_FILE, LESSON_TYPE_MODES_FILE), places.py (Places-list
                     JSON round-trip), lesson_type_prefs.py (per-student lesson-type
                     preference JSON round-trip, remembered across weeks by student ID only),
                     week_lock.py ("נעל יום והמשך": one week's locked days/lessons and
                     "נשלח" marks, JSON round-trip under C:\SchedulerData -- phone/name only,
                     never an address, for re-matching across a newer same-week upload),
                     geo.py (shared client base + ORS), google.py (Google client),
                     geo_quality.py (result checks), providers.py (Google by default;
                     ORS only if named or GEO_PROVIDER=ors), routing.py (geocoding/routing ->
                     LocationFor/TravelMinutes glue, HomeResolution/PlaceResolution repair
                     state), rules.py (validate(), SPEC §6 -- the only place scheduling rules
                     are implemented), solver.py (solve(), SPEC §7 -- the production CP-SAT
                     solver), greedy.py (comparison-only baseline, never called by the real
                     API), export.py (the exported workbook).
scripts/             one-off tools: geocode_spike.py (ORS) and google_spike.py (Google + matrix
                     comparison), transfer_times.py (3 shortest transfers per student, for
                     calibration), generate_manual_schedule_template.py (regenerates
                     templates/manual_schedule_template.xlsx), compare_manual_schedule.py
                     (validates a filled manual schedule against validate(), compares it to
                     the system's own solve, and can rerun the solver with it as a search
                     hint), fit_check.py (CLI for GET /api/review/unscheduled/{id}/fit-check --
                     against a live, already-solved session, probes whether an unscheduled
                     student genuinely has no slot or just lost the auction); generate_app_icon.py
                     (regenerates windows/scheduler.ico); need ORS_API_KEY / GOOGLE_MAPS_API_KEY
                     in .env
templates/           fillable Excel templates with no real data, e.g.
                     manual_schedule_template.xlsx (see compare_manual_schedule.py)
docs/                reports (e.g. the geocoding spike report), deploy-key.md (read-only
                     SSH deploy key for the instructor's PC), user-guide.md (one-page Hebrew
                     guide for the instructor himself)
windows/             the instructor's installable PC build: start_scheduler.ps1 (launcher:
                     already-running check, release-tag switch, reinstall/rebuild only on
                     change, start the server hidden, open the browser), start_scheduler.vbs
                     (what the desktop shortcut points at, so no console window ever shows),
                     start_scheduler.bat (visible-console fallback entry point),
                     setup_scheduler.ps1 (first-time install, run once by the developer -- not
                     the instructor), scheduler.ico (desktop shortcut icon)
frontend/            React + TypeScript (Vite), Hebrew RTL UI; `npm run build` output
                     (frontend/dist) is served directly by the backend in production (see
                     main.py's StaticFiles mount) -- there is no separate frontend server then
tests/               pytest; fixtures in tests/fixtures/
.github/workflows/   CI: ruff + pytest, frontend lint + build
pyproject.toml       Python deps and ruff/pytest config (repo root)
SPEC.md              requirements and milestones
INSTALL.md           Hebrew install/update/release-tagging steps, for the developer
```

Commands (Windows: `.\tasks.ps1 <task>`, same targets as the Makefile; use `make <task>` on Linux/macOS/CI):

- `install`: create `.venv` (Python 3.12), install backend and frontend dependencies
- `dev`: backend on :8000 and Vite on :5173 (open `http://localhost:5173`; Vite listens on `::1`, so `127.0.0.1:5173` does not connect)
- `test`: pytest
- `lint`: ruff, oxlint, and a frontend type-check/build

Local setup notes: Node 24 LTS and Python 3.12 are required. pytest's cache is disabled (`-p no:cacheprovider` in `pyproject.toml`).

## Hard rules

- **Never commit real student data** (names, emails, phones, addresses, or real exports). Use only the anonymised fixture `tests/fixtures/sample_week_anonymized.xlsx` or generated fake data. `.env` and any real files go in `.gitignore`.
- **No PII in logs, error messages, or analytics.**
- **`validate()` in the rules module is the only place scheduling rules are implemented.** The solver, the UI's live checks, and the tests all call it. Never re-implement a rule elsewhere.
- **Input contract:** read the first sheet; find columns by header text, never by position or sheet name. Any change to the contract means updating `SPEC.md` §4 and the parser tests.
- **Determinism:** fixed solver seed. Same input and settings give the same schedule.
- **Language:** UI text and exported files in Hebrew, RTL. Code, comments, commit messages in English.
- **Cost:** free tiers only. Ask before adding any paid service or dependency with a recurring cost.
- **Secrets** (routing/geocoding API keys) only in environment variables, server-side.
- **Home addresses are never persisted.** Only non-personal places (the mall, schools) may be cached on disk.
- **Never restart the backend while a session is loaded without asking first and waiting for an OK.** The in-memory session (upload, home-address fixes, routing, solve result) is wiped by any restart, with no hot-reload and no persistence (home addresses specifically must never be persisted, so there's nothing to restore from). Batch code changes so a restart happens at most once per round, and say so *before* restarting, not after.

## Domain cheat sheet

- One lesson unit = 40 min. `STANDARD` ("1.5") = 60 min, drop-off at the pickup place (home → home, mall → mall, school → home). `DOUBLE` = 80 min, pickup at home, mall, or school; drop-off is the opposite of home/mall, or the mall if picked up at school.
- A student's window means the **whole lesson** must fit inside a window that lists the pickup place.
- Consecutive lessons are either **chained** (the student drives the previous student to their drop-off; no gap; that leg is part of the next lesson's time, soft target 7 min / hard cap 10 min) or **unchained** (the instructor drives alone to the next pickup; no target, just enough time to get there; minimising this alone-driving time is a solver objective). The solver picks freely per pair — see H2, SPEC §6.1, and `docs/instructor-answers.md`.
- One car, one instructor; one lesson per student per day.
- Location tags: `בית` home, `קניון איילון` mall, `בית הספר` school.
- The instructor enters his working days/hours each run (pre-filled from last week); every lesson, including a chained leg, must fall inside them (H6). Solve is blocked until he confirms them.
- Driving tests (SPEC §6.5): entered before Solve, 1-2 students sharing one mall-anchored block (pre-test lessons + the test + the drive back). Never chained on either side; excluded from H3/fairness; the student(s) get no regular lesson that day or later that week.

## How to work

- Follow the milestones M0–M6 in `SPEC.md` §12, one at a time. Finish each with its acceptance criteria met and tests green before starting the next.
- Write the test first for every rule; add or adjust a test with every rule change.
- Prefer small, reviewable commits. At the end of each milestone, summarise what was done, what was decided, and what is still open.
- When the fixture output looks odd (too few lessons, strange gaps), show the specific case and explain it rather than tuning silently.
