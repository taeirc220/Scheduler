"""Judging geocoding results against the M1 spike's acceptance rules (SPEC §9).

Outcomes:
- OK: address-level, confident, street and city verified, inside the service area.
- FLAGGED: consistent with the request but weaker than OK (or not verifiable); the
  instructor must check it. Never counted as silently correct.
- WRONG: outside the area, wrong city or wrong street.
- NO_RESULT: the geocoder returned nothing.

A result is judged only on its top candidate. Thresholds are fixed here on purpose, before
seeing real output, so they cannot be tuned to pass.
"""

import re
from dataclasses import dataclass, field

from scheduler.geo import GeoResult

MIN_CONFIDENCE = 0.8
# Google's precision names that mean "house-number level" (SPEC §9). A result is exact only if
# it is one of these, not a partial match, and address-level with the requested house number.
EXACT_GRANULARITIES = {"ROOFTOP", "RANGE_INTERPOLATED"}
SCHOOL_TYPES = {"school", "primary_school", "secondary_school", "university",
                "educational_institution"}
MALL_TYPES = {"shopping_mall"}
# Coarse rectangle around Ramat Gan and Givatayim (with margin). City-name checks do the
# fine work: Tel Aviv lies partly inside this box.
AREA_LAT = (32.03, 32.12)
AREA_LNG = (34.77, 34.86)
CITIES = ("רמת גן", "גבעתיים")
# ORS names cities in Latin script; letters-only spellings accepted for each requested city
_LATIN_CITY = {"רמת גן": {"ramatgan"}, "גבעתיים": {"givatayim", "givataim"}}
_GENERIC_SCHOOL_WORDS = {"תיכון", "תיכונית", "ישיבה", "אולפנת", "אולפנה", "בית", "ספר"}
_MIN_TOKEN = 3

_QUOTES = dict.fromkeys(map(ord, "\"'`׳״“”‘’"))
_HEBREW = re.compile(r"[֐-׿]")
_MATRES = re.compile("[יו]")  # letters that vary between full and defective Hebrew spelling
_MIN_SKELETON = 3
_TRAILING_NUMBER = re.compile(r"\s*(\d+)\S*$")


@dataclass
class Verdict:
    outcome: str
    reasons: list[str] = field(default_factory=list)
    street_and_city_correct: bool | None = None  # None = could not be verified


def normalize(text: str) -> str:
    text = text.translate(_QUOTES).lower()
    text = re.sub(r"[\-־.,;:()\[\]/]", " ", text)
    return " ".join(text.split())


def split_address(text: str) -> tuple[str, str | None]:
    """'רחוב מספר, עיר' -> ('רחוב מספר', 'עיר'); the city is None without a comma. Splits on
    the *first* comma, not the last: a trailing ', ישראל' or similar (common when an address is
    copy-pasted from Maps/Waze) used to become the whole "city" via `rpartition`, so a correct
    address's real city (the segment right after the street) was discarded and the actual
    comparison failed against "ישראל" -- a correct, well-formed address was then rejected as
    WRONG_CITY. Keeping everything after the first comma means that trailing text just rides
    along in the city string instead of replacing it; `_match`'s substring check still finds the
    real city inside it."""
    street, _, rest = text.partition(",")
    if not rest:
        return text.strip(), None
    return street.strip(), rest.strip() or None


def google_maps_link(lat: float, lng: float) -> str:
    return f"https://www.google.com/maps/search/?api=1&query={lat},{lng}"


def is_pickable_result(result: GeoResult) -> bool:
    """SPEC §8/§9: only a street-address/premise-level result pins a home down to an actual
    building. Anything coarser -- a bare city/locality, a street with no house number, a venue
    -- would silently place the student at a city- or street-centroid and corrupt every drive
    time built from it, so it must never be offered as something the instructor can just click
    to accept as-is."""
    return result.layer == "address"


_PRECISION_LABELS = {
    "address": "כתובת מדויקת",
    "street": "רחוב בלבד (בלי מספר בית)",
    "venue": "מקום (לא כתובת)",
    "locality": "רמת עיר בלבד",
    "other": "לא ידוע",
}


def precision_label(result: GeoResult) -> str:
    """Plain-Hebrew precision for the repair UI (SPEC §8), so the instructor can tell a precise
    hit from a coarse one before picking -- not just an opaque internal `layer` string."""
    return _PRECISION_LABELS.get(result.layer or "other", _PRECISION_LABELS["other"])


def in_area(result: GeoResult) -> bool:
    return AREA_LAT[0] <= result.lat <= AREA_LAT[1] and AREA_LNG[0] <= result.lng <= AREA_LNG[1]


