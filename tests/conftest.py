"""Test isolation from the real environment (CLAUDE.md: tests never make real API calls, and
never touch the instructor's own real data on disk).

main.py now loads .env on import (so the running app picks up GOOGLE_MAPS_API_KEY/ORS_API_KEY
without needing a one-off script's own load_dotenv() call) -- which means importing it in a
test would otherwise load the real key too, and any test that uploads a file without explicitly
mocking make_provider would make real geocode/matrix calls. This strips both keys from the
environment for every test, regardless of what's in .env, so a test's isolation never depends
on remembering to mock make_provider everywhere; one that specifically wants a key absent (e.g.
to exercise the NO_KEY path) still works, since there's nothing left for it to delete.
"""

from pathlib import Path

import pytest

import scheduler.main as main_module

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"


@pytest.fixture(autouse=True)
def _no_real_api_keys(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    monkeypatch.delenv("ORS_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _isolated_data_files(monkeypatch, tmp_path):
    """SPEC/CLAUDE.md: never persist real data, places, lesson-type prefs, or fairness state
    from a test run. Found as a real incident (2026-11-27, instructor report): a test calling
    `/api/places` or `/api/export` without its own `monkeypatch.setattr(main_module,
    "...FILE", ...)` silently wrote fake test data over the instructor's real
    `data/places.json` / `data/schedule_fairness_state.json` -- confirmed to have happened at
    least twice (once before this incident, and again from a test added in the same session
    that investigated it). Relying on every individual test to remember its own monkeypatch is
    exactly the fragility that let it recur; this redirects all three *before* any test body
    runs, so a test that forgets its own override still can't reach the real files -- the
    per-test monkeypatches some tests still set are redundant now, not required."""
    monkeypatch.setattr(main_module, "PLACES_FILE", tmp_path / "places.json")
    monkeypatch.setattr(main_module, "PLACES_BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(main_module, "LESSON_TYPE_MODES_FILE", tmp_path / "lesson_type_modes.json")
    monkeypatch.setattr(main_module, "FAIRNESS_STATE_FILE", tmp_path / "fairness_state.json")
    monkeypatch.setattr(main_module, "MATRIX_USAGE_FILE", tmp_path / "matrix_usage.json")


def pytest_sessionstart(session):
    """Snapshot every real data file's mtime before the run -- see the guard below."""
    session.config._data_dir_snapshot = (
        {p: p.stat().st_mtime_ns for p in sorted(DATA_DIR.glob("*")) if p.is_file()}
        if DATA_DIR.is_dir() else {}
    )


def pytest_sessionfinish(session, exitstatus):
    """A hard guard, not just the fixture above: fails the run (loudly, in the terminal, even
    though the suite itself already reported green) if anything under data/ changed at all --
    catches a future isolation gap the autouse fixture above doesn't, rather than silently
    letting the instructor's real data drift again."""
    before = getattr(session.config, "_data_dir_snapshot", {})
    after = (
        {p: p.stat().st_mtime_ns for p in sorted(DATA_DIR.glob("*")) if p.is_file()}
        if DATA_DIR.is_dir() else {}
    )
    changed = sorted(str(p) for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    if changed:
        pytest.exit(
            "a test run modified real file(s) under data/ -- this must never happen "
            f"(CLAUDE.md): {changed}",
            returncode=1,
        )
