"""OpenRouteService client tests. No network: every call goes through httpx.MockTransport."""

import json

import httpx
import pytest

from scheduler.geo import GeoError, OrsProvider

KEY = "test-key-DO-NOT-LEAK-123"
ADDRESS = "רחוב סודי 99, עיר סודית"


def feature(lon=34.81, lat=32.07, **props):
    properties = {"label": "label", "confidence": 0.9, "match_type": "exact", "layer": "address",
                  "street": "ביאליק", "housenumber": "42", "locality": "רמת גן", **props}
    return {"geometry": {"coordinates": [lon, lat]}, "properties": properties}


class Recorder:
    """Transport handler that records requests and replies from a queue."""

    def __init__(self, *responses):
        self.requests: list[httpx.Request] = []
        self.responses = list(responses)

    def __call__(self, request):
        self.requests.append(request)
        reply = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


def ok(body, headers=None):
    return httpx.Response(200, json=body, headers=headers)


def provider(recorder, tmp_path=None, **kwargs):
    client = httpx.Client(transport=httpx.MockTransport(recorder))
    kwargs.setdefault("min_interval", 0)
    if tmp_path is not None:
        kwargs.setdefault("cache_dir", tmp_path)
    return OrsProvider(KEY, client=client, **kwargs)


# --- Requests ---------------------------------------------------------------------------


def test_key_is_sent_in_authorization_header_never_in_url():
    recorder = Recorder(ok({"features": []}))
    provider(recorder).geocode(ADDRESS)
    (request,) = recorder.requests
    assert request.headers["Authorization"] == KEY
    assert KEY not in str(request.url)
    assert "api_key" not in str(request.url)


def test_free_text_search_is_restricted_to_israel():
    recorder = Recorder(ok({"features": []}))
    provider(recorder).geocode(ADDRESS)
    (request,) = recorder.requests
    assert request.url.path == "/geocode/search"
    assert request.url.params["boundary.country"] == "IL"
    assert request.url.params["text"] == ADDRESS


def test_structured_search_sends_separate_fields_restricted_to_israel():
    recorder = Recorder(ok({"features": []}))
    provider(recorder).geocode_structured("ביאליק 42", "רמת גן")
    (request,) = recorder.requests
    assert request.url.path == "/geocode/search/structured"
    assert request.url.params["address"] == "ביאליק 42"
    assert request.url.params["locality"] == "רמת גן"
    assert request.url.params["country"] == "IL"
    assert request.url.params["boundary.country"] == "IL"


def test_results_are_parsed_into_geo_results():
    body = {"features": [feature(34.8123, 32.0712, name="ביאליק 42", accuracy="point")]}
    (result,) = provider(Recorder(ok(body))).geocode(ADDRESS)
    assert (result.lat, result.lng) == (32.0712, 34.8123)
    assert (result.confidence, result.match_type, result.layer) == (0.9, "exact", "address")
    assert (result.street, result.housenumber, result.locality) == ("ביאליק", "42", "רמת גן")


def test_missing_properties_become_none():
    body = {"features": [{"geometry": {"coordinates": [34.8, 32.0]}, "properties": {}}]}
    (result,) = provider(Recorder(ok(body))).geocode(ADDRESS)
    assert result.confidence is None and result.street is None and result.label == ""


def test_only_rate_limit_headers_are_kept():
    headers = {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "999",
               "x-ratelimit-reset": "1700000000", "set-cookie": "secret=1"}
    ors = provider(Recorder(ok({"features": []}, headers)))
    ors.geocode(ADDRESS)
    assert ors.last_rate_limit == {"limit": 1000, "remaining": 999, "reset": 1700000000}


# --- Cache ------------------------------------------------------------------------------


def test_cached_response_makes_no_second_request(tmp_path):
    recorder = Recorder(ok({"features": [feature()]}))
    ors = provider(recorder, tmp_path)
    first = ors.geocode(ADDRESS)
    second = provider(recorder, tmp_path).geocode(ADDRESS)  # new instance, same cache dir
    assert len(recorder.requests) == 1
    assert first == second


def test_cache_holds_response_bodies_only_never_the_key(tmp_path):
    provider(Recorder(ok({"features": [feature()]})), tmp_path).geocode(ADDRESS)
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files
    assert all(KEY not in p.read_text(encoding="utf-8") for p in files)


