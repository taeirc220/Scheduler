"""Choosing the geocoding and routing provider (SPEC §9).

Google is the default. The ORS client stays available behind the same interface, but is only
used when asked for by name or through GEO_PROVIDER=ors; nothing in the default path touches it.
"""

import os

from scheduler.geo import GeoError, GeoProvider, OrsProvider
from scheduler.google import GoogleProvider

DEFAULT_PROVIDER = "google"
_PROVIDERS = {"google": GoogleProvider, "ors": OrsProvider}


def make_provider(name: str | None = None, **kwargs) -> GeoProvider:
    """A provider from its name, else GEO_PROVIDER, else the default. Keyword arguments (cache
    directory, caps, ...) go to the provider. The key is read from the environment."""
    chosen = (name or os.environ.get("GEO_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    provider = _PROVIDERS.get(chosen)
    if provider is None:
        raise GeoError("UNKNOWN_PROVIDER")
    return provider.from_env(**kwargs)
