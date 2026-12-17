from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import IsolatedEnv
from opencode_provider_sync import cli, recovery
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.errors import BackupError, PlanChanged, StateError, TransactionError
from opencode_provider_sync.logging_utils import safe_diff_unavailable
from opencode_provider_sync.paths import target_id
from opencode_provider_sync.recovery import (
    apply_restore,
    create_copy,
    list_copies,
    prepare_restore,
    recovery_marker_path,
)
from opencode_provider_sync.services import FileVersion
from opencode_provider_sync.settings import BackupSettings, Settings
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.transaction import sha256_bytes

MODEL = "deepseek/deepseek-v3.2"


def _config(provider: str = "Venice", note: str | None = None) -> str:
    top = f'  "note": "{note}",\n' if note is not None else ""
    return (
        "{\n"
        f"{top}"
        '  "providers": {\n'
        '    "openrouter": {\n'
        '      "models": {\n'
        f'        "{MODEL}": {{\n'
        '          "variants": [\n'
        "            {\n"
        f'              "id": "Provider: {provider}",\n'
        '              "body": {\n'
        f'                "provider": {{"only": ["{provider.lower()}/fp8"], "allow_fallbacks": false}}\n'
        "              }\n"
        "            }\n"
        "          ]\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n"
    )


def _state_payload(target: Path, provider: str, *, schema: object = 1) -> dict[str, object]:
    variant_id = f"Provider: {provider}"
    tag = f"{provider.lower()}/fp8"
    return {
        "schema": schema,
        "target": str(target),
        "tool_version": "0.2.0",
        "updated_at": "2026-12-17T00:00:00+00:00",
        "models": {
            MODEL: {
                "api_model_id": MODEL,
                "created_model_entry": False,
                "variants": {
                    variant_id: {
                        "tag": tag,
                        "provider_name": provider,
                        "spec": {
                            "id": variant_id,
                            "body": {
                                "provider": {
                                    "only": [tag],
                                    "allow_fallbacks": False,
                                }
                            },
                        },
                    }
                },
            }
        },
    }


def _state_bytes(target: Path, provider: str, **kwargs: object) -> bytes:
    return (
        json.dumps(_state_payload(target, provider, **kwargs), ensure_ascii=False) + "\n"
    ).encode("utf-8")


def _write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8", newline="")
    else:
        path.write_bytes(data)


def _write_state(env: IsolatedEnv, target: Path, provider: str, **kwargs: object) -> bytes:
    data = _state_bytes(target, provider, **kwargs)
    _write(StateStore(env.paths, target).path, data)
    return data


def _settings(keep: int = 10, directory: Path | None = None) -> Settings:
    return Settings(
        backups=BackupSettings(keep=keep, dir=str(directory) if directory is not None else None)
    )


def _settings_version(env: IsolatedEnv) -> FileVersion:
    path = env.paths.settings_file
    if path.exists():
        return FileVersion.from_path(path)
    return FileVersion.from_bytes(path, b"", exists=False)


def _manager(env: IsolatedEnv, target: Path, *, keep: int = 10, directory: Path | None = None):
    backup_dir = directory if directory is not None else env.paths.backups_dir_for_target(target)
    return BackupManager(backup_dir, keep=keep, target_path=str(target))


def _create_backup(
    env: IsolatedEnv,
    target: Path,
    *,
    provider: str = "Venice",
    state_provider: str | None = None,
    reason: str = "manual",
    keep: int = 10,
    directory: Path | None = None,
):
    config_bytes = _config(provider).encode("utf-8")
    state_bytes = _state_bytes(target, state_provider) if state_provider is not None else None
    manager = _manager(env, target, keep=keep, directory=directory)
    info, _created = manager.create(
        config_bytes,
        target_path=str(target),
        reason=reason,
        state_data=state_bytes,
    )
    return info, config_bytes, state_bytes


def _write_marker(env: IsolatedEnv, target: Path) -> Path:
    marker = {
        "schema": 1,
        "target_id": target_id(target),
        "operation": "update",
        "backup_name": None,
        "config_before": {"exists": True, "sha256": "a" * 64},
        "config_after": {"exists": True, "sha256": "b" * 64},
        "state_before": {"exists": True, "sha256": "c" * 64},
        "state_after": {"exists": True, "sha256": "d" * 64},
        "created_at": "2026-12-17T00:00:00+00:00",
    }
    path = recovery_marker_path(env.paths, target)
    _write(path, json.dumps(marker))
    return path


def _edit_meta(info, mutator) -> None:
    meta = json.loads(info.meta_path.read_text(encoding="utf-8"))
    mutator(meta)
    info.meta_path.write_text(json.dumps(meta), encoding="utf-8")


