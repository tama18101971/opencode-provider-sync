from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import opencode_provider_sync.transaction as transaction
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.errors import BackupError, TransactionConflictError, TransactionError
from opencode_provider_sync.transaction import (
    atomic_write_bytes,
    ensure_unchanged,
    sha256_bytes,
    take_snapshot,
)


def _state_bytes(target: str, marker: str = "one") -> bytes:
    return json.dumps({"schema": 1, "target": target, "tool_version": marker, "models": {}}).encode(
        "utf-8"
    )


def test_backup_create_list_dedupe_and_prune(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 16, 8, 0, 0, tzinfo=timezone.utc)]

    def clock() -> datetime:
        return now[0]

    target = "/x/opencode.jsonc"
    state1 = _state_bytes(target, "one")
    state2 = _state_bytes(target, "two")
    manager = BackupManager(tmp_path / "backups", keep=3, now_fn=clock)
    data1 = b'{"a": 1}\n'
    info1, created1 = manager.create(
        data1, target_path=target, reason="pre-update", state_data=state1
    )
    assert created1 is True
    assert info1.path.read_bytes() == data1
    assert info1.sha256 == sha256_bytes(data1)
    assert info1.state_sha256 == sha256_bytes(state1)
    assert manager.verify_state(info1) == state1

    # Identical content is not duplicated.
    info_same, created_same = manager.create(
        data1, target_path=target, reason="manual", state_data=state1
    )
    assert created_same is False
    assert info_same.name == info1.name
    assert len(manager.list_backups()) == 1

    # Legacy low-level API can refresh the state snapshot only when explicitly requested.
    info_same2, created_same2 = manager.create(
        data1,
        target_path=target,
        reason="manual",
        state_data=state2,
        refresh_duplicate_state=True,
    )
    assert created_same2 is False
    assert info_same2.name == info1.name
    assert manager.verify_state(info_same2) == state2
    assert len(manager.list_backups()) == 1

    for index in range(2, 7):
        now[0] += timedelta(seconds=1)
        data = f'{{"a": {index}}}\n'.encode()
        info, created = manager.create(data, target_path="/x/opencode.jsonc", reason=f"run-{index}")
        assert created is True
        assert info.reason == f"run-{index}"
    backups = manager.list_backups()
    assert len(backups) == 3
    assert [b.reason for b in backups] == ["run-6", "run-5", "run-4"]
    assert backups[0].created_at >= backups[1].created_at >= backups[2].created_at
    # Files are private on POSIX.
    if os.name != "nt":
        assert stat.S_IMODE(backups[0].path.stat().st_mode) == 0o600


def test_backup_manager_filters_by_target_in_shared_directory(tmp_path: Path) -> None:
    shared = tmp_path / "shared-backups"
    target_a = "/configs/a/opencode.jsonc"
    target_b = "/configs/b/opencode.jsonc"
    now = [datetime(2026, 12, 16, 8, 0, 0, tzinfo=timezone.utc)]
    manager_a = BackupManager(shared, keep=2, now_fn=lambda: now[0], target_path=target_a)
    manager_b = BackupManager(shared, keep=1, now_fn=lambda: now[0], target_path=target_b)
    info_a, _ = manager_a.create(b'{"a": 1}\n', target_path=target_a, reason="manual")
    info_b, _ = manager_b.create(b'{"b": 1}\n', target_path=target_b, reason="manual")
    assert [i.name for i in manager_a.list_backups()] == [info_a.name]
    assert [i.name for i in manager_b.list_backups()] == [info_b.name]
    with pytest.raises(BackupError):
        manager_a.resolve(info_b.name)
    with pytest.raises(BackupError):
        manager_b.resolve(info_a.name)
    # Pruning for target B must not delete target A's backups.
    now[0] += timedelta(seconds=1)
    info_b2, _ = manager_b.create(b'{"b": 2}\n', target_path=target_b, reason="manual")
    assert [i.name for i in manager_b.list_backups()] == [info_b2.name]
    assert [i.name for i in manager_a.list_backups()] == [info_a.name]
    assert info_a.path.is_file()
    assert not info_b.path.exists()


def test_backup_resolve_and_traversal_rejection(tmp_path: Path) -> None:
    manager = BackupManager(tmp_path / "b", keep=5)
    data = b'{"x": 1}'
    info, _ = manager.create(data, target_path="/x/opencode.jsonc", reason="manual")
    assert manager.resolve(info.name).name == info.name
    assert manager.resolve(info.path.stem).name == info.name
    for bad in ("../secret", "sub/file", "..\\file", ""):
        with pytest.raises(BackupError):
            manager.resolve(bad)
    with pytest.raises(BackupError):
        manager.resolve("missing-backup")


