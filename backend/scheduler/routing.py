"""Turns the geocoding/routing clients (`geo.py`, `google.py`, `geo_quality.py`) into the
`LocationFor` and `TravelMinutes` callables `solver.py`/`rules.py` already expect (SPEC §9,
M3.5). No scheduling rule lives here -- a lookup that fails or comes back unverified is reported
through the solver's existing reason-code cascade (`ADDRESS_MISSING_OR_FAILED`,
`SCHOOL_UNRESOLVED`, `LOCATION_UNVERIFIED`), not re-decided in this module.
"""

from dataclasses import dataclass, field

from scheduler.geo import GeoError, GeoProvider
from scheduler.geo_quality import classify_home, normalize
from scheduler.models import Location, Place, Student
from scheduler.places import PlaceEntry
from scheduler.rules import TravelMinutes
from scheduler.solver import LocationFor

# The literal tag `parser.TAGS` maps to Place.MALL (SPEC §4) -- there is exactly one mall, so,
# unlike a school, it needs no per-student free text to look up in the Places list.
MALL_DISPLAY_NAME = "קניון איילון"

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
    location = Location(Place.HOME, key=f"home:{student.id}", verified=verdict.outcome == "OK")
    top = results[0]
    return location, (top.lat, top.lng)


def resolve_named_place_location(
    provider: GeoProvider, places: dict[str, PlaceEntry], text: str | None, place: Place,
) -> Location | None:
    """A school or the mall, looked up in the Places list (SPEC §5.2) by its normalized text --
    an entry only gets there once the instructor has already confirmed it, so, unlike a home
    address, nothing here is judged again; only its coordinates are fetched fresh (never cached
    to disk). `None` (not an unverified `Location`) if the text is missing, isn't in the list
    yet, or the coordinates lookup failed -- `SCHOOL_UNRESOLVED` (or the mall equivalent)."""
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
    named_cache: dict[tuple[str, Place], Location | None] = {}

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
        cache_key = (normalize(text) if text else "", place)
        if cache_key not in named_cache:
            resolved = None
            if text:
                resolved = _resolve_named_place_with_coordinates(provider, places, text, place)
                week.geocode_calls_used += 1
            if resolved:
                location, coords = resolved
                week.coordinates[location.key] = coords
                named_cache[cache_key] = location
            else:
                named_cache[cache_key] = None
        return named_cache[cache_key]

    def location_for(student: Student, place: Place) -> Location | None:
        if place == Place.HOME:
            return home(student)
        if place == Place.SCHOOL:
            return named(student.school_text, Place.SCHOOL)
        return named(MALL_DISPLAY_NAME, Place.MALL)

    week.location_for = location_for
    return week