def _match(requested: str, value: str | None, label: str) -> bool | None:
    """Does the result's field (or, failing that, its label) contain the requested text?

    None means the result is not in Hebrew, so it cannot be compared with a Hebrew request.
    """
    wanted = normalize(requested)
    source = value if value else label
    if not source or not _HEBREW.search(source):
        return None
    found = normalize(source)
    if not (wanted and found):
        return False
    if wanted in found or found in wanted:
        return True
    # Full vs defective spelling (ויצמן / וייצמן): compare without י and ו, but only when
    # enough letters remain that two different names cannot match by accident
    plain_wanted, plain_found = _skeleton(wanted), _skeleton(found)
    return (len(plain_wanted) >= _MIN_SKELETON and len(plain_found) >= _MIN_SKELETON
            and (plain_wanted in plain_found or plain_found in plain_wanted))


def _skeleton(text: str) -> str:
    return _MATRES.sub("", text)


def _city_match(city: str, locality: str | None, label: str) -> bool | None:
    """Like _match, but a Latin locality is compared with the city's known Latin spellings."""
    matched = _match(city, locality, label)
    if matched is not None or not locality:
        return matched
    expected = _LATIN_CITY.get(normalize(city))
    letters = re.sub(r"[^a-z]", "", locality.lower())
    if expected is None or not letters:
        return None
    return letters in expected


def _has_precision(result: GeoResult) -> bool:
    """Google-style result: exactness comes from granularity and the partial-match flag."""
    return result.granularity is not None or result.partial_match is not None


def _precision_reasons(result: GeoResult) -> list[str]:
    reasons = []
    if result.partial_match:
        reasons.append("PARTIAL_MATCH")
    if result.granularity not in EXACT_GRANULARITIES:
        reasons.append(f"GRANULARITY_{result.granularity}")
    return reasons


def _verdict(reasons: list[str], comparable: bool, note_incomparable: bool = True) -> Verdict:
    if not comparable and note_incomparable:
        reasons.append("NOT_COMPARABLE")
    return Verdict("FLAGGED" if reasons else "OK", reasons,
                   True if comparable else None)


def classify_home(address: str, results: list[GeoResult]) -> Verdict:
    if not results:
        return Verdict("NO_RESULT", [], False)
    top = results[0]
    if not in_area(top):
        return Verdict("WRONG", ["OUTSIDE_AREA"], False)

    street_part, city = split_address(address)
    number = _TRAILING_NUMBER.search(street_part)
    street = _TRAILING_NUMBER.sub("", street_part)

    # A city-level result carries no street, so there is nothing to compare: it is flagged
    # as city level, not called a wrong street
    city_level = top.layer in ("locality", "other")
    street_match = None if city_level else _match(street, top.street, top.label)
    city_match = _city_match(city, top.locality, top.label) if city else None
    wrong = [reason for reason, matched in (("WRONG_CITY", city_match),
                                            ("WRONG_STREET", street_match)) if matched is False]
    if wrong:
        return Verdict("WRONG", wrong, False)

    reasons = []
    if _has_precision(top):
        reasons += _precision_reasons(top)
        if top.layer != "address":
            reasons.append(f"LAYER_{top.layer}")
        if number and top.housenumber is None:
            reasons.append("NO_HOUSENUMBER")
    else:
        if top.layer != "address":
            reasons.append(f"LAYER_{top.layer}")
        if top.match_type != "exact":
            reasons.append(f"MATCH_{top.match_type or 'unknown'}")
        if top.confidence is None or top.confidence < MIN_CONFIDENCE:
            reasons.append("LOW_CONFIDENCE")
    if number and top.housenumber and number.group(1) != top.housenumber:
        reasons.append("HOUSENUMBER_MISMATCH")
    return _verdict(reasons, comparable=street_match is True and city_match is True,
                    note_incomparable=not city_level)


def classify_school(text: str, results: list[GeoResult], *,
                    types: set[str] | None = None) -> Verdict:
    """`types`, when given, are the place types that count (SCHOOL_TYPES, MALL_TYPES)."""
    if not results:
        return Verdict("NO_RESULT")
    top = results[0]
    if not in_area(top):
        return Verdict("WRONG", ["OUTSIDE_AREA"])

    normalized = normalize(text)
    city = next((c for c in CITIES if normalize(c) in normalized), None)
    if city and _city_match(city, top.locality, top.label) is False:
        return Verdict("WRONG", ["WRONG_CITY"])

    name = normalized.replace(normalize(city), " ") if city else normalized
    tokens = [t for t in name.split() if t not in _GENERIC_SCHOOL_WORDS and len(t) >= _MIN_TOKEN]
    reasons = []
    if top.granularity is not None or top.partial_match:
        reasons += _precision_reasons(top)
    if types is not None and not (types & set(top.types)):
        reasons.append("TYPE_MISMATCH")
    if top.layer != "venue":
        reasons.append(f"LAYER_{top.layer}")
    if not tokens:
        reasons.append("NO_DISTINCTIVE_NAME")
    elif not any(_skeleton(t) in _skeleton(normalize(f"{top.name or ''} {top.label}"))
                 for t in tokens):
        reasons.append("NAME_NOT_FOUND")
    return Verdict("FLAGGED" if reasons else "OK", reasons)
