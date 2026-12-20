"""Tests for routing.py (SPEC §9, M3.5): the real-geocoding glue behind LocationFor/TravelMinutes.
No network -- a hand-written fake GeoProvider stands in for Google/ORS."""

import pytest

from scheduler.geo import GeoError, GeoResult, MatrixResult
from scheduler.geo_quality import normalize
from scheduler.models import (
    DayHours,
    LessonType,
    Location,
    ParseResult,
    Place,
    Settings,
    Student,
    Window,
)
from scheduler.places import PlaceEntry
from scheduler.routing import (
    INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME,
    MALL_DISPLAY_NAME,
    HomeResolution,
    WeekRouting,
    build_location_for,
    build_travel_minutes,
    candidate_location_pairs,
    geocode_home,
    geocode_place_text,
    internal_test_meeting_point_location,
    missing_travel_pair_count,
    pin_is_in_service_area,
    resolve_home_location,
    resolve_mall_location,
    resolve_school_location,
    resolve_week,
    sync_week_coordinates,
    week_routing_from_resolutions,
)
from scheduler.solver import Candidate, build_candidates, solve

ADDRESS = "ביאליק 42, רמת גן"
SCHOOL_TEXT = "תיכון בליך"
SCHOOL_ENTRY = PlaceEntry(
    place_id="ChIJ_school_fake_id", address="בליך 9, רמת גן", aliases=(SCHOOL_TEXT,),
)
SCHOOL_ENTRY_KEY = normalize(SCHOOL_TEXT)
MALL_ENTRY = PlaceEntry(
    place_id="ChIJ_mall_fake_id", address="דרך בר יהודה, רמת גן", aliases=(MALL_DISPLAY_NAME,),
)
MALL_ENTRY_KEY = normalize(MALL_DISPLAY_NAME)


def _settings(**overrides):
    base = {"working_hours": {day: DayHours(0, 24 * 60) for day in range(6)}}
    base.update(overrides)
    return Settings(**base)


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
    result = _exact_result()
    location = resolve_home_location(FakeProvider([result]), _student())
    # Keyed by the resolved coordinates, not the student (SPEC §9, 2026-12-20) -- two students
    # geocoding to the same point collapse into one matrix/handover location.
    assert location == Location(
        Place.HOME, key=f"home:{result.lat:.5f},{result.lng:.5f}", verified=True,
    )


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
    places = {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}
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

    places = {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}
    assert resolve_school_location(ExplodingProvider(), places, _student(school_text=None)) is None


def test_place_details_failure_for_a_school_is_none_not_a_raise():
    provider = FakeProvider(place_details_error=GeoError("NETWORK"))
    places = {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}
    location = resolve_school_location(provider, places, _student(school_text=SCHOOL_TEXT))
    assert location is None


def test_mall_is_resolved_from_a_fixed_name_not_per_student_text():
    provider = FakeProvider(place_details_result=GeoResult(lat=32.1004, lng=34.8266))
    places = {MALL_ENTRY_KEY: MALL_ENTRY}
    location = resolve_mall_location(provider, places)
    assert location == Location(Place.MALL, key=f"place:{MALL_ENTRY.place_id}", verified=True)


def test_internal_test_meeting_point_is_resolved_unconditionally_by_resolve_week():
    # SPEC §6.7/§8 (redesigned 2026-11-28): unlike the mall/a school, the meeting point is
    # never referenced by any student window -- resolve_week still resolves it, every upload,
    # since it's a standing instructor setting that needs to be checkable before Solve.
    entry = PlaceEntry(
        place_id="ChIJ_meeting_fake_id", address="טבנקין 37, תל אביב",
        aliases=(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME,),
    )
    provider = FakeProvider(place_details_result=GeoResult(lat=32.08, lng=34.78))
    places = {normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME): entry}
    student = _student_with_windows(windows=(HOME_WINDOW,))

    _homes, place_texts = resolve_week(provider, [student], places)
    location = internal_test_meeting_point_location(place_texts)

    assert location == Location(Place.MALL, key=f"place:{entry.place_id}", verified=True)
    week = WeekRouting()
    sync_week_coordinates(week, _homes, place_texts)
    assert week.coordinates[location.key] == (32.08, 34.78)


def test_internal_test_meeting_point_not_in_places_list_is_none():
    provider = FakeProvider(place_details_result=GeoResult(lat=32.08, lng=34.78))
    student = _student_with_windows(windows=(HOME_WINDOW,))
    _homes, place_texts = resolve_week(provider, [student], {})
    assert internal_test_meeting_point_location(place_texts) is None