def test_without_cache_dir_nothing_is_written_and_every_call_hits_the_network(tmp_path,
                                                                             monkeypatch):
    monkeypatch.chdir(tmp_path)
    recorder = Recorder(ok({"features": []}))
    ors = provider(recorder)
    ors.geocode(ADDRESS)
    ors.geocode(ADDRESS)
    assert len(recorder.requests) == 2
    assert list(tmp_path.iterdir()) == []


def test_failed_responses_are_not_cached(tmp_path):
    recorder = Recorder(httpx.Response(500), ok({"features": []}))
    ors = provider(recorder, tmp_path)
    with pytest.raises(GeoError):
        ors.geocode(ADDRESS)
    ors.geocode(ADDRESS)
    assert len(recorder.requests) == 2


# --- Quota guard ------------------------------------------------------------------------


def test_geocode_daily_cap_stops_calls_before_the_network(tmp_path):
    recorder = Recorder(ok({"features": []}))
    ors = provider(recorder, tmp_path, geocode_cap=2)
    ors.geocode("a, x")
    ors.geocode("b, x")
    with pytest.raises(GeoError) as caught:
        ors.geocode("c, x")
    assert caught.value.category == "QUOTA_LOCAL"
    assert len(recorder.requests) == 2


def test_quota_count_survives_a_new_provider_instance(tmp_path):
    recorder = Recorder(ok({"features": []}))
    provider(recorder, tmp_path, geocode_cap=1).geocode("a, x")
    with pytest.raises(GeoError):
        provider(recorder, tmp_path, geocode_cap=1).geocode("b, x")


def test_cache_hits_do_not_use_quota(tmp_path):
    recorder = Recorder(ok({"features": []}))
    ors = provider(recorder, tmp_path, geocode_cap=1)
    for _ in range(3):
        ors.geocode("a, x")
    assert len(recorder.requests) == 1


def test_geocode_and_matrix_quotas_are_separate(tmp_path):
    recorder = Recorder(ok({"features": []}), ok({"durations": [[0]], "sources": [{}]}))
    ors = provider(recorder, tmp_path, geocode_cap=1, matrix_cap=1)
    ors.geocode("a, x")
    ors.matrix([(32.0, 34.8)])
    with pytest.raises(GeoError):
        ors.matrix([(32.1, 34.8)])


# --- Errors never leak secrets ----------------------------------------------------------


@pytest.mark.parametrize(("reply", "category"), [
    (httpx.Response(401), "AUTH"),
    (httpx.Response(403), "AUTH"),
    (httpx.Response(429), "RATE_LIMIT"),
    (httpx.Response(404), "HTTP_4XX"),
    (httpx.Response(503), "HTTP_5XX"),
    (httpx.Response(200, content=b"not json"), "BAD_RESPONSE"),
    (httpx.Response(200, json={"unexpected": True}), "BAD_RESPONSE"),
    (httpx.ConnectError(f"boom {KEY} {ADDRESS}"), "NETWORK"),
])
def test_errors_carry_a_category_and_no_request_details(reply, category):
    recorder = Recorder(reply)
    with pytest.raises(GeoError) as caught:
        provider(recorder).geocode(ADDRESS)
    error = caught.value
    assert error.category == category
    text = f"{error!s} {error!r} {error.args} {error.__cause__!r} {error.__context__!r}"
    for secret in (KEY, ADDRESS, "סודי", "boundary.country", "openrouteservice"):
        assert secret not in text


def test_rate_limit_is_not_retried():
    recorder = Recorder(httpx.Response(429))
    with pytest.raises(GeoError):
        provider(recorder).geocode(ADDRESS)
    assert len(recorder.requests) == 1


def test_provider_repr_does_not_contain_the_key():
    assert KEY not in repr(provider(Recorder(ok({"features": []}))))


def test_from_env_reads_key_and_fails_cleanly_without_it(monkeypatch):
    monkeypatch.delenv("ORS_API_KEY", raising=False)
    with pytest.raises(GeoError) as caught:
        OrsProvider.from_env()
    assert caught.value.category == "NO_KEY"
    monkeypatch.setenv("ORS_API_KEY", KEY)
    assert isinstance(OrsProvider.from_env(), OrsProvider)


# --- Matrix -----------------------------------------------------------------------------


