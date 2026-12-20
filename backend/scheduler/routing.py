"""Turns the geocoding/routing clients (`geo.py`, `google.py`, `geo_quality.py`) into the
`LocationFor` and `TravelMinutes` callables `solver.py`/`rules.py` already expect (SPEC §9,
M3.5). No scheduling rule lives here -- a lookup that fails or comes back unverified is reported
through the solver's existing reason-code cascade (`ADDRESS_MISSING_OR_FAILED`,
`PLACE_UNRESOLVED`, `LOCATION_UNVERIFIED`), not re-decided in this module.
"""

from collections import defaultdict
from dataclasses import dataclass, field

from scheduler.geo import GeoError, GeoProvider, GeoResult
from scheduler.geo_quality import classify_home, in_area, normalize, split_address
from scheduler.models import Location, Place, Student
from scheduler.places import PlaceEntry
from scheduler.rules import TravelMinutes
from scheduler.solver import Candidate, LocationFor

# The literal tag `parser.TAGS` maps to Place.MALL (SPEC §4) -- there is exactly one mall, so,
# unlike a school, it needs no per-student free text to look up in the Places list.
MALL_DISPLAY_NAME = "קניון איילון"

# The internal test's fixed meeting point (SPEC §6.7, added 2026-11-27; address corrected
# 2026-11-28 -- the original intersection text, "טבנקין פינת ברטונוב", never matched any real
# place and was never actually saved as a Places entry on the real install, so every real
# internal test failed with PLACE_UNRESOLVED; the exact street address geocodes cleanly).
# Resolved the same way as the mall -- a Places-list entry, geocoded once, never per-student.
# Only ever used as a transient waypoint for the two drive legs around the test (`solver.py`'s
# internal-test candidate building) -- never a `Lesson`'s own pickup/drop, so its
# `Location.place` tag (borrowed as `Place.MALL`, since `Location` requires one and nothing
# inspects it for this Location) never matters for H1/display purposes.
INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME = "טבנקין 37, תל אביב"

# A GeoError in any of these categories means the *provider itself* is the problem, not the one
# address/place being looked up right now (SPEC §9, 2026-12-19/2026-12-20, instructor reports):
# a rejected key (AUTH), a 429 (RATE_LIMIT), or this app's own local daily cap (QUOTA_LOCAL).
# geocode_home/geocode_place_text re-raise on these instead of folding them into a per-student
# "ERROR" outcome, so the caller shows one provider-wide banner instead of flagging every
# student individually.
_PROVIDER_WIDE_ERROR_CATEGORIES = {"AUTH", "RATE_LIMIT", "QUOTA_LOCAL"}

Coordinates = tuple[float, float]


def resolve_home_location(provider: GeoProvider, student: Student) -> Location | None:
    """A student's home, geocoded and judged against SPEC §9's quality gates. `None` (not a
    `Location`) means "address missing or the lookup itself failed or found nothing" --
    `ADDRESS_MISSING_OR_FAILED`. A `Location` with `verified=False` means a result exists but is
    FLAGGED or WRONG -- `LOCATION_UNVERIFIED`, same as an instructor-acknowledged-but-unfixed
    address (H5): the instructor still has to fix it, pin it, or override that option."""
    resolved = _resolve_home_with_coordinates(provider, student)
    return resolved[0] if resolved else None


def _resolve_home_with_coordinates(
    provider: GeoProvider, student: Student,
) -> tuple[Location, Coordinates] | None:
    """Same resolution as `resolve_home_location`, plus the coordinates `build_travel_minutes`
    needs for the matrix call -- one geocode call serves both, instead of geocoding twice."""
    if not student.home_address:
        return None
    try:
        results = provider.geocode(student.home_address)
    except GeoError:
        return None
    verdict = classify_home(student.home_address, results)
    if verdict.outcome == "NO_RESULT":
        return None
    top = results[0]
    # Same coordinate-keyed dedup as HomeResolution.location() -- two students who geocode to
    # the same point collapse into one matrix/handover location (SPEC §9, 2026-12-20).
    key = f"home:{top.lat:.5f},{top.lng:.5f}"
    location = Location(Place.HOME, key=key, verified=verdict.outcome == "OK")
    return location, (top.lat, top.lng)


