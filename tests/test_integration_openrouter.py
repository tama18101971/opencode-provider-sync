"""Optional integration tests against the real public OpenRouter API.

Skipped unless ``OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION=1`` is set.
They only perform GET requests to public endpoints, need no API key and never
touch a real OpenCode configuration.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from opencode_provider_sync.api import OpenRouterClient
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.settings import Settings

pytestmark = pytest.mark.integration


def _enabled() -> bool:
    return os.environ.get("OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION") == "1"


@pytest.mark.skipif(not _enabled(), reason="set OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION=1 to run")
def test_live_models_and_endpoints_parse(tmp_path: Path) -> None:
    settings = Settings()
    cache = ApiCache(tmp_path / "cache", ttl_seconds=settings.cache.ttl_seconds)
    client = OpenRouterClient(settings, cache, offline=False, no_cache=True)
    models = client.get_models(allow_stale=False)
    assert models.source == "network"
    assert len(models.data) > 10
    assert all("/" in model.id for model in models.data[:20])

    # Prefer a free or multi-provider model to exercise the endpoints parser.
    candidate = next((m for m in models.data if m.is_free), models.data[0])
    endpoints = client.get_endpoints(candidate.id, allow_stale=False)
    assert endpoints.source == "network"
    assert endpoints.data
    assert all(ep.tag and ep.provider_name for ep in endpoints.data)
    assert all(ep.input_price >= 0 and ep.output_price >= 0 for ep in endpoints.data)
