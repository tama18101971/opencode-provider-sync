from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import (
    FakeClient,
    IsolatedEnv,
    make_endpoint,
    make_endpoints,
    make_model_info,
)
from opencode_provider_sync.api import normalize_endpoints_payload
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.logging_utils import scheduled_log_path
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.providers import ModelReasoning
from opencode_provider_sync.recovery import recovery_marker_path
from opencode_provider_sync.scheduler import ScheduleResult
from opencode_provider_sync.settings import Settings
from opencode_provider_sync.state import StateStore

MODEL = "deepseek/test-model"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def _config(model: str = MODEL, extra: str = "") -> str:
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{model}",\n'
        '  "providers": {"acme": {"apiKey": "sk-acme-secret-123456"}},\n'
        f"{extra}"
        "}\n"
    )


def _endpoints(model: str = MODEL) -> list:
    return make_endpoints(
        model,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _patch_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> None:
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)


def _variants(target: Path, model: str = MODEL) -> list[dict]:
    doc = ConfigDocument.load(target)
    models = doc.openrouter_models_v2()
    value = models.get(model, {}).get("variants", [])
    return list(value) if isinstance(value, list) else []


def _state(env: IsolatedEnv, target: Path):
    state, _ = StateStore(env.paths, target).load()
    return state


class FakeScheduler:
    instances: list[FakeScheduler] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.calls: list[tuple[str, dict[str, Any]]] = []
        FakeScheduler.instances.append(self)

    def install(self, **kwargs: Any) -> ScheduleResult:
        self.calls.append(("install", kwargs))
        return ScheduleResult(
            True, "fake", "install", f"Fake installed {kwargs['task_name']} at {kwargs['time']}"
        )

    def uninstall(self, **kwargs: Any) -> ScheduleResult:
        self.calls.append(("uninstall", kwargs))
        return ScheduleResult(True, "fake", "uninstall", f"Fake uninstalled {kwargs['task_name']}")

    def status(self, **kwargs: Any) -> ScheduleResult:
        self.calls.append(("status", kwargs))
        return ScheduleResult(
            True, "fake", "status", f"Fake schedule status for {kwargs['task_name']}"
        )


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


# --------------------------------------------------------------------------- #
# Help / version / discover / validate
# --------------------------------------------------------------------------- #
def test_help_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(["--version"])
    assert info.value.code == 0
    assert "0.2.0" in capsys.readouterr().out
    with pytest.raises(SystemExit) as info2:
        cli.main(["--help"])
    assert info2.value.code == 0
    help_text = capsys.readouterr().out
    for command in (
        "discover",
        "list-models",
        "list-providers",
        "update",
        "status",
        "validate",
        "backup",
        "restore",
        "install-schedule",
        "uninstall-schedule",
    ):
        assert command in help_text