def test_school_text_matches_the_places_list_after_normalizing():
    provider = FakeProvider(place_details_result=GeoResult(lat=32.0558, lng=34.8175))
    places = {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}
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

    result = _exact_result()
    expected_key = f"home:{result.lat:.5f},{result.lng:.5f}"
    assert first == second == Location(Place.HOME, key=expected_key, verified=True)
    assert provider.geocode_calls == [ADDRESS]  # only one call despite two lookups


def test_mall_shared_by_two_students_is_resolved_once():
    provider = RecordingProvider(
        place_details_by_id={MALL_ENTRY.place_id: GeoResult(lat=32.1004, lng=34.8266)},
    )
    places = {MALL_ENTRY_KEY: MALL_ENTRY}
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
    places = {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}
    week = build_location_for(provider, [], places)
    student1 = Student(id="S1", name="A", row=2, windows=(), school_text=SCHOOL_TEXT)
    student2 = Student(id="S2", name="B", row=3, windows=(), school_text=SCHOOL_TEXT)

    week.location_for(student1, Place.SCHOOL)
    week.location_for(student2, Place.SCHOOL)

    assert provider.place_details_calls == [SCHOOL_ENTRY.place_id]


def test_school_with_two_different_spellings_across_students_is_resolved_once():
    """The cache must key by the resolved place_id, not by each student's own spelling (SPEC
    §5.2 aliases) -- otherwise every new spelling pays for its own place_details call."""
    import dataclasses

    other_spelling = "תיכון בליך, רמת גן"
    entry_with_two_aliases = dataclasses.replace(
        SCHOOL_ENTRY, aliases=(SCHOOL_TEXT, other_spelling),
    )
    provider = RecordingProvider(
        place_details_by_id={SCHOOL_ENTRY.place_id: GeoResult(lat=32.0558, lng=34.8175)},
    )
    places = {
        SCHOOL_ENTRY_KEY: entry_with_two_aliases,
        normalize(other_spelling): entry_with_two_aliases,
    }
    week = build_location_for(provider, [], places)
    student1 = Student(id="S1", name="A", row=2, windows=(), school_text=SCHOOL_TEXT)
    student2 = Student(id="S2", name="B", row=3, windows=(), school_text=other_spelling)

    week.location_for(student1, Place.SCHOOL)
    week.location_for(student2, Place.SCHOOL)

    assert provider.place_details_calls == [SCHOOL_ENTRY.place_id]  # one call, not two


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


# --- candidate_location_pairs / build_travel_minutes --------------------------------------


def _candidate(day, pickup, drop, student_id="S1", lesson_type=LessonType.STANDARD):
    return Candidate(
        student_id=student_id, lesson_type=lesson_type, day=day, pickup=pickup, drop=drop,
        duration=60, earliest_start=480, latest_start=600,
    )


HOME_A = Location(Place.HOME, key="home:A")
HOME_B = Location(Place.HOME, key="home:B")
MALL = Location(Place.MALL, key="place:mall")


def test_candidate_location_pairs_groups_by_day():
    candidates = [
        _candidate(0, pickup=HOME_B, drop=HOME_A),
        _candidate(1, pickup=HOME_A, drop=HOME_B),
    ]
    pairs = candidate_location_pairs(candidates)
    assert set(pairs) == {0, 1}
    assert pairs[0] == ([HOME_A], [HOME_B])
    assert pairs[1] == ([HOME_B], [HOME_A])


def test_candidate_location_pairs_dedupes_by_location_key():
    candidates = [
        _candidate(0, pickup=HOME_B, drop=HOME_A, student_id="S1"),
        _candidate(0, pickup=HOME_B, drop=HOME_A, student_id="S2"),  # same locations, new student
        _candidate(0, pickup=MALL, drop=HOME_A),
    ]
    origins, destinations = candidate_location_pairs(candidates)[0]
    assert origins == [HOME_A]  # HOME_A is the drop point for all three -- one entry
    assert destinations == [HOME_B, MALL]


class RecordingMatrixProvider:
    """matrix_rect() stand-in: a deterministic duration per coordinate pair, recording shape."""

    def __init__(self):
        self.calls: list[tuple[list, list]] = []

    def matrix_rect(self, origins, destinations):
        self.calls.append((list(origins), list(destinations)))
        durations = [[(abs(o[0] - d[0]) + abs(o[1] - d[1])) * 600 for d in destinations]
                     for o in origins]
        return MatrixResult(durations_s=durations, distances_m=None,
                            snapped_m=[None] * len(origins), elapsed_s=0.0)

    def geocode(self, text):
        raise NotImplementedError

    def place_details(self, place_id):
        raise NotImplementedError

    def matrix(self, points):
        raise NotImplementedError


def _week_with_coordinates(coordinates: dict) -> WeekRouting:
    week = WeekRouting()
    week.coordinates.update(coordinates)
    return week


