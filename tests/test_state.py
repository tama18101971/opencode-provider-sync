from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from opencode_provider_sync.errors import LockError
from opencode_provider_sync.paths import AppPaths, normalize_target_path, target_id
from opencode_provider_sync.state import (
    FileLock,
    LastTargetStore,
    ModelRecord,
    StateStore,
    TargetState,
    VariantRecord,
)


def _state(target: str) -> TargetState:
    return TargetState(
        target=target,
        models={
            "a/b": ModelRecord(
                api_model_id="a/b",
                variants={
                    "Provider: Venice": VariantRecord(
                        tag="venice/fp8",
                        provider_name="Venice",
                        spec={
                            "id": "Provider: Venice",
                            "body": {"provider": {"only": ["venice/fp8"]}},
                        },
                    )
                },
            )
        },
    )


def test_state_roundtrip_and_target_isolation(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    target = tmp_path / "opencode.jsonc"
    store = StateStore(paths, target)
    initial, warnings = store.load()
    assert initial.models == {} and warnings == []
    state = _state(str(target))
    store.save(state)
    loaded, warnings = store.load()
    assert warnings == []
    assert loaded.target == str(target)
    assert loaded.updated_at is not None
    assert loaded.models["a/b"].variants["Provider: Venice"].spec["id"] == "Provider: Venice"
    assert loaded.to_json()["schema"] == 1

    other_store = StateStore(paths, tmp_path / "other.jsonc")
    other, _ = other_store.load()
    assert other.models == {}


def test_corrupt_state_is_ignored_safely(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    target = tmp_path / "opencode.jsonc"
    store = StateStore(paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{not json", encoding="utf-8")
    state, warnings = store.load()
    assert state.models == {}
    assert warnings and "treated as user-owned" in warnings[0]

    store.path.write_text(
        json.dumps({"schema": 999, "target": str(target), "models": {}}), encoding="utf-8"
    )
    state, warnings = store.load()
    assert state.models == {} and warnings

    store.path.write_text(
        json.dumps({"schema": 1, "target": "C:/other/opencode.jsonc", "models": {}}),
        encoding="utf-8",
    )
    state, warnings = store.load()
    assert state.models == {} and warnings


def test_target_id_and_normalization() -> None:
    a = target_id("/tmp/Example/opencode.jsonc")
    b = target_id("/tmp/Example/opencode.jsonc")
    c = target_id("/tmp/Other/opencode.jsonc")
    assert a == b and a != c and len(a) == 16
    assert normalize_target_path("/tmp/a/../b") == normalize_target_path("/tmp/b")


def test_last_target_store(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="win32"
    )
    store = LastTargetStore(paths)
    assert store.load() is None
    store.save(tmp_path / "opencode.jsonc")
    assert store.load() == str((tmp_path / "opencode.jsonc").absolute())
    store.path.write_text("broken", encoding="utf-8")
    assert store.load() is None


def test_file_lock_blocks_second_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "locks" / "test.lock"
    first = FileLock(lock_path, timeout=0.0)
    first.acquire()
    try:
        second = FileLock(lock_path, timeout=0.05, poll_interval=0.01)
        with pytest.raises(LockError):
            second.acquire()
    finally:
        first.release()
    third = FileLock(lock_path, timeout=0.5)
    third.acquire()
    third.release()


def test_file_lock_blocks_another_process(tmp_path: Path) -> None:
    lock_path = tmp_path / "cross-process.lock"
    ready = tmp_path / "ready.flag"
    stop = tmp_path / "stop.flag"
    script = (
        "import pathlib, sys, time\n"
        "from opencode_provider_sync.state import FileLock\n"
        "lock = FileLock(pathlib.Path(sys.argv[1]), timeout=5)\n"
        "lock.acquire()\n"
        "pathlib.Path(sys.argv[2]).write_text('ready', encoding='utf-8')\n"
        "deadline = time.monotonic() + 10\n"
        "while not pathlib.Path(sys.argv[3]).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "lock.release()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path), str(ready), str(stop)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        if not ready.exists():
            stderr = ""
            if proc.poll() is not None and proc.stderr is not None:
                stderr = proc.stderr.read()
            pytest.fail(f"child process did not acquire the lock: {stderr}")
        contender = FileLock(lock_path, timeout=0.05, poll_interval=0.01)
        with pytest.raises(LockError):
            contender.acquire()
    finally:
        stop.write_text("stop", encoding="utf-8")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 0
    after = FileLock(lock_path, timeout=1.0)
    after.acquire()
    after.release()
