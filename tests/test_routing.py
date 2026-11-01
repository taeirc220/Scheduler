"""Tests for routing.py (SPEC §9, M3.5): the real-geocoding glue behind LocationFor/TravelMinutes.
No network -- a hand-written fake GeoProvider stands in for Google/ORS."""

from scheduler.geo import GeoError, GeoResult
from scheduler.geo_quality import normalize
from scheduler.models import Location, Place, Student
from scheduler.places import PlaceEntry
from scheduler.routing import (
    MALL_DISPLAY_NAME,
    build_location_for,
    resolve_home_location,
    resolve_mall_location,
    resolve_school_location,
)

ADDRESS = "ביאליק 42, רמת גן"
SCHOOL_TEXT = "תיכון בליך"
SCHOOL_ENTRY = PlaceEntry(
    name_as_typed=SCHOOL_TEXT, normalized_name=normalize(SCHOOL_TEXT),
    address="בליך 9, רמת גן", place_id="ChIJ_school_fake_id",
)
MALL_ENTRY = PlaceEntry(
    name_as_typed=MALL_DISPLAY_NAME, normalized_name=normalize(MALL_DISPLAY_NAME),
    address="דרך בר יהודה, רמת גן", place_id="ChIJ_mall_fake_id",
)


def _student(home_address=ADDRESS, school_text=None):
    return Student(
        id="S1", name="Student", row=2, windows=(),
        home_address=home_address, school_text=school_text,
    )


class FakeProvider:
    """geocode()/matrix()/place_details() stand-ins: a canned result or an exception to raise."""

    def __init__(self, geocode_results=None, geocode_error=None,
                 place_details_result=None, place_details_error=None):
        self._geocode_results = geocode_results if geocode_results is not None else []
        self._geocode_error = geocode_error
        self._place_details_result = place_details_result
        self._place_details_error = place_details_error

    def geocode(self, text):
        if self._geocode_error is not None:
            raise self._geocode_error
        return self._geocode_results

    def place_details(self, place_id):
        if self._place_details_error is not None:
            raise self._place_details_error
        return self._place_details_result

    def matrix(self, points):
        raise NotImplementedError


class RecordingProvider:
    """geocode()/place_details() keyed by input, recording call counts so dedup is verifiable.
    Raises KeyError for any call the test didn't expect."""

    def __init__(self, geocode_by_address=None, place_details_by_id=None):
        self.geocode_by_address = geocode_by_address or {}
        self.place_details_by_id = place_details_by_id or {}
        self.geocode_calls: list[str] = []
        self.place_details_calls: list[str] = []

    def geocode(self, text):
        self.geocode_calls.append(text)
        return self.geocode_by_address[text]

    def place_details(self, place_id):
        self.place_details_calls.append(place_id)
        return self.place_details_by_id[place_id]

    def matrix(self, points):
        raise NotImplementedError


def _exact_result(**overrides):
    result = dict(
        lat=32.0832283, lng=34.8146358, layer="address", granularity="ROOFTOP",
        partial_match=False, street="ביאליק", housenumber="42", locality="רמת גן",
    )
    result.update(overrides)
    return GeoResult(**result)


def test_exact_result_is_a_verified_home_location():
    location = resolve_home_location(FakeProvider([_exact_result()]), _student())
    assert location == Location(Place.HOME, key="home:S1", verified=True)


def test_flagged_result_is_an_unverified_location_not_none():
    flagged = _exact_result(granularity="GEOMETRIC_CENTER")  # not an exact granularity
    location = resolve_home_location(FakeProvider([flagged]), _student())
    assert location is not None
    assert location.verified is False


def test_wrong_result_is_an_unverified_location_not_none():
    wrong_city = _exact_result(locality="תל אביב")
    location = resolve_home_location(FakeProvider([wrong_city]), _student())
    assert location is not None
    assert location.verified is False


def test_no_result_is_none_not_an_unverified_location():
    assert resolve_home_location(FakeProvider([]), _student()) is None


def test_missing_address_is_none_without_calling_the_provider():
    class ExplodingProvider(FakeProvider):
        def geocode(self, text):
            raise AssertionError("should not be called for a missing address")

    assert resolve_home_location(ExplodingProvider(), _student(home_address=None)) is None
    assert resolve_home_location(ExplodingProvider(), _student(home_address="")) is None


def test_provider_failure_is_none_not_a_raise():
    provider = FakeProvider(geocode_error=GeoError("NETWORK"))
    assert resolve_home_location(provider, _student()) is None


def test_location_key_never_contains_the_address():
    location = resolve_home_location(FakeProvider([_exact_result()]), _student())
    assert ADDRESS not in location.key
    assert "ביאליק" not in location.key


# --- School / mall (Places list) -----------------------------------------------------------


def test_school_in_the_places_list_is_verified_without_judging_it_again():
    provider = FakeProvider(place_details_result=GeoResult(lat=32.0558, lng=34.8175))
    places = {SCHOOL_ENTRY.normalized_name: SCHOOL_ENTRY}
    location = resolve_school_location(provider, places, _student(school_text=SCHOOL_TEXT))
    assert location == Location(Place.SCHOOL, key=f"place:{SCHOOL_ENTRY.place_id}", verified=True)


