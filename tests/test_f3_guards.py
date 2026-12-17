"""F3: TOML/service path collision guards (D3) and last_target save warnings (D7)."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.state as state_module
import opencode_provider_sync.sync as sync
from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.errors import SettingsError, StateError
from opencode_provider_sync.logging_utils import scheduled_log_path, validate_target_path
from opencode_provider_sync.recovery import (
    apply_restore,
    commit_pair,
    create_copy,
    prepare_restore,
    recovery_marker_path,
)
from opencode_provider_sync.services import FileVersion
from opencode_provider_sync.settings import LoggingSettings, Settings, parse_settings_bytes
from opencode_provider_sync.state import LastTargetStore, StateStore
from opencode_provider_sync.sync import (
    UpdateOptions,
    UpdateRequest,
    apply_update,
    prepare_update,
    run_update,
)
from opencode_provider_sync.transaction import take_snapshot

MODEL = "deepseek/test-model"
SECRET = "F3D7-SYNTHETIC-EXCEPTION-SECRET"


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


def _write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8", newline="")
    else:
        path.write_bytes(data)


def _config(*, note: str | None = None) -> str:
    top = f'  "note": "{note}",\n' if note is not None else ""
    return (
        "{\n"
        f"{top}"
        '  "model": "openrouter/' + MODEL + '",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{}}\n'
        "  }}}\n"
        "}\n"
    )


def _endpoints() -> Any:
    return make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001"),
    )


def _patch_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> None:
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)


def _request(
    env: IsolatedEnv,
    target: Path,
    *,
    settings: Settings,
    settings_path: Path,
    settings_version: FileVersion,
) -> UpdateRequest:
    return UpdateRequest(
        target=target,
        target_source="test",
        paths=env.paths,
        settings=settings,
        options=UpdateOptions(),
        settings_path=settings_path,
        explicit_settings=True,
        settings_version=settings_version,
    )


def _read_settings(path: Path) -> tuple[Settings, FileVersion]:
    raw = path.read_bytes()
    settings = parse_settings_bytes(raw, base_dir=path.parent, source=path)
    return settings, FileVersion.from_bytes(path, raw, exists=True)


# --------------------------------------------------------------------------- #
# D3: A32 reproduction scenarios
# --------------------------------------------------------------------------- #
def test_cli_update_rejects_toml_at_last_target(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    settings_path = env.paths.last_target_file
    toml_bytes = b"min_providers = 2\n"
    _write(settings_path, toml_bytes)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--settings",
            str(settings_path),
            "--yes",
            "--no-cache",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "error:" in captured.err.lower()
    assert settings_path.read_bytes() == toml_bytes
    assert target.read_bytes() == original.encode("utf-8")
    assert not StateStore(env.paths, target).path.exists()
    assert not env.paths.backup_dir.exists()


def test_cli_update_rejects_empty_toml_at_target_lock_without_nul_write(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    lock_path = env.paths.lock_file_for_target(target)
    _write(lock_path, b"")
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--settings",
            str(lock_path),
            "--yes",
            "--no-cache",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "error:" in captured.err.lower()
    assert lock_path.read_bytes() == b""
    assert target.read_bytes() == original.encode("utf-8")
    assert not StateStore(env.paths, target).path.exists()
    assert not env.paths.backup_dir.exists()


def test_validate_target_path_protects_target_and_settings_roles(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    settings_path = env.root / "settings.toml"
    configured_log = env.root / "logs" / "configured.log"
    settings = Settings(logging=LoggingSettings(file=str(configured_log)))
    state_path = env.paths.state_file_for_target(target)
    marker = recovery_marker_path(env.paths, target)
    backup_dir = Settings().resolved_backup_dir(env.paths.backups_dir_for_target(target))
    scheduled = scheduled_log_path(env.paths)
    rotation = scheduled.with_name(scheduled.name + ".1")

    settings_role_paths = {
        "configuration target": target,
        "last-target state file": env.paths.last_target_file,
        "ownership state file": state_path,
        "target lock file": env.paths.lock_file_for_target(target),
        "backup lock file": env.paths.lock_file_for_target(backup_dir),
        "recovery marker file": marker,
        "scheduled log": scheduled,
        "scheduled log rotation": rotation,
        "configured logging file": configured_log,
    }
    target_role_paths = {
        **settings_role_paths,
        "tool settings file": settings_path,
    }
    del target_role_paths["configuration target"]

    for service_path in settings_role_paths.values():
        with pytest.raises(SettingsError):
            validate_target_path(
                target,
                env.paths,
                settings=settings,
                settings_path=service_path,
            )

    for service_path in target_role_paths.values():
        with pytest.raises(SettingsError):
            validate_target_path(
                service_path,
                env.paths,
                settings=settings,
                settings_path=settings_path,
            )


def test_settings_path_collision_checks_windows_case_relative_and_links(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    last_target = env.paths.last_target_file
    _write(last_target, "min_providers = 2\n")
    lock_path = env.paths.lock_file_for_target(target)

    relative_lock = Path(os.path.relpath(lock_path, Path.cwd()))
    with pytest.raises(SettingsError):
        validate_target_path(target, env.paths, settings_path=relative_lock)

    equivalent = env.paths.state_dir / "locks" / ".." / last_target.name
    with pytest.raises(SettingsError):
        validate_target_path(target, env.paths, settings_path=equivalent)

    if os.name == "nt":
        case_alias = last_target.with_name(last_target.name.upper())
        assert case_alias.exists()
        with pytest.raises(SettingsError):
            validate_target_path(target, env.paths, settings_path=case_alias)

    hardlink = env.root / "hardlink-settings.toml"
    try:
        os.link(last_target, hardlink)
    except (OSError, NotImplementedError):
        hardlink = None
    if hardlink is not None:
        with pytest.raises(SettingsError):
            validate_target_path(target, env.paths, settings_path=hardlink)
        with pytest.raises(SettingsError):
            validate_target_path(
                hardlink,
                env.paths,
                settings_path=env.root / "settings.toml",
            )

    symlink = env.root / "symlink-settings.toml"
    try:
        os.symlink(last_target, symlink)
    except (OSError, NotImplementedError):
        symlink = None
    if symlink is not None:
        with pytest.raises(SettingsError):
            validate_target_path(target, env.paths, settings_path=symlink)


def _collision_case(env: IsolatedEnv, target: Path, kind: str) -> tuple[Path, str]:
    backup_dir = Settings().resolved_backup_dir(env.paths.backups_dir_for_target(target))
    scheduled = scheduled_log_path(env.paths)
    if kind == "last_target":
        return env.paths.last_target_file, "min_providers = 2\n"
    if kind == "lock":
        return env.paths.lock_file_for_target(target), "min_providers = 2\n"
    if kind == "backup_lock":
        return env.paths.lock_file_for_target(backup_dir), "min_providers = 2\n"
    if kind == "state":
        return env.paths.state_file_for_target(target), "min_providers = 2\n"
    if kind == "marker":
        return recovery_marker_path(env.paths, target), "min_providers = 2\n"
    if kind == "scheduled_log":
        return scheduled, "min_providers = 2\n"
    if kind == "rotation":
        return scheduled.with_name(scheduled.name + ".1"), "min_providers = 2\n"
    if kind == "logging_file":
        path = env.root / "configured-logging.toml"
        return path, f'[logging]\nfile = "{path.as_posix()}"\n'
    raise AssertionError(kind)


@pytest.mark.parametrize(
    "kind",
    [
        "last_target",
        "lock",
        "backup_lock",
        "state",
        "marker",
        "scheduled_log",
        "rotation",
        "logging_file",
    ],
)
def test_programmatic_update_rejects_settings_path_collisions_before_lock_and_writes(
    env: IsolatedEnv, kind: str
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    conflict, text = _collision_case(env, target, kind)
    _write(conflict, text)
    conflict_bytes = conflict.read_bytes()
    settings, version = _read_settings(conflict)
    fake = FakeClient({MODEL: _endpoints()})

    with pytest.raises(SettingsError):
        prepare_update(
            _request(
                env,
                target,
                settings=settings,
                settings_path=conflict,
                settings_version=version,
            ),
            client=fake,
        )
    with pytest.raises(SettingsError):
        run_update(
            target,
            "test",
            settings,
            UpdateOptions(no_cache=True),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=fake,
            settings_path=conflict,
            explicit_settings=True,
            settings_version=version,
        )
    assert fake.endpoint_calls == []
    assert conflict.read_bytes() == conflict_bytes
    assert target.read_bytes() == original.encode("utf-8")
    assert not env.paths.backup_dir.exists()
    expected_state = env.paths.state_file_for_target(target)
    if kind != "state":
        assert not expected_state.exists()
    else:
        assert conflict_bytes == text.encode("utf-8")


@pytest.mark.parametrize("kind", ["last_target", "lock", "state", "marker"])
def test_commit_pair_rejects_settings_path_collisions_before_any_write(
    env: IsolatedEnv, kind: str
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    conflict, text = _collision_case(env, target, kind)
    _write(conflict, text)
    conflict_bytes = conflict.read_bytes()
    settings, version = _read_settings(conflict)
    before = take_snapshot(target)
    state_path = StateStore(env.paths, target).path
    state_before = take_snapshot(state_path)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))

    state_after = (json.dumps({"schema": 1, "target": str(target), "models": {}}) + "\n").encode(
        "utf-8"
    )
    with pytest.raises(SettingsError):
        commit_pair(
            target,
            before,
            _config(note="changed").encode("utf-8"),
            state_before,
            state_after,
            paths=env.paths,
            manager=manager,
            reason="pre-update",
            settings_path=conflict,
            settings_version=version,
            settings=settings,
        )
    assert target.read_bytes() == before.data
    assert conflict.read_bytes() == conflict_bytes
    assert not env.paths.backup_dir.exists()
    marker = recovery_marker_path(env.paths, target)
    if kind != "marker":
        assert not marker.exists()


@pytest.mark.parametrize("kind", ["last_target", "lock", "state", "marker"])
def test_restore_rejects_settings_path_collisions_before_lock(env: IsolatedEnv, kind: str) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    state_path = StateStore(env.paths, target).path
    _write(
        state_path,
        json.dumps({"schema": 1, "target": str(target), "tool_version": "0.2.0", "models": {}})
        + "\n",
    )
    backup = create_copy(target, Settings(), env.paths)
    assert backup.info is not None
    conflict, text = _collision_case(env, target, kind)
    _write(conflict, text)
    conflict_bytes = conflict.read_bytes()
    settings, version = _read_settings(conflict)
    before_target = target.read_bytes()
    before_state = state_path.read_bytes()

    with pytest.raises(SettingsError):
        prepare_restore(
            target,
            backup.info.name,
            settings,
            env.paths,
            settings_version=version,
        )
    assert conflict.read_bytes() == conflict_bytes
    assert target.read_bytes() == before_target
    assert state_path.read_bytes() == before_state

    if kind == "lock":
        _write(
            state_path,
            json.dumps({"schema": 1, "target": str(target), "tool_version": "0.2.0", "models": {}})
            + "\n",
        )
        normal_settings_path = env.root / "normal-settings.toml"
        _write(normal_settings_path, "min_providers = 1\n")
        normal_settings, normal_version = _read_settings(normal_settings_path)
        prepared = prepare_restore(
            target,
            backup.info.name,
            normal_settings,
            env.paths,
            settings_version=normal_version,
        )
        stale_prepared = replace(prepared, settings_version=version)
        _write(conflict, conflict_bytes)
        with pytest.raises(SettingsError):
            apply_restore(stale_prepared, confirmed_id=prepared.prepared_id)
        assert conflict.read_bytes() == conflict_bytes


@pytest.mark.parametrize("kind", ["last_target", "lock"])
@pytest.mark.parametrize("entry", ["prepare", "run"])
def test_b2_version_only_settings_path_collisions_rejected_before_lock_and_get(
    env: IsolatedEnv, kind: str, entry: str
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    conflict, text = _collision_case(env, target, kind)
    _write(conflict, text)
    conflict_bytes = conflict.read_bytes()
    settings, version = _read_settings(conflict)
    fake = FakeClient({MODEL: _endpoints()})
    options = UpdateOptions(no_cache=True)

    with pytest.raises(SettingsError):
        if entry == "prepare":
            prepare_update(
                UpdateRequest(
                    target=target,
                    target_source="test",
                    paths=env.paths,
                    settings=settings,
                    options=options,
                    settings_version=version,
                ),
                client=fake,
            )
        else:
            run_update(
                target,
                "test",
                settings,
                options,
                env.paths,
                assume_yes=True,
                print_fn=lambda _message: None,
                client=fake,
                settings_version=version,
            )
    assert fake.endpoint_calls == []
    assert conflict.read_bytes() == conflict_bytes
    assert target.read_bytes() == original.encode("utf-8")
    assert not StateStore(env.paths, target).path.exists()
    assert not env.paths.backup_dir.exists()


@pytest.mark.parametrize("kind", ["last_target", "lock"])
def test_b2_apply_update_rechecks_version_only_settings_path(env: IsolatedEnv, kind: str) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    normal_path = env.root / "normal-b2-settings.toml"
    _write(normal_path, "min_providers = 1\n")
    normal_settings, normal_version = _read_settings(normal_path)
    options = UpdateOptions(no_cache=True)
    fake = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(
        UpdateRequest(
            target=target,
            target_source="test",
            paths=env.paths,
            settings=normal_settings,
            options=options,
            settings_version=normal_version,
        ),
        client=fake,
    )
    calls_before = list(fake.endpoint_calls)

    conflict, text = _collision_case(env, target, kind)
    _write(conflict, text)
    conflict_bytes = conflict.read_bytes()
    conflict_settings, conflict_version = _read_settings(conflict)
    conflict_request = UpdateRequest(
        target=target,
        target_source="test",
        paths=env.paths,
        settings=conflict_settings,
        options=options,
        settings_version=conflict_version,
    )
    stale_prepared = replace(
        prepared,
        _request=conflict_request,
        _settings_version=conflict_version,
    )
    result = apply_update(
        stale_prepared,
        confirmed_id=prepared.preview.plan_id,
        client=fake,
    )
    assert result.status == "stale"
    assert result.exit_code == 1
    assert fake.endpoint_calls == calls_before
    assert conflict.read_bytes() == conflict_bytes
    assert target.read_bytes() == original.encode("utf-8")
    assert not StateStore(env.paths, target).path.exists()
    assert not env.paths.backup_dir.exists()


@pytest.mark.parametrize("kind", ["last_target", "lock"])
def test_b2_commit_pair_rejects_version_only_settings_path_collisions(
    env: IsolatedEnv, kind: str
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    conflict, text = _collision_case(env, target, kind)
    _write(conflict, text)
    conflict_bytes = conflict.read_bytes()
    settings, version = _read_settings(conflict)
    before = take_snapshot(target)
    state_path = StateStore(env.paths, target).path
    state_before = take_snapshot(state_path)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    state_after = (json.dumps({"schema": 1, "target": str(target), "models": {}}) + "\n").encode(
        "utf-8"
    )
    with pytest.raises(SettingsError):
        commit_pair(
            target,
            before,
            _config(note="changed").encode("utf-8"),
            state_before,
            state_after,
            paths=env.paths,
            manager=manager,
            reason="pre-update",
            settings_version=version,
            settings=settings,
        )
    assert target.read_bytes() == before.data
    assert conflict.read_bytes() == conflict_bytes
    assert not env.paths.backup_dir.exists()


def test_cli_backup_rejects_settings_at_last_target_before_lock(
    env: IsolatedEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_path = env.paths.last_target_file
    toml_bytes = b"min_providers = 2\n"
    _write(settings_path, toml_bytes)

    rc = cli.main(
        [
            "backup",
            "--config",
            str(target),
            "--settings",
            str(settings_path),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "error:" in captured.err.lower()
    assert settings_path.read_bytes() == toml_bytes
    assert not env.paths.backup_dir.exists()


def test_cli_rejects_settings_at_log_rotation_before_rotation_and_lock(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    log = scheduled_log_path(env.paths)
    _write(log, b"x" * 1_100_000)
    rotation = log.with_name(log.name + ".1")
    toml_bytes = b"min_providers = 2\n"
    _write(rotation, toml_bytes)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("rotation/lock must not run after path rejection")

    monkeypatch.setattr(cli, "write_scheduled_log_start", forbidden)
    monkeypatch.setattr(state_module.FileLock, "acquire", forbidden)
    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--settings",
            str(rotation),
            "--yes",
            "--no-cache",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "error:" in captured.err.lower()
    assert log.stat().st_size == 1_100_000
    assert rotation.read_bytes() == toml_bytes
    assert target.read_bytes() == original.encode("utf-8")


def test_positive_custom_toml_and_no_toml_update_backup_restore(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_path = env.root / "user-settings.toml"
    _write(settings_path, "min_providers = 2\n")
    fake = FakeClient({MODEL: _endpoints()})
    _patch_fake(monkeypatch, fake)

    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_path),
                "--yes",
                "--no-cache",
            ]
        )
        == 0
    )
    capsys.readouterr()
    updated = target.read_bytes()
    assert StateStore(env.paths, target).path.exists()
    assert LastTargetStore(env.paths).load() == str(target.absolute())

    assert (
        cli.main(
            [
                "backup",
                "--config",
                str(target),
                "--settings",
                str(settings_path),
            ]
        )
        == 0
    )
    capsys.readouterr()
    backups = BackupManager(
        env.paths.backups_dir_for_target(target), target_path=str(target)
    ).list_backups()
    assert backups

    _write(target, _config(note="changed after backup"))
    assert (
        cli.main(
            [
                "restore",
                "--config",
                str(target),
                "--settings",
                str(settings_path),
                "--latest",
                "--yes",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert target.read_bytes() == updated

    target2 = env.project / "opencode-no-toml.jsonc"
    _write(target2, _config())
    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target2),
                "--yes",
                "--no-cache",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert StateStore(env.paths, target2).path.exists()


# --------------------------------------------------------------------------- #
# D7: last_target save failures
# --------------------------------------------------------------------------- #
def _install_last_target_failure(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, error_kind: str
) -> None:
    if error_kind == "state":
        real_write = state_module._atomic_write_json

        def fail_last_target(path: Path, payload: Any, *, private: bool = True) -> None:
            if Path(path) == env.paths.last_target_file:
                raise StateError(f"simulated failure {SECRET}")
            real_write(path, payload, private=private)

        monkeypatch.setattr(state_module, "_atomic_write_json", fail_last_target)
    elif error_kind == "oserror":

        def fail_save(self: LastTargetStore, target: str | os.PathLike[str]) -> None:
            raise OSError(f"simulated failure {SECRET}")

        monkeypatch.setattr(LastTargetStore, "save", fail_save)
    else:
        raise AssertionError(error_kind)


@pytest.mark.parametrize("error_kind", ["state", "oserror"])
def test_update_last_target_failure_reports_public_warning_and_keeps_applied(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, error_kind: str
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(
        UpdateRequest(
            target=target,
            target_source="test",
            paths=env.paths,
            settings=Settings(),
            options=UpdateOptions(no_cache=True),
        ),
        client=client,
    )
    _install_last_target_failure(env, monkeypatch, error_kind)

    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert result.config_written is True
    assert result.state_written is True
    assert StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()
    assert not env.paths.last_target_file.exists()
    warnings = [issue for issue in result.issues if issue.severity == "warning"]
    assert any(issue.code == "last_target_failed" for issue in warnings)
    assert all(
        "last target" in issue.message.lower()
        for issue in warnings
        if issue.code == "last_target_failed"
    )
    assert all(SECRET not in issue.message for issue in result.issues)


@pytest.mark.parametrize("error_kind", ["state", "oserror"])
def test_cli_update_last_target_failure_keeps_zero_exit_and_prints_warning(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error_kind: str,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    _install_last_target_failure(env, monkeypatch, error_kind)

    rc = cli.main(["update", "--config", str(target), "--yes", "--no-cache"])
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert rc == 0
    assert "last target" in combined.lower()
    assert "warning" in combined.lower()
    assert SECRET not in combined
    assert target.read_bytes() != original.encode("utf-8")
    assert StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()
    assert not env.paths.last_target_file.exists()


@pytest.mark.parametrize("error_kind", ["state", "oserror"])
def test_run_update_last_target_failure_exposes_warning_in_result(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, error_kind: str
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    messages: list[str] = []
    _install_last_target_failure(env, monkeypatch, error_kind)

    result = run_update(
        target,
        "test",
        Settings(),
        UpdateOptions(no_cache=True),
        env.paths,
        assume_yes=True,
        print_fn=messages.append,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert any("last target" in warning.lower() for warning in result.warnings)
    assert any("last target" in message.lower() for message in messages)
    assert all(SECRET not in warning for warning in result.warnings)
    assert all(SECRET not in message for message in messages)
    assert not recovery_marker_path(env.paths, target).exists()


def _prepare_restore_case(env: IsolatedEnv) -> tuple[Path, Path, Any, Path, bytes, bytes]:
    target = env.project / "opencode.jsonc"
    old_config = _config(note="old")
    current_config = _config(note="current")
    old_state = (
        json.dumps(
            {
                "schema": 1,
                "target": str(target),
                "tool_version": "0.2.0",
                "updated_at": "2026-12-17T00:00:00+00:00",
                "models": {},
            }
        )
        + "\n"
    ).encode("utf-8")
    current_state = old_state.replace(b"2026-12-17T00:00:00+00:00", b"2026-12-17T01:00:00+00:00")
    state_path = StateStore(env.paths, target).path
    _write(target, old_config)
    _write(state_path, old_state)
    backup = create_copy(target, Settings(), env.paths)
    assert backup.info is not None
    _write(target, current_config)
    _write(state_path, current_state)
    settings_path = env.root / "restore-settings.toml"
    _write(settings_path, "min_providers = 1\n")
    settings, version = _read_settings(settings_path)
    prepared = prepare_restore(
        target,
        backup.info.name,
        settings,
        env.paths,
        settings_version=version,
    )
    return target, settings_path, prepared, state_path, old_config.encode("utf-8"), old_state


@pytest.mark.parametrize("error_kind", ["state", "oserror"])
def test_restore_last_target_failure_keeps_applied_and_reports_warning(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, error_kind: str
) -> None:
    target, _settings_path, prepared, state_path, old_config, old_state = _prepare_restore_case(env)
    _install_last_target_failure(env, monkeypatch, error_kind)
    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert target.read_bytes() == old_config
    assert state_path.read_bytes() == old_state
    assert not recovery_marker_path(env.paths, target).exists()
    assert any(
        issue.code == "last_target_failed" and issue.severity == "warning"
        for issue in result.issues
    )
    assert all(SECRET not in issue.message for issue in result.issues)
    assert not env.paths.last_target_file.exists()


@pytest.mark.parametrize("error_kind", ["state", "oserror"])
def test_cli_restore_last_target_failure_prints_warning_and_exits_zero(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error_kind: str,
) -> None:
    target = env.project / "opencode.jsonc"
    old_config = _config(note="old")
    current_config = _config(note="current")
    state_path = StateStore(env.paths, target).path
    _write(target, old_config)
    _write(
        state_path,
        json.dumps(
            {
                "schema": 1,
                "target": str(target),
                "tool_version": "0.2.0",
                "updated_at": "2026-12-17T00:00:00+00:00",
                "models": {},
            }
        )
        + "\n",
    )
    backup = create_copy(target, Settings(), env.paths)
    assert backup.info is not None
    _write(target, current_config)
    settings_path = env.root / "restore-cli-settings.toml"
    _write(settings_path, "min_providers = 1\n")
    _install_last_target_failure(env, monkeypatch, error_kind)

    rc = cli.main(
        [
            "restore",
            "--config",
            str(target),
            "--settings",
            str(settings_path),
            backup.info.name,
            "--yes",
        ]
    )
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert rc == 0
    assert target.read_bytes() == old_config.encode("utf-8")
    assert "last target" in combined.lower()
    assert "warning" in combined.lower()
    assert SECRET not in combined
    assert not recovery_marker_path(env.paths, target).exists()


def test_last_target_warning_absent_when_target_already_saved(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    LastTargetStore(env.paths).save(target)
    calls: list[str] = []

    def fail_save(self: LastTargetStore, value: str | os.PathLike[str]) -> None:
        calls.append(str(value))
        raise StateError(f"should not be called {SECRET}")

    monkeypatch.setattr(LastTargetStore, "save", fail_save)
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(
        UpdateRequest(
            target=target,
            target_source="test",
            paths=env.paths,
            settings=Settings(),
            options=UpdateOptions(no_cache=True),
        ),
        client=client,
    )
    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert calls == []
    assert not any(issue.code == "last_target_failed" for issue in result.issues)
