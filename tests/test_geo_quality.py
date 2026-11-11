"""Classification of geocoding results against the spike's acceptance rules."""

import pytest

from scheduler.geo import GeoResult
from scheduler.geo_quality import (
    classify_home,
    classify_school,
    google_maps_link,
    is_pickable_result,
    normalize,
    precision_label,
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


def test_split_address_keeps_trailing_text_after_a_second_comma_in_the_city():
    # A real bug: splitting on the *last* comma turned "ביאליק 42, רמת גן, ישראל" (a correct
    # address copy-pasted from Maps/Waze, trailing country name and all) into street="ביאליק
    # 42, רמת גן" / city="ישראל" -- the real city was silently thrown away, so an otherwise
    # perfect result failed WRONG_CITY. The first comma must be the split point.
    assert split_address("ביאליק 42, רמת גן, ישראל") == ("ביאליק 42", "רמת גן, ישראל")


@pytest.mark.parametrize(("layer", "pickable"), [
    ("address", True),
    ("street", False),
    ("locality", False),
    ("venue", False),
    ("other", False),
    (None, False),
])
def test_is_pickable_result_only_true_for_address_level(layer, pickable):
    # SPEC §8/§9: a city- or street-level "candidate" would silently place the student at a
    # city-/street-centroid and corrupt every drive time -- only address/premise level may be
    # offered as something the instructor can just click to accept.
    assert is_pickable_result(GeoResult(lat=32.08, lng=34.81, layer=layer)) is pickable


@pytest.mark.parametrize(("layer", "label"), [
    ("address", "כתובת מדויקת"),
    ("street", "רחוב בלבד (בלי מספר בית)"),
    ("locality", "רמת עיר בלבד"),
    ("venue", "מקום (לא כתובת)"),
    (None, "לא ידוע"),
    ("unknown-layer", "לא ידוע"),
])
def test_precision_label_is_plain_hebrew_per_layer(layer, label):
    assert precision_label(GeoResult(lat=32.08, lng=34.81, layer=layer)) == label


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


def test_a_correct_address_with_a_trailing_country_suffix_is_still_ok():
    # Regression for the split_address bug above: this used to fail WRONG_CITY.
    verdict = home([result()], address="ביאליק 42, רמת גן, ישראל")
    assert (verdict.outcome, verdict.reasons) == ("OK", [])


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


def school(results, text="תיכון קלעי, גבעתיים", **kwargs):
    return classify_school(text, results, **kwargs)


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


# --- Google-style results: exactness comes from granularity, not confidence --------------

from scheduler.geo_quality import MALL_TYPES, SCHOOL_TYPES  # noqa: E402


def google(**overrides):
    fields = {"confidence": None, "match_type": None, "granularity": "ROOFTOP",
              "partial_match": False, "layer": "address",
              "types": ("premise", "street_address")}
    fields.update(overrides)
    return result(**fields)


def test_rooftop_at_house_number_level_is_exact():
    verdict = home([google()])
    assert (verdict.outcome, verdict.reasons) == ("OK", [])
    assert verdict.street_and_city_correct is True


def test_range_interpolated_is_exact_too():
    assert home([google(granularity="RANGE_INTERPOLATED")]).outcome == "OK"


@pytest.mark.parametrize(("changes", "reason"), [
    ({"granularity": "GEOMETRIC_CENTER"}, "GRANULARITY_GEOMETRIC_CENTER"),
    ({"granularity": "APPROXIMATE"}, "GRANULARITY_APPROXIMATE"),
    ({"granularity": None}, "GRANULARITY_None"),
    ({"partial_match": True}, "PARTIAL_MATCH"),
    ({"layer": "street", "types": ("route",)}, "LAYER_street"),
    ({"layer": "locality", "types": ("locality",)}, "LAYER_locality"),
    ({"housenumber": "40"}, "HOUSENUMBER_MISMATCH"),
    ({"housenumber": None}, "NO_HOUSENUMBER"),
])
def test_anything_short_of_house_number_level_exact_is_flagged(changes, reason):
    verdict = home([google(**changes)])
    assert verdict.outcome == "FLAGGED"
    assert reason in verdict.reasons


def test_google_results_are_not_judged_on_confidence_or_match_type():
    verdict = home([google(confidence=None, match_type=None)])
    assert "LOW_CONFIDENCE" not in verdict.reasons
    assert not any(r.startswith("MATCH_") for r in verdict.reasons)


def test_exact_google_results_still_need_the_right_city_street_and_area():
    assert home([google(locality="תל אביב-יפו", lat=32.0853, lng=34.7818)]).reasons == [
        "WRONG_CITY"]
    assert home([google(street="הרצל", label="הרצל 42, רמת גן")]).reasons == ["WRONG_STREET"]
    assert home([google(lat=32.30, lng=34.85)]).reasons == ["OUTSIDE_AREA"]


def test_a_flagged_google_result_in_the_right_city_counts_as_verified_consistent():
    verdict = home([google(granularity="GEOMETRIC_CENTER", layer="street", types=("route",))])
    assert verdict.outcome == "FLAGGED"
    assert verdict.street_and_city_correct is True


def test_google_school_or_mall_place_needs_the_right_type_when_types_are_required():
    right = venue(types=("school", "point_of_interest"))
    wrong = venue(types=("restaurant",))
    assert school([right], types=SCHOOL_TYPES).outcome == "OK"
    verdict = school([wrong], types=SCHOOL_TYPES)
    assert verdict.outcome == "FLAGGED" and "TYPE_MISMATCH" in verdict.reasons
    assert school([wrong]).outcome == "OK"  # no type requirement, no check


def test_mall_type():
    mall = classify_school("קניון איילון, רמת גן", [venue(
        name="קניון איילון", label="קניון איילון, רמת גן, ישראל", locality="רמת גן",
        types=("shopping_mall",))], types=MALL_TYPES)
    assert mall.outcome == "OK"


def test_google_geocoded_venue_must_also_be_exact_and_not_partial():
    rooftop = venue(granularity="ROOFTOP", partial_match=False)
    assert school([rooftop]).outcome == "OK"
    for changes, reason in (({"granularity": "APPROXIMATE"}, "GRANULARITY_APPROXIMATE"),
                            ({"partial_match": True}, "PARTIAL_MATCH")):
        verdict = school([venue(**{"granularity": "ROOFTOP", "partial_match": False, **changes})])
        assert verdict.outcome == "FLAGGED" and reason in verdict.reasons


# --- Found in the Google run: Hebrew spelling variants and city-level results ------------


@pytest.mark.parametrize(("asked", "returned"), [("ויצמן", "וייצמן"), ("שינקין", "שיינקין"),
                                                 ("וייצמן", "ויצמן")])
def test_plene_and_defective_spellings_of_the_same_street_match(asked, returned):
    verdict = home([google(street=returned, label=f"{returned} 42, רמת גן, ישראל")],
                   f"{asked} 42, רמת גן")
    assert (verdict.outcome, verdict.street_and_city_correct) == ("OK", True)


def test_a_different_street_at_interpolated_precision_is_still_wrong():
    verdict = home([google(granularity="RANGE_INTERPOLATED", street="הלפיד",
                           label="הלפיד 42, רמת גן, ישראל")], 'הלמי"ד 42, רמת גן')
    assert (verdict.outcome, verdict.reasons) == ("WRONG", ["WRONG_STREET"])


def test_spelling_tolerance_needs_a_few_letters_left_so_short_names_cannot_match_by_accident():
    verdict = home([google(street="או", label="או 42, רמת גן")], "איי 42, רמת גן")
    assert verdict.reasons == ["WRONG_STREET"]  # both shrink to one letter: not enough to match


def test_a_city_level_result_with_no_street_is_flagged_not_wrong():
    verdict = home([google(granularity="APPROXIMATE", layer="locality",
                           types=("locality", "political"), street=None, housenumber=None,
                           label="רמת גן, ישראל")])
    assert verdict.outcome == "FLAGGED"
    assert {"GRANULARITY_APPROXIMATE", "LAYER_locality"} <= set(verdict.reasons)
    assert "WRONG_STREET" not in verdict.reasons and "NOT_COMPARABLE" not in verdict.reasons
    assert verdict.street_and_city_correct is None  # the street was never verified


def test_a_city_level_result_in_the_wrong_city_is_still_wrong():
    verdict = home([google(granularity="APPROXIMATE", layer="locality", street=None,
                           housenumber=None, locality="חולון", label="חולון, ישראל")])
    assert (verdict.outcome, verdict.reasons) == ("WRONG", ["WRONG_CITY"])


def test_school_name_spelling_variants_match():
    place = venue(name='אולפנת הרוא"ה (עירוני דתי בנות)', locality=None,
                  label="גולומב 6, רמת גן, ישראל", types=("school", "educational_institution"))
    assert school([place], 'אולפנת הרא"ה, רמת גן', types=SCHOOL_TYPES).outcome == "OK"


def test_a_different_school_name_is_still_not_found():
    place = venue(name='בי"ס תיכון אלון רמת גן', locality=None, label="אלון 1, רמת גן, ישראל",
                  types=("secondary_school",))
    verdict = school([place], "תיכון חדש רמת גן", types=SCHOOL_TYPES)
    assert "NAME_NOT_FOUND" in verdict.reasons


def test_educational_institution_counts_as_a_school_type():
    assert "educational_institution" in SCHOOL_TYPES
