"""Geocoding and travel-time clients: shared base and the OpenRouteService client (SPEC §9).

Privacy and safety rules enforced here, for every provider:
- The API key travels only in a header, never in a URL, and is never printed, logged, cached
  or included in an error.
- Errors carry a category only (`GeoError.category`, plus a numeric or constant status the
  provider sent), never the URL, headers, query text or the underlying exception, so an
  address cannot leak through an error message.
- Nothing is written to disk unless `cache_dir` is given. The spike passes a git-ignored
  directory; production must not persist home addresses (CLAUDE.md).
- Daily quotas are enforced locally before any request; a 429 is never retried.
"""

import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

import httpx

BASE_URL = "https://api.openrouteservice.org"
COUNTRY = "IL"
# ORS answered 403 "Quota exceeded" on the 101st geocoding request of the day (2026-09-21), so
# the cap follows what it enforced rather than the 1,000/day the Standard plan is said to
# allow. The matrix cap is unverified (its rate-limit header said 50).
GEOCODE_DAILY_CAP = 100
MATRIX_DAILY_CAP = 50
_RATE_HEADERS = {"limit": "x-ratelimit-limit", "remaining": "x-ratelimit-remaining",
                 "reset": "x-ratelimit-reset"}
_STATUS_CONSTANT = re.compile(r"^[A-Z][A-Z_]{2,39}$")

# httpx logs full request URLs at INFO; keep them out of any log output
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


class GeoError(Exception):
    """A failed lookup. `category`, plus the provider's numeric `api_code` or constant
    `api_status` (such as PERMISSION_DENIED) when it sent one, is the only detail; see the
    module docstring."""

    def __init__(self, category: str, api_code: int | None = None,
                 api_status: str | None = None):
        super().__init__(category)
        self.category = category
        self.api_code = api_code
        self.api_status = api_status


@dataclass(frozen=True)
class GeoResult:
    lat: float
    lng: float
    confidence: float | None = None
    match_type: str | None = None
    layer: str | None = None
    label: str = ""
    street: str | None = None
    housenumber: str | None = None
    locality: str | None = None
    name: str | None = None
    # Provider-specific exactness details (Google): precision, partial-match flag, result
    # types and the place ID (the only Google content that may be stored indefinitely).
    granularity: str | None = None
    partial_match: bool | None = None
    types: tuple[str, ...] = ()
    place_id: str | None = None


@dataclass(frozen=True)
class MatrixResult:
    durations_s: list[list[float | None]]
    distances_m: list[list[float | None]] | None
    snapped_m: list[float | None]
    elapsed_s: float

    @property
    def unroutable(self) -> list[tuple[int, int]]:
        """(source, destination) pairs the router returned no duration for."""
        return [(i, j) for i, row in enumerate(self.durations_s)
                for j, value in enumerate(row) if value is None]


