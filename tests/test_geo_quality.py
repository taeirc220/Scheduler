"""Classification of geocoding results against the spike's acceptance rules."""

import pytest

from scheduler.geo import GeoResult
from scheduler.geo_quality import (
    classify_home,
    classify_school,
    google_maps_link,
    normalize,
    split_address,
)

# Inside Ramat Gan
LAT, LNG = 32.0700, 34.8100


def result(**overrides):
    fields = {"lat": LAT, "lng": LNG, "confidence": 0.95, "match_type": "exact",
              "layer": "address", "label": "ביאליק 42, רמת גן", "street": "ביאליק",
              "housenumber": "42", "locality": "רמת גן", "name": "ביאליק 42"}
    fields.update(overrides)
    return GeoResult(**fields)


# --- Text helpers -----------------------------------------------------------------------


def test_split_address_into_street_and_city():
    assert split_address("ביאליק 42, רמת גן") == ("ביאליק 42", "רמת גן")
    assert split_address("  הרא\"ה 78 ,  רמת גן ") == ("הרא\"ה 78", "רמת גן")
    assert split_address("ללא עיר 5") == ("ללא עיר 5", None)


def test_normalize_unifies_quote_marks_case_and_spacing():
    assert normalize('הרא"ה') == normalize("הרא״ה") == normalize("הרא'ה".replace("'", '"'))
    assert normalize("  Ramat   GAN ") == "ramat gan"
    assert normalize("בן-גוריון") == normalize("בן גוריון")


def test_google_maps_link_uses_coordinates():
    assert google_maps_link(32.07, 34.81) == (
        "https://www.google.com/maps/search/?api=1&query=32.07,34.81")


# --- Homes ------------------------------------------------------------------------------


def home(results, address="ביאליק 42, רמת גן"):
    return classify_home(address, results)


def test_exact_address_match_in_the_right_city_is_ok():
    verdict = home([result()])
    assert (verdict.outcome, verdict.reasons) == ("OK", [])
    assert verdict.street_and_city_correct is True


def test_no_results():
    verdict = home([])
    assert verdict.outcome == "NO_RESULT"
    assert verdict.street_and_city_correct is False


def test_outside_area_is_wrong_even_if_labels_match():
    verdict = home([result(lat=32.30, lng=34.85)])
    assert (verdict.outcome, verdict.reasons) == ("WRONG", ["OUTSIDE_AREA"])
    assert verdict.street_and_city_correct is False


def test_tel_aviv_result_inside_the_box_is_caught_by_city_name():
    verdict = home([result(locality="תל אביב-יפו", lat=32.0853, lng=34.7818)])
    assert (verdict.outcome, verdict.reasons) == ("WRONG", ["WRONG_CITY"])


def test_wrong_street_is_wrong():
    verdict = home([result(street="הרצל", label="הרצל 42, רמת גן")])
    assert (verdict.outcome, verdict.reasons) == ("WRONG", ["WRONG_STREET"])


def test_givatayim_is_accepted_when_requested():
    verdict = home([result(street="כצנלסון", housenumber="54", locality="גבעתיים",
                           label="כצנלסון 54, גבעתיים")], "כצנלסון 54, גבעתיים")
    assert verdict.outcome == "OK"


@pytest.mark.parametrize(("changes", "reason"), [
    ({"confidence": 0.79}, "LOW_CONFIDENCE"),
    ({"confidence": None}, "LOW_CONFIDENCE"),
    ({"match_type": "interpolated"}, "MATCH_interpolated"),
    ({"match_type": "fallback"}, "MATCH_fallback"),
    ({"layer": "street"}, "LAYER_street"),
    ({"housenumber": "40"}, "HOUSENUMBER_MISMATCH"),
])
def test_weak_but_consistent_results_are_flagged_not_ok(changes, reason):
    verdict = home([result(**changes)])
    assert verdict.outcome == "FLAGGED"
    assert reason in verdict.reasons
    assert verdict.street_and_city_correct is True


def test_confidence_threshold_is_inclusive_at_0_8():
    assert home([result(confidence=0.8)]).outcome == "OK"