def test_school_not_yet_in_the_places_list_is_none():
    provider = FakeProvider(place_details_result=GeoResult(lat=0, lng=0))
    location = resolve_school_location(provider, {}, _student(school_text="בית ספר אחר"))
    assert location is None


def test_missing_school_text_is_none_without_calling_the_provider():
    class ExplodingProvider(FakeProvider):
        def place_details(self, place_id):
            raise AssertionError("should not be called without a school text")

    places = {SCHOOL_ENTRY.normalized_name: SCHOOL_ENTRY}
    assert resolve_school_location(ExplodingProvider(), places, _student(school_text=None)) is None


def test_place_details_failure_for_a_school_is_none_not_a_raise():
    provider = FakeProvider(place_details_error=GeoError("NETWORK"))
    places = {SCHOOL_ENTRY.normalized_name: SCHOOL_ENTRY}
    location = resolve_school_location(provider, places, _student(school_text=SCHOOL_TEXT))
    assert location is None


def test_mall_is_resolved_from_a_fixed_name_not_per_student_text():
    provider = FakeProvider(place_details_result=GeoResult(lat=32.1004, lng=34.8266))
    places = {MALL_ENTRY.normalized_name: MALL_ENTRY}
    location = resolve_mall_location(provider, places)
    assert location == Location(Place.MALL, key=f"place:{MALL_ENTRY.place_id}", verified=True)


def test_school_text_matches_the_places_list_after_normalizing():
    provider = FakeProvider(place_details_result=GeoResult(lat=32.0558, lng=34.8175))
    places = {SCHOOL_ENTRY.normalized_name: SCHOOL_ENTRY}
    # Different spacing/punctuation of the same name still matches via geo_quality.normalize.
    location = resolve_school_location(
        provider, places, _student(school_text=f"  {SCHOOL_TEXT}, "),
    )
    assert location is not None


# --- build_location_for (WeekRouting) ------------------------------------------------------


def test_home_is_resolved_once_per_student_even_if_asked_for_twice():
    provider = RecordingProvider(geocode_by_address={ADDRESS: [_exact_result()]})
    week = build_location_for(provider, [_student()], {})

    first = week.location_for(_student(), Place.HOME)
    second = week.location_for(_student(), Place.HOME)

    assert first == second == Location(Place.HOME, key="home:S1", verified=True)
    assert provider.geocode_calls == [ADDRESS]  # only one call despite two lookups


def test_mall_shared_by_two_students_is_resolved_once():
    provider = RecordingProvider(
        place_details_by_id={MALL_ENTRY.place_id: GeoResult(lat=32.1004, lng=34.8266)},
    )
    places = {MALL_ENTRY.normalized_name: MALL_ENTRY}
    week = build_location_for(provider, [], places)
    student1 = Student(id="S1", name="A", row=2, windows=())
    student2 = Student(id="S2", name="B", row=3, windows=())

    week.location_for(student1, Place.MALL)
    week.location_for(student2, Place.MALL)

    assert provider.place_details_calls == [MALL_ENTRY.place_id]


def test_school_shared_by_two_students_with_the_same_text_is_resolved_once():
    provider = RecordingProvider(
        place_details_by_id={SCHOOL_ENTRY.place_id: GeoResult(lat=32.0558, lng=34.8175)},
    )
    places = {SCHOOL_ENTRY.normalized_name: SCHOOL_ENTRY}
    week = build_location_for(provider, [], places)
    student1 = Student(id="S1", name="A", row=2, windows=(), school_text=SCHOOL_TEXT)
    student2 = Student(id="S2", name="B", row=3, windows=(), school_text=SCHOOL_TEXT)

    week.location_for(student1, Place.SCHOOL)
    week.location_for(student2, Place.SCHOOL)

    assert provider.place_details_calls == [SCHOOL_ENTRY.place_id]


def test_coordinates_are_populated_for_build_travel_minutes():
    provider = RecordingProvider(geocode_by_address={ADDRESS: [_exact_result()]})
    week = build_location_for(provider, [_student()], {})

    location = week.location_for(_student(), Place.HOME)

    assert week.coordinates[location.key] == (_exact_result().lat, _exact_result().lng)


def test_a_place_never_asked_for_is_never_looked_up():
    class ExplodingProvider(RecordingProvider):
        def geocode(self, text):
            raise AssertionError("home was never referenced, should not be geocoded")

        def place_details(self, place_id):
            raise AssertionError("mall was never referenced, should not be looked up")

    week = build_location_for(ExplodingProvider(), [_student()], {})
    # No call to week.location_for at all -- build_location_for itself must stay lazy.
    assert week.coordinates == {}


def test_missing_school_text_never_counts_as_a_geocode_call():
    provider = RecordingProvider()
    week = build_location_for(provider, [_student(school_text=None)], {})

    assert week.location_for(_student(school_text=None), Place.SCHOOL) is None
    assert provider.place_details_calls == []
