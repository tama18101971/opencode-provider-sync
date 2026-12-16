"""Optional integration tests against the real public OpenRouter API.

Skipped unless ``OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION=1`` is set.
They only perform GET requests to public endpoints, need no API key and never
touch a real OpenCode configuration.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import opencode_provider_sync.cli as cli
from conftest import IsolatedEnv
from opencode_provider_sync.api import OpenRouterClient
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.settings import Settings
from opencode_provider_sync.state import StateStore

pytestmark = pytest.mark.integration

LIVE_MODEL = "deepseek/deepseek-v4.1-flash-1214"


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


@pytest.mark.skipif(not _enabled(), reason="set OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION=1 to run")
def test_live_full_cli_sequence(
    isolated_env: IsolatedEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """discover -> validate -> dry-run -> update -> validate -> idempotent update -> backup -> restore."""
    env = isolated_env
    target = env.project / "opencode.jsonc"
    original_text = f"""{{
  // synthetic config close to a real user setup
  "$schema": "https://opencode.ai/config.json",
  "model": "openrouter/{LIVE_MODEL}",
  "providers": {{
    "acme": {{
      "name": "Acme",
      "settings": {{"apiKey": "{{env:ACME_API_KEY}}"}}
    }},
    "openrouter": {{
      "settings": {{"apiKey": "{{env:OPENROUTER_API_KEY}}"}},
      "models": {{
        "{LIVE_MODEL}": {{
          "limit": {{"context": 100000}},
          "variants": [
            {{"id": "high", "settings": {{"reasoningEffort": "high"}}}}
          ]
        }}
      }}
    }}
  }},
  "mcp": {{"servers": {{}}}}
}}
"""
    original_bytes = original_text.encode("utf-8")
    target.write_bytes(original_bytes)

    assert cli.main(["discover", "--config", str(target)]) == 0
    capsys.readouterr()
    assert cli.main(["validate", "--config", str(target)]) == 0
    capsys.readouterr()

    assert cli.main(["update", "--config", str(target), "--dry-run", "--diff"]) == 0
    dry_out = capsys.readouterr().out
    assert "Dry run: no files were modified." in dry_out
    assert "Provider: " in dry_out
    assert target.read_bytes() == original_bytes
    assert not StateStore(env.paths, target).path.exists()
    assert not env.paths.backups_dir_for_target(target).exists()

    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    updated_bytes = target.read_bytes()
    assert updated_bytes != original_bytes
    doc = ConfigDocument.load(target)
    assert doc.data["providers"]["acme"]["settings"]["apiKey"] == "{env:ACME_API_KEY}"
    assert doc.data["providers"]["openrouter"]["settings"]["apiKey"] == "{env:OPENROUTER_API_KEY}"
    variants = doc.data["providers"]["openrouter"]["models"][LIVE_MODEL]["variants"]
    ids = [item["id"] for item in variants]
    assert {"id": "high", "settings": {"reasoningEffort": "high"}} in variants
    assert "Provider: Auto (OpenRouter)" in ids
    assert len(ids) >= 3
    assert all(item["id"].startswith("Provider: ") for item in variants if item["id"] != "high")

    assert cli.main(["validate", "--config", str(target)]) == 0
    capsys.readouterr()
    config_mtime = target.stat().st_mtime_ns
    state_file = StateStore(env.paths, target).path
    state_bytes = state_file.read_bytes()
    state_mtime = state_file.stat().st_mtime_ns
    backup_dir = env.paths.backups_dir_for_target(target)
    backup_names = sorted(p.name for p in backup_dir.iterdir())

    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    second_out = capsys.readouterr().out
    assert "No changes: configuration is already up to date." in second_out
    assert target.read_bytes() == updated_bytes
    assert target.stat().st_mtime_ns == config_mtime
    assert state_file.read_bytes() == state_bytes
    assert state_file.stat().st_mtime_ns == state_mtime
    assert sorted(p.name for p in backup_dir.iterdir()) == backup_names

    # Manual backup of the updated configuration.
    assert cli.main(["backup", "--config", str(target)]) == 0
    capsys.readouterr()
    manager = BackupManager(backup_dir, target_path=str(target))
    backups = manager.list_backups()
    assert len(backups) == 2
    manual_backup = backups[0]
    pre_update_backup = next(b for b in backups if b.reason == "pre-update")
    assert manual_backup.reason == "manual"
    assert manager.verify(manual_backup) == updated_bytes
    assert manager.verify(pre_update_backup) == original_bytes

    # Dry-run restore of an older backup only previews.
    assert (
        cli.main(
            [
                "restore",
                "--config",
                str(target),
                pre_update_backup.name,
                "--dry-run",
                "--diff",
            ]
        )
        == 0
    )
    restore_dry = capsys.readouterr().out
    assert "Dry run" in restore_dry
    assert target.read_bytes() == updated_bytes

    # Restore the pre-update backup: configuration and ownership state return to the original.
    assert cli.main(["restore", "--config", str(target), pre_update_backup.name, "--yes"]) == 0
    capsys.readouterr()
    assert target.read_bytes() == original_bytes
    assert not state_file.exists()
    assert cli.main(["validate", "--config", str(target)]) == 0
    capsys.readouterr()

    # Restore the manual backup of the updated configuration together with its ownership state.
    assert cli.main(["restore", "--config", str(target), manual_backup.name, "--yes"]) == 0
    capsys.readouterr()
    assert target.read_bytes() == updated_bytes
    assert state_file.exists()
    assert state_file.read_bytes() == state_bytes
    assert cli.main(["validate", "--config", str(target)]) == 0
    capsys.readouterr()