def test_build_travel_minutes_requests_one_rectangle_for_the_whole_week():
    candidates = [
        _candidate(0, pickup=HOME_B, drop=HOME_A),
        _candidate(1, pickup=HOME_A, drop=HOME_B),
    ]
    week = _week_with_coordinates({"home:A": (32.0, 34.8), "home:B": (32.01, 34.81)})
    provider = RecordingMatrixProvider()

    build_travel_minutes(provider, week, candidates)

    # Batched once for the whole week, not once per day (re-bills recurring locations less --
    # a day-based split was tried and reverted, SPEC §9/2026-12-20: worse on the real fixture).
    assert len(provider.calls) == 1
    origins, destinations = provider.calls[0]
    assert len(origins) == 2
    assert len(destinations) == 2


def test_build_travel_minutes_converts_seconds_to_minutes_raw_and_unscaled():
    candidates = [_candidate(0, pickup=HOME_B, drop=HOME_A)]
    week = _week_with_coordinates({"home:A": (32.0, 34.8), "home:B": (32.0, 34.81)})
    provider = RecordingMatrixProvider()

    travel_minutes = build_travel_minutes(provider, week, candidates)

    expected_seconds = abs(34.8 - 34.81) * 600
    assert travel_minutes(HOME_A, HOME_B) == pytest.approx(expected_seconds / 60)


def test_build_travel_minutes_returns_none_for_a_pair_outside_every_day():
    candidates = [_candidate(0, pickup=HOME_B, drop=HOME_A)]
    week = _week_with_coordinates({"home:A": (32.0, 34.8), "home:B": (32.0, 34.81)})
    provider = RecordingMatrixProvider()

    travel_minutes = build_travel_minutes(provider, week, candidates)

    assert travel_minutes(MALL, HOME_A) is None


def test_missing_travel_pair_count_counts_only_none_values():
    """SPEC §7/§9 (added 2026-12-11, instructor report): a pair the matrix call covered but
    couldn't return a duration for -- not pairs never requested at all, which simply aren't in
    `drive_times` yet."""
    week = WeekRouting()
    week.drive_times[("home:A", "home:B")] = 5.0
    week.drive_times[("home:B", "home:A")] = None
    week.drive_times[("home:A", "mall")] = None
    assert missing_travel_pair_count(week) == 2


def test_missing_travel_pair_count_is_zero_when_nothing_is_missing():
    week = WeekRouting()
    week.drive_times[("home:A", "home:B")] = 5.0
    assert missing_travel_pair_count(week) == 0


def test_build_travel_minutes_skips_the_call_when_everything_is_already_known():
    candidates = [_candidate(0, pickup=HOME_B, drop=HOME_A)]
    week = _week_with_coordinates({"home:A": (32.0, 34.8), "home:B": (32.0, 34.81)})
    week.drive_times[("home:A", "home:B")] = 5.0  # already known from an earlier call
    provider = RecordingMatrixProvider()

    build_travel_minutes(provider, week, candidates)

    assert provider.calls == []  # nothing new needed, nothing requested


def test_a_location_recurring_on_several_days_is_billed_once_not_once_per_day():
    """The whole reason for week-wide (not per-day) batching: a location recurring across days
    with different partners each time must not be re-requested for each day it appears."""
    candidates = [
        _candidate(0, pickup=HOME_B, drop=HOME_A),
        _candidate(1, pickup=MALL, drop=HOME_A),  # HOME_A recurs as a drop point on day 1
    ]
    week = _week_with_coordinates({
        "home:A": (32.0, 34.8), "home:B": (32.01, 34.81), "place:mall": (32.02, 34.82),
    })
    provider = RecordingMatrixProvider()

    build_travel_minutes(provider, week, candidates)

    assert len(provider.calls) == 1
    origins, _destinations = provider.calls[0]
    assert len(origins) == 1  # HOME_A requested once, not once per day it recurs


def test_a_second_build_travel_minutes_call_with_the_same_candidates_makes_no_provider_calls():
    """Reuse across re-solves (SPEC M3.5): a WeekRouting already holding this week's drive
    times costs nothing further on a second solve with the same candidate set."""
    candidates = [_candidate(0, pickup=HOME_B, drop=HOME_A)]
    week = _week_with_coordinates({"home:A": (32.0, 34.8), "home:B": (32.0, 34.81)})
    provider = RecordingMatrixProvider()

    build_travel_minutes(provider, week, candidates)
    assert len(provider.calls) == 1

    build_travel_minutes(provider, week, candidates)  # a second solve, same WeekRouting
    assert len(provider.calls) == 1  # unchanged: nothing new to fetch


# --- Fixture integration (mocked provider, no network) -------------------------------------