# --------------------------------------------------------------------------- #
# list_copies / create_copy
# --------------------------------------------------------------------------- #
def test_list_copies_reports_integrity_state_and_hides_foreign_and_unreadable(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    other = env.project / "other.jsonc"
    _write(target, _config())
    _write_state(env, target, "Venice")
    shared = env.root / "shared-backups"
    settings = _settings(directory=shared)

    valid = create_copy(target, settings, env.paths)
    assert valid.status == "created"
    assert valid.info is not None
    valid_info = valid.info

    # Corrupt a second copy's backup bytes.
    manager = _manager(env, target, directory=shared)
    corrupted, _ = manager.create(
        _config("Other").encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=_state_bytes(target, "Venice"),
    )
    corrupted.path.write_bytes(b'{"corrupted": true}')

    # Invalid embedded ownership state is surfaced as an invalid row.
    invalid_state, _ = manager.create(
        _config("BadState").encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=b"not json",
    )

    # Foreign target manifest must not appear in this target's rows.
    foreign_info, _, _ = _create_backup(
        env, other, provider="Foreign", state_provider="Foreign", directory=shared
    )

    # Unreadable manifest without a trustworthy target: depersonalized warning only.
    secret_marker = "TOP-SECRET-MANIFEST-CONTENT"
    (shared / "broken.meta.json").write_text(secret_marker, encoding="utf-8")

    rows = list_copies(target, settings, env.paths)
    by_name = {row.info.name: row for row in rows if row.info is not None}
    assert valid_info.name in by_name
    assert by_name[valid_info.name].integrity == "ok"
    assert by_name[valid_info.name].state_present is True
    assert corrupted.name in by_name
    assert by_name[corrupted.name].integrity == "invalid"
    assert any(issue.code == "backup_corrupt" for issue in by_name[corrupted.name].issues)
    assert invalid_state.name in by_name
    assert by_name[invalid_state.name].integrity == "invalid"
    assert any(issue.code == "backup_state_invalid" for issue in by_name[invalid_state.name].issues)
    assert foreign_info.name not in by_name

    warnings = [row for row in rows if row.info is None]
    assert warnings
    assert all(row.integrity == "invalid" for row in warnings)
    messages = [issue.message for row in warnings for issue in row.issues]
    assert messages
    assert all(secret_marker not in message for message in messages)

    assert list_copies(target, _settings(directory=env.root / "missing"), env.paths) == ()


def test_create_copy_dry_run_dedupe_and_duplicate_state_protection(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    state1 = _write_state(env, target, "Venice")
    settings = _settings()
    before_dry = sorted(str(p) for p in env.app_home.rglob("*"))

    dry = create_copy(target, settings, env.paths, dry_run=True)
    assert dry.status == "would_create"
    assert not env.paths.backup_dir.exists()
    assert not env.paths.lock_file_for_target(target).exists()
    assert sorted(str(p) for p in env.app_home.rglob("*")) == before_dry

    created = create_copy(target, settings, env.paths)
    assert created.status == "created"
    assert created.info is not None
    assert created.info.reason == "manual"
    manager = _manager(env, target)
    assert manager.verify(created.info) == _config().encode("utf-8")
    assert manager.verify_state(created.info) == state1

    repeat = create_copy(target, settings, env.paths)
    assert repeat.status == "deduplicated"
    assert repeat.info is not None and repeat.info.name == created.info.name
    assert len(manager.list_backups()) == 1

    dry_same = create_copy(target, settings, env.paths, dry_run=True)
    assert dry_same.status == "no_change"
    assert dry_same.info is not None and dry_same.info.name == created.info.name
    assert len(manager.list_backups()) == 1

    # Same configuration bytes with a new ownership state must create a separate copy,
    # never mutating the existing copy's state snapshot.
    state2 = _write_state(env, target, "Morph")
    assert state2 != state1
    dry_diff = create_copy(target, settings, env.paths, dry_run=True)
    assert dry_diff.status == "would_create"
    assert len(manager.list_backups()) == 1
    duplicate = create_copy(target, settings, env.paths)
    assert duplicate.status == "created"
    assert duplicate.info is not None and duplicate.info.name != created.info.name
    backups = {info.name: info for info in manager.list_backups()}
    assert len(backups) == 2
    assert manager.verify_state(backups[created.info.name]) == state1
    assert manager.verify_state(backups[duplicate.info.name]) == state2

    missing = env.project / "missing.jsonc"
    with pytest.raises(BackupError, match="not found"):
        create_copy(missing, settings, env.paths)


def test_create_copy_shared_directory_isolated_per_target(isolated_env: IsolatedEnv) -> None:
    env = isolated_env
    target_a = env.project / "a" / "opencode.jsonc"
    target_b = env.project / "b" / "opencode.jsonc"
    _write(target_a, _config("A"))
    _write(target_b, _config("B"))
    shared = env.root / "shared"
    settings = _settings(keep=1, directory=shared)

    first_a = create_copy(target_a, settings, env.paths)
    assert first_a.status == "created" and first_a.info is not None
    created_b = create_copy(target_b, settings, env.paths)
    assert created_b.status == "created" and created_b.info is not None
    assert created_b.info.name != first_a.info.name

    rows_a = list_copies(target_a, settings, env.paths)
    rows_b = list_copies(target_b, settings, env.paths)
    assert {row.info.name for row in rows_a if row.info} == {first_a.info.name}
    assert {row.info.name for row in rows_b if row.info} == {created_b.info.name}

    # Creating a newer copy for A prunes only A's older copy, never B's copy.
    _write(target_a, _config("A2"))
    second_a = create_copy(target_a, settings, env.paths)
    assert second_a.status == "created" and second_a.info is not None
    manager_a = _manager(env, target_a, keep=1, directory=shared)
    manager_b = _manager(env, target_b, keep=1, directory=shared)
    assert [info.name for info in manager_a.list_backups()] == [second_a.info.name]
    assert [info.name for info in manager_b.list_backups()] == [created_b.info.name]
    assert not first_a.info.path.exists()


# --------------------------------------------------------------------------- #
# prepare_restore / apply_restore
# --------------------------------------------------------------------------- #
def test_prepare_and_apply_restore_roundtrip_with_pre_restore_backup(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)

    old_config = _config("Old")
    old_state = _state_bytes(target, "Old")
    _write(target, old_config)
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.status == "created" and backup.info is not None

    current_config = _config("Current")
    current_state = _write_state(env, target, "Current")
    _write(target, current_config)

    before_prepare = {
        "target": target.read_bytes(),
        "state": StateStore(env.paths, target).path.read_bytes(),
        "backups": sorted(p.name for p in backup.info.path.parent.iterdir()),
    }
    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert prepared.no_change is False
    assert prepared.name == backup.info.name
    assert prepared.state_present is True
    assert prepared.state_action == "restore"
    assert prepared.prepared_id
    assert prepared.redacted_diff
    assert "replaces_configuration" in {issue.code for issue in prepared.issues}
    assert prepared.warning in " ".join(issue.message for issue in prepared.issues)
    assert b"Provider" not in repr(prepared).encode("utf-8")
    assert {
        "target": target.read_bytes(),
        "state": StateStore(env.paths, target).path.read_bytes(),
        "backups": sorted(p.name for p in backup.info.path.parent.iterdir()),
    } == before_prepare

    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert result.config_written and result.state_written
    assert result.backup_name is not None
    assert target.read_text(encoding="utf-8") == old_config
    assert StateStore(env.paths, target).path.read_bytes() == old_state

    manager = _manager(env, target)
    safety = manager.resolve(result.backup_name)
    assert safety.reason == "pre-restore"
    assert manager.verify(safety) == current_config.encode("utf-8")
    assert manager.verify_state(safety) == current_state

    # Applying the same confirmation again is safe: stale, no writes.
    second = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert second.status == "stale"
    assert second.exit_code == 1
    assert isinstance(second.error, PlanChanged)
    assert target.read_text(encoding="utf-8") == old_config
    assert StateStore(env.paths, target).path.read_bytes() == old_state

    # A fresh preview now sees a no-op and apply does not change anything.
    reprepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert reprepared.no_change is True
    backups_before = sorted(p.name for p in backup.info.path.parent.iterdir())
    no_op = apply_restore(reprepared, confirmed_id=reprepared.prepared_id)
    assert no_op.status == "no_changes"
    assert no_op.applied is False
    assert target.read_text(encoding="utf-8") == old_config
    assert StateStore(env.paths, target).path.read_bytes() == old_state
    assert sorted(p.name for p in backup.info.path.parent.iterdir()) == backups_before


def test_restore_diff_uses_ownership_evidence_for_each_side(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)

    def config_with(managed_provider: str, secret_name: str, secret_tag: str) -> str:
        managed_id = f"Provider: {managed_provider}"
        managed_tag = f"{managed_provider.lower()}/fp8"
        return (
            "{\n"
            '  "providers": {"openrouter": {"models": {\n'
            f'    "{MODEL}": {{"variants": [\n'
            "      {\n"
            f'        "id": "{managed_id}",\n'
            f'        "body": {{"provider": {{"only": ["{managed_tag}"], '
            f'"allow_fallbacks": false}}}}\n'
            "      },\n"
            "      {\n"
            f'        "id": "Provider: {{env:{secret_name}}}",\n'
            f'        "body": {{"provider": {{"only": ["org/{secret_tag}"]}}}}\n'
            "      }\n"
            "    ]}\n"
            "  }}}\n"
            "}\n"
        )

    current_config = config_with(
        "CurrentManaged", "SYNTHETIC_CURRENT_SECRET", "SYNTHETIC_CURRENT_TAG"
    )
    backup_config = config_with("BackupManaged", "SYNTHETIC_BACKUP_SECRET", "SYNTHETIC_BACKUP_TAG")
    _write(target, current_config)
    _write_state(env, target, "CurrentManaged")
    manager = _manager(env, target)
    info, _ = manager.create(
        backup_config.encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=_state_bytes(target, "BackupManaged"),
    )
    prepared = prepare_restore(
        target,
        info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    diff = prepared.redacted_diff
    assert "Provider: CurrentManaged" in diff
    assert "Provider: BackupManaged" in diff
    for marker in (
        "SYNTHETIC_CURRENT_SECRET",
        "SYNTHETIC_CURRENT_TAG",
        "SYNTHETIC_BACKUP_SECRET",
        "SYNTHETIC_BACKUP_TAG",
    ):
        assert marker not in diff
        assert marker not in repr(prepared)


def test_list_copies_sanitizes_manifest_reason_references_and_controls(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    manager = _manager(env, target)
    info, _ = manager.create(
        _config().encode("utf-8"),
        target_path=str(target),
        reason="manual\n\x1b[31m{env:SYNTHETIC_MANIFEST_REASON}",
    )
    rows = list_copies(target, _settings(), env.paths)
    row = next(row for row in rows if row.info is not None and row.info.name == info.name)
    assert "SYNTHETIC_MANIFEST_REASON" not in row.info.reason
    assert "\x1b" not in row.info.reason
    assert "\n" not in row.info.reason


def test_d5_list_copies_limits_reason_to_known_tool_values(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    manager = _manager(env, target)
    known = {}
    for index, reason in enumerate(("manual", "pre-update", "pre-restore")):
        info, _ = manager.create(
            _config(f"Known{index}").encode("utf-8"),
            target_path=str(target),
            reason=reason,
        )
        known[reason] = info

    unknown_marker = "F2D5UNKNOWNMARKER"
    unknown, _ = manager.create(
        _config("Unknown").encode("utf-8"),
        target_path=str(target),
        reason=unknown_marker,
    )
    tampered_marker = "F2D5TAMPERMARKER"
    tampered, _ = manager.create(
        _config("Tampered").encode("utf-8"),
        target_path=str(target),
        reason="manual",
    )
    _edit_meta(
        tampered,
        lambda meta: (
            meta.__setitem__("sha256", "bad"),
            meta.__setitem__("reason", tampered_marker),
        ),
    )
    tampered_meta = tampered.meta_path.read_bytes()
    unknown_meta = unknown.meta_path.read_bytes()

    rows = list_copies(target, _settings(), env.paths)
    by_name = {row.info.name: row for row in rows if row.info is not None}
    for reason, info in known.items():
        assert by_name[info.name].integrity == "ok"
        assert by_name[info.name].info is not None
        assert by_name[info.name].info.reason == reason
    unknown_row = by_name[unknown.name]
    assert unknown_row.integrity == "ok"
    assert unknown_row.info is not None
    assert unknown_row.info.reason != unknown_marker
    assert unknown_row.info.reason in {"unknown", "invalid"}
    tampered_row = by_name[tampered.name]
    assert tampered_row.integrity == "invalid"
    assert tampered_row.info is not None
    assert tampered_row.info.reason != tampered_marker
    assert tampered_marker not in repr(tampered_row)
    assert any(issue.code == "backup_corrupt" for issue in tampered_row.issues)
    assert tampered.meta_path.read_bytes() == tampered_meta
    assert unknown.meta_path.read_bytes() == unknown_meta


def test_prepare_restore_rejects_corrupt_invalid_and_bad_state(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    _write(target, _config("Current"))

    manager = _manager(env, target)
    valid = manager.create(
        _config("Old").encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=_state_bytes(target, "Old"),
    )[0]
    valid.path.write_bytes(b'{"corrupt": true}')
    with pytest.raises(BackupError, match="integrity"):
        prepare_restore(target, valid.name, settings, env.paths, settings_version=settings_version)
    row = next(
        r for r in list_copies(target, settings, env.paths) if r.info and r.info.name == valid.name
    )
    assert row.integrity == "invalid"

    broken = manager.create(
        b'{"broken": ',
        target_path=str(target),
        reason="manual",
    )[0]
    with pytest.raises(BackupError, match="valid"):
        prepare_restore(target, broken.name, settings, env.paths, settings_version=settings_version)

    bad_state = manager.create(
        _config("Bad").encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=b"not json",
    )[0]
    with pytest.raises(BackupError, match="invalid"):
        prepare_restore(
            target, bad_state.name, settings, env.paths, settings_version=settings_version
        )

    invalid_schema = manager.create(
        _config("BadSchema").encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=_state_bytes(target, "BadSchema", schema=True),
    )[0]
    with pytest.raises(BackupError, match="invalid"):
        prepare_restore(
            target,
            invalid_schema.name,
            settings,
            env.paths,
            settings_version=settings_version,
        )

    wrong_target_state = (
        json.dumps(_state_payload(target, "Wrong") | {"target": str(env.project / "other.jsonc")})
        + "\n"
    ).encode("utf-8")
    wrong_target = manager.create(
        _config("WrongTarget").encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=wrong_target_state,
    )[0]
    with pytest.raises(BackupError, match="invalid"):
        prepare_restore(
            target,
            wrong_target.name,
            settings,
            env.paths,
            settings_version=settings_version,
        )

    bad_record_payload = _state_payload(target, "BadRecord")
    bad_record_payload["models"] = {
        MODEL: {
            "api_model_id": MODEL,
            "variants": {
                "Provider: BadRecord": {
                    "tag": "bad/fp8",
                    "provider_name": "Bad",
                    "spec": {"id": "Different: id"},
                }
            },
        }
    }
    bad_record = manager.create(
        _config("BadRecord").encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=(json.dumps(bad_record_payload) + "\n").encode("utf-8"),
    )[0]
    with pytest.raises(BackupError, match="invalid"):
        prepare_restore(
            target, bad_record.name, settings, env.paths, settings_version=settings_version
        )

    missing_state = manager.create(
        _config("MissingState").encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=_state_bytes(target, "MissingState"),
    )[0]
    _edit_meta(
        missing_state,
        lambda meta: (
            meta.pop("state_b64", None),
            meta.pop("state_sha256", None),
            meta.__setitem__("state_present", True),
        ),
    )
    with pytest.raises(BackupError, match="missing"):
        prepare_restore(
            target,
            missing_state.name,
            settings,
            env.paths,
            settings_version=settings_version,
        )


def test_legacy_manifest_leaves_current_state_and_duplicate_state_restores(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)

    old_config = _config("Old")
    _write(target, old_config)
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    # Turn the manifest into a legacy one without a trustworthy state_present flag,
    # while still embedding the old state bytes.
    _edit_meta(backup.info, lambda meta: meta.pop("state_present", None))
    current_state = _write_state(env, target, "Current")
    _write(target, _config("Current"))

    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert prepared.state_present is None
    assert prepared.state_action == "reset"
    assert "legacy_state_reset" in {issue.code for issue in prepared.issues}
    assert "will reset ownership" in " ".join(issue.message for issue in prepared.issues)
    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert result.state_written is True
    assert target.read_text(encoding="utf-8") == old_config
    assert not StateStore(env.paths, target).path.exists()
    assert result.backup_name is not None
    safety = _manager(env, target).resolve(result.backup_name)
    assert _manager(env, target).verify(safety) == _config("Current").encode("utf-8")
    assert _manager(env, target).verify_state(safety) == current_state

    # Same config with two different state snapshots: each backup restores its own state.
    _write(target, _config("Same"))
    state1 = _write_state(env, target, "Venice")
    first = create_copy(target, settings, env.paths)
    assert first.status == "created" and first.info is not None
    state2 = _write_state(env, target, "Morph")
    second = create_copy(target, settings, env.paths)
    assert second.status == "created" and second.info is not None
    assert second.info.name != first.info.name

    _write(target, _config("BeforeFirst"))
    _write_state(env, target, "Other")
    prepared1 = prepare_restore(
        target,
        first.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert prepared1.state_present is True
    assert apply_restore(prepared1, confirmed_id=prepared1.prepared_id).status == "applied"
    assert StateStore(env.paths, target).path.read_bytes() == state1

    _write(target, _config("BeforeSecond"))
    prepared2 = prepare_restore(
        target,
        second.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert apply_restore(prepared2, confirmed_id=prepared2.prepared_id).status == "applied"
    assert StateStore(env.paths, target).path.read_bytes() == state2


def test_prepare_restore_allows_broken_target_with_safe_diff_only(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    old_config = _config("Old")
    _write(target, old_config)
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    _write(target, '{"providers": {\n')
    _write_state(env, target, "Current")

    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert "current_config_unreadable" in {issue.code for issue in prepared.issues}
    assert prepared.redacted_diff == safe_diff_unavailable(target)
    assert "providers" not in prepared.redacted_diff.lower()
    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert target.read_text(encoding="utf-8") == old_config


@pytest.mark.parametrize(
    "mutation",
    ["confirmation", "target", "state", "settings", "backup", "manifest", "missing"],
)
def test_apply_restore_stale_when_inputs_change_after_preview(
    isolated_env: IsolatedEnv, mutation: str
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_path = env.paths.settings_file
    if mutation == "settings":
        _write(settings_path, "[backups]\nkeep = 5\n")
    settings_version = _settings_version(env)
    _write(target, _config("Old"))
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    _write(target, _config("Current"))
    current_state = _write_state(env, target, "Current")
    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    before_target = target.read_bytes()
    before_state = StateStore(env.paths, target).path.read_bytes()
    confirmed = prepared.prepared_id

    if mutation == "confirmation":
        confirmed = "not-the-id"
    elif mutation == "target":
        _write(target, _config("External"))
    elif mutation == "state":
        _write(StateStore(env.paths, target).path, current_state + b" ")
    elif mutation == "settings":
        _write(settings_path, "[backups]\nkeep = 6\n")
    elif mutation == "backup":
        backup.info.path.write_bytes(b'{"changed": true}')
    elif mutation == "manifest":
        _edit_meta(backup.info, lambda meta: meta.__setitem__("reason", "tampered"))
    elif mutation == "missing":
        backup.info.path.unlink()
        backup.info.meta_path.unlink()
    backups_before_apply = sorted(p.name for p in backup.info.path.parent.iterdir())

    result = apply_restore(prepared, confirmed_id=confirmed)
    assert result.status == "stale"
    assert result.exit_code == 1
    assert isinstance(result.error, PlanChanged)
    assert result.applied is False
    if mutation in ("confirmation", "settings", "backup", "manifest", "missing"):
        assert target.read_bytes() == before_target
        assert StateStore(env.paths, target).path.read_bytes() == before_state
        assert sorted(p.name for p in backup.info.path.parent.iterdir()) == backups_before_apply


def test_apply_restore_keep_one_defers_prune_and_preserves_selected_on_failure(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings(keep=1)
    settings_version = _settings_version(env)
    old_config = _config("Old")
    _write(target, old_config)
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.status == "created" and backup.info is not None
    selected = backup.info
    assert len(_manager(env, target, keep=1).list_backups()) == 1

    current_config = _config("Current")
    _write(target, current_config)
    current_state = _write_state(env, target, "Current")
    prepared = prepare_restore(
        target,
        selected.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )

    def fail_config_write(*_args, **_kwargs) -> None:
        raise TransactionError("disk full")

    with monkeypatch.context() as mp:
        mp.setattr(recovery, "atomic_write_bytes", fail_config_write)
        failed = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert failed.status == "failed"
    assert failed.exit_code == 1
    assert target.read_text(encoding="utf-8") == current_config
    assert StateStore(env.paths, target).path.read_bytes() == current_state
    # The selected copy must survive the failed restore; deferred prune created a
    # pre-restore copy without removing the copy being restored.
    assert selected.path.exists()
    assert selected.meta_path.exists()
    names = {info.name for info in _manager(env, target, keep=1).list_backups()}
    assert selected.name in names
    assert len(names) == 2

    # Retry succeeds; only now is retention applied (keep=1 keeps the protected
    # pre-restore copy and prunes the older selected copy).
    retried = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert retried.status == "applied"
    assert target.read_text(encoding="utf-8") == old_config
    assert StateStore(env.paths, target).path.read_bytes() == _state_bytes(target, "Old")
    remaining = _manager(env, target, keep=1).list_backups()
    assert len(remaining) == 1
    assert remaining[0].reason == "pre-restore"
    assert remaining[0].name == retried.backup_name
    assert not selected.path.exists()


def test_apply_restore_state_deletion_failure_and_untrusted_state(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    manager = _manager(env, target)
    old_config = _config("Old")
    delete_backup = manager.create(
        old_config.encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=None,
    )[0]
    assert delete_backup.state_present is False

    current_config = _config("Current")
    _write(target, current_config)
    current_state = _write_state(env, target, "Current")
    state_path = StateStore(env.paths, target).path
    prepared = prepare_restore(
        target,
        delete_backup.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert prepared.state_present is False
    assert prepared.state_action == "delete"

    real_unlink = Path.unlink

    def fail_state_unlink(self: Path, *args, **kwargs) -> None:
        if self == state_path:
            raise PermissionError("state is locked")
        return real_unlink(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", fail_state_unlink)
        failed = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert failed.status == "failed"
    assert failed.exit_code == 1
    assert isinstance(failed.error, StateError)
    # Rollback restored the previous configuration and kept the current state.
    assert target.read_text(encoding="utf-8") == current_config
    assert state_path.read_bytes() == current_state
    assert failed.backup_name is not None
    assert manager.resolve(failed.backup_name).reason == "pre-restore"

    # Retrying the same confirmation is safe and now deletes the state.
    retried = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert retried.status == "applied"
    assert retried.state_written is True
    assert target.read_text(encoding="utf-8") == old_config
    assert not state_path.exists()

    # Untrusted current state must refuse deletion (and not overwrite config).
    _write(target, current_config)
    _write(state_path, _state_bytes(target, "Untrusted", schema=True))
    prepared_delete = prepare_restore(
        target,
        delete_backup.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    refused = apply_restore(prepared_delete, confirmed_id=prepared_delete.prepared_id)
    assert refused.status == "failed"
    assert refused.exit_code == 1
    assert "state_untrusted" in {issue.code for issue in refused.issues}
    assert target.read_text(encoding="utf-8") == current_config
    assert state_path.exists()


def test_apply_restore_recovery_required_marker_is_completed_only_by_confirmed_restore(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    old_config = _config("Old")
    _write(target, old_config)
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    _write(target, _config("Current"))
    _write_state(env, target, "Current")
    marker = _write_marker(env, target)

    # Normal updates remain blocked by the pending recovery marker.
    from opencode_provider_sync.recovery import check_recovery

    assert check_recovery(env.paths, target, cleanup=False).status == "recovery_required"

    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert "recovery_pending" in {issue.code for issue in prepared.issues}

    # A stale apply preserves the old marker.
    stale = apply_restore(prepared, confirmed_id="wrong")
    assert stale.status == "stale"
    assert marker.exists()

    applied = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert applied.status == "applied"
    assert target.read_text(encoding="utf-8") == old_config
    assert StateStore(env.paths, target).path.read_bytes() == _state_bytes(target, "Old")
    assert not marker.exists()
    assert check_recovery(env.paths, target, cleanup=False).status == "none"


def test_apply_restore_rollback_failure_returns_recovery_required(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    manager = _manager(env, target)
    old_config = _config("Old")
    backup = manager.create(
        old_config.encode("utf-8"),
        target_path=str(target),
        reason="manual",
        state_data=None,
    )[0]
    current_config = _config("Current")
    _write(target, current_config)
    _write_state(env, target, "Current")
    state_path = StateStore(env.paths, target).path
    prepared = prepare_restore(
        target,
        backup.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )

    real_write = recovery.atomic_write_bytes
    calls = {"count": 0}

    def write_then_fail_on_rollback(path, data, **kwargs) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise TransactionError("rollback disk full")
        real_write(path, data, **kwargs)

    real_unlink = Path.unlink

    def fail_state_unlink(self: Path, *args, **kwargs) -> None:
        if self == state_path:
            raise PermissionError("state is locked")
        return real_unlink(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(recovery, "atomic_write_bytes", write_then_fail_on_rollback)
        mp.setattr(Path, "unlink", fail_state_unlink)
        result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "recovery_required"
    assert result.exit_code == 1
    assert result.error is not None
    assert target.read_text(encoding="utf-8") == old_config
    assert state_path.read_bytes() == _state_bytes(target, "Current")
    marker = recovery_marker_path(env.paths, target)
    assert marker.exists()


def test_apply_restore_prune_failure_after_commit_keeps_applied_result(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings(keep=1)
    settings_version = _settings_version(env)
    old_config = _config("Old")
    _write(target, old_config)
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None

    _write(target, _config("Current"))
    _write_state(env, target, "Current")
    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    real_lock = recovery._backup_dir_lock
    calls = {"count": 0}

    def second_lock_fails(paths, directory, timeout):
        calls["count"] += 1
        if calls["count"] == 2:
            raise recovery.LockError("simulated prune lock failure")
        return real_lock(paths, directory, timeout)

    with monkeypatch.context() as mp:
        mp.setattr(recovery, "_backup_dir_lock", second_lock_fails)
        result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert target.read_text(encoding="utf-8") == old_config
    assert any(issue.severity == "warning" for issue in result.issues)


def test_mixed_pair_with_matching_jsonc_restores_state_and_checks_both_parts(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    config = _config("Venice")
    _write(target, config)
    expected_state = _write_state(env, target, "Venice")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    current_state = _write_state(env, target, "Morph")
    assert current_state != expected_state
    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    # Matching configuration bytes alone are not a successful restore when state differs.
    assert prepared.no_change is False
    assert prepared.state_action == "restore"
    assert "state_divergence" in {issue.code for issue in prepared.issues}
    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert result.applied is True
    assert result.config_written is False
    assert result.state_written is True
    assert target.read_text(encoding="utf-8") == config
    state_path = StateStore(env.paths, target).path
    assert state_path.read_bytes() == expected_state
    assert result.backup_name is not None
    safety = _manager(env, target).resolve(result.backup_name)
    assert _manager(env, target).verify(safety) == config.encode("utf-8")
    assert _manager(env, target).verify_state(safety) == current_state
    # Only after the pair matches the backup is a fresh preview a no-op.
    reprepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert reprepared.no_change is True
    assert "state_divergence" not in {issue.code for issue in reprepared.issues}


def test_mixed_pair_with_matching_jsonc_keeps_marker_on_state_failure(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    config = _config("Venice")
    _write(target, config)
    _write_state(env, target, "Venice")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    current_state = _write_state(env, target, "Morph")
    marker = _write_marker(env, target)
    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )
    assert prepared.no_change is False
    assert "recovery_pending" in {issue.code for issue in prepared.issues}

    def fail_state_write(self: StateStore, _data: bytes, **_kwargs: object) -> None:
        raise StateError("simulated state failure")

    with monkeypatch.context() as mp:
        mp.setattr(StateStore, "write_prepared_bytes", fail_state_write)
        result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "failed"
    assert result.applied is False
    assert result.exit_code == 1
    assert target.read_text(encoding="utf-8") == config
    assert StateStore(env.paths, target).path.read_bytes() == current_state
    assert marker.exists()


def test_legacy_restore_with_untrusted_current_state_stops_before_writing(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    _write(target, _config("Old"))
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    _edit_meta(backup.info, lambda meta: meta.pop("state_present", None))
    current_config = _config("Current")
    _write(target, current_config)
    state_path = StateStore(env.paths, target).path
    untrusted_state = _state_bytes(target, "Untrusted", schema=True)
    _write(state_path, untrusted_state)
    with pytest.raises(StateError, match="cannot be safely reset"):
        prepare_restore(
            target,
            backup.info.name,
            settings,
            env.paths,
            settings_version=settings_version,
        )
    assert target.read_text(encoding="utf-8") == current_config
    assert state_path.read_bytes() == untrusted_state
    assert not recovery_marker_path(env.paths, target).exists()


def test_create_copy_detects_working_pair_changed_between_snapshots(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    _write(target, _config("One"))
    _write_state(env, target, "One")
    real_snapshot = recovery.take_snapshot
    calls = {"count": 0}

    def racing_snapshot(path):
        snapshot = real_snapshot(path)
        calls["count"] += 1
        if calls["count"] == 1:
            # Change configuration after its snapshot and before the state snapshot.
            _write(target, _config("Two"))
        return snapshot

    monkeypatch.setattr(recovery, "take_snapshot", racing_snapshot)
    with pytest.raises(BackupError, match="changed"):
        create_copy(target, settings, env.paths)
    assert not env.paths.backup_dir.exists()


def test_create_copy_with_pending_recovery_refuses_mixed_pair_and_never_prunes(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings(keep=1)
    _write(target, _config("Old"))
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.status == "created" and backup.info is not None
    old = backup.info
    old_meta = old.meta_path.read_bytes()
    old_bytes = old.path.read_bytes()

    # Interrupted transition: marker references the verified backup and current pair is mixed.
    _write(target, _config("Mixed"))
    marker_path = recovery_marker_path(env.paths, target)
    marker = {
        "schema": 1,
        "target_id": target_id(target),
        "operation": "update",
        "backup_name": old.name,
        "config_before": {"exists": True, "sha256": "a" * 64},
        "config_after": {"exists": True, "sha256": "b" * 64},
        "state_before": {"exists": True, "sha256": "c" * 64},
        "state_after": {"exists": True, "sha256": "d" * 64},
    }
    _write(marker_path, json.dumps(marker))

    with pytest.raises(BackupError, match="Recovery is required"):
        create_copy(target, settings, env.paths)
    assert marker_path.exists()
    assert old.path.read_bytes() == old_bytes
    assert old.meta_path.read_bytes() == old_meta
    assert _manager(env, target, keep=1).verify_state(old) == _state_bytes(target, "Old")


def test_create_copy_during_unfinished_recovery_skips_automatic_prune(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings(keep=1)
    _write(target, _config("Old"))
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.status == "created" and backup.info is not None
    old = backup.info

    # The current pair matches the marker's new pair (crash before marker cleanup).
    _write(target, _config("New"))
    new_state = _write_state(env, target, "New")
    marker_path = recovery_marker_path(env.paths, target)
    marker = {
        "schema": 1,
        "target_id": target_id(target),
        "operation": "update",
        "backup_name": old.name,
        "config_before": {"exists": True, "sha256": "a" * 64},
        "config_after": {"exists": True, "sha256": sha256_bytes(target.read_bytes())},
        "state_before": {"exists": True, "sha256": "c" * 64},
        "state_after": {"exists": True, "sha256": sha256_bytes(new_state)},
    }
    _write(marker_path, json.dumps(marker))

    created = create_copy(target, settings, env.paths)
    assert created.status == "created" and created.info is not None
    assert created.info.name != old.name
    assert marker_path.exists()
    # No automatic cleanup while recovery is unfinished: the old copy survives.
    assert old.path.exists()
    assert old.meta_path.exists()
    assert len(_manager(env, target, keep=1).list_backups()) == 2


def test_apply_restore_keeps_marker_and_skips_prune_when_marker_removal_fails(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings(keep=1)
    settings_version = _settings_version(env)
    _write(target, _config("Old"))
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.status == "created" and backup.info is not None
    selected = backup.info
    _write(target, _config("Current"))
    _write_state(env, target, "Current")
    prepared = prepare_restore(
        target,
        selected.name,
        settings,
        env.paths,
        settings_version=settings_version,
    )

    def fail_marker_removal(_path: Path) -> None:
        raise StateError("marker removal failed")

    with monkeypatch.context() as mp:
        mp.setattr(recovery, "_remove_marker", fail_marker_removal)
        result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert result.applied is True
    marker = recovery_marker_path(env.paths, target)
    assert marker.exists()
    assert "prune_skipped" in {issue.code for issue in result.issues}
    assert selected.path.exists()
    assert len(_manager(env, target, keep=1).list_backups()) == 2


def test_cli_restore_legacy_shows_ownership_reset(
    isolated_env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    _write(target, _config("Old"))
    _write_state(env, target, "Old")
    backup = create_copy(target, _settings(), env.paths)
    assert backup.info is not None
    _edit_meta(backup.info, lambda meta: meta.pop("state_present", None))
    _write(target, _config("Current"))
    _write_state(env, target, "Current")

    assert cli.main(["restore", "--config", str(target), backup.info.name, "--yes"]) == 0
    captured = capsys.readouterr()
    assert "reset ownership" in captured.err
    assert target.read_text(encoding="utf-8") == _config("Old")
    assert not StateStore(env.paths, target).path.exists()


def test_recovery_required_message_only_suggests_existing_actions(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    _write(target, _config("Current"))
    marker = _write_marker(env, target)
    check = recovery.check_recovery(env.paths, target, cleanup=False)
    assert check.status == "recovery_required"
    assert check.message is not None
    assert "opencode-provider-sync restore" in check.message
    assert "explicitly accept" not in check.message.lower()
    assert marker.exists()


# --------------------------------------------------------------------------- #
# CLI compatibility
# --------------------------------------------------------------------------- #
def test_cli_restore_mixed_pair_restores_state_and_rejects_paths(
    isolated_env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    config = _config("Venice")
    _write(target, config)
    expected_state = _write_state(env, target, "Venice")
    backup = create_copy(target, _settings(), env.paths)
    assert backup.info is not None
    _write_state(env, target, "Morph")

    assert cli.main(["restore", "--config", str(target), "--latest", "--yes"]) == 0
    captured = capsys.readouterr()
    assert "Restored backup" in captured.out
    assert "ownership state differs" in captured.err
    assert StateStore(env.paths, target).path.read_bytes() == expected_state

    assert cli.main(["restore", "--config", str(target), "../evil", "--yes"]) == 1
    captured = capsys.readouterr()
    assert "plain file name" in captured.err
    assert StateStore(env.paths, target).path.read_bytes() == expected_state


# --------------------------------------------------------------------------- #
# F1: D1 restorable retention and D6 recovery guidance
# --------------------------------------------------------------------------- #
def test_d1_keep_one_backup_of_broken_config_preserves_restorable_copy(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings(keep=1)
    settings_version = _settings_version(env)
    original = _config("Old")
    _write(target, original)
    first = create_copy(target, settings, env.paths)
    assert first.status == "created" and first.info is not None
    old = first.info
    old_bytes = old.path.read_bytes()
    old_meta = old.meta_path.read_bytes()
    initial = prepare_restore(
        target, old.name, settings, env.paths, settings_version=settings_version
    )
    assert initial.name == old.name

    _write(target, '{"providers":')
    second = create_copy(target, settings, env.paths)
    assert second.status == "created" and second.info is not None
    assert second.info.name != old.name
    assert any(issue.code == "backup_not_restorable" for issue in second.issues)
    assert old.path.exists()
    assert old.path.read_bytes() == old_bytes
    assert old.meta_path.read_bytes() == old_meta
    assert old.path.read_bytes() == original.encode("utf-8")
    assert second.info.path.read_bytes() == b'{"providers":'

    rows = {row.info.name: row for row in list_copies(target, settings, env.paths) if row.info}
    assert rows[old.name].integrity == "ok"
    assert rows[second.info.name].integrity == "invalid"
    assert any(issue.code == "backup_not_restorable" for issue in rows[second.info.name].issues)

    prepared = prepare_restore(
        target, old.name, settings, env.paths, settings_version=settings_version
    )
    assert prepared.name == old.name
    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert result.exit_code == 0
    assert target.read_bytes() == original.encode("utf-8")
    assert old.path.exists() and old.meta_path.exists()
    assert old.path.read_bytes() == old_bytes
    assert old.meta_path.read_bytes() == old_meta


def test_d1_keep_one_restore_over_broken_config_preserves_selected_copy(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings(keep=1)
    settings_version = _settings_version(env)
    old_config = _config("Old")
    old_state = _state_bytes(target, "Old")
    _write(target, old_config)
    _write_state(env, target, "Old")
    first = create_copy(target, settings, env.paths)
    assert first.status == "created" and first.info is not None
    selected = first.info
    selected_bytes = selected.path.read_bytes()
    selected_meta = selected.meta_path.read_bytes()

    broken_bytes = b'{"providers":'
    _write(target, broken_bytes)
    _write_state(env, target, "Current")
    prepared = prepare_restore(
        target, selected.name, settings, env.paths, settings_version=settings_version
    )
    assert "current_config_unreadable" in {issue.code for issue in prepared.issues}
    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert result.exit_code == 0
    assert result.backup_name is not None
    assert target.read_bytes() == old_config.encode("utf-8")
    assert StateStore(env.paths, target).path.read_bytes() == old_state
    assert selected.path.exists() and selected.meta_path.exists()
    assert selected.path.read_bytes() == selected_bytes
    assert selected.meta_path.read_bytes() == selected_meta

    safety = _manager(env, target, keep=1).resolve(result.backup_name)
    assert safety.path.read_bytes() == broken_bytes
    safety_problem = _manager(env, target, keep=1).restore_problem(safety)
    assert safety_problem is not None
    assert safety_problem[0] == "backup_not_restorable"
    rows = {row.info.name: row for row in list_copies(target, settings, env.paths) if row.info}
    assert rows[selected.name].integrity == "ok"
    assert rows[safety.name].integrity == "invalid"
    assert any(issue.code == "backup_not_restorable" for issue in rows[safety.name].issues)

    reprepared = prepare_restore(
        target, selected.name, settings, env.paths, settings_version=settings_version
    )
    assert reprepared.name == selected.name
    assert reprepared.no_change is True


def test_b4_verified_backup_with_untrusted_state_does_not_promise_restore(
    isolated_env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    settings_version = _settings_version(env)
    _write(target, _config("Old"))
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    backup_bytes = backup.info.path.read_bytes()
    backup_meta = backup.info.meta_path.read_bytes()
    _write(target, _config("Current"))
    state_path = StateStore(env.paths, target).path
    corrupt_state = b"{"
    _write(state_path, corrupt_state)
    marker_path = _write_marker(env, target)
    marker_bytes = marker_path.read_bytes()
    target_bytes = target.read_bytes()
    rows = list_copies(target, settings, env.paths)
    assert [row.integrity for row in rows if row.info is not None] == ["ok"]

    check = recovery.check_recovery(env.paths, target, cleanup=False, settings=settings)
    assert check.status == "recovery_required"
    assert check.message is not None
    assert "opencode-provider-sync restore --list" in check.message
    assert "manual inspection" in check.message
    assert "opencode-provider-sync restore <backup-name> --yes" not in check.message
    with pytest.raises(BackupError, match="Recovery is required") as exc:
        create_copy(target, settings, env.paths)
    assert "opencode-provider-sync restore --list" in str(exc.value)
    assert "manual inspection" in str(exc.value)
    assert "opencode-provider-sync restore <backup-name> --yes" not in str(exc.value)
    with pytest.raises(StateError) as prep_exc:
        prepare_restore(
            target,
            backup.info.name,
            settings,
            env.paths,
            settings_version=settings_version,
        )
    assert "opencode-provider-sync restore --list" in str(prep_exc.value)
    assert "manual inspection" in str(prep_exc.value)
    assert "opencode-provider-sync restore <backup-name> --yes" not in str(prep_exc.value)

    rc = cli.main(["restore", "--config", str(target), backup.info.name, "--yes"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "manual inspection" in captured.err
    assert "opencode-provider-sync restore --list" in captured.err
    assert "opencode-provider-sync restore <backup-name> --yes" not in captured.err
    assert target.read_bytes() == target_bytes
    assert state_path.read_bytes() == corrupt_state
    assert marker_path.read_bytes() == marker_bytes
    assert backup.info.path.read_bytes() == backup_bytes
    assert backup.info.meta_path.read_bytes() == backup_meta


def test_recovery_guidance_requires_manual_inspection_without_restorable_backup(
    isolated_env: IsolatedEnv,
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings = _settings()
    _write(target, _config("Old"))
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.info is not None
    _write(target, _config("Current"))
    _write_state(env, target, "Current")
    marker_path = recovery_marker_path(env.paths, target)
    marker = {
        "schema": 1,
        "target_id": target_id(target),
        "operation": "update",
        "backup_name": backup.info.name,
        "config_before": {"exists": True, "sha256": "a" * 64},
        "config_after": {"exists": True, "sha256": "b" * 64},
        "state_before": {"exists": True, "sha256": "c" * 64},
        "state_after": {"exists": True, "sha256": "d" * 64},
    }
    _write(marker_path, json.dumps(marker))

    check = recovery.check_recovery(env.paths, target, cleanup=False, settings=settings)
    assert check.status == "recovery_required"
    assert check.message is not None
    assert "opencode-provider-sync restore --list" in check.message
    assert "opencode-provider-sync restore <backup-name> --yes" in check.message
    assert "--config" in check.message and "--settings" in check.message
    assert backup.info.name in check.message
    with pytest.raises(BackupError, match="Recovery is required") as exc:
        create_copy(target, settings, env.paths)
    assert "opencode-provider-sync restore --list" in str(exc.value)
    assert "opencode-provider-sync restore <backup-name> --yes" in str(exc.value)

    # A marker name that cannot be verified must not be exposed in the message.
    marker["backup_name"] = "UNVERIFIED-MARKER-VALUE"
    _write(marker_path, json.dumps(marker))
    hidden = recovery.check_recovery(env.paths, target, cleanup=False, settings=settings)
    assert hidden.message is not None
    assert "UNVERIFIED-MARKER-VALUE" not in hidden.message
    assert "Verified backup:" not in hidden.message

    backup.info.path.unlink()
    backup.info.meta_path.unlink()
    absent = recovery.check_recovery(env.paths, target, cleanup=False, settings=settings)
    assert absent.status == "recovery_required"
    assert absent.message is not None
    assert "No restorable verified backup" in absent.message
    assert "recovery remains blocked" in absent.message
    assert "manual inspection" in absent.message
    assert "opencode-provider-sync restore --list" in absent.message
    assert "restore <backup-name> --yes" not in absent.message
    assert "delete" not in absent.message.lower()
    assert "remove" not in absent.message.lower()
    with pytest.raises(BackupError, match="Recovery is required") as exc2:
        create_copy(target, settings, env.paths)
    assert "No restorable verified backup" in str(exc2.value)
    assert "manual inspection" in str(exc2.value)
    assert marker_path.exists()


def test_recovery_suggested_commands_are_executable(
    isolated_env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env = isolated_env
    target = env.project / "opencode.jsonc"
    settings_file = env.paths.settings_file
    _write(settings_file, "[backups]\nkeep = 1\n")
    settings = _settings(keep=1)
    settings_version = _settings_version(env)
    old_config = _config("Old")
    old_state = _state_bytes(target, "Old")
    _write(target, old_config)
    _write_state(env, target, "Old")
    backup = create_copy(target, settings, env.paths)
    assert backup.status == "created" and backup.info is not None
    _write(target, _config("Current"))
    _write_state(env, target, "Current")
    marker_path = recovery_marker_path(env.paths, target)
    marker = {
        "schema": 1,
        "target_id": target_id(target),
        "operation": "update",
        "backup_name": backup.info.name,
        "config_before": {"exists": True, "sha256": "a" * 64},
        "config_after": {"exists": True, "sha256": "b" * 64},
        "state_before": {"exists": True, "sha256": "c" * 64},
        "state_after": {"exists": True, "sha256": "d" * 64},
    }
    _write(marker_path, json.dumps(marker))
    check = recovery.check_recovery(env.paths, target, cleanup=False, settings=settings)
    assert check.message is not None
    assert "opencode-provider-sync restore --list" in check.message
    assert "opencode-provider-sync restore <backup-name> --yes" in check.message
    assert "--config" in check.message and "--settings" in check.message

    assert (
        cli.main(
            [
                "restore",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--list",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert backup.info.name in captured.out
    prepared = prepare_restore(
        target, backup.info.name, settings, env.paths, settings_version=settings_version
    )
    assert "recovery_pending" in {issue.code for issue in prepared.issues}

    assert (
        cli.main(
            [
                "restore",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                backup.info.name,
                "--yes",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "Restored backup" in captured.out
    assert target.read_bytes() == old_config.encode("utf-8")
    assert StateStore(env.paths, target).path.read_bytes() == old_state
    assert not marker_path.exists()
