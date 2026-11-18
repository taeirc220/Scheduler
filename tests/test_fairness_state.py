"""Tests for the cross-week fairness rotation state (SPEC §6.2, added 2026-11-16)."""

from scheduler.fairness_state import (
    FairnessState,
    boost_for,
    load_fairness_state,
    save_fairness_state,
    update_after_export,
)


def test_load_missing_file_returns_empty_state(tmp_path):
    state = load_fairness_state(tmp_path / "nope.json")
    assert state == FairnessState()


def test_load_corrupt_file_returns_empty_state(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("not json", encoding="utf-8")
    assert load_fairness_state(path) == FairnessState()


def test_save_and_load_round_trips(tmp_path):
    path = tmp_path / "state.json"
    state = FairnessState(
        last_counted_week_start="2026-11-01", consecutive_missed_weeks={"S1": 2, "S2": 0},
    )
    save_fairness_state(path, state)
    assert load_fairness_state(path) == state


def test_boost_for_scales_by_missed_weeks():
    state = FairnessState(consecutive_missed_weeks={"S1": 2, "S2": 0})
    boosts = boost_for(state, fairness_boost_per_missed_week=0.15)
    assert boosts == {"S1": 0.30, "S2": 0.0}


def test_update_after_export_increments_the_unscheduled_and_resets_the_scheduled():
    state = FairnessState(
        last_counted_week_start="2026-10-25", consecutive_missed_weeks={"S1": 1, "S2": 3},
    )
    updated = update_after_export(
        state, "2026-11-01", all_student_ids={"S1", "S2", "S3"},
        scheduled_student_ids={"S1"},
    )
    assert updated.last_counted_week_start == "2026-11-01"
    assert updated.consecutive_missed_weeks["S1"] == 0  # scheduled -- reset
    assert updated.consecutive_missed_weeks["S2"] == 4  # unscheduled -- incremented
    assert updated.consecutive_missed_weeks["S3"] == 1  # new student, missed this week


def test_update_after_export_is_a_no_op_for_an_already_counted_week():
    state = FairnessState(
        last_counted_week_start="2026-11-01", consecutive_missed_weeks={"S1": 1},
    )
    updated = update_after_export(
        state, "2026-11-01", all_student_ids={"S1"}, scheduled_student_ids=set(),
    )
    assert updated is state  # the exact same object -- no recount, no new allocation
