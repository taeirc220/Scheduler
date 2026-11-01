"""Tests for routing.py (SPEC §9, M3.5): the real-geocoding glue behind LocationFor/TravelMinutes.
No network -- a hand-written fake GeoProvider stands in for Google/ORS."""

from scheduler.geo import GeoError, GeoResult
from scheduler.models import Location, Place, Student
from scheduler.routing import resolve_home_location

ADDRESS = "ביאליק 42, רמת גן"


def _student(home_address=ADDRESS):
    return Student(id="S1", name="Student", row=2, windows=(), home_address=home_address)


class FakeProvider:
    """geocode()/matrix() stand-ins: a canned result list or an exception to raise."""

    def __init__(self, geocode_results=None, geocode_error=None):
        self._geocode_results = geocode_results if geocode_results is not None else []
        self._geocode_error = geocode_error

    def geocode(self, text):
        if self._geocode_error is not None:
            raise self._geocode_error
        return self._geocode_results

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