def test_matrix_sends_lon_lat_order_and_parses_nulls_and_snapping():
    body = {
        "durations": [[0, 300.0], [None, 0]],
        "distances": [[0, 2100.0], [None, 0]],
        "sources": [{"location": [34.8, 32.0], "snapped_distance": 4.2},
                    {"location": [34.9, 32.1], "snapped_distance": 310.0}],
    }
    recorder = Recorder(ok(body, {"x-ratelimit-remaining": "499", "x-ratelimit-limit": "500"}))
    ors = provider(recorder)
    matrix = ors.matrix([(32.0, 34.8), (32.1, 34.9)])

    (request,) = recorder.requests
    assert request.method == "POST"
    assert request.url.path == "/v2/matrix/driving-car"
    assert request.headers["Authorization"] == KEY
    sent = json.loads(request.content)
    assert sent["locations"] == [[34.8, 32.0], [34.9, 32.1]]
    assert set(sent["metrics"]) == {"duration", "distance"}

    assert matrix.durations_s == [[0, 300.0], [None, 0]]
    assert matrix.snapped_m == [4.2, 310.0]
    assert matrix.unroutable == [(1, 0)]
    assert matrix.elapsed_s >= 0
    assert ors.last_rate_limit["remaining"] == 499


def test_matrix_result_is_cached_and_bad_shape_is_rejected(tmp_path):
    body = {"durations": [[0]], "sources": [{"snapped_distance": 1.0}]}
    recorder = Recorder(ok(body))
    ors = provider(recorder, tmp_path)
    ors.matrix([(32.0, 34.8)])
    ors.matrix([(32.0, 34.8)])
    assert len(recorder.requests) == 1

    with pytest.raises(GeoError) as caught:
        provider(Recorder(ok({"durations": [[0, 1]], "sources": [{}]}))).matrix([(32.0, 34.8)])
    assert caught.value.category == "BAD_RESPONSE"


def test_api_error_code_is_exposed_but_the_message_is_not():
    reply = httpx.Response(400, json={"error": {"code": 6004, "message": f"leak {ADDRESS}"}})
    with pytest.raises(GeoError) as caught:
        provider(Recorder(reply)).matrix([(32.0, 34.8)])
    error = caught.value
    assert (error.category, error.api_code) == ("HTTP_4XX", 6004)
    assert ADDRESS not in f"{error!s} {error!r} {error.args}"


def test_error_without_a_numeric_code_has_none():
    reply = httpx.Response(400, json={"error": "text only"})
    with pytest.raises(GeoError) as caught:
        provider(Recorder(reply)).geocode(ADDRESS)
    assert caught.value.api_code is None


def test_area_rectangle_is_sent_as_boundary_rect_params_alongside_country():
    recorder = Recorder(ok({"features": []}))
    provider(recorder).geocode(ADDRESS, rect=(34.77, 32.03, 34.86, 32.12))
    params = recorder.requests[0].url.params
    assert (params["boundary.rect.min_lon"], params["boundary.rect.min_lat"],
            params["boundary.rect.max_lon"], params["boundary.rect.max_lat"]) == (
        "34.77", "32.03", "34.86", "32.12")
    assert params["boundary.country"] == "IL"


def test_rectangle_is_part_of_the_cache_key(tmp_path):
    recorder = Recorder(ok({"features": []}))
    ors = provider(recorder, tmp_path)
    ors.geocode(ADDRESS)
    ors.geocode(ADDRESS, rect=(34.77, 32.03, 34.86, 32.12))
    assert len(recorder.requests) == 2


def test_cache_only_kind_never_touches_the_network_or_the_quota(tmp_path):
    recorder = Recorder(ok({"features": [feature()]}))
    provider(recorder, tmp_path).geocode(ADDRESS)  # warm the cache
    offline = provider(recorder, tmp_path, cache_only={"geocode"})
    assert offline.geocode(ADDRESS)  # cache hit still works
    with pytest.raises(GeoError) as caught:
        offline.geocode("אחר, עיר")
    assert caught.value.category == "NOT_CACHED"
    assert len(recorder.requests) == 1
    assert offline.quota.used("geocode") == 1


def test_cache_only_geocoding_still_allows_matrix_calls(tmp_path):
    recorder = Recorder(ok({"durations": [[0]], "sources": [{}]}))
    provider(recorder, tmp_path, cache_only={"geocode"}).matrix([(32.0, 34.8)])
    assert len(recorder.requests) == 1


def test_default_geocode_cap_matches_what_ors_enforced_on_this_key():
    from scheduler.geo import GEOCODE_DAILY_CAP
    assert GEOCODE_DAILY_CAP == 100
