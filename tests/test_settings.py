from __future__ import annotations

import codecs
from decimal import Decimal
from pathlib import Path

import pytest

from opencode_provider_sync.errors import SettingsError
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.settings import Settings, load_settings, parse_settings


def test_default_settings() -> None:
    s = Settings()
    assert s.sort == "request_cost"
    assert s.min_providers == 2
    assert s.cache.ttl_seconds == 6 * 3600
    assert s.cache.enabled is True
    assert s.cache.allow_stale_updates is False
    assert s.network.timeout_seconds == 20.0
    assert s.network.retries == 3
    assert s.network.max_concurrency == 4
    assert s.cost.input_tokens == 10000
    assert s.cost.output_tokens == 2000
    assert s.backups.keep == 10
    assert s.routing.allow_fallbacks is False
    assert s.routing.include_auto_variant is True
    assert s.schedule.time == "08:00"
    assert s.logging.level == "INFO"
    assert s.logging.scheduled_max_bytes == 1024 * 1024
    assert s.logging.scheduled_backup_count == 3
    assert s.filters.max_input_price_per_million is None


def test_parse_full_toml_mapping() -> None:
    data = {
        "config_path": "~/oc/opencode.jsonc",
        "models": ["deepseek/a", "deepseek/b"],
        "exclude_models": ["deepseek/c"],
        "exclude_providers": ["bad"],
        "preferred_providers": ["venice", "together"],
        "sort": "priority",
        "allow_new_models": True,
        "min_providers": 3,
        "lock_timeout_seconds": 2.5,
        "filters": {
            "min_context": 32000,
            "max_input_price_per_million": "1.5",
            "max_output_price_per_million": 10,
            "require_tools": True,
            "require_reasoning": True,
            "require_parameters": ["tools", "response_format"],
            "quantizations": ["fp8", "fp16"],
            "include_unavailable": True,
            "include_providers": ["venice"],
        },
        "cost": {"input_tokens": 500, "output_tokens": 100},
        "routing": {"allow_fallbacks": True, "include_auto_variant": False},
        "cache": {"enabled": False, "ttl_hours": 1.5, "allow_stale_updates": True},
        "network": {
            "timeout_seconds": 5,
            "retries": 2,
            "backoff_base_seconds": 0.5,
            "backoff_max_seconds": 5,
            "max_concurrency": 2,
        },
        "backups": {"keep": 4, "dir": "backups"},
        "logging": {
            "level": "debug",
            "file": "logs/tool.log",
            "scheduled_max_bytes": 2048,
            "scheduled_backup_count": 5,
        },
        "schedule": {"time": "23:45", "task_name": "MyTask"},
    }
    s = parse_settings(data, base_dir=Path("/base"))
    assert s.config_path == "~/oc/opencode.jsonc"
    assert s.models == ["deepseek/a", "deepseek/b"]
    assert s.sort == "priority"
    assert s.allow_new_models is True
    assert s.min_providers == 3
    assert s.lock_timeout_seconds == 2.5
    assert s.filters.max_input_price_per_million == Decimal("1.5")
    assert s.filters.max_output_price_per_million == Decimal("10")
    assert s.filters.require_tools is True
    assert s.cache.ttl_seconds == 5400
    assert s.cache.enabled is False
    assert s.cache.allow_stale_updates is True
    assert s.routing.allow_fallbacks is True
    assert s.logging.level == "DEBUG"
    assert s.logging.scheduled_max_bytes == 2048
    assert s.logging.scheduled_backup_count == 5
    assert s.schedule.time == "23:45"
    assert s.schedule.task_name == "MyTask"
    assert s.resolved_backup_dir(Path("/default")) == Path("/base/backups")
    assert s.resolved_log_file() == Path("/base/logs/tool.log")


def test_load_settings_missing_default_and_explicit(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    assert load_settings(paths=paths).sort == "request_cost"
    with pytest.raises(SettingsError, match="not found"):
        load_settings(tmp_path / "missing.toml", paths=paths, explicit=True)


def test_old_config_without_scheduler_log_keys_remains_compatible(tmp_path: Path) -> None:
    settings_path = tmp_path / "config.toml"
    settings_path.write_text(
        '[logging]\nlevel = "WARNING"\nfile = "old.log"\n'
        '[schedule]\ntime = "07:30"\ntask_name = "OldTask"\n',
        encoding="utf-8",
    )
    settings = load_settings(settings_path, explicit=True)
    assert settings.logging.level == "WARNING"
    assert settings.logging.file == "old.log"
    assert settings.logging.scheduled_max_bytes == 1024 * 1024
    assert settings.logging.scheduled_backup_count == 3
    assert settings.schedule.time == "07:30"
    assert settings.schedule.task_name == "OldTask"


def test_load_settings_toml_utf8_bom_and_relative_base(tmp_path: Path) -> None:
    settings_path = tmp_path / "config.toml"
    raw = codecs.BOM_UTF8 + b'config_path = "local/opencode.jsonc"\nbackups = { dir = "bak" }\n'
    settings_path.write_bytes(raw)
    settings = load_settings(settings_path, explicit=True)
    assert settings.base_dir == tmp_path
    assert settings.resolved_config_path() == tmp_path / "local" / "opencode.jsonc"
    assert settings.resolved_backup_dir(Path("/x")) == tmp_path / "bak"


@pytest.mark.parametrize(
    "data",
    [
        {"unknown_key": 1},
        {"sort": "fastest"},
        {"min_providers": 0},
        {"min_providers": True},
        {"models": "not-a-list"},
        {"models": ["ok", 3]},
        {"allow_new_models": "yes"},
        {"lock_timeout_seconds": -1},
        {"filters": {"unknown": 1}},
        {"filters": {"min_context": -5}},
        {"filters": {"max_input_price_per_million": -1}},
        {"filters": {"max_input_price_per_million": True}},
        {"filters": {"require_tools": 1}},
        {"filters": {"require_parameters": [1]}},
        {"cost": {"input_tokens": -1}},
        {"routing": {"allow_fallbacks": "no"}},
        {"cache": {"ttl_hours": -1}},
        {"network": {"timeout_seconds": 0}},
        {"network": {"retries": 11}},
        {"network": {"max_concurrency": 0}},
        {"network": {"backoff_base_seconds": 5, "backoff_max_seconds": 1}},
        {"backups": {"keep": 0}},
        {"backups": {"keep": True}},
        {"logging": {"level": "TRACE"}},
        {"logging": {"file": 1}},
        {"logging": {"scheduled_max_bytes": 0}},
        {"logging": {"scheduled_max_bytes": True}},
        {"logging": {"scheduled_max_bytes": "1024"}},
        {"logging": {"scheduled_backup_count": -1}},
        {"logging": {"scheduled_backup_count": 101}},
        {"logging": {"scheduled_backup_count": True}},
        {"schedule": {"time": "25:00"}},
        {"schedule": {"task_name": ""}},
        {"cost": "nope"},
    ],
)
def test_invalid_settings_are_rejected(data: dict[str, object]) -> None:
    with pytest.raises(SettingsError):
        parse_settings(data)
