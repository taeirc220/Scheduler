"""Tests for the monthly Routes matrix element counter (SPEC §9, added 2026-12-20)."""

from datetime import UTC, datetime

from scheduler.matrix_usage import (
    FREE_MONTHLY_CAP,
    MatrixUsage,
    load_matrix_usage,
    record_matrix_elements,
    save_matrix_usage,
)

_THIS_MONTH = datetime.now(UTC).strftime("%Y-%m")


def test_load_missing_file_returns_zero_for_this_month(tmp_path):
    usage = load_matrix_usage(tmp_path / "nope.json")
    assert usage == MatrixUsage(month=_THIS_MONTH, elements=0)


def test_load_corrupt_file_returns_zero(tmp_path):
    path = tmp_path / "usage.json"
    path.write_text("not json", encoding="utf-8")
    assert load_matrix_usage(path) == MatrixUsage(month=_THIS_MONTH, elements=0)


def test_save_and_load_round_trips(tmp_path):
    path = tmp_path / "usage.json"
    usage = MatrixUsage(month=_THIS_MONTH, elements=462)
    save_matrix_usage(path, usage)
    assert load_matrix_usage(path) == usage


def test_a_file_from_an_earlier_month_resets_to_zero_not_last_months_total(tmp_path):
    path = tmp_path / "usage.json"
    save_matrix_usage(path, MatrixUsage(month="2020-01", elements=9999))
    assert load_matrix_usage(path) == MatrixUsage(month=_THIS_MONTH, elements=0)


def test_record_matrix_elements_accumulates(tmp_path):
    path = tmp_path / "usage.json"
    record_matrix_elements(path, 462)
    usage = record_matrix_elements(path, 38)
    assert usage.elements == 500


def test_record_matrix_elements_with_zero_is_a_no_op_write(tmp_path):
    path = tmp_path / "usage.json"
    record_matrix_elements(path, 100)
    record_matrix_elements(path, 0)
    assert load_matrix_usage(path).elements == 100


def test_free_monthly_cap_is_ten_thousand():
    assert FREE_MONTHLY_CAP == 10_000