def test_fixture_routing_pipeline_schedules_students_and_uses_far_fewer_elements_than_a_full_matrix(
    monkeypatch,
):
    """End-to-end: real parsed fixture -> build_location_for -> solver.build_candidates ->
    build_travel_minutes -> solve(), entirely behind a mocked provider (no network). Reports the
    week-wide rectangular element count against a full NxN matrix over every distinct location in
    the week, backing SPEC M3.5's quota estimate."""
    import zlib

    from scheduler.geo_quality import Verdict
    from scheduler.parser import parse_workbook
    from scheduler.solver import build_candidates, solve

    # classify_home is geo_quality's own job (tested in test_geo_quality.py); here every
    # synthetic address is simply treated as OK, so this test can focus on the routing wiring.
    monkeypatch.setattr(
        "scheduler.routing.classify_home", lambda address, results: Verdict("OK"),
    )

    def synthetic_point(key: str) -> tuple[float, float]:
        digest = zlib.crc32(key.encode())
        return (32.0 + (digest % 1000) / 10000, 34.8 + ((digest // 1000) % 1000) / 10000)

    class FixtureProvider:
        def __init__(self):
            self.matrix_calls: list[tuple[int, int]] = []

        def geocode(self, text):
            return [GeoResult(lat=synthetic_point(text)[0], lng=synthetic_point(text)[1])]

        def place_details(self, place_id):
            lat, lng = synthetic_point(place_id)
            return GeoResult(lat=lat, lng=lng, place_id=place_id)

        def matrix_rect(self, origins, destinations):
            self.matrix_calls.append((len(origins), len(destinations)))
            durations = [
                [(abs(o[0] - d[0]) + abs(o[1] - d[1])) * 36000 for d in destinations]
                for o in origins
            ]
            return MatrixResult(durations_s=durations, distances_m=None,
                                snapped_m=[None] * len(origins), elapsed_s=0.0)

        def matrix(self, points):
            raise NotImplementedError

    parsed = parse_workbook(
        __import__("pathlib").Path(__file__).parent / "fixtures" / "sample_week_anonymized.xlsx",
    )
    distinct_schools = {s.school_text for s in parsed.students if s.school_text}
    places = {
        normalize(text): PlaceEntry(
            place_id=f"place_id:{normalize(text)}", address="", aliases=(text,),
        )
        for text in distinct_schools
    }
    places[normalize(MALL_DISPLAY_NAME)] = PlaceEntry(
        place_id=f"place_id:{normalize(MALL_DISPLAY_NAME)}", address="",
        aliases=(MALL_DISPLAY_NAME,),
    )

    provider = FixtureProvider()
    week = build_location_for(provider, parsed.students, places)
    settings = _settings(working_hours={day: DayHours(7 * 60, 21 * 60) for day in range(6)})

    candidates = build_candidates(parsed, settings, week.location_for)
    travel_minutes = build_travel_minutes(provider, week, candidates)
    result = solve(parsed, settings, travel_minutes, week.location_for)

    assert len(result.schedule.lessons) > 0

    full_matrix_elements = len(week.coordinates) ** 2
    week_wide_elements = week.matrix_elements_used
    # A strict per-day batching was tried and reverted (SPEC §9, 2026-12-20, instructor report):
    # even with a cache shared across days, it still re-bills a location recurring across days
    # with a different partner each time, measured *worse* than this week-wide rectangle on
    # this same fixture (597 vs. 462) -- a rectangle-only API can't request individual cells, so
    # splitting into several smaller rectangles doesn't generally beat one bounding rectangle.
    assert week_wide_elements < full_matrix_elements
    print(  # noqa: T201 -- the whole point of this test is to report these two numbers
        f"\nfixture routing: {len(week.coordinates)} distinct locations, "
        f"full matrix would be {full_matrix_elements} elements, "
        f"week-wide rectangle used {week_wide_elements} elements "
        f"({week_wide_elements / full_matrix_elements:.0%} of a full matrix), "
        f"{len(provider.matrix_calls)} matrix_rect call(s), "
        f"scheduled {len(result.schedule.lessons)}/{len(parsed.students)}",
    )


# --- Eager resolution with repair state (SPEC §8, H5) --------------------------------------


def _student_with_windows(student_id="S1", home_address=ADDRESS, school_text=None, windows=()):
    return Student(
        id=student_id, name="Student", row=2, windows=windows,
        home_address=home_address, school_text=school_text,
    )


HOME_WINDOW = Window(day=0, start=480, end=600, places=(Place.HOME,))
SCHOOL_WINDOW = Window(day=0, start=480, end=600, places=(Place.SCHOOL,))
MALL_WINDOW = Window(day=0, start=480, end=600, places=(Place.MALL,))


# --- geocode_home -----------------------------------------------------------------------


def test_geocode_home_ok_result():
    result = _exact_result()
    resolution = geocode_home(FakeProvider([result]), _student())
    assert resolution.status == "verified"
    assert resolution.outcome == "OK"
    expected_key = f"home:{result.lat:.5f},{result.lng:.5f}"
    assert resolution.location() == Location(Place.HOME, key=expected_key, verified=True)


def test_geocode_home_flagged_result_status_and_location():
    flagged = _exact_result(granularity="GEOMETRIC_CENTER")
    resolution = geocode_home(FakeProvider([flagged]), _student())
    assert resolution.status == "flagged"
    location = resolution.location()
    assert location is not None and location.verified is False


def test_geocode_home_no_result_is_failed_with_no_location():
    resolution = geocode_home(FakeProvider([]), _student())
    assert resolution.status == "failed"
    assert resolution.location() is None


def test_geocode_home_missing_address_is_failed_without_calling_the_provider():
    class ExplodingProvider(FakeProvider):
        def geocode(self, text):
            raise AssertionError("should not be called for a missing address")

    resolution = geocode_home(ExplodingProvider(), _student(home_address=None))
    assert resolution.outcome == "NO_ADDRESS"
    assert resolution.status == "failed"


def test_geocode_home_provider_error_is_failed_not_a_raise():
    resolution = geocode_home(FakeProvider(geocode_error=GeoError("NETWORK")), _student())
    assert resolution.outcome == "ERROR"
    assert resolution.status == "failed"


@pytest.mark.parametrize("category", ["AUTH", "RATE_LIMIT", "QUOTA_LOCAL"])
def test_geocode_home_provider_wide_errors_raise_instead_of_one_students_own_failure(category):
    """SPEC §9, 2026-12-19/2026-12-20 (instructor reports): a rejected key, a 429, or the app's
    own local daily cap are the *provider's* problem, never this one student's -- re-raised so
    the caller shows one banner instead of flagging every student as individually unresolved."""
    with pytest.raises(GeoError):
        geocode_home(FakeProvider(geocode_error=GeoError(category)), _student())


@pytest.mark.parametrize("category", ["AUTH", "RATE_LIMIT", "QUOTA_LOCAL"])
def test_geocode_place_text_provider_wide_errors_raise_too(category):
    provider = FakeProvider(place_details_error=GeoError(category))
    places = {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}
    with pytest.raises(GeoError):
        geocode_place_text(provider, places, SCHOOL_TEXT, Place.SCHOOL)


def test_geocode_home_keeps_at_most_three_candidates():
    results = [_exact_result(lat=32.0 + i / 1000) for i in range(5)]
    resolution = geocode_home(FakeProvider(results), _student())
    assert len(resolution.candidates) == 3


def test_geocode_home_edit_and_retry_uses_the_new_address_not_the_students():
    class AssertingProvider(FakeProvider):
        def geocode(self, text):
            assert text == "new address"  # the edited text, not _student()'s own ADDRESS
            return [_exact_result()]

    resolution = geocode_home(AssertingProvider(), _student(), address="new address")
    assert len(resolution.candidates) == 1


def test_geocode_home_retries_with_the_students_original_city_when_the_edit_has_none():
    # ADDRESS ("ביאליק 42, רמת גן") is the student's own export text; the edit below is a bare
    # street with no city of its own, and the first (city-less) query comes back empty.
    provider = RecordingProvider(geocode_by_address={
        "שינסקי 7": [],
        "שינסקי 7, רמת גן": [_exact_result(street="שינסקי", housenumber="7")],
    })
    resolution = geocode_home(provider, _student(), address="שינסקי 7")

    assert provider.geocode_calls == ["שינסקי 7", "שינסקי 7, רמת גן"]
    assert resolution.outcome == "OK"
    assert resolution.status == "verified"


def test_geocode_home_retry_is_classified_against_the_retried_text():
    # Same as above, but the retry result's city would fail WRONG_CITY if judged against the
    # original (city-less) query instead of the text actually sent for it.
    provider = RecordingProvider(geocode_by_address={
        "שינסקי 7": [],
        "שינסקי 7, רמת גן": [_exact_result(street="שינסקי", housenumber="7", locality="רמת גן")],
    })
    resolution = geocode_home(provider, _student(), address="שינסקי 7")
    assert resolution.outcome == "OK"


def test_geocode_home_no_retry_when_the_edit_already_has_a_city():
    class ExplodingProvider(FakeProvider):
        calls = 0

        def geocode(self, text):
            ExplodingProvider.calls += 1
            if ExplodingProvider.calls > 1:
                raise AssertionError("should not retry: the edited text already has a city")
            return []

    resolution = geocode_home(ExplodingProvider(), _student(), address="שינסקי 7, חולון")
    assert resolution.outcome == "NO_RESULT"


def test_geocode_home_no_retry_when_the_students_own_address_also_has_no_city():
    class ExplodingProvider(FakeProvider):
        calls = 0

        def geocode(self, text):
            ExplodingProvider.calls += 1
            if ExplodingProvider.calls > 1:
                raise AssertionError("should not retry: no city to retry with, from either side")
            return []

    resolution = geocode_home(
        ExplodingProvider(), _student(home_address="ללא עיר 5"), address="שינסקי 7",
    )
    assert resolution.outcome == "NO_RESULT"


def test_geocode_home_retry_that_also_comes_back_empty_stays_no_result():
    provider = RecordingProvider(geocode_by_address={
        "שינסקי 7": [], "שינסקי 7, רמת גן": [],
    })
    resolution = geocode_home(provider, _student(), address="שינסקי 7")
    assert resolution.outcome == "NO_RESULT"
    assert resolution.candidates == ()


def test_geocode_home_no_retry_for_the_initial_lookup_not_just_edits():
    # `address=None` (the initial, not-yet-edited lookup) must never retry either -- only an
    # explicit edit (SPEC §8) does, since retrying the very first lookup silently would hide a
    # genuinely incomplete export address instead of flagging it for the instructor to fix.
    class ExplodingProvider(FakeProvider):
        calls = 0

        def geocode(self, text):
            ExplodingProvider.calls += 1
            if ExplodingProvider.calls > 1:
                raise AssertionError("should not retry the initial (non-edit) lookup")
            return []

    resolution = geocode_home(ExplodingProvider(), _student(home_address="שינסקי 7"))
    assert resolution.outcome == "NO_RESULT"


# --- HomeResolution repair state -----------------------------------------------------------


def test_only_city_level_candidates_true_when_every_candidate_is_locality():
    resolution = HomeResolution(
        student_id="S1", outcome="FLAGGED",
        candidates=(_exact_result(layer="locality"),),
    )
    assert resolution.only_city_level_candidates is True


def test_only_city_level_candidates_false_when_a_street_address_candidate_exists():
    resolution = HomeResolution(
        student_id="S1", outcome="FLAGGED",
        candidates=(_exact_result(layer="locality"), _exact_result(layer="address")),
    )
    assert resolution.only_city_level_candidates is False


def test_only_city_level_candidates_false_when_there_are_no_candidates_at_all():
    resolution = HomeResolution(student_id="S1", outcome="NO_RESULT")
    assert resolution.only_city_level_candidates is False


def test_home_resolution_pin_takes_priority_and_is_verified():
    resolution = HomeResolution(student_id="S1", outcome="WRONG", pin=(32.07, 34.80))
    assert resolution.status == "pinned"
    location = resolution.location()
    assert location is not None and location.verified is True
    assert resolution.resolved_coordinates == (32.07, 34.80)


def test_home_resolution_selected_candidate_is_verified():
    candidates = (_exact_result(lat=1.0), _exact_result(lat=2.0), _exact_result(lat=3.0))
    resolution = HomeResolution(
        student_id="S1", outcome="FLAGGED", candidates=candidates, selected_index=1,
    )
    assert resolution.status == "verified"
    assert resolution.resolved_coordinates == (2.0, candidates[1].lng)


def test_home_resolution_override_wins_over_everything_and_is_verified():
    resolution = HomeResolution(student_id="S1", outcome="NO_RESULT", overridden=True)
    assert resolution.status == "overridden"
    location = resolution.location()
    assert location is not None and location.verified is True


# --- geocode_place_text / PlaceResolution --------------------------------------------------


def test_geocode_place_text_found_is_verified():
    provider = FakeProvider(place_details_result=GeoResult(lat=32.0558, lng=34.8175))
    resolution = geocode_place_text(
        provider, {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}, SCHOOL_TEXT, Place.SCHOOL,
    )
    assert resolution.status == "verified"
    assert resolution.location() == Location(
        Place.SCHOOL, key=f"place:{SCHOOL_ENTRY.place_id}", verified=True,
    )


def test_geocode_place_text_not_in_the_list_is_unresolved():
    resolution = geocode_place_text(FakeProvider(), {}, "בית ספר לא ידוע", Place.SCHOOL)
    assert resolution.status == "unresolved"
    assert resolution.location() is None


def test_geocode_place_text_place_details_failure_is_unresolved():
    provider = FakeProvider(place_details_error=GeoError("NETWORK"))
    resolution = geocode_place_text(
        provider, {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}, SCHOOL_TEXT, Place.SCHOOL,
    )
    assert resolution.status == "unresolved"
    assert resolution.location() is None


# --- pin_is_in_service_area ---------------------------------------------------------------


def test_pin_inside_the_service_area():
    assert pin_is_in_service_area(32.07, 34.80) is True


def test_pin_outside_the_service_area():
    assert pin_is_in_service_area(31.5, 34.80) is False


# --- resolve_week -------------------------------------------------------------------------


def test_resolve_week_resolves_only_referenced_places():
    provider = FakeProvider([_exact_result()])
    student = _student_with_windows(windows=(HOME_WINDOW,))
    homes, place_texts = resolve_week(provider, [student], {})
    assert "S1" in homes
    # No SCHOOL/MALL window -- nothing to resolve there, except the internal test's meeting
    # point (SPEC §6.7/§8), always resolved regardless of this week's roster.
    assert set(place_texts) == {normalize(INTERNAL_TEST_MEETING_POINT_DISPLAY_NAME)}


def test_resolve_week_resolves_home_for_a_student_with_only_school_windows():
    """Home is also a drop-off (A1/A2): a STANDARD picked up at school ends at home, so a
    student with no literal "home" window still needs their home resolved -- missed before
    this was fixed (confirmed on real data: such a student's home was never geocoded at all,
    not merely flagged)."""
    provider = FakeProvider(
        geocode_results=[_exact_result()], place_details_result=GeoResult(lat=32.0, lng=34.8),
    )
    student = _student_with_windows(school_text=SCHOOL_TEXT, windows=(SCHOOL_WINDOW,))
    homes, _place_texts = resolve_week(provider, [student], {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY})
    assert "S1" in homes


def test_resolve_week_resolves_home_for_a_student_with_only_mall_windows():
    """A DOUBLE picked up at the mall also ends at home (A1/A2)."""
    provider = FakeProvider(
        geocode_results=[_exact_result()], place_details_result=GeoResult(lat=32.0, lng=34.8),
    )
    student = _student_with_windows(windows=(MALL_WINDOW,))
    homes, _place_texts = resolve_week(provider, [student], {MALL_ENTRY_KEY: MALL_ENTRY})
    assert "S1" in homes


def test_resolve_week_skips_a_student_with_no_windows_at_all():
    class ExplodingProvider(FakeProvider):
        def geocode(self, text):
            raise AssertionError("a student with no windows can never have a schedulable "
                                 "lesson -- their home should not be geocoded either")

    student = _student_with_windows(windows=())
    homes, _place_texts = resolve_week(ExplodingProvider(), [student], {})
    assert homes == {}


def test_resolve_week_dedupes_a_school_shared_by_two_students():
    class CountingProvider(FakeProvider):
        def __init__(self):
            super().__init__(place_details_result=GeoResult(lat=32.0558, lng=34.8175))
            self.calls = 0

        def place_details(self, place_id):
            self.calls += 1
            return super().place_details(place_id)

    provider = CountingProvider()
    students = [
        _student_with_windows("S1", school_text=SCHOOL_TEXT, windows=(SCHOOL_WINDOW,)),
        _student_with_windows("S2", school_text=SCHOOL_TEXT, windows=(SCHOOL_WINDOW,)),
    ]
    homes, place_texts = resolve_week(provider, students, {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY})
    # Still only 1 call: the meeting point (§6.7) is always *attempted*, but isn't in this
    # places dict, so geocode_place_text skips it without a provider call -- same as a school
    # text with no matching Places entry.
    assert provider.calls == 1
    assert len(place_texts) == 2  # the shared school, plus the unresolved meeting-point entry


def test_resolve_week_resolves_the_mall_once_for_every_student_referencing_it():
    provider = FakeProvider(place_details_result=GeoResult(lat=32.1004, lng=34.8266))
    students = [
        _student_with_windows("S1", windows=(MALL_WINDOW,)),
        _student_with_windows("S2", windows=(MALL_WINDOW,)),
    ]
    homes, place_texts = resolve_week(provider, students, {MALL_ENTRY_KEY: MALL_ENTRY})
    assert len(place_texts) == 2  # the mall, plus the unresolved meeting-point entry
    assert next(iter(place_texts.values())).kind == Place.MALL


# --- week_routing_from_resolutions / sync_week_coordinates ---------------------------------


def test_week_routing_location_for_reads_live_from_the_resolution_dicts():
    homes = {"S1": HomeResolution(student_id="S1", outcome="NO_RESULT")}
    place_texts = {}
    week = week_routing_from_resolutions(homes, place_texts)
    student = _student_with_windows(windows=(HOME_WINDOW,))

    assert week.location_for(student, Place.HOME) is None  # failed, no override yet

    homes["S1"].overridden = True  # a repair action mutating the dict in place

    assert week.location_for(student, Place.HOME) is not None  # picked up without rebuilding


def test_sync_week_coordinates_rebuilds_coordinates_and_clears_drive_times():
    homes = {
        "S1": HomeResolution(
            student_id="S1", outcome="OK", candidates=(_exact_result(lat=32.05, lng=34.81),),
        ),
    }
    week = week_routing_from_resolutions(homes, {})
    stale_key = homes["S1"].location().key
    week.drive_times[(stale_key, stale_key)] = 5.0  # stale, from before a repair

    homes["S1"].pin = (32.07, 34.80)  # the repair: a pin replaces the geocoded result -- a new
    # location identity too, since the key is coordinate-derived (SPEC §9, 2026-12-20)
    sync_week_coordinates(week, homes, {})

    assert week.coordinates[homes["S1"].location().key] == (32.07, 34.80)
    assert stale_key not in week.coordinates
    assert week.drive_times == {}


def test_sync_week_coordinates_only_drops_drive_times_touching_the_changed_location():
    """SPEC §9, narrowed 2026-12-20 (instructor report: fixing one flagged address used to
    force a full matrix re-fetch for every pair, not just the pairs involving that one address)
    -- a pair between two *other* students, uninvolved in the repair, must survive it; only the
    pair touching the repaired student's own old location is dropped."""
    homes = {
        "S1": HomeResolution(
            student_id="S1", outcome="OK", candidates=(_exact_result(lat=32.05, lng=34.81),),
        ),
        "S2": HomeResolution(
            student_id="S2", outcome="OK", candidates=(_exact_result(lat=32.09, lng=34.79),),
        ),
        "S3": HomeResolution(
            student_id="S3", outcome="OK", candidates=(_exact_result(lat=32.11, lng=34.77),),
        ),
    }
    week = week_routing_from_resolutions(homes, {})
    key1 = homes["S1"].location().key
    key2, key3 = homes["S2"].location().key, homes["S3"].location().key
    week.drive_times[(key1, key2)] = 7.0  # involves the student about to be repaired
    week.drive_times[(key2, key3)] = 9.0  # unrelated to the repair

    homes["S1"].pin = (32.07, 34.80)  # only S1's home is repaired
    sync_week_coordinates(week, homes, {})

    assert (key1, key2) not in week.drive_times  # S1's own old pair is gone
    assert week.drive_times[(key2, key3)] == 9.0  # S2/S3's pair survives untouched
    assert week.coordinates[key2] == (32.09, 34.79)
    assert week.coordinates[key3] == (32.11, 34.77)


# --- End-to-end: a school-only student needs a verified home too --------------------------


class _FakeProviderWithMatrix(FakeProvider):
    """FakeProvider plus a trivial matrix_rect(), for the two end-to-end tests below that
    actually run build_travel_minutes (FakeProvider itself has no matrix_rect -- only
    RecordingMatrixProvider does, which in turn has no geocode()/place_details())."""

    def matrix_rect(self, origins, destinations):
        durations = [[60.0 for _ in destinations] for _ in origins]
        return MatrixResult(durations_s=durations, distances_m=None,
                            snapped_m=[None] * len(origins), elapsed_s=0.0)


def test_school_only_student_is_scheduled_school_to_home_once_home_is_verified():
    provider = _FakeProviderWithMatrix(
        geocode_results=[_exact_result()], place_details_result=GeoResult(lat=32.0, lng=34.8),
    )
    places = {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}
    student = _student_with_windows(school_text=SCHOOL_TEXT, windows=(SCHOOL_WINDOW,))
    homes, place_texts = resolve_week(provider, [student], places)
    week = week_routing_from_resolutions(homes, place_texts)
    parsed = ParseResult(students=[student], issues=[])
    settings = Settings(working_hours={0: DayHours(0, 24 * 60)})

    candidates = build_candidates(parsed, settings, week.location_for)
    travel_minutes = build_travel_minutes(provider, week, candidates)
    result = solve(parsed, settings, travel_minutes, week.location_for)

    assert len(result.schedule.lessons) == 1
    lesson = result.schedule.lessons[0]
    assert (lesson.pickup.place, lesson.drop.place) == (Place.SCHOOL, Place.HOME)


def test_school_only_student_is_unscheduled_when_home_fails_to_resolve():
    provider = _FakeProviderWithMatrix(
        geocode_results=[], place_details_result=GeoResult(lat=32.0, lng=34.8),
    )  # geocode_results=[] -- home resolution fails (NO_RESULT), same as a bad address
    places = {SCHOOL_ENTRY_KEY: SCHOOL_ENTRY}
    student = _student_with_windows(school_text=SCHOOL_TEXT, windows=(SCHOOL_WINDOW,))
    homes, place_texts = resolve_week(provider, [student], places)
    week = week_routing_from_resolutions(homes, place_texts)
    parsed = ParseResult(students=[student], issues=[])
    settings = Settings(working_hours={0: DayHours(0, 24 * 60)})

    candidates = build_candidates(parsed, settings, week.location_for)
    travel_minutes = build_travel_minutes(provider, week, candidates)
    result = solve(parsed, settings, travel_minutes, week.location_for)

    assert len(result.schedule.lessons) == 0
    assert [(u.student_id, u.reason) for u in result.unscheduled] == [
        ("S1", "ADDRESS_MISSING_OR_FAILED"),
    ]