def resolve_named_place_location(
    provider: GeoProvider, places: dict[str, PlaceEntry], text: str | None, place: Place,
) -> Location | None:
    """A school or the mall, looked up in the Places list (SPEC §5.2) by its normalized text --
    an entry only gets there once the instructor has already confirmed it, so, unlike a home
    address, nothing here is judged again; only its coordinates are fetched fresh (never cached
    to disk). `None` (not an unverified `Location`) if the text is missing, isn't in the list
    yet, or the coordinates lookup failed -- `PLACE_UNRESOLVED` either way."""
    resolved = _resolve_named_place_with_coordinates(provider, places, text, place)
    return resolved[0] if resolved else None


def _resolve_named_place_with_coordinates(
    provider: GeoProvider, places: dict[str, PlaceEntry], text: str | None, place: Place,
) -> tuple[Location, Coordinates] | None:
    if not text:
        return None
    entry = places.get(normalize(text))
    if entry is None:
        return None
    try:
        result = provider.place_details(entry.place_id)
    except GeoError:
        return None
    location = Location(place, key=f"place:{entry.place_id}", verified=True)
    return location, (result.lat, result.lng)


def resolve_school_location(
    provider: GeoProvider, places: dict[str, PlaceEntry], student: Student,
) -> Location | None:
    return resolve_named_place_location(provider, places, student.school_text, Place.SCHOOL)


def resolve_mall_location(
    provider: GeoProvider, places: dict[str, PlaceEntry],
) -> Location | None:
    return resolve_named_place_location(provider, places, MALL_DISPLAY_NAME, Place.MALL)


def internal_test_meeting_point_location(
    place_texts: dict[str, "PlaceResolution"],
) -> Location | None:
    """SPEC §6.7/§8 (resolution redesigned 2026-11-28): the internal test's fixed meeting
    point is resolved into `place_texts` exactly like the mall/a school -- unconditionally, by
    `resolve_week`, not only when some student's window references it -- so this is a plain
    dict lookup, never a fresh provider call at solve time. `None` if it isn't verified yet
    (`PLACE_UNRESOLVED`, surfaced on the Validation screen before Solve, same as any other
    unresolved place -- see `validation_locations` in main.py)."""
    resolution = place_texts.get(normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME))
    return resolution.location() if resolution else None


@dataclass
class WeekRouting:
    """Everything one week's solve needs from the routing provider (SPEC §9, M3.5), built once
    and safe to reuse across any number of re-solves without a single extra provider call:
    `location_for` and `travel_minutes` are plain closures over already-fetched data here, and
    hold no reference to the provider itself once built. Coordinates and raw (unscaled) drive
    times live here, in memory only -- never persisted (CLAUDE.md, SPEC §5.2). `travel_minutes`
    and `drive_times` stay empty until `build_travel_minutes` has run on this same object."""

    location_for: LocationFor | None = None
    coordinates: dict[str, Coordinates] = field(default_factory=dict)
    travel_minutes: TravelMinutes | None = None
    drive_times: dict[tuple[str, str], float | None] = field(default_factory=dict)
    geocode_calls_used: int = 0
    matrix_elements_used: int = 0


