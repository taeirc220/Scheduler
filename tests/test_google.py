"""Google Maps Platform client tests (Geocoding v4, Places Text Search, Routes matrix).

No network: every call goes through httpx.MockTransport.
"""

import json
from urllib.parse import unquote

import httpx
import pytest

from scheduler.geo import GeoError
from scheduler.google import (
    GEOCODE_DAILY_CAP,
    MATRIX_ELEMENTS_DAILY_CAP,
    MAX_ELEMENTS_PER_REQUEST,
    PLACES_DAILY_CAP,
    PLACES_FIELD_MASK,
    GoogleProvider,
)

KEY = "google-test-key-DO-NOT-LEAK"
ADDRESS = "רחוב סודי 99, עיר סודית"
RECT = (34.77, 32.03, 34.86, 32.12)  # min_lon, min_lat, max_lon, max_lat


def v4_result(**overrides):
    result = {
        "location": {"latitude": 32.07, "longitude": 34.81},
        "granularity": "ROOFTOP",
        "partialMatch": False,
        "formattedAddress": "ביאליק 42, רמת גן, ישראל",
        "addressComponents": [
            {"longText": "42", "shortText": "42", "types": ["street_number"]},
            {"longText": "ביאליק", "shortText": "ביאליק", "types": ["route"]},
            {"longText": "רמת גן", "shortText": "רמת גן", "types": ["locality", "political"]},
        ],
        "types": ["premise", "street_address"],
        "placeId": "ChIJabc",
    }
    result.update(overrides)
    return result


class Recorder:
    def __init__(self, *responses):
        self.requests: list[httpx.Request] = []
        self.responses = list(responses)

    def __call__(self, request):
        self.requests.append(request)
        reply = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if callable(reply):
            reply = reply(request)
        if isinstance(reply, Exception):
            raise reply
        return reply


def ok(body, headers=None):
    return httpx.Response(200, json=body, headers=headers)


def provider(handler, tmp_path=None, **kwargs):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    kwargs.setdefault("min_interval", 0)
    if tmp_path is not None:
        kwargs.setdefault("cache_dir", tmp_path)
    return GoogleProvider(KEY, client=client, **kwargs)


# --- Geocoding v4 -----------------------------------------------------------------------


def test_key_goes_in_the_header_address_in_the_path_never_the_key_in_the_url():
    recorder = Recorder(ok({"results": [v4_result()]}))
    provider(recorder).geocode(ADDRESS)
    (request,) = recorder.requests
    assert request.url.host == "geocode.googleapis.com"
    assert unquote(request.url.path) == f"/v4/geocode/address/{ADDRESS}"
    assert request.headers["X-Goog-Api-Key"] == KEY
    assert KEY not in str(request.url)
    assert "key" not in request.url.params


def test_geocode_asks_for_hebrew_and_biases_to_israel():
    recorder = Recorder(ok({"results": []}))
    provider(recorder).geocode(ADDRESS)
    params = recorder.requests[0].url.params
    assert (params["languageCode"], params["regionCode"]) == ("he", "IL")


def test_an_address_with_a_slash_stays_in_one_path_segment():
    recorder = Recorder(ok({}))
    provider(recorder).geocode("רחוב 1/2, עיר")
    assert recorder.requests[0].url.raw_path.count(b"/") == 4  # /v4/geocode/address/<one segment>


def test_result_fields_are_parsed():
    (result,) = provider(Recorder(ok({"results": [v4_result()]}))).geocode(ADDRESS)
    assert (result.lat, result.lng) == (32.07, 34.81)
    assert (result.granularity, result.partial_match) == ("ROOFTOP", False)
    assert result.types == ("premise", "street_address")
    assert (result.street, result.housenumber, result.locality) == ("ביאליק", "42", "רמת גן")
    assert result.label == "ביאליק 42, רמת גן, ישראל"
    assert result.layer == "address"
    assert result.place_id == "ChIJabc"
    assert result.confidence is None  # Google has no confidence score


@pytest.mark.parametrize(("types", "layer"), [
    (["premise", "street_address"], "address"),
    (["subpremise"], "address"),
    (["route"], "street"),
    (["locality", "political"], "locality"),
    (["establishment", "point_of_interest", "school"], "venue"),
    (["administrative_area_level_1"], "other"),
    ([], "other"),
])
def test_layer_is_derived_from_result_types(types, layer):
    (result,) = provider(Recorder(ok({"results": [v4_result(types=types)]}))).geocode(ADDRESS)
    assert result.layer == layer


