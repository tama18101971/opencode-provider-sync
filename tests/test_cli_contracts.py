"""CLI contract and test-isolation regression tests (S01)."""

from __future__ import annotations

import argparse
import io
import json
import os
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync
import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import (
    FakeClient,
    IsolatedEnv,
    make_endpoint,
    make_endpoints,
    make_model_info,
)
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.errors import ToolError
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.scheduler import Scheduler, ScheduleResult
from opencode_provider_sync.state import StateStore

MODEL = "deepseek/test-model"
COMMANDS = (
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
)
COMMAND_BASES: dict[str, list[str]] = {
    "discover": ["discover"],
    "list-models": ["list-models"],
    "list-providers": ["list-providers", "--model", "a/b"],
    "update": ["update"],
    "status": ["status"],
    "validate": ["validate"],
    "backup": ["backup"],
    "restore": ["restore"],
    "install-schedule": ["install-schedule"],
    "uninstall-schedule": ["uninstall-schedule"],
}
COMMON_DEFAULTS: dict[str, Any] = {
    "config": None,
    "settings": None,
    "sort": None,
    "exclude_provider": [],
    "min_quantization_bits": None,
    "allow_unknown_quantization": None,
    "dry_run": False,
    "diff": False,
    "allow_stale_cache": False,
    "offline": False,
    "no_cache": False,
    "yes": False,
    "verbose": False,
    "quiet": False,
    "lock_timeout": None,
}
COMMAND_DEFAULTS: dict[str, dict[str, Any]] = {
    "discover": {"json": False},
    "list-models": {"free_only": False, "exclude_model": [], "json": False},
    "list-providers": {"model": ["a/b"], "json": False, "explain": False},
    "update": {
        "model": [],
        "free_only": False,
        "exclude_model": [],
        "add_missing": False,
        "explain": False,
    },
    "status": {},
    "validate": {},
    "backup": {"list_backups": False},
    "restore": {"backup": None, "list_backups": False, "latest": False},
    "install-schedule": {"time": None, "task_name": None},
    "uninstall-schedule": {"task_name": None},
}


class FakeScheduler:
    instances: list[FakeScheduler] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.calls: list[tuple[str, dict[str, Any]]] = []
        FakeScheduler.instances.append(self)

    def install(self, **kwargs: Any) -> ScheduleResult:
        self.calls.append(("install", kwargs))
        return ScheduleResult(
            True,
            "fake",
            "install",
            f"Fake installed {kwargs['task_name']} at {kwargs['time']}",
        )

    def uninstall(self, **kwargs: Any) -> ScheduleResult:
        self.calls.append(("uninstall", kwargs))
        return ScheduleResult(True, "fake", "uninstall", f"Fake uninstalled {kwargs['task_name']}")

    def status(self, **kwargs: Any) -> ScheduleResult:
        self.calls.append(("status", kwargs))
        return ScheduleResult(
            True,
            "fake",
            "status",
            f"Fake schedule status for {kwargs['task_name']}",
        )


class FakeStdin(io.StringIO):
    def __init__(self, text: str = "", *, tty: bool) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config(model: str = MODEL) -> str:
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{model}",\n'
        '  "providers": {"acme": {"apiKey": "sk-acme-secret-123456"}},\n'
        "}\n"
    )


def _endpoints(model: str = MODEL) -> list[Any]:
    return make_endpoints(
        model,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _patch_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> None:
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)