def build_location_for(
    provider: GeoProvider, students: list[Student], places: dict[str, PlaceEntry],
) -> WeekRouting:
    """A `WeekRouting` whose `location_for` resolves every (student, place) combination lazily,
    the first time `solver.build_candidates()` actually asks for it -- so only places a window
    actually references are ever looked up (SPEC §5.2), and a school or the mall shared by
    several students is only looked up once, not once per student."""
    week = WeekRouting()
    home_cache: dict[str, Location | None] = {}
    # Keyed by place_id, not by the student's own text: several aliases (SPEC §5.2) can name
    # the same real place, and must share one place_details call, not pay for one each.
    named_cache: dict[str, Location | None] = {}

    def home(student: Student) -> Location | None:
        if student.id not in home_cache:
            resolved = _resolve_home_with_coordinates(provider, student)
            week.geocode_calls_used += 1
            if resolved:
                location, coords = resolved
                week.coordinates[location.key] = coords
                home_cache[student.id] = location
            else:
                home_cache[student.id] = None
        return home_cache[student.id]

    def named(text: str | None, place: Place) -> Location | None:
        if not text:
            return None
        entry = places.get(normalize(text))
        if entry is None:
            return None  # not in the Places list at all -- nothing to resolve or cache by id
        if entry.place_id not in named_cache:
            resolved = _resolve_named_place_with_coordinates(provider, places, text, place)
            week.geocode_calls_used += 1
            if resolved:
                location, coords = resolved
                week.coordinates[location.key] = coords
                named_cache[entry.place_id] = location
            else:
                named_cache[entry.place_id] = None
        return named_cache[entry.place_id]

    def location_for(student: Student, place: Place) -> Location | None:
        if place == Place.HOME:
            return home(student)
        if place == Place.SCHOOL:
            return named(student.school_text, Place.SCHOOL)
        return named(MALL_DISPLAY_NAME, Place.MALL)

    week.location_for = location_for
    return week


def candidate_location_pairs(
    candidates: list[Candidate],
) -> dict[int, tuple[list[Location], list[Location]]]:
    """Per day: every distinct drop location (an origin, H2's chained/unchained transfer start)
    and every distinct pickup location (a destination) among that day's candidates -- every
    location pair that could ever be adjacent on the same day (H2), before `solver.py`'s own
    per-pair arc pruning narrows it further. Deduped by `Location.key`, in first-seen order."""
    origins: dict[int, dict[str, Location]] = defaultdict(dict)
    destinations: dict[int, dict[str, Location]] = defaultdict(dict)
    for candidate in candidates:
        origins[candidate.day].setdefault(candidate.drop.key, candidate.drop)
        destinations[candidate.day].setdefault(candidate.pickup.key, candidate.pickup)
    return {
        day: (list(origins[day].values()), list(destinations[day].values()))
        for day in origins
    }


