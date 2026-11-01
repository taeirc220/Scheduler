"""Google Maps Platform client: Geocoding v4, Places text search, Routes matrix (SPEC §9).

Uses only endpoints that take the API key in the `X-Goog-Api-Key` header. The older geocoding
endpoint accepts the key only as a URL parameter and is deliberately not used. Safety rules
(no key, URL, header or address in errors or logs; local daily caps; disk cache only when a
directory is given) come from `geo.HttpProvider`.

Caching terms: only place IDs may be stored indefinitely (Google's "Exceptions from caching
restrictions"). Nothing here persists coordinates outside the opt-in, git-ignored spike cache.
"""

import os
import re
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import quote

import httpx

from scheduler.geo import GeoError, GeoResult, HttpProvider, MatrixResult

GEOCODE_URL = "https://geocode.googleapis.com/v4/geocode/address/"
PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
PLACE_DETAILS_URL = "https://places.googleapis.com/v1/places/"
ROUTES_URL = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"

# The product owner's daily caps, enforced locally on top of the Google console caps
GEOCODE_DAILY_CAP = 300
PLACES_DAILY_CAP = 20
MATRIX_ELEMENTS_DAILY_CAP = 3000  # matrix elements = origins x destinations
MAX_ELEMENTS_PER_REQUEST = 625  # Routes API documented limit for non-transit routes

# Only the fields needed: name, address, point and type. IDs alone would be free, but the
# rest puts a request in the Pro tier (5,000 free per month at the time of writing).
PLACES_FIELD_MASK = ("places.id,places.displayName,places.formattedAddress,"
                     "places.location,places.types")
# Only the coordinates: a listed place's non-coordinate fields (name, address) were already
# confirmed by the instructor when it was added to the Places list (SPEC §5.2) and are stored
# there -- Place Details is called solely to get coordinates fresh for this run, never persisted.
PLACE_DETAILS_FIELD_MASK = "id,location"
MATRIX_FIELD_MASK = "originIndex,destinationIndex,duration,distanceMeters,status,condition"

_ADDRESS_TYPES = {"street_address", "premise", "subpremise"}
_VENUE_TYPES = {"establishment", "point_of_interest"}
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)s$")


def _waypoint(lat: float, lng: float) -> dict:
    return {"waypoint": {"location": {"latLng": {"latitude": lat, "longitude": lng}}}}