def test_a_street_number_component_with_no_house_number_result_type_is_still_a_route():
    (result,) = provider(Recorder(ok({"results": [v4_result(types=["route"])]}))).geocode(ADDRESS)
    assert result.layer == "street"


@pytest.mark.parametrize("body", [{}, {"results": []}])
def test_no_results_is_an_empty_list_not_an_error(body):
    assert provider(Recorder(ok(body))).geocode(ADDRESS) == []


def test_missing_optional_fields_become_none_or_empty():
    body = {"results": [{"location": {"latitude": 32.0, "longitude": 34.8}}]}
    (result,) = provider(Recorder(ok(body))).geocode(ADDRESS)
    assert result.granularity is None and result.partial_match is None
    assert result.types == () and result.street is None and result.label == ""


def test_result_without_a_location_is_a_bad_response():
    with pytest.raises(GeoError) as caught:
        provider(Recorder(ok({"results": [{"granularity": "ROOFTOP"}]}))).geocode(ADDRESS)
    assert caught.value.category == "BAD_RESPONSE"


# --- Errors never leak secrets ----------------------------------------------------------


def error_reply(status, code_status):
    return httpx.Response(status, json={"error": {"code": status, "status": code_status,
                                                  "message": f"leak {KEY} {ADDRESS}"}})


@pytest.mark.parametrize(("reply", "category", "api_status"), [
    (error_reply(400, "INVALID_ARGUMENT"), "HTTP_4XX", "INVALID_ARGUMENT"),
    (error_reply(401, "UNAUTHENTICATED"), "AUTH", "UNAUTHENTICATED"),
    (error_reply(403, "PERMISSION_DENIED"), "AUTH", "PERMISSION_DENIED"),
    (error_reply(429, "RESOURCE_EXHAUSTED"), "RATE_LIMIT", "RESOURCE_EXHAUSTED"),
    (error_reply(500, "INTERNAL"), "HTTP_5XX", "INTERNAL"),
    (httpx.Response(404), "HTTP_4XX", None),
    (httpx.Response(200, content=b"not json"), "BAD_RESPONSE", None),
    (httpx.Response(200, json=[1, 2]), "BAD_RESPONSE", None),
    (httpx.ConnectError(f"boom {KEY} {ADDRESS}"), "NETWORK", None),
])
def test_errors_carry_only_a_category_and_a_status_constant(reply, category, api_status):
    with pytest.raises(GeoError) as caught:
        provider(Recorder(reply)).geocode(ADDRESS)
    error = caught.value
    assert (error.category, error.api_status) == (category, api_status)
    text = f"{error!s} {error!r} {error.args} {error.__cause__!r} {error.__context__!r}"
    for secret in (KEY, ADDRESS, "סודי", "googleapis", "leak"):
        assert secret not in text


def test_an_unexpected_status_string_is_dropped_rather_than_echoed():
    reply = httpx.Response(400, json={"error": {"status": f"free text {ADDRESS}"}})
    with pytest.raises(GeoError) as caught:
        provider(Recorder(reply)).geocode(ADDRESS)
    assert caught.value.api_status is None


def test_rate_limit_is_not_retried():
    recorder = Recorder(error_reply(429, "RESOURCE_EXHAUSTED"))
    with pytest.raises(GeoError):
        provider(recorder).geocode(ADDRESS)
    assert len(recorder.requests) == 1


def test_provider_repr_does_not_contain_the_key():
    assert KEY not in repr(provider(Recorder(ok({}))))