def build_travel_minutes(
    provider: GeoProvider, week: WeekRouting, candidates: list[Candidate],
) -> TravelMinutes:
    """Fills in `week.travel_minutes` and `week.drive_times` with one rectangular matrix call for
    the whole week: origins = every location that is ever a drop point on some day, destinations
    = every location that is ever a pickup point on some day (SPEC §9, M3.5) -- never a square
    matrix over every location regardless of role.

    `candidate_location_pairs` still groups by day first, so a location that is never a drop or
    pickup point on *any* day never enters the request at all; but the request itself is batched
    once per week, not once per day. Measured on the real fixture: a strict per-day batching
    re-bills locations that recur across several different days so heavily that it used *more*
    elements than a single full matrix over every distinct location (766-798 vs. 484); one
    week-wide rectangle used 462 -- fewer than the full matrix, at the cost of occasionally
    pricing in a pair that, it turns out, is never actually needed on any single day (an origin
    and a destination that are each real on some day, just never the *same* day).

    A day-based split (never combine two locations unless they share a day) was tried and
    reverted (SPEC §9, 2026-12-20, instructor report): even *with* a cache shared across days
    (never re-requesting a pair an earlier day's own call already resolved), splitting into one
    rectangle per day still re-bills a location recurring across days with a different partner
    each time -- measured at 597 elements on the real fixture, *worse* than this week-wide
    rectangle's 462. A rectangle-only API can't request individual cells, so there is a genuine,
    measured tension between "never combine non-cooccurring locations" and "never split one
    rectangle into several, each paying the bundling tax again" -- this week-wide rectangle is
    the better side of that trade-off on real data, confirmed empirically, not merely assumed.

    An origin or destination already covered against everything on the other side, in
    `week.drive_times`, is dropped from the request first (e.g. an unchanged re-solve costs
    nothing further); a provider call is only an all-or-nothing rectangle, though, so a pair can
    still be re-fetched if it shares a request with a genuinely new origin or destination.

    Must run after `solver.build_candidates()` has already called `week.location_for` for every
    candidate here -- that's what populates `week.coordinates` for `candidate.pickup`/`.drop`.
    `MatrixResult.durations_s` is seconds (SPEC §9's matrix response); converted to minutes here
    since that's `TravelMinutes`'s contract, but otherwise raw and unscaled:
    `travel_time_scale` is applied exactly once, in `rules.drive_minutes`, never here."""
    origins: dict[str, Location] = {}
    destinations: dict[str, Location] = {}
    for day_origins, day_destinations in candidate_location_pairs(candidates).values():
        for origin in day_origins:
            origins.setdefault(origin.key, origin)
        for destination in day_destinations:
            destinations.setdefault(destination.key, destination)

    needed_origins = [
        origin for origin in origins.values()
        if any((origin.key, d.key) not in week.drive_times for d in destinations.values())
    ]
    needed_destinations = [
        destination for destination in destinations.values()
        if any((o.key, destination.key) not in week.drive_times for o in origins.values())
    ]
    if needed_origins and needed_destinations:
        result = provider.matrix_rect(
            [week.coordinates[origin.key] for origin in needed_origins],
            [week.coordinates[destination.key] for destination in needed_destinations],
        )
        week.matrix_elements_used += len(needed_origins) * len(needed_destinations)
        for i, origin in enumerate(needed_origins):
            for j, destination in enumerate(needed_destinations):
                seconds = result.durations_s[i][j]
                week.drive_times[(origin.key, destination.key)] = (
                    None if seconds is None else seconds / 60
                )

    def travel_minutes(origin: Location, destination: Location) -> float | None:
        return week.drive_times.get((origin.key, destination.key))

    week.travel_minutes = travel_minutes
    return travel_minutes


def missing_travel_pair_count(week: WeekRouting) -> int:
    """How many of this week's needed travel-matrix pairs came back with no drive time at all
    (SPEC §9/§7, added 2026-12-11, instructor report): a pair the matrix call covered, but the
    provider couldn't return a duration for. `drive_minutes` turns each into a silent `None`,
    indistinguishable from a real "too far to be worth it" -- which is exactly how a missing
    pair can masquerade as `NO_FREE_SLOT` (now split out as `DRIVE_TIME_UNKNOWN`, SPEC §7).
    Counts `week.drive_times`'s own `None` values, so it reflects only pairs this week's
    candidates actually needed, not a theoretical worst case -- call only after
    `build_travel_minutes` has run."""
    return sum(1 for value in week.drive_times.values() if value is None)


# --- Eager resolution with repair state (SPEC §8, H5) ---------------------------------------
#
# build_location_for() above resolves lazily, the first time a solve asks, and throws the
# verdict away once it has a Location. The validation screen needs the opposite: resolve every
# home/school/mall once, right after upload, and keep enough detail (candidates, a chosen pin,
# an override) that a repair action can change the outcome without re-geocoding from scratch.
# Nothing here re-decides a scheduling rule -- `.location()` is still the one place that turns
# a resolution into the `Location` solver.py/rules.py already know how to read.


