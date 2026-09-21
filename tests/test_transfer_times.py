"""scripts/transfer_times.py: each student's shortest transfers, for calibration."""

import importlib.util
from pathlib import Path

import pytest

from scheduler.geo_quality import split_address
from scheduler.parser import parse_workbook
from test_google_spike import providers  # fake Google and ORS servers

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("transfer_times",
                                              ROOT / "scripts" / "transfer_times.py")
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)

LABELS = ["mall", "S001", "S002", "S003", "S004"]
#             mall  S001 S002 S003 S004   (seconds; row = from, column = to)
MATRIX = [[0, 600, 660, 720, 780],
          [540, 0, 240, 300, 420],
          [600, 180, 0, 360, 120],
          [660, 330, 390, 0, 210],
          [720, 450, 150, 270, 0]]


def rows_by_student(**kwargs):
    return {r["student"]: r for r in tool.shortest_transfers(LABELS, MATRIX, **kwargs)}


def test_each_student_gets_their_three_shortest_transfers_to_other_homes():
    rows = rows_by_student()
    assert [(o, m) for o, m in rows["S001"]["shortest"]] == [("S002", 4.0), ("S003", 5.0),
                                                              ("S004", 7.0)]
    assert [o for o, _ in rows["S002"]["shortest"]] == ["S004", "S001", "S003"]


def test_the_mall_is_never_ranked_as_a_home_and_is_reported_separately():
    rows = rows_by_student()
    assert all("mall" not in [o for o, _ in r["shortest"]] for r in rows.values())
    assert (rows["S001"]["to_mall"], rows["S001"]["from_mall"]) == (9.0, 10.0)
    assert "mall" not in rows


def test_fewer_than_three_other_homes_gives_fewer_entries():
    rows = {r["student"]: r for r in tool.shortest_transfers(
        ["mall", "S001", "S002"], [[0, 60, 60], [60, 0, 120], [60, 120, 0]])}
    assert [o for o, _ in rows["S001"]["shortest"]] == ["S002"]


def test_k_is_adjustable():
    rows = rows_by_student(k=1)
    assert len(rows["S003"]["shortest"]) == 1


def test_travel_time_scale_multiplies_every_time():
    plain, scaled = rows_by_student(), rows_by_student(scale=1.5)
    for student in plain:
        for (_, a), (_, b) in zip(plain[student]["shortest"], scaled[student]["shortest"],
                                  strict=True):
            assert b == pytest.approx(a * 1.5)
    assert scaled["S001"]["to_mall"] == pytest.approx(9.0 * 1.5)


def test_scaling_can_change_which_transfers_are_within_the_target():
    within = lambda rows: [m <= 7 for _, m in rows["S001"]["shortest"]]  # noqa: E731
    assert within(rows_by_student()) == [True, True, True]
    assert within(rows_by_student(scale=1.5)) == [True, False, False]  # 6.0, 7.5, 10.5


def test_missing_times_are_skipped_and_ties_break_by_label():
    matrix = [[0, 60, 60, 60], [60, 0, None, 300], [60, 300, 0, 300], [60, 300, 300, 0]]
    rows = {r["student"]: r for r in tool.shortest_transfers(["mall", "S001", "S002", "S003"],
                                                             matrix)}
    assert [o for o, _ in rows["S001"]["shortest"]] == ["S003"]
    assert [o for o, _ in rows["S002"]["shortest"]] == ["S001", "S003"]


# --- End to end against the fake Google server --------------------------------------------


def run(tmp_path, capsys, argv=()):
    google, _, calls = providers(tmp_path)
    result = tool.main(list(argv), provider=google)
    return result, calls, capsys.readouterr().out


def test_prints_a_line_per_located_student_with_ids_and_minutes_only(tmp_path, capsys):
    result, calls, printed = run(tmp_path, capsys)
    assert len(result["rows"]) == 25
    assert result["not_located"] == []
    assert printed.count("\nS0") >= 25
    homes = [s.home_address for s in parse_workbook(tool.spike.base.FIXTURE).students]
    assert not any(split_address(h)[0] in printed for h in homes)
    assert "google-spike-key" not in printed
    assert calls["geocode"] == 25 and calls["places"] == 1  # 25 homes and the mall
    assert calls["routes_elements"] == 26 * 26


def test_the_scale_is_applied_and_shown(tmp_path, capsys):
    plain, _, _ = run(tmp_path / "a", capsys)
    scaled, _, printed = run(tmp_path / "b", capsys, ["--scale", "2.0"])
    assert "travel_time_scale = 2.0" in printed
    first_plain = plain["rows"][0]["shortest"][0][1]
    first_scaled = scaled["rows"][0]["shortest"][0][1]
    assert first_scaled == pytest.approx(first_plain * 2)


def test_a_rerun_uses_the_cache_only(tmp_path, capsys):
    run(tmp_path, capsys)
    _, calls, _ = run(tmp_path, capsys)
    assert calls == {"geocode": 0, "places": 0, "routes": 0, "routes_elements": 0, "ors": 0}


def test_students_without_an_exact_location_are_listed_not_dropped(tmp_path, capsys):
    google, _, _ = providers(tmp_path)
    fixture_students = [s.id for s in parse_workbook(tool.spike.base.FIXTURE).students]
    real_lookup = tool.spike.lookup

    def failing(provider, kind, text):
        results, error, network, seconds = real_lookup(provider, kind, text)
        if kind == "geocode" and text.startswith("ביאליק"):  # one home cannot be located
            return [], error, network, seconds
        return results, error, network, seconds

    tool.spike.lookup = failing
    try:
        result = tool.main([], provider=google)
    finally:
        tool.spike.lookup = real_lookup
    printed = capsys.readouterr().out
    assert len(result["not_located"]) >= 1
    assert set(result["not_located"]) <= set(fixture_students)
    assert "not located exactly" in printed
    for student in result["not_located"]:
        assert student in printed