def test_from_env_reads_the_google_key_and_fails_cleanly_without_it(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    with pytest.raises(GeoError) as caught:
        GoogleProvider.from_env()
    assert caught.value.category == "NO_KEY"
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", KEY)
    assert isinstance(GoogleProvider.from_env(), GoogleProvider)


# --- Daily caps, enforced locally on top of Google's console caps -------------------------


def test_default_daily_caps_are_the_ones_set_by_the_product_owner():
    assert GEOCODE_DAILY_CAP == 300
    assert PLACES_DAILY_CAP == 20
    assert MATRIX_ELEMENTS_DAILY_CAP == 3000
    assert MAX_ELEMENTS_PER_REQUEST == 625  # Routes API documented limit


def test_geocode_cap_stops_calls_before_the_network(tmp_path):
    recorder = Recorder(ok({}))
    google = provider(recorder, tmp_path, geocode_cap=2)
    google.geocode("a, x")
    google.geocode("b, x")
    with pytest.raises(GeoError) as caught:
        google.geocode("c, x")
    assert caught.value.category == "QUOTA_LOCAL"
    assert len(recorder.requests) == 2


def test_caps_persist_across_provider_instances(tmp_path):
    recorder = Recorder(ok({}))
    provider(recorder, tmp_path, geocode_cap=1).geocode("a, x")
    with pytest.raises(GeoError):
        provider(recorder, tmp_path, geocode_cap=1).geocode("b, x")


def test_cache_hits_do_not_use_quota(tmp_path):
    recorder = Recorder(ok({}))
    google = provider(recorder, tmp_path, geocode_cap=1)
    for _ in range(3):
        google.geocode("a, x")
    assert len(recorder.requests) == 1


def test_geocode_places_and_matrix_have_separate_counters(tmp_path):
    places = ok({"places": []})
    matrix = ok([{"originIndex": 0, "destinationIndex": 0, "duration": "0s",
                  "condition": "ROUTE_EXISTS"}])
    recorder = Recorder(ok({}), places, matrix)
    google = provider(recorder, tmp_path, geocode_cap=1, places_cap=1, matrix_cap=1)
    google.geocode("a, x")
    google.places_text_search("a", rect=RECT)
    google.matrix([(32.0, 34.8)])
    for call in (lambda: google.geocode("b, x"),
                 lambda: google.places_text_search("b", rect=RECT),
                 lambda: google.matrix([(32.1, 34.8)])):
        with pytest.raises(GeoError) as caught:
            call()
        assert caught.value.category == "QUOTA_LOCAL"


def test_places_cap_defaults_to_twenty_calls(tmp_path):
    recorder = Recorder(ok({"places": []}))
    google = provider(recorder, tmp_path)
    for i in range(20):
        google.places_text_search(f"school {i}", rect=RECT)
    with pytest.raises(GeoError) as caught:
        google.places_text_search("school 21", rect=RECT)
    assert caught.value.category == "QUOTA_LOCAL"
    assert len(recorder.requests) == 20


def test_cache_holds_response_bodies_only_never_the_key(tmp_path):
    provider(Recorder(ok({"results": [v4_result()]})), tmp_path).geocode(ADDRESS)
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files
    assert all(KEY not in p.read_text(encoding="utf-8") for p in files)


def test_without_a_cache_dir_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    google = provider(Recorder(ok({})))
    google.geocode(ADDRESS)
    assert list(tmp_path.iterdir()) == []


# --- Places Text Search -----------------------------------------------------------------


def place(**overrides):
    result = {"id": "P1", "displayName": {"text": "תיכון בליך", "languageCode": "he"},
              "formattedAddress": "בליך 9, רמת גן, ישראל",
              "location": {"latitude": 32.0558, "longitude": 34.8175}, "types": ["school"]}
    result.update(overrides)
    return result


def test_places_request_uses_a_minimal_field_mask_and_the_key_header():
    recorder = Recorder(ok({"places": [place()]}))
    provider(recorder).places_text_search("תיכון בליך, רמת גן", rect=RECT)
    (request,) = recorder.requests
    assert request.method == "POST"
    assert (request.url.host, request.url.path) == ("places.googleapis.com",
                                                    "/v1/places:searchText")
    assert request.headers["X-Goog-Api-Key"] == KEY
    assert KEY not in str(request.url)
    assert request.headers["X-Goog-FieldMask"] == PLACES_FIELD_MASK


def test_places_field_mask_asks_only_for_the_fields_needed():
    assert PLACES_FIELD_MASK == ("places.id,places.displayName,places.formattedAddress,"
                                 "places.location,places.types")


def test_places_body_biases_to_the_service_area_in_hebrew():
    recorder = Recorder(ok({"places": []}))
    provider(recorder).places_text_search("תיכון בליך, רמת גן", rect=RECT)
    body = json.loads(recorder.requests[0].content)
    assert body["textQuery"] == "תיכון בליך, רמת גן"
    assert (body["languageCode"], body["regionCode"]) == ("he", "IL")
    assert body["locationBias"] == {"rectangle": {
        "low": {"latitude": 32.03, "longitude": 34.77},
        "high": {"latitude": 32.12, "longitude": 34.86}}}
    assert body["pageSize"] == 3


def test_places_results_become_venue_results_with_a_place_id():
    (result,) = provider(Recorder(ok({"places": [place()]}))).places_text_search("x", rect=RECT)
    assert (result.lat, result.lng) == (32.0558, 34.8175)
    assert (result.place_id, result.name, result.layer) == ("P1", "תיכון בליך", "venue")
    assert result.label == "בליך 9, רמת גן, ישראל"
    assert result.types == ("school",)
    assert result.granularity is None


def test_places_with_no_matches_returns_an_empty_list():
    assert provider(Recorder(ok({}))).places_text_search("x", rect=RECT) == []


def test_field_mask_is_part_of_the_places_cache_key(tmp_path):
    recorder = Recorder(ok({"places": [place()]}))
    google = provider(recorder, tmp_path)
    google.places_text_search("x", rect=RECT)
    google.places_text_search("x", rect=RECT)
    assert len(recorder.requests) == 1


# --- Place Details ------------------------------------------------------------------------


def test_place_details_key_in_header_id_in_the_path():
    recorder = Recorder(ok({"id": "ChIJabc", "location": {"latitude": 32.07, "longitude": 34.81}}))
    provider(recorder).place_details("ChIJabc")
    (request,) = recorder.requests
    assert request.method == "GET"
    assert (request.url.host, request.url.path) == ("places.googleapis.com", "/v1/places/ChIJabc")
    assert request.headers["X-Goog-Api-Key"] == KEY
    assert KEY not in str(request.url)


def test_place_details_uses_a_minimal_field_mask():
    recorder = Recorder(ok({"id": "P1", "location": {"latitude": 32.0, "longitude": 34.8}}))
    provider(recorder).place_details("P1")
    assert recorder.requests[0].headers["X-Goog-FieldMask"] == "id,location"


def test_place_details_returns_coordinates_only():
    recorder = Recorder(ok({"id": "P1", "location": {"latitude": 32.0558, "longitude": 34.8175}}))
    result = provider(recorder).place_details("P1")
    assert (result.lat, result.lng) == (32.0558, 34.8175)
    assert (result.place_id, result.layer) == ("P1", "venue")


def test_place_details_missing_id_falls_back_to_the_requested_one():
    recorder = Recorder(ok({"location": {"latitude": 32.0, "longitude": 34.8}}))
    result = provider(recorder).place_details("P1")
    assert result.place_id == "P1"


def test_place_details_without_a_location_is_a_bad_response():
    recorder = Recorder(ok({"id": "P1"}))
    with pytest.raises(GeoError) as excinfo:
        provider(recorder).place_details("P1")
    assert excinfo.value.category == "BAD_RESPONSE"


def test_place_details_counts_against_the_same_cap_as_places_text_search(tmp_path):
    google = provider(Recorder(ok({"id": "P1", "location": {"latitude": 32.0, "longitude": 34.8}})),
                      tmp_path)
    google.quota.use("places", PLACES_DAILY_CAP - 1)
    google.place_details("P1")
    assert google.quota.remaining("places") == 0


def test_place_details_errors_carry_only_a_category():
    recorder = Recorder(httpx.Response(403, json=[{"error": {"status": "PERMISSION_DENIED"}}]))
    with pytest.raises(GeoError) as excinfo:
        provider(recorder).place_details("P1")
    assert (excinfo.value.category, excinfo.value.api_status) == ("AUTH", "PERMISSION_DENIED")


# --- Route matrix -----------------------------------------------------------------------


def points(n):
    return [(32.0 + i * 0.001, 34.8) for i in range(n)]


def points_from(start, n):
    return [(32.0 + i * 0.001, 34.8) for i in range(start, start + n)]


def seconds(o, d):
    return 0 if o == d else 100 + 10 * o + d


def matrix_handler(missing=(), errors=()):
    """Fake Routes API: durations depend on the GLOBAL point indices, elements come back
    in reverse order (the real API streams them in no fixed order)."""
    def handler(request):
        body = json.loads(request.content)

        def index(waypoint):
            latitude = waypoint["waypoint"]["location"]["latLng"]["latitude"]
            return round((latitude - 32.0) / 0.001)

        origins = [index(o) for o in body["origins"]]
        destinations = [index(d) for d in body["destinations"]]
        elements = []
        for oi, o in enumerate(origins):
            for di, d in enumerate(destinations):
                element = {"originIndex": oi, "destinationIndex": di,
                           "duration": f"{seconds(o, d)}s", "distanceMeters": 1000 + o + d,
                           "condition": "ROUTE_EXISTS"}
                if (o, d) in missing:
                    element = {"originIndex": oi, "destinationIndex": di,
                               "condition": "ROUTE_NOT_FOUND"}
                if (o, d) in errors:
                    element = {"originIndex": oi, "destinationIndex": di,
                               "status": {"code": 3}, "condition": "ROUTE_EXISTS"}
                elements.append(element)
        return ok(elements[::-1])
    return handler


def test_matrix_request_shape_and_headers():
    recorder = Recorder(matrix_handler())
    provider(recorder).matrix(points(3))
    (request,) = recorder.requests
    assert request.method == "POST"
    assert (request.url.host, request.url.path) == (
        "routes.googleapis.com", "/distanceMatrix/v2:computeRouteMatrix")
    assert request.headers["X-Goog-Api-Key"] == KEY
    assert KEY not in str(request.url)
    assert request.headers["X-Goog-FieldMask"] == (
        "originIndex,destinationIndex,duration,distanceMeters,status,condition")
    body = json.loads(request.content)
    assert body["travelMode"] == "DRIVE"
    assert body["routingPreference"] == "TRAFFIC_UNAWARE"  # free-flow, as in SPEC A7
    first = body["origins"][0]["waypoint"]["location"]["latLng"]
    assert first == {"latitude": 32.0, "longitude": 34.8}


def test_matrix_parses_durations_distances_and_unroutable_pairs():
    matrix = provider(Recorder(matrix_handler(missing={(0, 1)}, errors={(2, 0)}))).matrix(points(3))
    assert matrix.durations_s[0][0] == 0
    assert matrix.durations_s[1][2] == seconds(1, 2)
    assert matrix.durations_s[0][1] is None  # ROUTE_NOT_FOUND
    assert matrix.durations_s[2][0] is None  # element with an error status
    assert matrix.unroutable == [(0, 1), (2, 0)]
    assert matrix.distances_m[1][2] == 1003
    assert matrix.snapped_m == [None, None, None]
    assert matrix.elapsed_s >= 0


def test_large_matrices_are_split_into_requests_of_at_most_625_elements():
    recorder = Recorder(matrix_handler())
    google = provider(recorder)
    matrix = google.matrix(points(26))  # 676 elements
    sizes = [len(json.loads(r.content)["origins"]) * len(json.loads(r.content)["destinations"])
             for r in recorder.requests]
    assert len(recorder.requests) == 2
    assert sizes == [24 * 26, 2 * 26]
    assert max(sizes) <= 625
    # chunks are stitched back together with the right global indices
    assert all(matrix.durations_s[o][d] == seconds(o, d) for o in range(26) for d in range(26))


def test_matrix_elements_count_against_the_daily_cap(tmp_path):
    recorder = Recorder(matrix_handler())
    google = provider(recorder, tmp_path)
    google.matrix(points(26))
    assert google.quota.used("matrix") == 676


def test_matrix_over_the_cap_is_refused_before_any_request(tmp_path):
    recorder = Recorder(matrix_handler())
    google = provider(recorder, tmp_path, matrix_cap=600)
    with pytest.raises(GeoError) as caught:
        google.matrix(points(26))  # first chunk alone is 624 elements
    assert caught.value.category == "QUOTA_LOCAL"
    assert recorder.requests == []


def test_a_matrix_that_would_pass_the_cap_is_refused_whole_so_nothing_is_wasted(tmp_path):
    recorder = Recorder(matrix_handler())
    google = provider(recorder, tmp_path, matrix_cap=650)  # 676 needed, 650 allowed
    with pytest.raises(GeoError) as caught:
        google.matrix(points(26))
    assert caught.value.category == "QUOTA_LOCAL"
    assert recorder.requests == []
    assert google.quota.used("matrix") == 0


def test_cached_chunks_do_not_count_towards_the_up_front_cap_check(tmp_path):
    recorder = Recorder(matrix_handler())
    provider(recorder, tmp_path).matrix(points(26))  # fills the cache, uses 676
    tight = provider(recorder, tmp_path, matrix_cap=676)  # nothing left today
    tight.matrix(points(26))  # served from the cache, so allowed
    assert len(recorder.requests) == 2


def test_matrix_is_cached_per_chunk(tmp_path):
    recorder = Recorder(matrix_handler())
    google = provider(recorder, tmp_path)
    google.matrix(points(26))
    google.matrix(points(26))
    assert len(recorder.requests) == 2
    assert google.quota.used("matrix") == 676


# --- Rectangular matrix (matrix_rect, SPEC §9, M3.5) -------------------------------------


def test_matrix_rect_bills_origins_times_destinations_not_the_union_squared(tmp_path):
    recorder = Recorder(matrix_handler())
    google = provider(recorder, tmp_path)
    google.matrix_rect(points_from(0, 3), points_from(10, 2))  # 3 drops x 2 pickups = 6
    assert google.quota.used("matrix") == 6


def test_matrix_rect_shape_is_origins_by_destinations_not_square():
    matrix = provider(Recorder(matrix_handler())).matrix_rect(points_from(0, 3), points_from(10, 2))
    assert len(matrix.durations_s) == 3
    assert all(len(row) == 2 for row in matrix.durations_s)


def test_matrix_rect_uses_the_right_global_indices_on_each_side():
    matrix = provider(Recorder(matrix_handler())).matrix_rect(points_from(0, 3), points_from(10, 2))
    assert matrix.durations_s[0][0] == seconds(0, 10)
    assert matrix.durations_s[2][1] == seconds(2, 11)


def test_matrix_rect_chunks_on_the_origin_side_for_the_request_limit(tmp_path):
    recorder = Recorder(matrix_handler())
    google = provider(recorder, tmp_path)
    # 50 origins x 20 destinations = 1000 elements, chunked at 625 (31 origins/chunk here)
    google.matrix_rect(points_from(0, 50), points_from(100, 20))
    sizes = [len(json.loads(r.content)["origins"]) * len(json.loads(r.content)["destinations"])
             for r in recorder.requests]
    assert len(recorder.requests) == 2
    assert max(sizes) <= 625
    assert sum(sizes) == 1000


def test_matrix_rect_over_the_cap_is_refused_before_any_request(tmp_path):
    recorder = Recorder(matrix_handler())
    google = provider(recorder, tmp_path, matrix_cap=5)
    with pytest.raises(GeoError) as caught:
        google.matrix_rect(points_from(0, 3), points_from(10, 2))  # needs 6
    assert caught.value.category == "QUOTA_LOCAL"
    assert recorder.requests == []


def test_matrix_rect_and_matrix_share_the_same_matrix_quota_counter(tmp_path):
    recorder = Recorder(matrix_handler())
    google = provider(recorder, tmp_path)
    google.matrix(points(3))  # 9 elements
    google.matrix_rect(points_from(0, 3), points_from(10, 2))  # 6 elements
    assert google.quota.used("matrix") == 15


def test_matrix_with_a_missing_element_is_a_bad_response():
    def truncated(request):
        elements = json.loads(matrix_handler()(request).content)
        return ok(elements[:-1])

    with pytest.raises(GeoError) as caught:
        provider(Recorder(truncated)).matrix(points(3))
    assert caught.value.category == "BAD_RESPONSE"


def test_matrix_needs_at_least_one_point():
    with pytest.raises(GeoError) as caught:
        provider(Recorder(matrix_handler())).matrix([])
    assert caught.value.category == "BAD_RESPONSE"


def test_cache_only_geocoding_never_touches_the_network(tmp_path):
    recorder = Recorder(ok({}))
    offline = provider(recorder, tmp_path, cache_only={"geocode"})
    with pytest.raises(GeoError) as caught:
        offline.geocode("x, y")
    assert caught.value.category == "NOT_CACHED"
    assert recorder.requests == []