@dataclass
class HomeResolution:
    """One student's home geocoding resolution. `status` is "verified" (an OK result, a picked
    candidate, a pin, or an override), "flagged" (a result exists but didn't pass SPEC §9's
    gates and hasn't been fixed), or "failed" (no address, no result, or the lookup itself
    failed) -- `ADDRESS_MISSING_OR_FAILED` only ever means "failed" here (SPEC §7)."""

    student_id: str
    outcome: str  # classify_home's own outcomes (OK/FLAGGED/WRONG/NO_RESULT), or NO_ADDRESS/ERROR
    candidates: tuple[GeoResult, ...] = ()  # up to 3 raw geocode results, for the repair UI
    queried_address: str | None = None  # the text actually geocoded (original or edited+retried)
    selected_index: int | None = None  # instructor picked candidates[selected_index]
    pin: Coordinates | None = None  # a manual pin, already service-area-checked
    overridden: bool = False  # H5: this one place is used despite staying flagged

    @property
    def status(self) -> str:
        if self.overridden:
            return "overridden"
        if self.pin is not None:
            return "pinned"
        if self.selected_index is not None or self.outcome == "OK":
            return "verified"
        if self.outcome in ("FLAGGED", "WRONG"):
            return "flagged"
        return "failed"  # NO_RESULT, NO_ADDRESS, ERROR

    @property
    def resolved_coordinates(self) -> Coordinates | None:
        if self.pin is not None:
            return self.pin
        if self.selected_index is not None:
            chosen = self.candidates[self.selected_index]
            return (chosen.lat, chosen.lng)
        if self.candidates:
            top = self.candidates[0]
            return (top.lat, top.lng)
        return None

    def location(self) -> Location | None:
        status = self.status
        if status == "failed":
            return None
        # Keyed by the resolved coordinates, not the student (SPEC §9, added 2026-12-20,
        # instructor report: cutting Routes matrix elements) -- two students who geocode to the
        # exact same point (siblings, roommates, same building) collapse into one location for
        # both the matrix and H2's own "same place, no driving needed" handover check, instead
        # of being billed and chained as if they lived apart. Rounded to ~1m so float noise in
        # two otherwise-identical lookups can't split them into separate keys; a genuinely
        # different address a few meters apart is unaffected by this rounding in practice (it
        # already differs by far more than 1m). Falls back to the per-student key in the
        # unreachable case of a non-"failed" status with no coordinates at all, so a location()
        # call never raises.
        coordinates = self.resolved_coordinates
        if coordinates is None:
            key = f"home:{self.student_id}"
        else:
            lat, lng = coordinates
            key = f"home:{lat:.5f},{lng:.5f}"
        return Location(Place.HOME, key=key, verified=status != "flagged")

    @property
    def only_city_level_candidates(self) -> bool:
        """True when Google found something, but every candidate is city-level (locality) --
        the repair UI shows a specific Hebrew message for this, not the generic "needs
        checking" one, since no amount of picking among these would ever give a real address
        (SPEC §8)."""
        return bool(self.candidates) and all(c.layer == "locality" for c in self.candidates)


@dataclass
class PlaceResolution:
    """One distinct school/mall text's resolution against the Places list (SPEC §5.2/§8).
    "unresolved" until the text is matched to an existing place (a new alias) or a new place is
    added -- there is no FLAGGED/WRONG state here, since a listed place was already confirmed
    once by the instructor (§5.2); only its coordinates lookup can still fail."""

    text: str
    kind: Place  # Place.SCHOOL or Place.MALL
    place_id: str | None = None
    resolved_coordinates: Coordinates | None = None

    @property
    def status(self) -> str:
        return "verified" if self.place_id and self.resolved_coordinates else "unresolved"

    def location(self) -> Location | None:
        if not self.place_id or not self.resolved_coordinates:
            return None
        return Location(self.kind, key=f"place:{self.place_id}", verified=True)