class GoogleProvider(HttpProvider):
    def __init__(self, api_key: str, *, cache_dir: str | Path | None = None,
                 client: httpx.Client | None = None, min_interval: float = 0.1,
                 geocode_cap: int = GEOCODE_DAILY_CAP, places_cap: int = PLACES_DAILY_CAP,
                 matrix_cap: int = MATRIX_ELEMENTS_DAILY_CAP, cache_only: Iterable[str] = ()):
        super().__init__(api_key, base_url="", auth_header="X-Goog-Api-Key",
                         caps={"geocode": geocode_cap, "places": places_cap,
                               "matrix": matrix_cap},
                         cache_dir=cache_dir, client=client, min_interval=min_interval,
                         cache_only=cache_only)

    @classmethod
    def from_env(cls, **kwargs) -> "GoogleProvider":
        return cls(os.environ.get("GOOGLE_MAPS_API_KEY", ""), **kwargs)

    # --- Public API ---------------------------------------------------------------------

    def geocode(self, text: str) -> list[GeoResult]:
        """Geocode an address in Hebrew, biased to Israel."""
        body, _ = self._call("geocode", "GET", GEOCODE_URL + quote(text, safe=""),
                             {"languageCode": "he", "regionCode": "IL"})
        results = body.get("results", [])  # an empty body means no match
        if not isinstance(results, list):
            raise GeoError("BAD_RESPONSE")
        try:
            return [self._parse_geocode_result(item) for item in results]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise GeoError("BAD_RESPONSE") from None

    def places_text_search(self, text: str, *,
                           rect: tuple[float, float, float, float]) -> list[GeoResult]:
        """Places (New) text search, biased to `rect` = (min_lon, min_lat, max_lon, max_lat)."""
        min_lon, min_lat, max_lon, max_lat = rect
        payload = {
            "textQuery": text, "languageCode": "he", "regionCode": "IL", "pageSize": 3,
            "locationBias": {"rectangle": {
                "low": {"latitude": min_lat, "longitude": min_lon},
                "high": {"latitude": max_lat, "longitude": max_lon}}},
        }
        body, _ = self._call("places", "POST", PLACES_URL, payload,
                             headers={"X-Goog-FieldMask": PLACES_FIELD_MASK})
        places = body.get("places", [])
        if not isinstance(places, list):
            raise GeoError("BAD_RESPONSE")
        try:
            return [self._parse_place(item) for item in places]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise GeoError("BAD_RESPONSE") from None

    def place_details(self, place_id: str) -> GeoResult:
        """Fresh coordinates for a Places-list entry (SPEC §5.2): only the place ID is stored
        indefinitely, so its coordinates are re-fetched for every run rather than cached to
        disk. Counted against the same `places` daily cap as text search -- both are Places API
        calls."""
        body, _ = self._call(
            "places", "GET", PLACE_DETAILS_URL + quote(place_id, safe=""), {},
            headers={"X-Goog-FieldMask": PLACE_DETAILS_FIELD_MASK},
        )
        try:
            location = body["location"]
            return GeoResult(
                lat=float(location["latitude"]), lng=float(location["longitude"]),
                layer="venue", place_id=body.get("id", place_id),
            )
        except (KeyError, TypeError, ValueError):
            raise GeoError("BAD_RESPONSE") from None

    def matrix(self, points: list[tuple[float, float]]) -> MatrixResult:
        """Free-flow driving durations between (lat, lng) points, in requests of at most 625
        elements. The whole matrix is refused up front if it would pass the daily cap."""
        return self._matrix_rect(points, points)

    def matrix_rect(
        self, origins: list[tuple[float, float]], destinations: list[tuple[float, float]],
    ) -> MatrixResult:
        """Free-flow driving durations from each origin to each destination (SPEC §9, M3.5): a
        rectangular request, billed at `len(origins) * len(destinations)` elements rather than
        the square of their union -- for one day's drop points to its pickup points, origins and
        destinations are usually different, often much smaller, sets."""
        return self._matrix_rect(origins, destinations)

    def _matrix_rect(
        self, origins: list[tuple[float, float]], destinations: list[tuple[float, float]],
    ) -> MatrixResult:
        n_o, n_d = len(origins), len(destinations)
        if n_o == 0 or n_d == 0 or n_d > MAX_ELEMENTS_PER_REQUEST:
            raise GeoError("BAD_RESPONSE")
        rows = max(1, MAX_ELEMENTS_PER_REQUEST // n_d)
        chunks = [(start, min(start + rows, n_o)) for start in range(0, n_o, rows)]
        headers = {"X-Goog-FieldMask": MATRIX_FIELD_MASK}
        origin_waypoints = [_waypoint(lat, lng) for lat, lng in origins]
        dest_waypoints = [_waypoint(lat, lng) for lat, lng in destinations]

        def payload(start: int, end: int) -> dict:
            return {"origins": origin_waypoints[start:end], "destinations": dest_waypoints,
                    "travelMode": "DRIVE", "routingPreference": "TRAFFIC_UNAWARE"}

        needed = sum((end - start) * n_d for start, end in chunks
                     if not self._is_cached("matrix", "POST", ROUTES_URL, payload(start, end),
                                            headers))
        if needed > self.quota.remaining("matrix"):
            raise GeoError("QUOTA_LOCAL")

        durations: list[list[float | None]] = [[None] * n_d for _ in range(n_o)]
        distances: list[list[float | None]] = [[None] * n_d for _ in range(n_o)]
        seen: set[tuple[int, int]] = set()
        total_elapsed = 0.0
        for start, end in chunks:
            body, elapsed = self._call("matrix", "POST", ROUTES_URL, payload(start, end),
                                       headers=headers, cost=(end - start) * n_d, expect=list)
            total_elapsed += elapsed
            try:
                for element in body:
                    origin = start + element["originIndex"]
                    destination = element["destinationIndex"]
                    if not (start <= origin < end and 0 <= destination < n_d):
                        raise ValueError
                    seen.add((origin, destination))
                    if element.get("condition") != "ROUTE_EXISTS" or element.get("status"):
                        continue
                    match = _DURATION.match(element["duration"])
                    if match is None:
                        raise ValueError
                    durations[origin][destination] = float(match.group(1))
                    meters = element.get("distanceMeters")
                    distances[origin][destination] = None if meters is None else float(meters)
            except (KeyError, TypeError, ValueError, AttributeError):
                raise GeoError("BAD_RESPONSE") from None
        if len(seen) != n_o * n_d:
            raise GeoError("BAD_RESPONSE")
        return MatrixResult(durations_s=durations, distances_m=distances,
                            snapped_m=[None] * n_o, elapsed_s=total_elapsed)

    # --- Parsing ------------------------------------------------------------------------

    @staticmethod
    def _parse_geocode_result(item: dict) -> GeoResult:
        location = item["location"]
        components = item.get("addressComponents") or []

        def component(kind: str) -> str | None:
            for entry in components:
                if kind in (entry.get("types") or []):
                    return entry.get("longText")
            return None

        types = tuple(item.get("types") or ())
        if _ADDRESS_TYPES & set(types):
            layer = "address"
        elif "route" in types:
            layer = "street"
        elif _VENUE_TYPES & set(types):
            layer = "venue"
        elif "locality" in types:
            layer = "locality"
        else:
            layer = "other"
        partial = item.get("partialMatch")
        return GeoResult(
            lat=float(location["latitude"]), lng=float(location["longitude"]),
            layer=layer, label=item.get("formattedAddress") or "",
            street=component("route"), housenumber=component("street_number"),
            locality=component("locality"),
            granularity=item.get("granularity"),
            partial_match=partial if isinstance(partial, bool) else None,
            types=types, place_id=item.get("placeId"),
        )

    @staticmethod
    def _parse_place(item: dict) -> GeoResult:
        location = item["location"]
        display = item.get("displayName") or {}
        return GeoResult(
            lat=float(location["latitude"]), lng=float(location["longitude"]),
            layer="venue", label=item.get("formattedAddress") or "",
            name=display.get("text"), types=tuple(item.get("types") or ()),
            place_id=item.get("id"),
        )