def test_latin_labels_cannot_be_compared_and_are_flagged_not_trusted():
    verdict = home([result(street="Bialik Street", locality="Ramat Gan",
                           label="42 Bialik Street, Ramat Gan, Israel")])
    assert verdict.outcome == "FLAGGED"
    assert "NOT_COMPARABLE" in verdict.reasons
    assert verdict.street_and_city_correct is None  # unverified, needs the spot-check


def test_only_the_top_result_is_judged():
    verdict = home([result(), result(street="הרצל", label="הרצל 42, רמת גן")])
    assert verdict.outcome == "OK"


def test_quote_variants_in_street_names_still_match():
    verdict = home([result(street="הרא״ה", label="הרא״ה 78, רמת גן", housenumber="78")],
                   'הרא"ה 78, רמת גן')
    assert verdict.outcome == "OK"


def test_silent_error_is_impossible_by_construction():
    """Anything not OK is FLAGGED, WRONG or NO_RESULT: a wrong match never comes back as OK."""
    wrong_variants = [result(street="אחר"), result(locality="תל אביב"), result(lat=31.0),
                      result(lng=35.5)]
    assert all(home([w]).outcome != "OK" for w in wrong_variants)


# --- Schools ----------------------------------------------------------------------------


def school(results, text="תיכון קלעי, גבעתיים"):
    return classify_school(text, results)


def venue(**overrides):
    fields = {"layer": "venue", "name": "תיכון קלעי", "label": "תיכון קלעי, גבעתיים",
              "locality": "גבעתיים", "street": None, "housenumber": None}
    fields.update(overrides)
    return result(**fields)


def test_school_found_by_distinctive_name_in_the_right_city_is_ok():
    assert school([venue()]).outcome == "OK"


def test_school_without_result_or_outside_area():
    assert school([]).outcome == "NO_RESULT"
    assert school([venue(lat=32.5)]).outcome == "WRONG"


def test_school_in_the_wrong_city_is_wrong():
    assert school([venue(locality="תל אביב")]).outcome == "WRONG"


def test_school_with_a_different_name_is_flagged_for_manual_check():
    verdict = school([venue(name="בית ספר אחר", label="בית ספר אחר, גבעתיים")])
    assert verdict.outcome == "FLAGGED"
    assert "NAME_NOT_FOUND" in verdict.reasons


def test_school_text_with_only_generic_words_cannot_be_auto_verified():
    verdict = school([venue(name="ישיבה", label="ישיבה, רמת גן", locality="רמת גן")],
                     "ישיבה תיכונית רמת גן")
    assert verdict.outcome == "FLAGGED"
    assert "NO_DISTINCTIVE_NAME" in verdict.reasons


def test_school_city_can_be_embedded_in_the_text_without_a_comma():
    verdict = school([venue(name="תיכון חדש", label="תיכון חדש, רמת גן", locality="רמת גן")],
                     "תיכון חדש רמת גן")
    assert verdict.outcome == "OK"


def test_school_that_is_only_an_address_is_flagged():
    verdict = school([venue(layer="address")])
    assert verdict.outcome == "FLAGGED"
    assert "LAYER_address" in verdict.reasons


# --- Latin city names (ORS labels cities in Latin script) --------------------------------


@pytest.mark.parametrize(("hebrew", "latin"), [("רמת גן", "Ramat Gan"),
                                               ("גבעתיים", "Giv‘atayim"),
                                               ("גבעתיים", "Givatayim")])
def test_latin_spelling_of_the_requested_city_verifies_the_city(hebrew, latin):
    verdict = home([result(locality=latin, label=f"42 ביאליק, {latin}, TA, Israel")],
                   f"ביאליק 42, {hebrew}")
    assert verdict.outcome == "OK"
    assert verdict.street_and_city_correct is True


def test_latin_name_of_a_different_city_is_a_wrong_city():
    verdict = home([result(locality="Tel Aviv-Yafo", lat=32.0853, lng=34.7818)])
    assert (verdict.outcome, verdict.reasons) == ("WRONG", ["WRONG_CITY"])


def test_school_with_latin_city_is_checked_too():
    assert school([venue(locality="Giv‘atayim")]).outcome == "OK"
    assert school([venue(locality="Bnei Brak")]).reasons == ["WRONG_CITY"]