def geocode_home(
    provider: GeoProvider, student: Student, address: str | None = None,
) -> HomeResolution:
    """One fresh geocode attempt for `student`'s home, or for `address` instead (an edit+retry,
    SPEC §8) -- always a new `HomeResolution`, with the repair state reset: an edited address is
    a new lookup, not a correction of the old one.

    If an *edited* address comes back with zero results and has no city of its own (no comma),
    it's retried once with the student's original city (split out of the export's own
    `home_address`, SPEC §4) appended -- a bare street/number, entered without repeating the
    city, is the one case this can cheaply and safely improve: the geocoder has no location-bias
    parameter for the service area the way the Places search does, so biasing the query text
    itself with a known-good city is the available lever. The original address's own city is
    tried over a hardcoded default so a student genuinely outside Ramat Gan/Givatayim isn't
    silently pulled into them. Classification always runs against whichever text actually
    produced the results, so a successful retry's city is correctly matched, not compared
    against the shorter text that failed."""
    text = address if address is not None else student.home_address
    if not text:
        return HomeResolution(student_id=student.id, outcome="NO_ADDRESS")
    try:
        results = provider.geocode(text)
    except GeoError as exc:
        # AUTH/RATE_LIMIT/QUOTA_LOCAL all mean the *provider*, not this one address, is the
        # problem (bad credentials, billing, API not enabled, a 429, or the app's own local
        # daily cap) -- true of every address, not this one in particular. Raised through
        # rather than folded into a per-student "ERROR" outcome, so the caller can show one
        # provider-wide banner instead of flagging every single student as individually
        # unresolved (instructor reports, 2026-12-19/2026-12-20).
        if exc.category in _PROVIDER_WIDE_ERROR_CATEGORIES:
            raise
        return HomeResolution(student_id=student.id, outcome="ERROR", queried_address=text)
    if not results and address is not None:
        _, typed_city = split_address(text)
        if typed_city is None:
            _, original_city = split_address(student.home_address or "")
            if original_city:
                retry_text = f"{text}, {original_city}"
                try:
                    retry_results = provider.geocode(retry_text)
                except GeoError:
                    retry_results = []
                if retry_results:
                    text, results = retry_text, retry_results
    verdict = classify_home(text, results)
    return HomeResolution(
        student_id=student.id, outcome=verdict.outcome, candidates=tuple(results[:3]),
        queried_address=text,
    )


def geocode_place_text(
    provider: GeoProvider, places: dict[str, PlaceEntry], text: str, kind: Place,
) -> PlaceResolution:
    """One fresh Places-list lookup (+ coordinates fetch if matched) for `text`."""
    entry = places.get(normalize(text))
    if entry is None:
        return PlaceResolution(text=text, kind=kind)
    try:
        result = provider.place_details(entry.place_id)
    except GeoError as exc:
        # Same provider-wide-failure reasoning as geocode_home's own re-raise above.
        if exc.category in _PROVIDER_WIDE_ERROR_CATEGORIES:
            raise
        return PlaceResolution(text=text, kind=kind, place_id=entry.place_id)
    return PlaceResolution(
        text=text, kind=kind, place_id=entry.place_id,
        resolved_coordinates=(result.lat, result.lng),
    )


def pin_is_in_service_area(lat: float, lng: float) -> bool:
    """SPEC §8/§9: a manual pin must pass the same service-area sanity check as a geocoded
    result before it counts as verified."""
    return in_area(GeoResult(lat=lat, lng=lng))