def _snapshot(root: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        key = path.relative_to(root).as_posix()
        if path.is_dir():
            result[key + "/"] = None
        else:
            result[key] = path.read_bytes()
    return result


def _common_flags() -> list[str]:
    return [
        "--config",
        "cfg.jsonc",
        "--settings",
        "settings.toml",
        "--sort",
        "input",
        "--exclude-provider",
        "alpha",
        "--exclude-provider",
        "beta",
        "--dry-run",
        "--diff",
        "--allow-stale-cache",
        "--offline",
        "--no-cache",
        "--yes",
        "--verbose",
        "--quiet",
        "--lock-timeout",
        "3.5",
    ]


def _common_values() -> dict[str, Any]:
    return {
        "config": "cfg.jsonc",
        "settings": "settings.toml",
        "sort": "input",
        "exclude_provider": ["alpha", "beta"],
        "dry_run": True,
        "diff": True,
        "allow_stale_cache": True,
        "offline": True,
        "no_cache": True,
        "yes": True,
        "verbose": True,
        "quiet": True,
        "lock_timeout": 3.5,
    }


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


# --------------------------------------------------------------------------- #
# Parser contract
# --------------------------------------------------------------------------- #
def test_parser_defines_all_ten_commands_and_exact_defaults() -> None:
    parser = cli.build_parser()
    assert parser.prog == "opencode-provider-sync"
    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert len(sub_actions) == 1
    assert set(sub_actions[0].choices) == set(COMMANDS)

    sort_action = next(a for a in parser._actions if "--sort" in a.option_strings)
    assert tuple(sort_action.choices or ()) == (
        "name",
        "input",
        "output",
        "request_cost",
        "priority",
        "cache_read",
        "cache_write",
    )
    lock_action = next(a for a in parser._actions if "--lock-timeout" in a.option_strings)
    assert lock_action.type is float

    for command, base in COMMAND_BASES.items():
        namespace = parser.parse_args(base)
        values = {key: value for key, value in vars(namespace).items() if key != "func"}
        expected = {
            **COMMON_DEFAULTS,
            "command": command,
            **COMMAND_DEFAULTS[command],
        }
        assert values == expected, command
        assert namespace.func is getattr(cli, f"cmd_{command.replace('-', '_')}")


def test_command_specific_arguments_parse() -> None:
    parser = cli.build_parser()

    ns = parser.parse_args(["discover", "--json"])
    assert ns.json is True

    ns = parser.parse_args(
        [
            "list-models",
            "--free-only",
            "--exclude-model",
            "a/*",
            "--exclude-model",
            "b/c",
            "--json",
        ]
    )
    assert ns.free_only is True
    assert ns.exclude_model == ["a/*", "b/c"]
    assert ns.json is True

    ns = parser.parse_args(
        ["list-providers", "--model", "a/b", "--model", "c/d", "--json", "--explain"]
    )
    assert ns.model == ["a/b", "c/d"]
    assert ns.json is True and ns.explain is True

    ns = parser.parse_args(
        [
            "update",
            "--model",
            "a/b",
            "--free-only",
            "--exclude-model",
            "x/y",
            "--add-missing",
            "--explain",
        ]
    )
    assert ns.model == ["a/b"]
    assert ns.free_only is True
    assert ns.exclude_model == ["x/y"]
    assert ns.add_missing is True and ns.explain is True

    ns = parser.parse_args(["backup", "--list"])
    assert ns.list_backups is True

    ns = parser.parse_args(["restore", "backup-name", "--list", "--latest"])
    assert ns.backup == "backup-name"
    assert ns.list_backups is True and ns.latest is True

    ns = parser.parse_args(["install-schedule", "--time", "09:15", "--task-name", "Custom"])
    assert ns.time == "09:15" and ns.task_name == "Custom"

    ns = parser.parse_args(["uninstall-schedule", "--task-name", "Custom"])
    assert ns.task_name == "Custom"


@pytest.mark.parametrize("command", COMMANDS)
def test_common_flags_work_before_and_after_subcommand(command: str) -> None:
    parser = cli.build_parser()
    base = COMMAND_BASES[command]
    flags = _common_flags()
    expected_common = _common_values()
    for argv in (flags + base, base + flags):
        namespace = parser.parse_args(argv)
        values = {key: value for key, value in vars(namespace).items() if key != "func"}
        assert values["command"] == command
        for key, value in expected_common.items():
            assert values[key] == value, (command, key)
        for key, value in COMMAND_DEFAULTS[command].items():
            assert values[key] == value, (command, key)


def test_mixed_common_flag_positions_are_preserved() -> None:
    parser = cli.build_parser()
    ns = parser.parse_args(
        ["--config", "cfg.jsonc", "update", "--yes", "--exclude-provider", "alpha"]
    )
    assert ns.config == "cfg.jsonc"
    assert ns.yes is True
    assert ns.exclude_provider == ["alpha"]
    assert ns.command == "update"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["unknown-command"],
        ["list-providers"],
        ["list-providers", "--model", "a/b", "--sort", "bogus"],
        ["update", "--lock-timeout", "not-a-number"],
        ["discover", "--version"],
    ],
)
def test_parser_errors_exit_2_on_stderr(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(argv)
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err


# --------------------------------------------------------------------------- #
# Version, help, Qt and read-only behavior
# --------------------------------------------------------------------------- #
def test_version_and_help_contract(env: IsolatedEnv, capsys: pytest.CaptureFixture[str]) -> None:
    before = _snapshot(env.root)

    with pytest.raises(SystemExit) as info:
        cli.main(["--version"])
    assert info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == f"opencode-provider-sync {opencode_provider_sync.__version__}\n"
    assert captured.err == ""

    with pytest.raises(SystemExit) as info:
        cli.main(["--help"])
    assert info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("usage: opencode-provider-sync")
    assert captured.err == ""
    for command in COMMANDS:
        assert command in captured.out
    for flag in ("--config", "--dry-run", "--yes", "--lock-timeout"):
        assert flag in captured.out

    with pytest.raises(SystemExit) as info:
        cli.main(["update", "--help"])
    assert info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("usage: opencode-provider-sync update")
    assert "--add-missing" in captured.out
    assert captured.err == ""

    assert _snapshot(env.root) == before


def test_module_entry_point_runs_outside_checkout(env: IsolatedEnv) -> None:
    before = _snapshot(env.root)
    proc = subprocess.run(
        [sys.executable, "-m", "opencode_provider_sync", "--version"],
        cwd=env.project,
        env=env.child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"opencode-provider-sync {opencode_provider_sync.__version__}"
    assert proc.stderr == ""
    assert _snapshot(env.root) == before


def test_cli_import_does_not_load_qt_or_tomlkit(env: IsolatedEnv) -> None:
    script = (
        "import json, sys\n"
        "import opencode_provider_sync.cli\n"
        "blocked_roots = {'PySide6', 'PyQt6', 'PyQt5', 'PySide2', 'shiboken6', "
        "'shiboken2', 'tomlkit'}\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules\n"
        "    if name.split('.')[0] in blocked_roots\n"
        "    or name == 'opencode_provider_sync.gui'\n"
        "    or name.startswith('opencode_provider_sync.gui.')\n"
        ")\n"
        "print(json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=env.project,
        env=env.child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == []


def test_all_ten_commands_smoke_without_writes(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    fake = FakeClient({MODEL: _endpoints()}, models=[make_model_info(MODEL)])
    _patch_fake(monkeypatch, fake)
    FakeScheduler.instances.clear()
    monkeypatch.setattr(cli, "Scheduler", FakeScheduler)
    before = _snapshot(env.root)

    assert cli.main(["discover", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["platform"]
    assert captured.err == ""

    assert cli.main(["list-models", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)[0]["id"] == MODEL
    assert captured.err == ""

    assert cli.main(["list-providers", "--model", MODEL, "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)[0]["model"] == MODEL
    assert captured.err == ""

    assert cli.main(["update", "--config", str(target), "--dry-run", "--diff"]) == 0
    captured = capsys.readouterr()
    assert "Dry run: no files were modified." in captured.out
    assert captured.err == ""

    assert cli.main(["status", "--config", str(target)]) == 0
    captured = capsys.readouterr()
    assert "Target:" in captured.out
    assert "Configuration: valid JSONC" in captured.out
    assert "API cache:" in captured.out
    assert "Fake schedule status" in captured.out
    assert captured.err == ""

    assert cli.main(["validate", "--config", str(target)]) == 0
    captured = capsys.readouterr()
    assert "OK:" in captured.out
    assert captured.err == ""

    assert cli.main(["backup", "--config", str(target), "--list"]) == 0
    captured = capsys.readouterr()
    assert "No backups found." in captured.out
    assert captured.err == ""

    assert cli.main(["restore", "--config", str(target), "--list"]) == 0
    captured = capsys.readouterr()
    assert "No backups found." in captured.out
    assert captured.err == ""

    assert cli.main(["install-schedule", "--config", str(target), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Fake installed" in captured.out
    assert captured.err == ""
    install_call = FakeScheduler.instances[-1].calls[-1]
    assert install_call[0] == "install"
    assert install_call[1]["dry_run"] is True
    assert install_call[1]["time"] == "08:00"
    assert install_call[1]["task_name"] == "OpenCodeProviderSync"
    assert "update" in install_call[1]["command"]
    assert "--yes" in install_call[1]["command"]

    assert cli.main(["uninstall-schedule", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Fake uninstalled" in captured.out
    assert captured.err == ""
    uninstall_call = FakeScheduler.instances[-1].calls[-1]
    assert uninstall_call[0] == "uninstall"
    assert uninstall_call[1]["dry_run"] is True

    assert _snapshot(env.root) == before


# --------------------------------------------------------------------------- #
# Streams, JSON, exit codes
# --------------------------------------------------------------------------- #
def test_json_stdout_and_error_streams(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeClient(
        {MODEL: _endpoints()},
        models=[make_model_info(MODEL, prompt="0.000001", completion="0.000002")],
    )
    _patch_fake(monkeypatch, fake)

    assert cli.main(["discover", "--json"]) == 0
    captured = capsys.readouterr()
    discover_payload = json.loads(captured.out)
    assert set(discover_payload) == {
        "cwd",
        "global_dir",
        "platform",
        "candidates",
        "writable",
        "notes",
        "saved_target",
        "default_new_path",
    }
    assert captured.err == ""

    assert cli.main(["list-models", "--json"]) == 0
    captured = capsys.readouterr()
    models_payload = json.loads(captured.out)
    assert len(models_payload) == 1
    assert set(models_payload[0]) == {
        "id",
        "name",
        "context_length",
        "prompt_price_per_million",
        "completion_price_per_million",
        "free",
    }
    assert models_payload[0]["prompt_price_per_million"] == "1"
    assert captured.err == ""

    assert cli.main(["list-providers", "--model", MODEL, "--json"]) == 0
    captured = capsys.readouterr()
    providers_payload = json.loads(captured.out)
    assert len(providers_payload) == 1
    assert set(providers_payload[0]) == {
        "model",
        "source",
        "reasoning_mode",
        "reasoning_efforts",
        "model_reasoning",
        "selected_endpoints",
        "max_providers",
        "max_variants",
        "always_include_providers",
        "planned_variants",
        "warnings",
        "conflicts",
        "excluded_providers",
        "providers",
    }
    assert providers_payload[0]["model"] == MODEL
    assert providers_payload[0]["providers"]
    assert captured.err == ""

    # Errors go to stderr, never to stdout.
    assert cli.main(["validate", "--config", str(env.project / "missing.jsonc")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Configuration not found" in captured.err

    assert cli.main(["list-providers", "--model", "bad/id/extra"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error:")

    assert cli.main(["list-models", "--quiet"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    stale = FakeClient(
        {MODEL: _endpoints()},
        models=[make_model_info(MODEL)],
        source="cache-stale",
        warning="old cache",
    )
    _patch_fake(monkeypatch, stale)
    assert cli.main(["list-models"]) == 0
    captured = capsys.readouterr()
    assert "OpenRouter models" in captured.out
    assert "stale" in captured.err.lower()


def test_exit_codes_0_1_2_and_130(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["discover"]) == 0
    assert capsys.readouterr().err == ""

    assert cli.main(["validate", "--config", str(env.project / "missing.jsonc")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err

    with pytest.raises(SystemExit) as info:
        cli.main(["not-a-command"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err

    def raise_tool_error(_args: argparse.Namespace) -> int:
        raise ToolError("synthetic tool failure")

    monkeypatch.setattr(cli, "cmd_discover", raise_tool_error)
    assert cli.main(["discover"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: synthetic tool failure\n"

    def raise_os_error(_args: argparse.Namespace) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(cli, "cmd_discover", raise_os_error)
    assert cli.main(["discover"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: disk full\n"

    def raise_interrupt(_args: argparse.Namespace) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "cmd_discover", raise_interrupt)
    assert cli.main(["discover"]) == 130
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Interrupted\n"

    target = env.project / "opencode.jsonc"
    _write(target, _config())

    def interrupt_update(*_args: Any, **_kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "run_update", interrupt_update)
    assert cli.main(["update", "--config", str(target), "--dry-run"]) == 130
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Interrupted\n"
    assert target.read_text(encoding="utf-8") == _config()


# --------------------------------------------------------------------------- #
# TTY behavior
# --------------------------------------------------------------------------- #
def test_update_tty_confirmation_and_non_interactive_refusal(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin(tty=False))
    assert cli.main(["update", "--config", str(target)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Refusing to modify configuration without --yes" in captured.err
    assert target.read_text(encoding="utf-8") == _config()
    assert not env.paths.backup_dir.exists()
    assert not env.paths.state_dir.exists()
    assert not env.paths.cache_dir.exists()

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("n\n", tty=True))
    assert cli.main(["update", "--config", str(target)]) == 0
    captured = capsys.readouterr()
    assert "Aborted; nothing was written." in captured.out
    assert target.read_text(encoding="utf-8") == _config()
    assert not env.paths.backup_dir.exists()
    assert not StateStore(env.paths, target).path.exists()
    assert not env.paths.cache_dir.exists()

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("y\n", tty=True))
    assert cli.main(["update", "--config", str(target)]) == 0
    captured = capsys.readouterr()
    assert "Updated" in captured.out
    assert "Provider: Venice" in target.read_text(encoding="utf-8")


def test_tty_target_selection_and_refusal(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    global_file = env.xdg / "opencode" / "opencode.jsonc"
    project_file = env.project / "opencode.jsonc"
    _write(global_file, '{"model": "openrouter/a/b"}\n')
    _write(project_file, '{"model": "openrouter/c/d"}\n')

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("2\n", tty=False))
    assert cli.main(["validate"]) == 1
    captured = capsys.readouterr()
    assert "Refusing to choose silently" in captured.err

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("2\n", tty=True))
    assert cli.main(["validate"]) == 0
    captured = capsys.readouterr()
    assert "OK:" in captured.out
    assert str(project_file.absolute()) in captured.out
    assert "selected interactively" in captured.out
    assert captured.err == ""


def test_tty_restore_selection_and_confirmation(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    info, created = manager.create(
        original.encode("utf-8"), target_path=str(target), reason="manual"
    )
    assert created
    changed = _config(MODEL).replace('"acme"', '"changed"')
    _write(target, changed)

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("1\n", tty=False))
    assert cli.main(["restore", "--config", str(target)]) == 1
    captured = capsys.readouterr()
    assert "Specify a backup name or --latest" in captured.err
    assert target.read_text(encoding="utf-8") == changed

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("1\ny\n", tty=True))
    assert cli.main(["restore", "--config", str(target)]) == 0
    captured = capsys.readouterr()
    assert "Available backups:" in captured.out
    assert info.name in captured.out
    assert "Restored backup" in captured.out
    assert target.read_text(encoding="utf-8") == original


def test_tty_schedule_confirmation(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    FakeScheduler.instances.clear()
    monkeypatch.setattr(cli, "Scheduler", FakeScheduler)

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("n\n", tty=True))
    assert cli.main(["install-schedule", "--config", str(target)]) == 0
    captured = capsys.readouterr()
    assert "Aborted; scheduled task was not installed." in captured.out
    assert FakeScheduler.instances[-1].calls == []

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("y\n", tty=True))
    assert cli.main(["install-schedule", "--config", str(target)]) == 0
    capsys.readouterr()
    call = FakeScheduler.instances[-1].calls[-1]
    assert call[0] == "install" and call[1]["dry_run"] is False

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("n\n", tty=True))
    assert cli.main(["uninstall-schedule"]) == 0
    captured = capsys.readouterr()
    assert "Aborted; scheduled task was not changed." in captured.out
    assert FakeScheduler.instances[-1].calls == []

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin("y\n", tty=True))
    assert cli.main(["uninstall-schedule"]) == 0
    capsys.readouterr()
    call = FakeScheduler.instances[-1].calls[-1]
    assert call[0] == "uninstall" and call[1]["dry_run"] is False


# --------------------------------------------------------------------------- #
# Dry-run and isolation
# --------------------------------------------------------------------------- #
def test_dry_run_operations_never_write(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    FakeScheduler.instances.clear()
    monkeypatch.setattr(cli, "Scheduler", FakeScheduler)
    before = _snapshot(env.root)

    assert cli.main(["update", "--config", str(target), "--dry-run", "--diff", "--verbose"]) == 0
    captured = capsys.readouterr()
    assert "Dry run: no files were modified." in captured.out
    assert captured.err == ""
    assert _snapshot(env.root) == before

    assert cli.main(["backup", "--config", str(target), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Dry run" in captured.out
    assert _snapshot(env.root) == before

    assert cli.main(["install-schedule", "--config", str(target), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Fake installed" in captured.out
    assert FakeScheduler.instances[-1].calls[-1][1]["dry_run"] is True
    assert _snapshot(env.root) == before

    assert cli.main(["uninstall-schedule", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Fake uninstalled" in captured.out
    assert FakeScheduler.instances[-1].calls[-1][1]["dry_run"] is True
    assert _snapshot(env.root) == before

    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    info, created = manager.create(
        original.encode("utf-8"), target_path=str(target), reason="manual"
    )
    assert created
    changed = original.replace('"acme"', '"changed"')
    _write(target, changed)
    before_restore = _snapshot(env.root)
    assert cli.main(["restore", "--config", str(target), info.name, "--dry-run", "--diff"]) == 0
    captured = capsys.readouterr()
    assert "Dry run" in captured.out
    assert target.read_text(encoding="utf-8") == changed
    assert _snapshot(env.root) == before_restore


@pytest.fixture
def foreign_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    foreign_config = tmp_path / "foreign.jsonc"
    foreign_config.write_text('{"model": "openrouter/foreign/model"}\n', encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG", str(foreign_config))
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "foreign-config-dir"))
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"model":"openrouter/foreign/model"}')
    monkeypatch.setenv("OPENCODE_CLI_CONFIG_CONTENT", '{"model":"openrouter/foreign/model"}')
    monkeypatch.setenv("OPENCODE_DISABLE_PROJECT_CONFIG", "1")
    monkeypatch.setenv("OPENCODE_PROVIDER_SYNC_HOME", str(tmp_path / "foreign-home"))
    return foreign_config


def test_foreign_inherited_environment_is_cleared(
    foreign_env: Path,
    isolated_env: IsolatedEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for key in (
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_DIR",
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_CLI_CONFIG_CONTENT",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
    ):
        assert key not in os.environ
    assert os.environ["OPENCODE_PROVIDER_SYNC_HOME"] == str(isolated_env.app_home)
    assert str(foreign_env) not in os.environ.get("OPENCODE_CONFIG", "")

    assert cli.main(["discover", "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["candidates"] == []
    assert payload["notes"] == []
    assert str(foreign_env) not in captured.out


def test_windows_platform_substitution(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    win_root = env.root / "winprofile"
    local = win_root / "local"
    home = win_root / "home"
    program_data = win_root / "programdata"
    win_paths = AppPaths.resolve(
        env={"LOCALAPPDATA": str(local), "USERPROFILE": str(home)},
        platform="win32",
    )
    assert win_paths.settings_file == local / "opencode-provider-sync" / "config.toml"
    assert win_paths.state_dir == local / "opencode-provider-sync" / "state"
    assert win_paths.cache_dir == local / "opencode-provider-sync" / "cache"
    assert win_paths.backup_dir == local / "opencode-provider-sync" / "backups"

    override_root = win_root / "override"
    override = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(override_root), "LOCALAPPDATA": str(local)},
        platform="win32",
    )
    assert override.settings_file == override_root / "config.toml"
    assert override.state_dir == override_root / "state"

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("OPENCODE_PROVIDER_SYNC_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ProgramData", str(program_data))
    monkeypatch.setenv("PROGRAMDATA", str(program_data))

    global_file = env.xdg / "opencode" / "opencode.jsonc"
    _write(global_file, '{"model": "openrouter/a/b"}\n')
    system_file = program_data / "opencode" / "opencode.json"
    _write(system_file, '{"model": "openrouter/system/model"}\n')

    assert cli.main(["discover", "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["platform"] == "win32"
    kinds = {(c["kind"], c["path"], c["writable"]) for c in payload["candidates"]}
    assert ("global", str(global_file.absolute()), True) in kinds
    assert ("system", str(system_file.absolute()), False) in kinds
    assert captured.err == ""

    target = env.project / "opencode.jsonc"
    _write(target, _config())
    assert cli.main(["install-schedule", "--config", str(target), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Would register daily Windows scheduled task" in captured.out
    assert captured.err == ""

    assert cli.main(["uninstall-schedule", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Would delete scheduled task" in captured.out
    assert captured.err == ""


def test_unmocked_network_and_real_scheduler_are_blocked(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(AssertionError, match="network"):
        urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=1)
    with pytest.raises(AssertionError, match="network"):
        socket.create_connection(("openrouter.ai", 443), timeout=1)

    guard_paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(env.root / "guard-app")},
        platform="linux",
    )
    scheduler = Scheduler(platform="linux", paths=guard_paths)
    with pytest.raises(AssertionError, match="scheduler"):
        scheduler.install(
            task_name="T", time="08:00", command=["python", "-m", "opencode_provider_sync"]
        )

    with pytest.raises(AssertionError, match="network"):
        cli.main(["list-models", "--no-cache"])
    capsys.readouterr()

    target = env.project / "opencode.jsonc"
    _write(target, _config())
    with pytest.raises(AssertionError, match="scheduler"):
        cli.main(["install-schedule", "--config", str(target), "--yes"])
    capsys.readouterr()