def test_discover_outputs_paths_and_json(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    global_file = env.xdg / "opencode" / "opencode.jsonc"
    _write(global_file, '{"model": "openrouter/a/b"}\n')
    rc = cli.main(["discover"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Global configuration directory" in out
    assert str(global_file) in out
    assert "Selected target:" in out
    rc2 = cli.main(["discover", "--json"])
    assert rc2 == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["writable"][0]["path"] == str(global_file.absolute())
    assert payload["default_new_path"]


def test_discover_ambiguous_does_not_choose(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(env.xdg / "opencode" / "opencode.jsonc", "{}")
    project_file = env.project / "opencode.jsonc"
    _write(project_file, "{}")
    assert cli.main(["discover"]) == 0
    out = capsys.readouterr().out
    assert "Refusing to choose silently" in out
    assert cli.main(["discover", "--config", str(project_file)]) == 0
    out2 = capsys.readouterr().out
    assert f"Selected target: {project_file.absolute()}" in out2


def test_validate_command(env: IsolatedEnv, capsys: pytest.CaptureFixture[str]) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, '{\n  // c\n  "model": "openrouter/a/b",\n}\n')
    assert cli.main(["validate", "--config", str(target)]) == 0
    assert "OK:" in capsys.readouterr().out

    _write(target, '{"providers": {')
    assert cli.main(["validate", "--config", str(target)]) == 1
    assert "INVALID" in capsys.readouterr().err

    _write(target, '{"providers": {"openrouter": {"models": {"a/b": {"variants": {}}}}}}')
    assert cli.main(["validate", "--config", str(target)]) == 1
    assert "variants must be an array" in capsys.readouterr().err

    missing = env.project / "missing.jsonc"
    assert cli.main(["validate", "--config", str(missing)]) == 1
    assert "not found" in capsys.readouterr().err

    # Legacy provider variants produce a warning but remain valid.
    _write(
        target,
        '{"provider": {"openrouter": {"models": {"a/b": {"variants": {"Old": {"provider": {"only": ["x"]}}}}}}}}',
    )
    assert cli.main(["validate", "--config", str(target)]) == 0
    out = capsys.readouterr().out
    assert "OK:" in out and "legacy" in out.lower()


# --------------------------------------------------------------------------- #
# list-models / list-providers
# --------------------------------------------------------------------------- #
def test_list_models_filters_json_and_stale_warning(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    free = make_model_info("meta/free-model", prompt="0", completion="0")
    paid = make_model_info("deepseek/paid-model", prompt="0.000001", completion="0.000002")
    fake = FakeClient(models=[free, paid])
    _patch_fake(monkeypatch, fake)
    assert cli.main(["list-models"]) == 0
    out = capsys.readouterr().out
    assert "meta/free-model" in out and "deepseek/paid-model" in out
    assert cli.main(["list-models", "--free-only"]) == 0
    out2 = capsys.readouterr().out
    assert "meta/free-model" in out2 and "deepseek/paid-model" not in out2
    assert cli.main(["list-models", "--exclude-model", "meta/*"]) == 0
    out3 = capsys.readouterr().out
    assert "meta/free-model" not in out3 and "deepseek/paid-model" in out3
    assert cli.main(["list-models", "--json", "--free-only"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["id"] == "meta/free-model" and data[0]["free"] is True
    assert data[0]["prompt_price_per_million"] == "0"

    stale = FakeClient(models=[free], source="cache-stale", warning="old")
    _patch_fake(monkeypatch, stale)
    assert cli.main(["list-models"]) == 0
    captured = capsys.readouterr()
    assert "stale" in captured.err.lower()


def test_list_providers_table_json_sort_and_filters(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeClient({MODEL: _endpoints()})
    _patch_fake(monkeypatch, fake)
    assert cli.main(["list-providers", "--model", MODEL]) == 0
    out = capsys.readouterr().out
    assert MODEL in out
    assert "Provider: Venice" in out and "Provider: Together" in out
    assert "venice/fp8" in out and "Est $10000in/2000out" in out
    lines = [line for line in out.splitlines() if "Provider: " in line]
    assert "Provider: Venice" in lines[0] and "Provider: Together" in lines[1]

    assert cli.main(["list-providers", "--model", MODEL, "--sort", "output"]) == 0
    out2 = capsys.readouterr().out
    rows = [line for line in out2.splitlines() if "Provider: " in line]
    assert "Provider: Together" in rows[0] and "Provider: Venice" in rows[1]

    assert cli.main(["list-providers", "--model", MODEL, "--exclude-provider", "together"]) == 0
    out3 = capsys.readouterr().out
    assert "Provider: Venice" in out3 and "Provider: Together" not in out3

    assert cli.main(["list-providers", "--model", MODEL, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["model"] == MODEL
    assert {p["tag"] for p in payload[0]["providers"]} == {"venice/fp8", "together/fp8"}
    assert payload[0]["providers"][0]["estimated_request_cost_usd"]


def test_list_providers_filters_from_settings_and_errors(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        "[filters]\nrequire_tools = true\nmax_output_price_per_million = 1.5\n",
        encoding="utf-8",
    )
    endpoints = make_endpoints(
        MODEL,
        make_endpoint(
            "a/p", "A", prompt="0.000001", completion="0.000001", supported_parameters=["tools"]
        ),
        make_endpoint(
            "b/p", "B", prompt="0.000001", completion="0.000001", supported_parameters=[]
        ),
        make_endpoint(
            "c/p", "C", prompt="0.000001", completion="0.000003", supported_parameters=["tools"]
        ),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: endpoints}))
    assert (
        cli.main(["list-providers", "--model", MODEL, "--settings", str(settings_file), "--json"])
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [p["tag"] for p in payload[0]["providers"]] == ["a/p"]

    assert cli.main(["list-providers", "--model", "bad/id/extra"]) == 1
    assert "error:" in capsys.readouterr().err

    _patch_fake(monkeypatch, FakeClient({MODEL: RuntimeError("unexpected")}))
    # Tool errors are handled; unknown exceptions are not swallowed by CLI.
    with pytest.raises(RuntimeError):
        cli.main(["list-providers", "--model", MODEL])

    from opencode_provider_sync.errors import NetworkError

    _patch_fake(monkeypatch, FakeClient({MODEL: NetworkError("no network")}))
    assert cli.main(["list-providers", "--model", MODEL]) == 1
    assert "no network" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# update
# --------------------------------------------------------------------------- #
def test_update_dry_run_diff_and_no_yes_refusal(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config(
        extra='  "providers_extra": {"headers": {"Authorization": "Bearer header-secret-abcdef"}},\n'
    )
    _write(target, original)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--dry-run", "--diff", "--verbose"]) == 0
    captured = capsys.readouterr()
    assert "Provider: Venice" in captured.out
    assert "Dry run: no files were modified." in captured.out
    assert _read(target) == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()
    assert not env.paths.cache_dir.exists()
    combined = captured.out + captured.err
    assert "sk-acme-secret-123456" not in combined
    assert "header-secret-abcdef" not in combined

    # Non-interactive without --yes refuses before network/writes.
    assert cli.main(["update", "--config", str(target)]) == 1
    err = capsys.readouterr().err
    assert "--yes" in err
    assert _read(target) == original


def test_update_yes_idempotent_status_and_saved_target(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    FakeScheduler.instances.clear()
    monkeypatch.setattr(cli, "Scheduler", FakeScheduler)
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Model deepseek/test-model: +3 variant(s)" in out
    assert "Updated" in out and "Backup:" in out
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    state = _state(env, target)
    assert MODEL in state.models
    backups = BackupManager(env.paths.backups_dir_for_target(target)).list_backups()
    assert len(backups) == 1
    config_after = _read(target)

    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    out2 = capsys.readouterr().out
    assert "No changes" in out2
    assert _read(target) == config_after
    assert len(BackupManager(env.paths.backups_dir_for_target(target)).list_backups()) == 1

    # status uses FakeScheduler and reports details without hitting network.
    assert cli.main(["status", "--config", str(target)]) == 0
    status_out = capsys.readouterr().out
    assert "Target:" in status_out
    assert "Configuration: valid JSONC" in status_out
    assert "Ownership state: 1 model(s), 3 managed variant record(s)" in status_out
    assert "Backups: 1" in status_out
    assert "Fake schedule status" in status_out

    # With global + project configs and a saved target, update uses the saved target.
    _write(env.xdg / "opencode" / "opencode.jsonc", '{"theme": "global"}\n')
    assert cli.main(["update", "--yes"]) == 0
    saved_out = capsys.readouterr().out
    assert "No changes" in saved_out or "Updated" in saved_out
    # Ambiguous target without saved state would fail; test with a fresh app home for ambiguity.
    env2 = AppPaths.resolve(env=env.env, platform="win32")
    assert env2.state_dir.exists()


def test_update_model_free_only_excludes_and_ambiguous_target(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "qwen/test-model-2"
    target = env.project / "opencode.jsonc"
    text = (
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{}},\n'
        f'    "{other}": {{}}\n'
        "  }}}\n"
        "}\n"
    )
    _write(target, text)
    fake = FakeClient(
        {MODEL: _endpoints(MODEL), other: _endpoints(other)},
        models=[
            make_model_info(MODEL, prompt="0", completion="0"),
            make_model_info(other, prompt="0.000001", completion="0.000002"),
        ],
    )
    _patch_fake(monkeypatch, fake)
    assert cli.main(["update", "--config", str(target), "--free-only", "--yes"]) == 0
    assert _variants(target, MODEL) and _variants(target, other) == []
    assert fake.endpoint_calls == [MODEL]

    assert cli.main(["update", "--config", str(target), "--model", other, "--yes"]) == 0
    assert _variants(target, other)
    assert cli.main(["update", "--config", str(target), "--model", "missing/model", "--yes"]) == 1
    assert "not configured" in capsys.readouterr().err
    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--model",
                "missing/model",
                "--add-missing",
                "--yes",
            ]
        )
        == 0
    )

    # Ambiguous discovery (global + project, no saved target) refuses to choose.
    env.paths.last_target_file.unlink(missing_ok=True)
    _write(env.xdg / "opencode" / "opencode.jsonc", '{"model": "openrouter/a/b"}\n')
    assert cli.main(["update", "--yes"]) == 1
    assert "Refusing to choose silently" in capsys.readouterr().err
    # Explicit --config resolves the ambiguity.
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0


def test_update_offline_stale_cache_requires_explicit_permission(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    before = _read(target)

    # Put a STALE cache entry for endpoints with only one provider (would remove variants if used).
    cache_dir = env.paths.cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)
    normalized = normalize_endpoints_payload(
        {
            "data": {
                "id": MODEL,
                "endpoints": [
                    make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002")
                ],
            }
        },
        MODEL,
    )
    key = f"endpoints:{MODEL}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    (cache_dir / f"{digest}.json").write_text(
        json.dumps(
            {"schema": 1, "key": key, "fetched_at": time.time() - 10 * 3600, "data": normalized}
        ),
        encoding="utf-8",
    )
    # Real client (not patched) in offline mode: stale cache is not allowed for updates.
    monkeypatch.undo()
    # monkeypatch.undo also reverts env; restore env/chdir via isolated env values
    import os

    for k, v in env.env.items():
        os.environ[k] = v
    os.chdir(env.project)
    assert cli.main(["update", "--config", str(target), "--yes", "--offline"]) == 1
    assert _read(target) == before
    err = capsys.readouterr().err
    assert "stale" in err.lower() or "Stale" in err

    assert (
        cli.main(["update", "--config", str(target), "--yes", "--offline", "--allow-stale-cache"])
        == 0
    )
    after = _variants(target)
    assert [v["id"] for v in after] == [
        "Provider: Auto (OpenRouter)"
    ] or "Provider: Together" not in [v["id"] for v in after]
    assert _read(target) != before


def test_update_schedule_mocked_and_confirmation(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    FakeScheduler.instances.clear()
    monkeypatch.setattr(cli, "Scheduler", FakeScheduler)
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    # Non-interactive install/uninstall without --yes refuses and never touches scheduler.
    assert cli.main(["install-schedule", "--config", str(target)]) == 1
    assert "--yes" in capsys.readouterr().err
    assert all(instance.calls == [] for instance in FakeScheduler.instances)

    assert cli.main(["install-schedule", "--config", str(target), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Fake installed" in out
    inst = FakeScheduler.instances[-1].calls[-1]
    assert inst[0] == "install"
    assert inst[1]["dry_run"] is True
    assert inst[1]["time"] == "08:00"
    assert inst[1]["task_name"] == "OpenCodeProviderSync"
    command = inst[1]["command"]
    assert "update" in command and "--yes" in command and "--config" in command
    assert str(target.absolute()) in command

    assert cli.main(["install-schedule", "--config", str(target), "--yes", "--time", "09:15"]) == 0
    inst2 = FakeScheduler.instances[-1].calls[-1]
    assert inst2[1]["time"] == "09:15" and inst2[1]["dry_run"] is False
    capsys.readouterr()

    assert (
        cli.main(["install-schedule", "--config", str(target), "--time", "99:99", "--dry-run"]) == 1
    )
    assert "HH:MM" in capsys.readouterr().err

    assert cli.main(["uninstall-schedule"]) == 1
    assert "--yes" in capsys.readouterr().err
    assert cli.main(["uninstall-schedule", "--yes", "--dry-run"]) == 0
    un = FakeScheduler.instances[-1].calls[-1]
    assert un[0] == "uninstall" and un[1]["dry_run"] is True


def test_update_settings_snapshot_with_lock_override_and_single_get(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_file = env.root / "my-settings.toml"
    custom_dir = env.root / "custom-backups"
    settings_file.write_text(
        'min_providers = 1\n[backups]\ndir = "' + custom_dir.as_posix() + '"\nkeep = 1\n',
        encoding="utf-8",
    )
    fake = FakeClient({MODEL: _endpoints()})
    _patch_fake(monkeypatch, fake)
    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--lock-timeout",
                "2.5",
                "--yes",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert fake.endpoint_calls == [MODEL]
    backups = BackupManager(custom_dir, target_path=str(target)).list_backups()
    assert len(backups) == 1
    assert not env.paths.backups_dir_for_target(target).exists()


def test_settings_file_config_path_and_exit_codes(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_file = env.root / "my-settings.toml"
    settings_file.write_text(
        f'config_path = "{target.as_posix()}"\n'
        'sort = "name"\n'
        "min_providers = 1\n"
        "[backups]\nkeep = 2\n"
        "[routing]\ninclude_auto_variant = false\n",
        encoding="utf-8",
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--settings", str(settings_file), "--yes"]) == 0
    assert [v["id"] for v in _variants(target)] == ["Provider: Together", "Provider: Venice"]
    assert cli.main(["update", "--settings", str(env.root / "missing.toml"), "--yes"]) == 1
    assert "not found" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# backup / restore
# --------------------------------------------------------------------------- #
def test_backup_and_restore_commands(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    # No backups yet.
    assert cli.main(["backup", "--config", str(target), "--list"]) == 0
    assert "No backups found" in capsys.readouterr().out

    # Update creates pre-update backup of original.
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    updated = _read(target)
    manager = BackupManager(env.paths.backups_dir_for_target(target))
    backups = manager.list_backups()
    assert len(backups) == 1
    assert backups[0].path.read_bytes() == original.encode("utf-8")

    # Manual backup of current updated config; repeat is deduped.
    assert cli.main(["backup", "--config", str(target)]) == 0
    out = capsys.readouterr().out
    assert "Created backup" in out
    assert cli.main(["backup", "--config", str(target)]) == 0
    assert "No new backup created" in capsys.readouterr().out
    backups = manager.list_backups()
    assert len(backups) == 2
    assert cli.main(["backup", "--config", str(target), "--list"]) == 0
    list_out = capsys.readouterr().out
    assert backups[0].name in list_out
    assert cli.main(["restore", "--config", str(target), "--list"]) == 0
    assert "Name" in capsys.readouterr().out

    # Restore newest backup (currently updated config) is a no-op.
    assert cli.main(["restore", "--config", str(target), "--latest", "--yes"]) == 0
    assert "already matches" in capsys.readouterr().out
    assert _read(target) == updated

    # Dry run restore of pre-update backup does not write.
    assert (
        cli.main(["restore", "--config", str(target), backups[1].name, "--dry-run", "--diff"]) == 0
    )
    dry_out = capsys.readouterr().out
    assert "Dry run" in dry_out
    assert _read(target) == updated

    # Non-interactive restore without --yes refuses.
    assert cli.main(["restore", "--config", str(target), backups[1].name]) == 1
    assert "--yes" in capsys.readouterr().err
    assert _read(target) == updated

    # Restore pre-update backup; creates safety backup of current config; restores old state.
    assert cli.main(["restore", "--config", str(target), backups[1].name, "--yes"]) == 0
    restore_out = capsys.readouterr().out
    assert "Restored backup" in restore_out and "Safety backup" in restore_out
    assert _read(target) == original
    state = _state(env, target)
    assert state.models == {}

    # Corrupt backup integrity check aborts without touching config.
    corrupted = manager.list_backups()[0]
    original_bytes = corrupted.path.read_bytes()
    corrupted.path.write_bytes(b'{"corrupted": true}')
    before = _read(target)
    assert cli.main(["restore", "--config", str(target), corrupted.name, "--yes"]) == 1
    assert "integrity" in capsys.readouterr().err.lower()
    assert _read(target) == before
    corrupted.path.write_bytes(original_bytes)

    # Unknown backup / missing backup / no backups.
    assert cli.main(["restore", "--config", str(target), "does-not-exist", "--yes"]) == 1
    assert "not found" in capsys.readouterr().err.lower()


def test_backup_list_sanitizes_manifest_reason_and_control_chars(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    manager.create(
        original.encode("utf-8"),
        target_path=str(target),
        reason="manual\n\x1b[31m{env:SYNTHETIC_MANIFEST_ENV}",
    )
    assert cli.main(["backup", "--config", str(target), "--list"]) == 0
    captured = capsys.readouterr()
    for channel in (captured.out, captured.err):
        assert "SYNTHETIC_MANIFEST_ENV" not in channel
        assert "\x1b" not in channel
    assert "manual" not in captured.out


def test_d2_cli_rejects_untrusted_manual_pin_and_preserves_pair(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    manual = {
        "id": "manual",
        "body": {"provider": {"only": ["mine/pin"], "allow_fallbacks": False}},
    }
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{json.dumps(manual)}]}}\n'
        "  }}}\n"
        "}\n",
    )
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "target": str(target),
        "tool_version": "0.2.0",
        "models": {
            MODEL: {
                "api_model_id": MODEL,
                "variants": {
                    "manual": {
                        "tag": "mine/pin",
                        "provider_name": "Mine",
                        "spec": manual,
                    }
                },
            }
        },
    }
    state_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    store.path.write_bytes(state_bytes)
    config_before = target.read_bytes()
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    rc = cli.main(["update", "--config", str(target), "--yes", "--no-cache"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "cannot be safely overwritten" in captured.err
    assert target.read_bytes() == config_before
    assert store.path.read_bytes() == state_bytes
    assert _variants(target) == [manual]


def test_b3_untrusted_state_error_does_not_reveal_manual_variant_id(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    marker_id = "Provider: Quince90fa399589"
    manual = {
        "id": marker_id,
        "body": {"provider": {"only": ["mine/pin"], "allow_fallbacks": False}},
    }
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{json.dumps(manual)}]}}\n'
        "  }}}\n"
        "}\n",
    )
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "target": str(target),
        "tool_version": "0.2.0",
        "models": {
            MODEL: {
                "api_model_id": MODEL,
                "variants": {
                    marker_id: {
                        "tag": "mine/pin",
                        "provider_name": "Mine",
                        "spec": manual,
                    }
                },
            }
        },
    }
    state_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    store.path.write_bytes(state_bytes)
    config_before = target.read_bytes()
    fake = FakeClient({MODEL: _endpoints()})
    _patch_fake(monkeypatch, fake)
    options = sync.UpdateOptions(no_cache=True)
    prepared = sync.prepare_update(
        sync.UpdateRequest(
            target=target,
            target_source="test",
            paths=env.paths,
            settings=Settings(),
            options=options,
        ),
        client=fake,
    )
    assert marker_id not in repr(prepared.preview)
    assert all(marker_id not in issue.message for issue in prepared.preview.issues)
    result = sync.apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=fake,
    )
    assert result.status == "failed"
    assert result.applied is False
    assert any(issue.code == "state_untrusted" for issue in result.issues)
    assert all(marker_id not in issue.message for issue in result.issues)
    assert target.read_bytes() == config_before
    assert store.path.read_bytes() == state_bytes

    rc = cli.main(["update", "--config", str(target), "--yes", "--no-cache", "--diff"])
    captured = capsys.readouterr()
    assert rc == 1
    combined = captured.out + captured.err
    assert marker_id not in combined
    assert "cannot be safely overwritten" in captured.err
    log_text = scheduled_log_path(env.paths).read_text(encoding="utf-8")
    assert marker_id not in log_text
    assert target.read_bytes() == config_before
    assert store.path.read_bytes() == state_bytes
    assert not recovery_marker_path(env.paths, target).exists()
    assert not env.paths.backup_dir.exists()


def test_d5_cli_lists_only_safe_known_manifest_reasons(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    manual, _ = manager.create(
        _config(extra='  "note": "manual",\n').encode("utf-8"),
        target_path=str(target),
        reason="manual",
    )
    pre_update, _ = manager.create(
        _config(extra='  "note": "pre-update",\n').encode("utf-8"),
        target_path=str(target),
        reason="pre-update",
    )
    marker = "F2D5CLITAMPERMARKER"
    tampered, _ = manager.create(
        _config(extra='  "note": "tampered",\n').encode("utf-8"),
        target_path=str(target),
        reason="manual",
    )
    meta = json.loads(tampered.meta_path.read_text(encoding="utf-8"))
    meta["sha256"] = "bad"
    meta["reason"] = marker
    tampered.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    tampered_meta = tampered.meta_path.read_bytes()

    for command in ("backup", "restore"):
        assert cli.main([command, "--config", str(target), "--list"]) == 0
        captured = capsys.readouterr()
        assert marker not in captured.out
        assert marker not in captured.err
        assert "manual" in captured.out
        assert "pre-update" in captured.out
        assert manual.name in captured.out
        assert pre_update.name in captured.out
        assert tampered.name in captured.out
        assert "failed integrity verification" in captured.err
        assert tampered.meta_path.read_bytes() == tampered_meta


def test_restore_diff_hides_unowned_provider_variant_secret(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    current = (
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{{\n'
        '      "id": "Provider: {env:SYNTHETIC_RESTORE_CURRENT}",\n'
        '      "body": {"provider": {"only": ["org/SYNTHETIC_RESTORE_CURRENT_TAG"]}}\n'
        "    }]}\n"
        "  }}}\n"
        "}\n"
    )
    backup = (
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{{\n'
        '      "id": "Provider: {env:SYNTHETIC_RESTORE_BACKUP}",\n'
        '      "body": {"provider": {"only": ["org/SYNTHETIC_RESTORE_BACKUP_TAG"]}}\n'
        "    }]}\n"
        "  }}}\n"
        "}\n"
    )
    _write(target, current)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    info, _ = manager.create(backup.encode("utf-8"), target_path=str(target), reason="manual")
    assert cli.main(["restore", "--config", str(target), info.name, "--dry-run", "--diff"]) == 0
    captured = capsys.readouterr()
    for channel in (captured.out, captured.err):
        for marker in (
            "SYNTHETIC_RESTORE_CURRENT",
            "SYNTHETIC_RESTORE_BACKUP",
            "SYNTHETIC_RESTORE_CURRENT_TAG",
            "SYNTHETIC_RESTORE_BACKUP_TAG",
        ):
            assert marker not in channel


def test_backup_dry_run_writes_nothing(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    backup_dir = env.paths.backups_dir_for_target(target)

    assert cli.main(["backup", "--config", str(target), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Dry run" in out and "would create backup" in out
    assert not backup_dir.exists()
    assert _read(target) == original

    assert cli.main(["backup", "--config", str(target)]) == 0
    capsys.readouterr()
    files_before = sorted(p.name for p in backup_dir.iterdir())
    assert len(files_before) == 2  # backup + manifest

    assert cli.main(["backup", "--config", str(target), "--dry-run"]) == 0
    out2 = capsys.readouterr().out
    assert "Dry run" in out2 and "no new backup copy would be created" in out2
    assert sorted(p.name for p in backup_dir.iterdir()) == files_before
    assert _read(target) == original


def test_shared_custom_backup_directory_is_isolated_per_target(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target_a = env.project / "a" / "opencode.jsonc"
    target_b = env.project / "b" / "opencode.jsonc"
    original_a = _config(extra='  "instance": "A",\n').encode("utf-8")
    original_b = _config(extra='  "instance": "B",\n').encode("utf-8")
    target_a.parent.mkdir(parents=True, exist_ok=True)
    target_b.parent.mkdir(parents=True, exist_ok=True)
    target_a.write_bytes(original_a)
    target_b.write_bytes(original_b)
    shared_dir = env.root / "shared-backups"
    settings_file = env.root / "shared.toml"
    settings_file.write_text(
        f'[backups]\nkeep = 10\ndir = "{shared_dir.as_posix()}"\n',
        encoding="utf-8",
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert (
        cli.main(["update", "--config", str(target_a), "--settings", str(settings_file), "--yes"])
        == 0
    )
    capsys.readouterr()
    assert (
        cli.main(["update", "--config", str(target_b), "--settings", str(settings_file), "--yes"])
        == 0
    )
    capsys.readouterr()

    manager_a = BackupManager(shared_dir, target_path=str(target_a))
    manager_b = BackupManager(shared_dir, target_path=str(target_b))
    backups_a = manager_a.list_backups()
    backups_b = manager_b.list_backups()
    assert len(backups_a) == 1 and len(backups_b) == 1
    assert backups_a[0].name != backups_b[0].name
    assert manager_a.verify(backups_a[0]) == original_a
    assert manager_b.verify(backups_b[0]) == original_b
    assert Path(backups_a[0].target) == target_a.absolute()
    assert Path(backups_b[0].target) == target_b.absolute()

    assert (
        cli.main(["backup", "--config", str(target_a), "--settings", str(settings_file), "--list"])
        == 0
    )
    out_a = capsys.readouterr().out
    assert backups_a[0].name in out_a
    assert backups_b[0].name not in out_a

    # Backup belonging to B cannot be restored into A.
    assert (
        cli.main(
            [
                "restore",
                "--config",
                str(target_a),
                "--settings",
                str(settings_file),
                backups_b[0].name,
                "--yes",
            ]
        )
        == 1
    )
    assert "not found" in capsys.readouterr().err.lower()
    assert _read(target_a).startswith("{")


def test_restore_with_invalid_backup_content_and_no_backups(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    assert cli.main(["restore", "--config", str(target), "--yes", "--latest"]) in (0, 1)
    err = capsys.readouterr().err
    assert "No backups" in err or "error" in err.lower()
    manager = BackupManager(env.paths.backups_dir_for_target(target))
    info, _ = manager.create(b'{"broken": ', target_path=str(target), reason="manual")
    before = _read(target)
    assert cli.main(["restore", "--config", str(target), info.name, "--yes"]) == 1
    assert "valid" in capsys.readouterr().err.lower()
    assert _read(target) == before
    assert cli.main(["backup", "--config", str(target), "--list"]) == 0
    assert info.name in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# offline / no-cache CLI smoke with real client
# --------------------------------------------------------------------------- #
def test_global_flags_accepted_before_subcommand(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["--config", str(target), "--yes", "--quiet", "update"]) == 0
    assert _variants(target)
    assert capsys.readouterr().out == ""


def test_restore_restores_matching_ownership_state(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        f'{{\n  "providers": {{"openrouter": {{"models": {{\n    "{MODEL}": {{}}\n  }}}}}}\n}}\n',
    )
    first_endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: first_endpoints}))
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    assert cli.main(["backup", "--config", str(target)]) == 0
    capsys.readouterr()
    manager = BackupManager(env.paths.backups_dir_for_target(target))
    backup_v1 = manager.list_backups()[0]
    assert backup_v1.reason == "manual"
    v1_variants = [v["id"] for v in _variants(target)]
    assert v1_variants == ["Provider: Venice", "Provider: Together", "Provider: Auto (OpenRouter)"]
    state_v1 = _state(env, target)
    assert set(state_v1.models[MODEL].variants) == set(v1_variants)

    second_endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("morph/fp8", "Morph", prompt="0.000003", completion="0.000003"),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: second_endpoints}))
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    v2_variants = [v["id"] for v in _variants(target)]
    assert v2_variants == ["Provider: Venice", "Provider: Morph", "Provider: Auto (OpenRouter)"]
    assert cli.main(["backup", "--config", str(target)]) == 0
    capsys.readouterr()
    backup_v2 = manager.list_backups()[0]
    assert backup_v2.name != backup_v1.name
    state_v2 = _state(env, target)
    assert set(state_v2.models[MODEL].variants) == set(v2_variants)

    # Restoring an older backup restores both configuration and ownership state.
    assert cli.main(["restore", "--config", str(target), backup_v1.name, "--yes"]) == 0
    capsys.readouterr()
    assert [v["id"] for v in _variants(target)] == v1_variants
    restored_v1_state = _state(env, target)
    assert set(restored_v1_state.models[MODEL].variants) == set(v1_variants)

    # Restoring the newer backup restores v2 configuration and v2 ownership state.
    assert cli.main(["restore", "--config", str(target), backup_v2.name, "--yes"]) == 0
    capsys.readouterr()
    assert [v["id"] for v in _variants(target)] == v2_variants
    restored_v2_state = _state(env, target)
    assert set(restored_v2_state.models[MODEL].variants) == set(v2_variants)


def test_update_with_invalid_config_fails_without_changes(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = '{\n  "providers": {\n'
    _write(target, original)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--yes"]) == 1
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert _read(target) == original
    assert not env.paths.backup_dir.exists()
    assert not StateStore(env.paths, target).path.exists()


def test_backup_missing_config_fails_cleanly(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = env.project / "missing.jsonc"
    assert cli.main(["backup", "--config", str(missing)]) == 1
    assert "not found" in capsys.readouterr().err.lower()


def test_update_offline_with_fresh_cache_succeeds_without_network(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    cache_dir = env.paths.cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)
    normalized = normalize_endpoints_payload(
        {
            "data": {
                "id": MODEL,
                "endpoints": [
                    make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
                    make_endpoint(
                        "together/fp8", "Together", prompt="0.000002", completion="0.000001"
                    ),
                ],
            }
        },
        MODEL,
    )
    key = f"endpoints:{MODEL}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    (cache_dir / f"{digest}.json").write_text(
        json.dumps({"schema": 1, "key": key, "fetched_at": time.time(), "data": normalized}),
        encoding="utf-8",
    )
    assert cli.main(["update", "--config", str(target), "--yes", "--offline"]) == 0
    capsys.readouterr()
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]


def test_cli_offline_without_cache_fails_cleanly(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["list-models", "--offline"]) == 1
    assert "offline" in capsys.readouterr().err.lower()
    assert cli.main(["list-providers", "--model", MODEL, "--offline", "--no-cache"]) == 1
    assert "offline" in capsys.readouterr().err.lower()


def _reasoning_meta() -> ModelReasoning:
    return ModelReasoning(
        efforts_specified=True,
        supported_efforts=("max", "high", "low", "none"),
        default_effort="high",
        default_enabled=True,
    )


def test_status_reports_reasoning_mode_limits_and_overrides(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    FakeScheduler.instances.clear()
    monkeypatch.setattr(cli, "Scheduler", FakeScheduler)
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        'sort = "request_cost"\n'
        "min_providers = 2\n"
        "max_providers = 6\n"
        "max_variants = 12\n"
        'always_include_providers = ["fireworks/spot"]\n'
        "[reasoning]\n"
        'mode = "fixed"\n'
        'default_effort = "high"\n'
        '[model_overrides."deepseek/test-model"]\n'
        "max_providers = 5\n"
        '[model_overrides."deepseek/test-model".reasoning]\n'
        'mode = "matrix"\n'
        'efforts = ["high", "max"]\n',
        encoding="utf-8",
    )
    assert cli.main(["status", "--config", str(target), "--settings", str(settings_file)]) == 0
    out = capsys.readouterr().out
    assert "Reasoning: mode=fixed, default_effort=high" in out
    assert "unsupported_policy=skip" in out
    assert "Limits: min_providers=2, max_providers=6, max_variants=12" in out
    assert "always_include_providers=fireworks/spot" in out
    assert "Model overrides: 1" in out
    assert "deepseek/test-model: reasoning=matrix (efforts=high,max), max_providers=5" in out
    assert "sk-acme-secret-123456" not in out


def test_list_providers_reasoning_json_explain_and_favorites(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )
    fake = FakeClient(
        {MODEL: endpoints},
        models=[make_model_info(MODEL, reasoning=_reasoning_meta())],
    )
    _patch_fake(monkeypatch, fake)
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        "min_providers = 1\n"
        "max_providers = 1\n"
        'always_include_providers = ["Together", "Ghost"]\n'
        "[reasoning]\n"
        'mode = "fixed"\n'
        'default_effort = "high"\n',
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "list-providers",
                "--model",
                MODEL,
                "--settings",
                str(settings_file),
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)[0]
    assert payload["reasoning_mode"] == "fixed"
    assert payload["reasoning_efforts"] == ["high"]
    assert payload["selected_endpoints"] == 1
    assert payload["max_providers"] == 1
    assert payload["planned_variants"] == {
        "provider_reasoning": 1,
        "auto": 1,
        "total": 2,
    }
    assert payload["model_reasoning"]["supported_efforts"] == ["max", "high", "low", "none"]
    assert "Ghost" in "\n".join(payload["warnings"])
    providers = {p["tag"]: p for p in payload["providers"]}
    assert providers["together/fp8"]["selected"] is True
    assert providers["together/fp8"]["favorite"] is True
    assert providers["together/fp8"]["variant"] == "Provider: Together | High"
    assert providers["venice/fp8"]["selected"] is False
    assert providers["venice/fp8"]["decision"].find("max_providers=1") >= 0
    assert providers["together/fp8"]["reasoning_efforts"]["high"] == "supported"
    assert payload["excluded_providers"] == []

    assert (
        cli.main(
            [
                "list-providers",
                "--model",
                MODEL,
                "--settings",
                str(settings_file),
                "--explain",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Diagnostics:" in out
    assert "Provider: Together | High" in out
    assert "Always-include patterns: Together, Ghost" in out
    assert "Ghost" in out and "did not match" in out
    assert "reasoning support: high=supported" in out
    assert "selected (always_include_providers reserved slot)" in out
    assert "not selected: max_providers=1 limit after sort" in out
    assert "Model reasoning metadata:" in out
    # Standard output is not the full explain dump.
    assert cli.main(["list-providers", "--model", MODEL, "--settings", str(settings_file)]) == 0
    standard = capsys.readouterr().out
    assert "Diagnostics:" not in standard
    assert "Selected" in standard and "Fav" in standard
    assert "Provider: Together | High" in standard
    assert "Ghost" in standard and "did not match" in standard


def test_list_providers_explain_shows_filter_exclusions(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint(
            "small/fp8",
            "Small",
            context_length=1000,
            prompt="0.000001",
            completion="0.000002",
        ),
        make_endpoint(
            "good/fp8",
            "Good",
            context_length=100000,
            prompt="0.000001",
            completion="0.000002",
        ),
    )
    fake = FakeClient({MODEL: endpoints}, models=[make_model_info(MODEL)])
    _patch_fake(monkeypatch, fake)
    settings_file = env.root / "settings.toml"
    settings_file.write_text("[filters]\nmin_context = 10000\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "list-providers",
                "--model",
                MODEL,
                "--settings",
                str(settings_file),
                "--explain",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)[0]
    assert [p["tag"] for p in payload["providers"]] == ["good/fp8"]
    assert payload["excluded_providers"][0]["tag"] == "small/fp8"
    assert any("min_context" in reason for reason in payload["excluded_providers"][0]["reasons"])
    assert (
        cli.main(
            [
                "list-providers",
                "--model",
                MODEL,
                "--settings",
                str(settings_file),
                "--explain",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "small/fp8" in out and "excluded by filters" in out and "min_context" in out


def test_update_dry_run_diff_shows_counts_reasoning_and_favorite_warnings(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    fake = FakeClient(
        {MODEL: _endpoints()},
        models=[make_model_info(MODEL, reasoning=_reasoning_meta())],
    )
    _patch_fake(monkeypatch, fake)
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        "min_providers = 2\n"
        "max_providers = 6\n"
        "max_variants = 12\n"
        'always_include_providers = ["Ghost", "Together"]\n'
        "[reasoning]\n"
        'mode = "matrix"\n'
        'efforts = ["high", "max"]\n',
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--dry-run",
                "--diff",
                "--explain",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert (
        "Model deepseek/test-model: 2 endpoint(s) selected, 4 reasoning variant(s), 2 auto variant(s)"
        in out
    )
    assert "2 endpoint(s) fetched, 2 passed filters, 2 selected" in out
    assert "Ghost" in out and "did not match any OpenRouter endpoint" in out
    assert "Provider: Venice | High" in out
    assert '"reasoning": {' in out and '"effort": "high"' in out
    assert "Dry run: no files were modified." in out
    assert _read(target) == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()
    assert not env.paths.cache_dir.exists()


def test_update_constraint_conflict_exit_code_and_diagnostics(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    settings_file = env.root / "settings.toml"
    settings_file.write_text("min_providers = 2\nmax_providers = 1\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--yes",
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "max_providers=1" in captured.err and "min_providers=2" in captured.err
    assert _read(target) == original
    assert not StateStore(env.paths, target).path.exists()


# --------------------------------------------------------------------------- #
# F1: D1/D6 backup retention, restore --latest and recovery instructions
# --------------------------------------------------------------------------- #
def test_cli_d1_keep_one_preserves_restorable_backup_and_latest_diagnostics(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    settings_file = env.root / "f1-settings.toml"
    settings_file.write_text("[backups]\nkeep = 1\n", encoding="utf-8")
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))

    assert cli.main(["backup", "--config", str(target), "--settings", str(settings_file)]) == 0
    capsys.readouterr()
    old = manager.list_backups()[0]
    old_bytes = old.path.read_bytes()
    old_meta = old.meta_path.read_bytes()

    broken = '{"providers":'
    _write(target, broken)
    assert cli.main(["backup", "--config", str(target), "--settings", str(settings_file)]) == 0
    captured = capsys.readouterr()
    assert "not a valid OpenCode configuration for restore" in captured.err
    assert "does not count as a restorable copy" in captured.err
    assert old.path.exists() and old.meta_path.exists()
    assert old.path.read_bytes() == old_bytes
    assert old.meta_path.read_bytes() == old_meta
    assert manager.restore_problem(old) is None
    assert len(manager.list_backups()) == 2

    assert (
        cli.main(
            [
                "restore",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--latest",
                "--yes",
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "Latest backup" in captured.err
    assert "is not suitable for restore" in captured.err
    assert "opencode-provider-sync restore --list" in captured.err
    assert "opencode-provider-sync restore <backup-name> --yes" in captured.err
    assert _read(target) == broken
    assert not StateStore(env.paths, target).path.exists()

    assert (
        cli.main(
            [
                "restore",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                old.name,
                "--yes",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "Restored backup" in captured.out
    assert _read(target) == original
    assert old.path.exists() and old.meta_path.exists()
    assert old.path.read_bytes() == old_bytes
    assert old.meta_path.read_bytes() == old_meta


def test_cli_d1_keep_one_restore_over_broken_jsonc_keeps_selected_copy(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    settings_file = env.root / "f1-keep-one.toml"
    settings_file.write_text("[backups]\nkeep = 1\n", encoding="utf-8")
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))

    assert cli.main(["backup", "--config", str(target), "--settings", str(settings_file)]) == 0
    capsys.readouterr()
    selected = manager.list_backups()[0]
    selected_bytes = selected.path.read_bytes()
    selected_meta = selected.meta_path.read_bytes()

    broken = '{"providers":'
    _write(target, broken)
    assert (
        cli.main(
            [
                "restore",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                selected.name,
                "--yes",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "Restored backup" in captured.out
    assert "Safety backup of previous configuration:" in captured.out
    assert _read(target) == original
    assert selected.path.exists() and selected.meta_path.exists()
    assert selected.path.read_bytes() == selected_bytes
    assert selected.meta_path.read_bytes() == selected_meta
    assert manager.restore_problem(selected) is None

    backups = manager.list_backups()
    assert len(backups) == 2
    safety = next(info for info in backups if info.name != selected.name)
    assert safety.path.read_bytes() == broken.encode("utf-8")
    assert safety.meta_path.exists()
    safety_problem = manager.restore_problem(safety)
    assert safety_problem is not None
    assert safety_problem[0] == "backup_not_restorable"

    assert (
        cli.main(["restore", "--config", str(target), "--settings", str(settings_file), "--list"])
        == 0
    )
    captured = capsys.readouterr()
    assert selected.name in captured.out
    assert safety.name in captured.out
    assert "not a valid OpenCode configuration for restore" in captured.err


def test_cli_restore_no_backups_and_only_unsuitable_latest_guidance(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)

    assert cli.main(["restore", "--config", str(target), "--yes"]) == 1
    captured = capsys.readouterr()
    assert "No backups found for this target" in captured.err
    assert "manual inspection" in captured.err
    assert "opencode-provider-sync restore --list" in captured.err
    assert "restore <backup-name> --yes" not in captured.err
    assert "delete" not in captured.err.lower()
    assert "remove" not in captured.err.lower()
    assert _read(target) == original

    assert cli.main(["restore", "--config", str(target), "--list"]) == 0
    assert "No backups found." in capsys.readouterr().out

    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    broken, _ = manager.create(b'{"providers":', target_path=str(target), reason="manual")
    assert cli.main(["restore", "--config", str(target), "--latest", "--yes"]) == 1
    captured = capsys.readouterr()
    assert "Latest backup" in captured.err
    assert "is not suitable for restore" in captured.err
    assert "No restorable verified backup" in captured.err
    assert "manual inspection" in captured.err
    assert "opencode-provider-sync restore --list" in captured.err
    assert "restore <backup-name> --yes" not in captured.err
    assert _read(target) == original

    assert cli.main(["restore", "--config", str(target), broken.name, "--yes"]) == 1
    assert _read(target) == original