def resolve_week(
    provider: GeoProvider, students: list[Student], places: dict[str, PlaceEntry],
) -> tuple[dict[str, HomeResolution], dict[str, PlaceResolution]]:
    """Resolves every home with any window at all, and every distinct school/mall text actually
    referenced by some window, once each, right after upload (SPEC §8) -- not lazily during a
    solve. A school or the mall shared by several students is only looked up once (keyed by
    normalized text), and a school/mall no window references at all is never looked up.

    Home is resolved whenever a student has *any* window, not only one tagged "home" (A1/A2):
    it's also the drop-off for a STANDARD picked up at school and a DOUBLE picked up at the
    mall, and the leg a chained student drives the previous one home on. A student with only
    school/mall windows still needs a verified home or none of those lessons can be scheduled
    -- confirmed missing (not geocoded at all) on real data before this was fixed."""
    homes: dict[str, HomeResolution] = {}
    place_texts: dict[str, PlaceResolution] = {}
    for student in students:
        referenced = {p for w in student.windows for p in w.places}
        if student.windows and student.id not in homes:
            homes[student.id] = geocode_home(provider, student)
        if Place.SCHOOL in referenced and student.school_text:
            key = normalize(student.school_text)
            if key not in place_texts:
                place_texts[key] = geocode_place_text(
                    provider, places, student.school_text, Place.SCHOOL,
                )
        if Place.MALL in referenced:
            key = normalize(MALL_DISPLAY_NAME)
            if key not in place_texts:
                place_texts[key] = geocode_place_text(
                    provider, places, MALL_DISPLAY_NAME, Place.MALL,
                )
    # The internal test's fixed meeting point (SPEC §6.7/§8, added 2026-11-28): unlike the
    # mall/a school, never referenced by any student window, so resolved unconditionally here
    # rather than only when "referenced" -- it's a standing instructor setting, not roster
    # data, and needs to be checkable (and fixable, via the same Validation-screen flow as any
    # other unresolved place) on every upload, whether or not this week actually uses it.
    meeting_point_key = normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME)
    place_texts[meeting_point_key] = geocode_place_text(
        provider, places, INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME, Place.MALL,
    )
    return homes, place_texts


def week_routing_from_resolutions(
    homes: dict[str, HomeResolution], place_texts: dict[str, PlaceResolution],
) -> WeekRouting:
    """A `WeekRouting` whose `location_for` reads live from `homes`/`place_texts` -- a repair
    action that mutates either dict in place (session.py) is picked up on the very next call,
    with no rebuild needed. `coordinates` is a snapshot for `build_travel_minutes`; refresh it
    (`sync_week_coordinates`) after any repair, since that snapshot does go stale."""
    week = WeekRouting()
    sync_week_coordinates(week, homes, place_texts)

    def location_for(student: Student, place: Place) -> Location | None:
        if place == Place.HOME:
            resolution = homes.get(student.id)
            return resolution.location() if resolution else None
        if place == Place.SCHOOL:
            if not student.school_text:
                return None
            resolution = place_texts.get(normalize(student.school_text))
            return resolution.location() if resolution else None
        resolution = place_texts.get(normalize(MALL_DISPLAY_NAME))
        return resolution.location() if resolution else None

    week.location_for = location_for
    week.geocode_calls_used = len(homes) + len(place_texts)
    return week


def sync_week_coordinates(
    week: WeekRouting, homes: dict[str, HomeResolution], place_texts: dict[str, PlaceResolution],
) -> None:
    """Rebuilds `week.coordinates` from the current resolutions, and drops only the cached drive
    times that actually went stale (SPEC §9, narrowed 2026-12-20 -- instructor report: fixing one
    flagged address used to drop the *entire* matrix cache, forcing a full re-fetch of every
    pair on the very next solve, not just the pairs involving the one address that changed).

    A location whose key is unchanged and whose coordinates are unchanged needs nothing redone;
    only a location that appeared, disappeared, or moved under the same key (the `Location.key`
    schemes here are coordinate-/place-id-derived, so "moved under the same key" shouldn't
    happen in practice, but is still checked rather than assumed) loses its own drive times --
    every other pair stays exactly as cheap to reuse as before this one repair.
    `build_travel_minutes` will simply re-fetch what's needed on the next solve."""
    new_coordinates: dict[str, Coordinates] = {}
    for resolution in (*homes.values(), *place_texts.values()):
        location = resolution.location()
        if location is not None and resolution.resolved_coordinates is not None:
            new_coordinates[location.key] = resolution.resolved_coordinates
    changed_keys = {
        key for key, coords in new_coordinates.items() if week.coordinates.get(key) != coords
    }
    changed_keys |= set(week.coordinates) - set(new_coordinates)  # removed locations too
    week.coordinates = new_coordinates
    if changed_keys:
        week.drive_times = {
            pair: value for pair, value in week.drive_times.items()
            if pair[0] not in changed_keys and pair[1] not in changed_keys
        }
