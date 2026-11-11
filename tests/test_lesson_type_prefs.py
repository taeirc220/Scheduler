"""Tests for the remembered per-student lesson-type preference (SPEC §5.1/§6.3): ID-only,
non-personal, persisted across weeks the same way the Places list is."""

import json

from scheduler.lesson_type_prefs import load_lesson_type_modes, save_lesson_type_modes
from scheduler.models import LessonTypeMode


def test_load_missing_file_is_an_empty_dict(tmp_path):
    assert load_lesson_type_modes(tmp_path / "lesson_type_modes.json") == {}


def test_round_trip(tmp_path):
    path = tmp_path / "lesson_type_modes.json"
    modes = {"S1": LessonTypeMode.STANDARD_ONLY, "S2": LessonTypeMode.DOUBLE_ONLY}
    save_lesson_type_modes(path, modes)

    assert load_lesson_type_modes(path) == modes


def test_saved_file_holds_only_the_student_id_and_mode(tmp_path):
    path = tmp_path / "lesson_type_modes.json"
    save_lesson_type_modes(path, {"S1": LessonTypeMode.DOUBLE_ONLY})

    raw = json.loads(path.read_text(encoding="utf-8"))

    assert raw == {"S1": "DOUBLE_ONLY"}


def test_save_creates_parent_directories(tmp_path):
    path = tmp_path / "nested" / "dir" / "lesson_type_modes.json"
    save_lesson_type_modes(path, {"S1": LessonTypeMode.DOUBLE_ONLY})
    assert path.exists()


def test_load_overwritten_file_reflects_the_latest_save(tmp_path):
    path = tmp_path / "lesson_type_modes.json"
    save_lesson_type_modes(path, {"S1": LessonTypeMode.DOUBLE_ONLY})
    save_lesson_type_modes(path, {"S1": LessonTypeMode.STANDARD_ONLY})

    assert load_lesson_type_modes(path) == {"S1": LessonTypeMode.STANDARD_ONLY}


def test_load_corrupt_json_is_an_empty_dict_not_a_crash(tmp_path):
    path = tmp_path / "lesson_type_modes.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert load_lesson_type_modes(path) == {}


def test_load_unknown_mode_value_is_an_empty_dict_not_a_crash(tmp_path):
    path = tmp_path / "lesson_type_modes.json"
    path.write_text(json.dumps({"S1": "NOT_A_REAL_MODE"}), encoding="utf-8")
    assert load_lesson_type_modes(path) == {}
