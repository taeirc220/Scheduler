"""Provider selection: Google is the default; ORS stays available but only when asked for."""

import pytest

from scheduler.geo import GeoError, GeoProvider, OrsProvider
from scheduler.google import GoogleProvider
from scheduler.providers import DEFAULT_PROVIDER, make_provider


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "google-key")
    monkeypatch.setenv("ORS_API_KEY", "ors-key")
    monkeypatch.delenv("GEO_PROVIDER", raising=False)


def test_the_default_provider_is_google():
    assert DEFAULT_PROVIDER == "google"
    assert isinstance(make_provider(), GoogleProvider)


def test_ors_is_used_only_when_named_explicitly():
    assert isinstance(make_provider("ors"), OrsProvider)


def test_the_environment_can_switch_to_ors_and_an_explicit_name_wins(monkeypatch):
    monkeypatch.setenv("GEO_PROVIDER", "ors")
    assert isinstance(make_provider(), OrsProvider)
    assert isinstance(make_provider("google"), GoogleProvider)


def test_names_are_not_case_sensitive():
    assert isinstance(make_provider("Google"), GoogleProvider)


def test_an_unknown_provider_is_a_categorised_error():
    with pytest.raises(GeoError) as caught:
        make_provider("mapquest")
    assert caught.value.category == "UNKNOWN_PROVIDER"


def test_a_missing_key_is_reported_as_a_category_only(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY")
    with pytest.raises(GeoError) as caught:
        make_provider()
    assert caught.value.category == "NO_KEY"


def test_both_providers_satisfy_the_same_interface():
    for name in ("google", "ors"):
        provider = make_provider(name)
        assert isinstance(provider, GeoProvider)
        assert callable(provider.geocode) and callable(provider.matrix)


def test_options_are_passed_through_to_the_provider(tmp_path):
    provider = make_provider("google", cache_dir=tmp_path, geocode_cap=7)
    assert provider.quota.remaining("geocode") == 7
