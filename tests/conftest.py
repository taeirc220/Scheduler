"""Test isolation from the real environment (CLAUDE.md: tests never make real API calls).

main.py now loads .env on import (so the running app picks up GOOGLE_MAPS_API_KEY/ORS_API_KEY
without needing a one-off script's own load_dotenv() call) -- which means importing it in a
test would otherwise load the real key too, and any test that uploads a file without explicitly
mocking make_provider would make real geocode/matrix calls. This strips both keys from the
environment for every test, regardless of what's in .env, so a test's isolation never depends
on remembering to mock make_provider everywhere; one that specifically wants a key absent (e.g.
to exercise the NO_KEY path) still works, since there's nothing left for it to delete.
"""

import pytest


@pytest.fixture(autouse=True)
def _no_real_api_keys(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    monkeypatch.delenv("ORS_API_KEY", raising=False)
