"""Turns the geocoding/routing clients (`geo.py`, `google.py`, `geo_quality.py`) into the
`LocationFor` and `TravelMinutes` callables `solver.py`/`rules.py` already expect (SPEC §9,
M3.5). No scheduling rule lives here -- a lookup that fails or comes back unverified is reported
through the solver's existing reason-code cascade (`ADDRESS_MISSING_OR_FAILED`,
`SCHOOL_UNRESOLVED`, `LOCATION_UNVERIFIED`), not re-decided in this module.
"""

from scheduler.geo import GeoError, GeoProvider
from scheduler.geo_quality import classify_home, normalize
from scheduler.models import Location, Place, Student
from scheduler.places import PlaceEntry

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