class _Quota:
    """Per-day counters, persisted when a directory is given (UTC day)."""

    def __init__(self, directory: Path | None, caps: dict[str, int]):
        self._file = directory / "quota.json" if directory else None
        self._caps = caps
        self._memory: dict = {}

    def _load(self) -> dict:
        state = self._memory
        if self._file and self._file.exists():
            try:
                state = json.loads(self._file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
        today = datetime.now(UTC).date().isoformat()
        return state if state.get("date") == today else {"date": today}

    def use(self, kind: str, amount: int = 1) -> None:
        state = self._load()
        if state.get(kind, 0) + amount > self._caps[kind]:
            raise GeoError("QUOTA_LOCAL")
        state[kind] = state.get(kind, 0) + amount  # counted before the call: failures still cost
        self._memory = state
        if self._file:
            self._file.write_text(json.dumps(state), encoding="utf-8")

    def used(self, kind: str) -> int:
        return self._load().get(kind, 0)

    def remaining(self, kind: str) -> int:
        return self._caps[kind] - self.used(kind)


@runtime_checkable
class GeoProvider(Protocol):
    """What the rest of the app needs from a geocoding/routing provider (SPEC §9)."""

    def geocode(self, text: str) -> list[GeoResult]: ...

    def matrix(self, points: list[tuple[float, float]]) -> MatrixResult: ...


class HttpProvider:
    """Shared plumbing: key in a header, disk cache, local daily caps, throttling, and
    errors reduced to categories."""

    def __init__(self, api_key: str, *, base_url: str, auth_header: str, caps: dict[str, int],
                 cache_dir: str | Path | None = None, client: httpx.Client | None = None,
                 min_interval: float = 0.0, cache_only: Iterable[str] = ()):
        if not api_key:
            raise GeoError("NO_KEY")
        self._key = api_key
        self._base_url = base_url.rstrip("/")
        self._auth_header = auth_header
        self._client = client or httpx.Client(timeout=60)
        self._min_interval = min_interval
        self._last_call = 0.0
        self._cache_dir = Path(cache_dir) if cache_dir else None
        if self._cache_dir:
            (self._cache_dir / "responses").mkdir(parents=True, exist_ok=True)
        self.quota = _Quota(self._cache_dir, caps)
        self.last_rate_limit: dict[str, int] = {}
        self.cache_only = set(cache_only)  # kinds that never use the network

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    def _cache_path(self, kind: str, method: str, path: str, data: dict,
                    headers: dict | None) -> Path | None:
        if not self._cache_dir:
            return None
        digest = hashlib.sha256(json.dumps([kind, method, path, data, headers or {}],
                                           sort_keys=True, ensure_ascii=False).encode()
                                ).hexdigest()
        return self._cache_dir / "responses" / f"{digest}.json"

    def _is_cached(self, kind: str, method: str, path: str, data: dict,
                   headers: dict | None = None) -> bool:
        cached = self._cache_path(kind, method, path, data, headers)
        return bool(cached and cached.exists())

    def _call(self, kind: str, method: str, path: str, data: dict, *,
              headers: dict | None = None, cost: int = 1,
              expect: type = dict) -> tuple[dict | list, float]:
        cached = self._cache_path(kind, method, path, data, headers)
        if cached and cached.exists():
            record = json.loads(cached.read_text(encoding="utf-8"))
            return record["body"], record["elapsed_s"]

        if kind in self.cache_only:
            raise GeoError("NOT_CACHED")
        self.quota.use(kind, cost)
        wait = self._min_interval - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)

        request = {"params": data} if method == "GET" else {"json": data}
        started = time.monotonic()
        try:
            response = self._client.request(
                method, self._base_url + path,
                headers={self._auth_header: self._key, **(headers or {})}, **request)
        except httpx.HTTPError:
            response = None
        self._last_call = time.monotonic()
        elapsed = self._last_call - started
        if response is None:  # raised outside the except block so no context is attached
            raise GeoError("NETWORK")

        self._remember_rate_limit(response)
        try:
            body = response.json()
        except ValueError:
            body = None
        self._raise_for_status(response.status_code, body)
        if not isinstance(body, expect):
            raise GeoError("BAD_RESPONSE")

        if cached:
            cached.write_text(json.dumps({"body": body, "elapsed_s": elapsed},
                                         ensure_ascii=False), encoding="utf-8")
        return body, elapsed

    def _remember_rate_limit(self, response: httpx.Response) -> None:
        found = {}
        for name, header in _RATE_HEADERS.items():
            try:
                found[name] = int(float(response.headers[header]))
            except (KeyError, ValueError):
                continue
        if found:
            self.last_rate_limit = found

    @staticmethod
    def _raise_for_status(status: int, body: object) -> None:
        if 200 <= status < 300:
            return
        first = body[0] if isinstance(body, list) and body else body
        error = first.get("error") if isinstance(first, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        code = code if isinstance(code, int) and not isinstance(code, bool) else None
        api_status = error.get("status") if isinstance(error, dict) else None
        # Only a constant like PERMISSION_DENIED is kept; free text could echo a query
        api_status = api_status if (isinstance(api_status, str)
                                    and _STATUS_CONSTANT.match(api_status)) else None
        if status in (401, 403):
            raise GeoError("AUTH", code, api_status)
        if status == 429:
            raise GeoError("RATE_LIMIT", code, api_status)
        if 400 <= status < 500:
            raise GeoError("HTTP_4XX", code, api_status)
        raise GeoError("HTTP_5XX" if status >= 500 else "HTTP_OTHER", code, api_status)


class OrsProvider(HttpProvider):
    def __init__(self, api_key: str, *, base_url: str = BASE_URL,
                 cache_dir: str | Path | None = None, client: httpx.Client | None = None,
                 min_interval: float = 0.7, geocode_cap: int = GEOCODE_DAILY_CAP,
                 matrix_cap: int = MATRIX_DAILY_CAP, cache_only: Iterable[str] = ()):
        super().__init__(api_key, base_url=base_url, auth_header="Authorization",
                         caps={"geocode": geocode_cap, "matrix": matrix_cap},
                         cache_dir=cache_dir, client=client, min_interval=min_interval,
                         cache_only=cache_only)

    @classmethod
    def from_env(cls, **kwargs) -> "OrsProvider":
        return cls(os.environ.get("ORS_API_KEY", ""), **kwargs)

    # --- Public API ---------------------------------------------------------------------

    def geocode(self, text: str, *,
                rect: tuple[float, float, float, float] | None = None) -> list[GeoResult]:
        """Free-text search. `rect` = (min_lon, min_lat, max_lon, max_lat) limits results to
        a service area on top of the country restriction."""
        params = {"text": text, "boundary.country": COUNTRY, "size": 3}
        if rect:
            params.update(zip(("boundary.rect.min_lon", "boundary.rect.min_lat",
                               "boundary.rect.max_lon", "boundary.rect.max_lat"), rect,
                              strict=True))
        return self._parse_features(self._call("geocode", "GET", "/geocode/search", params))

    def geocode_structured(self, address: str, locality: str) -> list[GeoResult]:
        params = {"address": address, "locality": locality, "country": COUNTRY,
                  "boundary.country": COUNTRY, "size": 3}
        body, _ = self._call("geocode", "GET", "/geocode/search/structured", params)
        return self._parse_features((body, 0.0))

    def matrix(self, points: list[tuple[float, float]]) -> MatrixResult:
        """Driving durations between (lat, lng) points; row = source, column = destination."""
        payload = {"locations": [[lng, lat] for lat, lng in points],
                   "metrics": ["duration", "distance"], "units": "m"}
        body, elapsed = self._call("matrix", "POST", "/v2/matrix/driving-car", payload)
        return self._parse_matrix(body, len(points), elapsed)

    # --- Parsing ------------------------------------------------------------------------

    @staticmethod
    def _parse_features(call_result: tuple[dict, float]) -> list[GeoResult]:
        body, _ = call_result
        features = body.get("features")
        if not isinstance(features, list):
            raise GeoError("BAD_RESPONSE")
        results = []
        for feature in features:
            try:
                lng, lat = feature["geometry"]["coordinates"][:2]
                props = feature.get("properties") or {}
                results.append(GeoResult(
                    lat=float(lat), lng=float(lng),
                    confidence=_number(props.get("confidence")),
                    match_type=props.get("match_type"),
                    layer=props.get("layer"),
                    label=props.get("label") or "",
                    street=props.get("street"),
                    housenumber=_text(props.get("housenumber")),
                    locality=props.get("locality"),
                    name=props.get("name"),
                ))
            except (KeyError, TypeError, ValueError, AttributeError):
                raise GeoError("BAD_RESPONSE") from None
        return results

    @staticmethod
    def _parse_matrix(body: dict, size: int, elapsed: float) -> MatrixResult:
        durations = body.get("durations")
        distances = body.get("distances")
        sources = body.get("sources")
        square = (isinstance(durations, list) and len(durations) == size
                  and all(isinstance(row, list) and len(row) == size for row in durations))
        if not square or not isinstance(sources, list) or len(sources) != size:
            raise GeoError("BAD_RESPONSE")
        return MatrixResult(
            durations_s=durations,
            distances_m=distances if isinstance(distances, list) else None,
            snapped_m=[_number(s.get("snapped_distance")) if isinstance(s, dict) else None
                       for s in sources],
            elapsed_s=elapsed,
        )


def _number(value) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _text(value) -> str | None:
    return None if value is None else str(value)