def test_backup_verify_detects_corruption(tmp_path: Path) -> None:
    manager = BackupManager(tmp_path / "b", keep=5)
    data = b'{"x": 1}\n'
    info, _ = manager.create(
        data, target_path="/x/opencode.jsonc", reason="manual", state_data=b'{"st":1}'
    )
    assert manager.verify(info) == data
    # Corrupt backup bytes.
    info.path.write_bytes(b'{"x": 2}\n')
    with pytest.raises(BackupError, match="integrity"):
        manager.verify(info)
    # Restore original bytes, corrupt manifest hash.
    info.path.write_bytes(data)
    assert manager.verify(info) == data
    meta = json.loads(info.meta_path.read_text(encoding="utf-8"))
    meta["sha256"] = "0" * 64
    info.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(BackupError):
        manager.verify(info)
    # Corrupt state metadata.
    meta["sha256"] = info.sha256
    meta["state_b64"] = "!!!notbase64!!!"
    info.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(BackupError):
        manager.verify_state(info)
    # Manifest claims state is present but the state data is missing.
    meta.pop("state_b64", None)
    meta.pop("state_sha256", None)
    meta["state_present"] = True
    info.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(BackupError, match="missing"):
        manager.verify_state(info)
    # Old manifest without state metadata is unknown (None), not an error.
    meta.pop("state_present", None)
    info.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    legacy_info = manager.resolve(info.name)
    assert manager.verify_state(legacy_info) is None


