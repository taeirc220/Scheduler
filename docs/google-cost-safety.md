# Google Cloud cost-safety checklist

APIs this project uses: **Geocoding API** (v4, `geocode.googleapis.com`), **Places API (New)**
(text search), **Routes API** (`computeRouteMatrix`, `TRAFFIC_UNAWARE`). Do this once per Google
Cloud project before real (non-spike) use, and re-check after any change to the APIs used.

The app already enforces its own local daily caps on top of these (see `providers.py` /
`google.py` and SPEC §9): 300 geocode requests, 20 Places requests, 3,000 matrix elements a day.
The console-side steps below are a second, independent safety net — they stop spend even if the
local counter is ever bypassed, reset, or wrong.

## 1. Set a budget alert

1. Go to **Billing** → select the billing account linked to this project.
2. Open **Budgets & alerts** → **Create budget**.
3. Scope: this specific project only (not the whole billing account, if it's shared).
4. Amount: pick a small monthly ceiling comfortably above expected usage but low enough that
   breaching it is meaningful — a few dollars is enough given the free-tier volumes in SPEC §9.
5. Alert thresholds: keep the defaults (50%, 90%, 100%) or add 25% for an earlier warning.
6. Recipients: an email address you actually check. Optionally connect a Pub/Sub topic later for
   an automated cutoff — not required for v1.
7. Save, then confirm the budget appears under **Budgets & alerts** with the right scope.

Note: a budget alert **notifies**, it does not automatically stop billing or disable APIs. It's
a smoke alarm, not a shutoff valve — the quotas below are the actual limiter.

## 2. Set per-API daily quotas

For **each** of the three APIs:

1. Go to **APIs & Services** → **Enabled APIs & services** → select the API
   (Geocoding API, Places API (New), Routes API).
2. Open the **Quotas & System Limits** tab.
3. Find the relevant daily/per-project limit:
   - Geocoding API: requests per day.
   - Places API (New): Text Search requests per day.
   - Routes API: `computeRouteMatrix` elements per day (or requests per day, depending on what
     the console exposes).
4. Select the quota → **Edit quota** → set a daily cap a bit above what the local counters allow
   (e.g. ~350–400 for geocoding, ~30 for Places, ~3,500 for matrix elements), so the console
   isn't the first thing to trip during normal use, but still far below anything costly.
5. Submit. Some quota decreases apply immediately; increases may need a justification form (not
   needed here, since these are caps, not increases beyond default).
6. Repeat for the other two APIs.

## 3. Restrict the API key

1. **APIs & Services** → **Credentials** → select the key used by this project (from `.env`,
   never pasted here).
2. **API restrictions**: restrict the key to only the three APIs above (not "unrestricted").
3. **Application restrictions**: if the key is only ever called from the backend server, consider
   an IP restriction once the deployment's server IP is known (skip for now if IP is not yet
   fixed, e.g. local dev).
4. Save.

## 4. Verify

- Trigger a small real call (or re-run `scripts/google_spike.py`) and confirm it still succeeds
  after steps 1–3 (i.e. the quotas weren't set below normal usage).
- Check **Quotas & System Limits** shows the new caps, and **Budgets & alerts** lists the budget.

## Open questions to verify before launch

Carried over from `docs/decision-provider.md` — both unverified as of 2026-09-21:

- [ ] **Billing tier for the no-traffic matrix.** Which SKU/tier `computeRouteMatrix` with
  `TRAFFIC_UNAWARE` bills under, and its specific free-monthly-quota number (the general Routes
  API pricing page was read but the exact SKU for this call was not confirmed).
- [ ] **Current caching terms.** The *current* Google Maps Platform Service Specific Terms
  clause on caching coordinates and other non-place-ID content (only the "place IDs may be
  stored indefinitely" exception has been verified word for word; the general caching-duration
  clause for coordinates has not been re-checked against the current terms).

Both should be confirmed (read the current terms/pricing pages directly) before the tool is used
for a real week, per SPEC §5.2 and §9.
