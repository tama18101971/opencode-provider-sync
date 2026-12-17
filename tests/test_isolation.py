"""Regression tests for A26 test-profile isolation (A01)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from conftest import IsolatedEnv
from opencode_provider_sync.discovery import discover_configs
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.scheduler import Scheduler

TESTS_DIR = Path(__file__).resolve().parent


def _write_config(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _snapshot(root: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        key = path.relative_to(root).as_posix()
        result[key] = None if path.is_dir() else path.read_bytes()
    return result


def _hostile_env(tmp_path: Path) -> dict[str, str]:
    hostile = tmp_path / "hostile-profile"
    env = os.environ.copy()
    for key in list(env):
        if key.upper().startswith("OPENCODE_") or key.upper().startswith("OCPS_"):
            env.pop(key, None)
    env.update(
        {
            "HOME": str(hostile / "home"),
            "USERPROFILE": str(hostile / "home"),
            "XDG_CONFIG_HOME": str(hostile / "xdg"),
            "XDG_DATA_HOME": str(hostile / "data"),
            "XDG_CACHE_HOME": str(hostile / "cache"),
            "XDG_STATE_HOME": str(hostile / "state"),
            "APPDATA": str(hostile / "appdata"),
            "LOCALAPPDATA": str(hostile / "localappdata"),
            "ProgramData": str(hostile / "programdata"),
            "PROGRAMDATA": str(hostile / "programdata"),
            "OPENCODE_PROVIDER_SYNC_HOME": str(hostile / "apphome"),
            "OPENCODE_CONFIG": str(hostile / "explicit" / "opencode.jsonc"),
            "OPENCODE_CONFIG_DIR": str(hostile / "config-dir"),
            "OPENCODE_CONFIG_CONTENT": '{"model":"openrouter/hostile/model"}',
            "OPENCODE_CLI_CONFIG_CONTENT": '{"model":"openrouter/hostile/cli"}',
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        }
    )
    return env


def test_external_config_outside_active_root_is_not_discovered(
    tmp_path: Path, isolated_env: IsolatedEnv
) -> None:
    external_root = tmp_path / "external-stand"
    child = external_root / "child"
    child.mkdir(parents=True)
    payload = b'{"model": "openrouter/synthetic/external"}\n'
    external = _write_config(external_root / "opencode.jsonc", payload)
    before_mtime = external.stat().st_mtime_ns

    result = discover_configs(cwd=child, env=isolated_env.env, platform="win32")

    candidate_paths = [c.path for c in result.candidates]
    writable_paths = [c.path for c in result.writable]
    assert external.absolute() not in candidate_paths
    assert external.absolute() not in writable_paths
    assert external.read_bytes() == payload
    assert external.stat().st_mtime_ns == before_mtime


def test_internal_ancestor_config_inside_active_root_is_discovered(
    isolated_env: IsolatedEnv,
) -> None:
    internal = _write_config(
        isolated_env.root / "opencode.jsonc",
        b'{"model": "openrouter/synthetic/internal"}\n',
    )

    result = discover_configs(cwd=isolated_env.project, env=isolated_env.env, platform="win32")

    assert internal.absolute() in [c.path for c in result.writable]


def test_environment_is_cleared_before_import_in_child(tmp_path: Path) -> None:
    env = _hostile_env(tmp_path)
    hostile_config = Path(env["OPENCODE_CONFIG"])
    payload = b'{"model": "openrouter/hostile/inherited"}\n'
    _write_config(hostile_config, payload)
    # Load tests/conftest.py directly, without the parent bootstrap sitecustomize.
    env["PYTHONPATH"] = str(TESTS_DIR)
    script = (
        "import json, os, sys\n"
        f"sys.path.insert(0, {str(TESTS_DIR)!r})\n"
        "import conftest\n"
        "from opencode_provider_sync.paths import AppPaths\n"
        "print(json.dumps({\n"
        "    'opencode': {k: v for k, v in os.environ.items() "
        "if k.upper().startswith('OPENCODE_')},\n"
        "    'settings': str(AppPaths.resolve().settings_file),\n"
        "    'cwd': os.getcwd(),\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert "OPENCODE_CONFIG" not in data["opencode"]
    assert "OPENCODE_CONFIG_DIR" not in data["opencode"]
    assert "OPENCODE_CONFIG_CONTENT" not in data["opencode"]
    assert "OPENCODE_CLI_CONFIG_CONTENT" not in data["opencode"]
    assert data["opencode"].get("OPENCODE_PROVIDER_SYNC_HOME") != env["OPENCODE_PROVIDER_SYNC_HOME"]
    assert env["OPENCODE_PROVIDER_SYNC_HOME"] not in data["settings"]
    assert not Path(data["cwd"]).is_relative_to(tmp_path)
    assert hostile_config.read_bytes() == payload


def test_child_cli_uses_same_profile_and_ignores_hostile_environment(
    tmp_path: Path, isolated_env: IsolatedEnv
) -> None:
    hostile = tmp_path / "child-hostile"
    hostile_config = _write_config(
        hostile / "explicit" / "opencode.jsonc",
        b'{"model": "openrouter/hostile/child"}\n',
    )
    payload = hostile_config.read_bytes()
    env = os.environ.copy()
    for key in list(env):
        if key.upper().startswith("OPENCODE_"):
            env.pop(key, None)
    env.update(
        {
            "HOME": str(hostile / "home"),
            "USERPROFILE": str(hostile / "home"),
            "XDG_CONFIG_HOME": str(hostile / "xdg"),
            "ProgramData": str(hostile / "programdata"),
            "PROGRAMDATA": str(hostile / "programdata"),
            "OPENCODE_PROVIDER_SYNC_HOME": str(hostile / "apphome"),
            "OPENCODE_CONFIG": str(hostile_config),
            "OPENCODE_CONFIG_DIR": str(hostile / "config-dir"),
            "OPENCODE_CONFIG_CONTENT": '{"model":"openrouter/hostile/child"}',
        }
    )
    before = _snapshot(isolated_env.root)

    proc = subprocess.run(
        [sys.executable, "-m", "opencode_provider_sync", "discover", "--json"],
        cwd=isolated_env.project,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    payload_json = json.loads(proc.stdout)
    assert payload_json["global_dir"] == str((isolated_env.xdg / "opencode").absolute())
    assert str(hostile_config.absolute()) not in proc.stdout
    assert all(c["path"] != str(hostile_config.absolute()) for c in payload_json["candidates"])
    assert payload_json["candidates"] == []
    assert hostile_config.read_bytes() == payload
    assert _snapshot(isolated_env.root) == before


def test_child_python_blocks_network_and_scheduler(
    tmp_path: Path, isolated_env: IsolatedEnv
) -> None:
    script = (
        "import json, socket, urllib.request\n"
        "from opencode_provider_sync.paths import AppPaths\n"
        "from opencode_provider_sync.scheduler import Scheduler\n"
        "out = {}\n"
        "def attempt(name, fn):\n"
        "    try:\n"
        "        fn()\n"
        "        out[name] = 'NOT_BLOCKED'\n"
        "    except BaseException as exc:\n"
        "        out[name] = type(exc).__name__ + ': ' + str(exc)\n"
        "attempt('urlopen', lambda: urllib.request.urlopen("
        "'https://openrouter.ai/api/v1/models', timeout=1))\n"
        "attempt('socket', lambda: socket.create_connection(('openrouter.ai', 443), timeout=1))\n"
        "paths = AppPaths.resolve()\n"
        "attempt('scheduler', lambda: Scheduler(platform='linux', paths=paths).install("
        "task_name='T', time='08:00', command=['python', '-m', 'opencode_provider_sync']))\n"
        "print(json.dumps(out))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=isolated_env.project,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["urlopen"].startswith("AssertionError")
    assert "network" in data["urlopen"].lower()
    assert data["socket"].startswith("AssertionError")
    assert "network" in data["socket"].lower()
    assert data["scheduler"].startswith("AssertionError")
    assert "scheduler" in data["scheduler"].lower()


def test_monkeypatch_undo_does_not_remove_session_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_home = os.environ["OPENCODE_PROVIDER_SYNC_HOME"]
    monkeypatch.setenv("OPENCODE_PROVIDER_SYNC_HOME", str(tmp_path / "hostile-home"))
    monkeypatch.setenv("OPENCODE_CONFIG", str(tmp_path / "hostile.jsonc"))
    monkeypatch.undo()
    assert os.environ["OPENCODE_PROVIDER_SYNC_HOME"] == original_home
    assert "OPENCODE_CONFIG" not in os.environ

    with pytest.raises(AssertionError, match="network"):
        urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=1)
    with pytest.raises(AssertionError, match="scheduler"):
        Scheduler(platform="linux", paths=AppPaths.resolve()).install(
            task_name="T", time="08:00", command=["python", "-m", "opencode_provider_sync"]
        )


def test_posix_discovery_does_not_check_real_system_directories(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[str] = []
    original_is_file = Path.is_file

    def spy(self: Path) -> bool:
        checked.append(str(self))
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", spy)
    for platform in ("linux", "darwin"):
        discover_configs(cwd=isolated_env.project, env=isolated_env.env, platform=platform)
    normalized = [path.replace("\\", "/") for path in checked]
    assert not any(
        path.startswith("/etc/opencode") or path.startswith("/Library/Application Support/opencode")
        for path in normalized
    )