def test_snapshot_and_unchanged_detection(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    missing = take_snapshot(target)
    assert missing.exists is False
    target.write_text("one", encoding="utf-8")
    snap = take_snapshot(target)
    assert snap.exists and snap.data == b"one" and snap.sha256 == sha256_bytes(b"one")
    ensure_unchanged(target, snap)
    target.write_text("two", encoding="utf-8")
    with pytest.raises(TransactionConflictError):
        ensure_unchanged(target, snap)


def test_atomic_write_creates_and_replaces_without_temp_leftovers(tmp_path: Path) -> None:
    target = tmp_path / "dir with space" / "Тест.jsonc"
    atomic_write_bytes(target, b'{"a": 1}\r\n')
    assert target.read_bytes() == b'{"a": 1}\r\n'
    assert [p.name for p in target.parent.iterdir()] == [target.name]

    snap = take_snapshot(target)
    atomic_write_bytes(target, b'{"a": 2}\r\n', expected=snap)
    assert target.read_bytes() == b'{"a": 2}\r\n'
    assert [p.name for p in target.parent.iterdir()] == [target.name]
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_atomic_write_conflict_leaves_other_process_content_intact(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text("original", encoding="utf-8")
    snap = take_snapshot(target)
    target.write_text("external change", encoding="utf-8")
    with pytest.raises(TransactionConflictError):
        atomic_write_bytes(target, b"new", expected=snap)
    assert target.read_text(encoding="utf-8") == "external change"
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


def test_before_replace_hook_detects_race(tmp_path: Path) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text("original", encoding="utf-8")
    snap = take_snapshot(target)

    def racing_hook() -> None:
        target.write_text("raced", encoding="utf-8")

    with pytest.raises(TransactionConflictError):
        atomic_write_bytes(target, b"new", expected=snap, before_replace=racing_hook)
    assert target.read_text(encoding="utf-8") == "raced"
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


def test_atomic_write_retries_transient_windows_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text("original", encoding="utf-8")
    real_replace = os.replace
    attempts = [0]
    sleeps: list[float] = []

    def flaky_replace(src, dst):
        attempts[0] += 1
        if attempts[0] < 3:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        return real_replace(src, dst)

    monkeypatch.setattr(transaction.os, "replace", flaky_replace)
    atomic_write_bytes(target, b"new", retry_delay=0.1, sleep=sleeps.append)
    assert attempts[0] == 3
    assert sleeps == [0.1, 0.2]
    assert target.read_bytes() == b"new"


def test_atomic_write_failure_after_retries_preserves_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text("original", encoding="utf-8")
    sleeps: list[float] = []

    def always_fail(_src, _dst):
        err = PermissionError("locked")
        err.winerror = 32  # type: ignore[attr-defined]
        raise err

    monkeypatch.setattr(transaction.os, "replace", always_fail)
    with pytest.raises(TransactionError):
        atomic_write_bytes(target, b"new", retries=3, retry_delay=0.1, sleep=sleeps.append)
    assert target.read_text(encoding="utf-8") == "original"
    assert sleeps == [0.1, 0.2]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["opencode.jsonc"]


def test_backup_same_config_different_state_creates_separate_copy_without_mutation(
    tmp_path: Path,
) -> None:
    manager = BackupManager(tmp_path / "b", keep=5, target_path="/x/opencode.jsonc")
    data = b'{"x": 1}\n'
    first, created_first = manager.create(
        data, target_path="/x/opencode.jsonc", reason="manual", state_data=b'{"s":1}'
    )
    assert created_first is True
    first_meta = first.meta_path.read_bytes()
    first_path = first.path.read_bytes()

    second, created_second = manager.create(
        data, target_path="/x/opencode.jsonc", reason="manual", state_data=b'{"s":2}'
    )
    assert created_second is True
    assert second.name != first.name
    assert first.meta_path.read_bytes() == first_meta
    assert first.path.read_bytes() == first_path
    assert first.path.exists()
    assert manager.verify_state(first) == b'{"s":1}'
    assert manager.verify_state(second) == b'{"s":2}'
    assert len(manager.list_backups()) == 2

    # The exact same config/state pair is still deduplicated.
    repeated, created_repeated = manager.create(
        data, target_path="/x/opencode.jsonc", reason="manual", state_data=b'{"s":2}'
    )
    assert created_repeated is False
    assert repeated.name == second.name
    assert len(manager.list_backups()) == 2


def test_backup_verify_binds_manifest_target_schema_and_state_flag(tmp_path: Path) -> None:
    manager = BackupManager(tmp_path / "b", keep=5, target_path="/x/opencode.jsonc")
    info, _ = manager.create(
        b'{"x": 1}\n',
        target_path="/x/opencode.jsonc",
        reason="manual",
        state_data=b'{"st":1}',
    )
    original_meta = info.meta_path.read_bytes()

    meta = json.loads(original_meta.decode("utf-8"))
    meta["target"] = "/other/opencode.jsonc"
    info.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(BackupError):
        manager.verify(info)
    with pytest.raises(BackupError):
        manager.verify_state(info)
    assert manager.list_backups() == []

    meta = json.loads(original_meta.decode("utf-8"))
    meta["schema"] = True
    info.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(BackupError):
        manager.verify(info)
    assert manager.list_backups() == []

    meta = json.loads(original_meta.decode("utf-8"))
    meta["state_present"] = "false"
    info.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(BackupError):
        manager.verify_state(info)
    assert manager.list_backups() == []

    info.meta_path.write_bytes(original_meta)
    assert manager.verify(info) == b'{"x": 1}\n'


def test_prune_keeps_foreign_and_unverified_files_with_keep_one(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 16, 8, 0, 0, tzinfo=timezone.utc)]
    directory = tmp_path / "b"
    manager = BackupManager(
        directory,
        keep=1,
        now_fn=lambda: now[0],
        target_path="/x/opencode.jsonc",
    )
    first, _ = manager.create(
        b'{"x": 1}\n',
        target_path="/x/opencode.jsonc",
        reason="manual",
        state_data=_state_bytes("/x/opencode.jsonc"),
    )
    foreign_meta = {
        "schema": 1,
        "target": "/x/opencode.jsonc",
        "created_at": "2000-01-01T00:00:00+00:00",
        "size": 1,
        "sha256": "bad",
        "reason": "manual",
        "state_present": False,
    }
    other = directory / "other.txt"
    other.write_bytes(b"x")
    other_meta = directory / "other.txt.meta.json"
    other_meta.write_text(json.dumps(foreign_meta), encoding="utf-8")
    # An own-looking name with an unverifiable manifest must also survive retention.
    forged = directory / "opencode-20000101-000000-000000.jsonc"
    forged.write_bytes(b"{}")
    forged_meta = directory / "opencode-20000101-000000-000000.jsonc.meta.json"
    forged_meta.write_text(json.dumps(foreign_meta), encoding="utf-8")
    other_before = other.read_bytes()
    other_meta_before = other_meta.read_bytes()
    forged_before = forged.read_bytes()
    forged_meta_before = forged_meta.read_bytes()

    now[0] += timedelta(seconds=1)
    second, _ = manager.create(
        b'{"x": 2}\n',
        target_path="/x/opencode.jsonc",
        reason="manual",
        state_data=_state_bytes("/x/opencode.jsonc"),
    )
    assert second.name != first.name
    assert other.read_bytes() == other_before
    assert other_meta.read_bytes() == other_meta_before
    assert forged.read_bytes() == forged_before
    assert forged_meta.read_bytes() == forged_meta_before
    assert not first.path.exists()


def test_create_keep_one_corrupt_new_copy_preserves_previous_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = BackupManager(tmp_path / "b", keep=1, target_path="/x/opencode.jsonc")
    old, _ = manager.create(
        b'{"x": 1}\n', target_path="/x/opencode.jsonc", reason="manual", state_data=b"{}"
    )
    old_meta = old.meta_path.read_bytes()
    old_bytes = old.path.read_bytes()
    real_verify = BackupManager.verify
    corrupted = {"done": False}

    def corrupt_new_then_verify(self: BackupManager, info) -> bytes:
        if info.name != old.name and not corrupted["done"] and info.path.exists():
            corrupted["done"] = True
            info.path.write_bytes(b"corrupt-new-copy")
        return real_verify(self, info)

    monkeypatch.setattr(BackupManager, "verify", corrupt_new_then_verify)
    with pytest.raises(BackupError):
        manager.create(
            b'{"x": 2}\n', target_path="/x/opencode.jsonc", reason="manual", state_data=b"{}"
        )
    assert corrupted["done"] is True
    assert old.path.read_bytes() == old_bytes
    assert old.meta_path.read_bytes() == old_meta
    assert manager.verify_state(old) == b"{}"


def test_retention_keeps_restorable_and_never_counts_unsuitable_snapshot_keep_one(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 12, 16, 8, 0, 0, tzinfo=timezone.utc)]
    target = "/x/opencode.jsonc"
    manager = BackupManager(tmp_path / "b", keep=1, now_fn=lambda: now[0], target_path=target)
    valid_one = b'{"providers": {}}\n'
    first, _ = manager.create(
        valid_one,
        target_path=target,
        reason="manual",
        state_data=_state_bytes(target),
    )
    first_bytes = first.path.read_bytes()
    first_meta = first.meta_path.read_bytes()
    assert manager.restore_problem(first) is None

    now[0] += timedelta(seconds=1)
    broken_bytes = b'{"providers":'
    broken, created = manager.create(
        broken_bytes,
        target_path=target,
        reason="manual",
        state_data=_state_bytes(target),
    )
    assert created is True
    assert manager.restore_problem(broken) == (
        "backup_not_restorable",
        "Backup is not a valid OpenCode configuration",
    )
    with pytest.raises(BackupError, match="valid"):
        manager.verify_restorable(broken)
    assert first.path.exists()
    assert first.path.read_bytes() == first_bytes
    assert first.meta_path.read_bytes() == first_meta
    assert manager.restore_problem(first) is None
    assert broken.path.read_bytes() == broken_bytes
    assert broken.meta_path.exists()

    now[0] += timedelta(seconds=1)
    valid_two = b'{"providers": {"openrouter": {}}}\n'
    second, _ = manager.create(
        valid_two,
        target_path=target,
        reason="manual",
        state_data=_state_bytes(target),
    )
    assert second.path.exists()
    assert not first.path.exists()
    assert not first.meta_path.exists()
    # The unsuitable emergency copy neither counted toward keep nor was deleted.
    assert broken.path.exists()
    assert broken.meta_path.exists()

    now[0] += timedelta(seconds=1)
    valid_three = b'{"providers": {"openrouter": {"models": {}}}}\n'
    third, _ = manager.create(
        valid_three,
        target_path=target,
        reason="manual",
        state_data=_state_bytes(target),
    )
    assert third.path.exists()
    assert not second.path.exists()
    assert not second.meta_path.exists()
    assert broken.path.exists()
    assert broken.meta_path.exists()


def test_restorable_check_rejects_verified_hash_with_invalid_state(tmp_path: Path) -> None:
    target = "/x/opencode.jsonc"
    manager = BackupManager(tmp_path / "b", keep=1, target_path=target)
    info, _ = manager.create(
        b'{"providers": {}}\n',
        target_path=target,
        reason="manual",
        state_data=b"not json",
    )
    # The manifest, size and SHA-256 are valid, but the embedded state is unusable.
    assert manager.verify(info) == b'{"providers": {}}\n'
    problem = manager.restore_problem(info)
    assert problem is not None
    assert problem[0] == "backup_state_invalid"
    with pytest.raises(BackupError, match="invalid"):
        manager.verify_restorable(info)
