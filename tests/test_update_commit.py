"""S07: protected pair commit, apply_update recheck and crash recovery."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.recovery as recovery
import opencode_provider_sync.state as state_module
import opencode_provider_sync.sync as sync
from conftest import (
    FakeClient,
    FakeOpener,
    FakeResponse,
    IsolatedEnv,
    make_endpoint,
    make_endpoints,
)
from opencode_provider_sync.api import OpenRouterClient
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import (
    ApiError,
    BackupError,
    NetworkError,
    OperationCancelled,
    SettingsError,
    StateError,
    ToolError,
    TransactionError,
)
from opencode_provider_sync.paths import normalize_target_path
from opencode_provider_sync.recovery import (
    CommitResult,
    RecoveryRequiredError,
    apply_restore,
    check_recovery,
    commit_pair,
    prepare_restore,
    recovery_marker_path,
)
from opencode_provider_sync.services import FileVersion
from opencode_provider_sync.settings import (
    BackupSettings,
    CacheSettings,
    CostSettings,
    Settings,
    parse_settings_bytes,
)
from opencode_provider_sync.state import FileLock, StateStore, VariantRecord
from opencode_provider_sync.sync import (
    UpdateOptions,
    UpdateRequest,
    apply_update,
    prepare_update,
    run_update,
)
from opencode_provider_sync.transaction import take_snapshot

MODEL = "deepseek/test-model"
MODEL2 = "qwen/test-model-2"


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config(models: list[str] | None = None, extra: str = "") -> str:
    names = models or [MODEL]
    lines = ["{", '  "$schema": "https://opencode.ai/config.json",']
    if len(names) == 1:
        lines.append(f'  "model": "openrouter/{names[0]}",')
    lines.append('  "providers": {"openrouter": {"models": {')
    for name in names:
        lines.append(f'    "{name}": {{}},')
    lines.append("  }}},")
    if extra:
        lines.append(extra)
    lines.append('  "theme": "my-theme"')
    lines.append("}")
    return "\n".join(lines) + "\n"


def _endpoints(model: str = MODEL, *, bravo_prompt: str = "0.000002") -> list[Any]:
    return make_endpoints(
        model,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"),
        make_endpoint("bravo/fp8", "Bravo", prompt=bravo_prompt, completion="0.000001"),
    )


def _request(
    env: IsolatedEnv,
    target: Path,
    *,
    settings: Settings | None = None,
    options: UpdateOptions | None = None,
    settings_path: Path | None = None,
    explicit_settings: bool = False,
    settings_version: FileVersion | None = None,
) -> UpdateRequest:
    return UpdateRequest(
        target=target,
        target_source="test",
        paths=env.paths,
        settings=settings or Settings(),
        options=options or UpdateOptions(),
        settings_path=settings_path,
        explicit_settings=explicit_settings,
        settings_version=settings_version,
    )


def _prime(
    env: IsolatedEnv,
    target: Path,
    client: FakeClient,
    *,
    settings: Settings | None = None,
    options: UpdateOptions | None = None,
) -> Any:
    result = run_update(
        target,
        "test",
        settings or Settings(),
        options or UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=client,
    )
    assert result.exit_code == 0
    assert result.applied is True
    return result


def _variants(target: Path, model: str = MODEL) -> list[dict[str, Any]]:
    doc = ConfigDocument.load(target)
    models = doc.openrouter_models_v2()
    if model not in models:
        return []
    value = models[model].get("variants", [])
    return list(value) if isinstance(value, list) else []


def _backups(env: IsolatedEnv, target: Path) -> list[Any]:
    return BackupManager(env.paths.backups_dir_for_target(target)).list_backups()


def _cache_files(env: IsolatedEnv) -> list[Path]:
    if not env.paths.cache_dir.is_dir():
        return []
    return sorted(env.paths.cache_dir.glob("*.json"))


# --------------------------------------------------------------------------- #
# CLI / apply commit basics
# --------------------------------------------------------------------------- #
def test_cli_yes_commits_pair_with_verified_backup_and_single_get(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    fake = FakeClient({MODEL: _endpoints()})
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    assert fake.endpoint_calls == [MODEL]  # no second GET for --yes
    assert not recovery_marker_path(env.paths, target).exists()
    backups = _backups(env, target)
    assert len(backups) == 1
    assert backups[0].reason == "pre-update"
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    assert manager.verify(backups[0]) == original.encode("utf-8")
    assert manager.verify_state(backups[0]) is None
    state = StateStore(env.paths, target).load()[0]
    assert MODEL in state.models
    assert _variants(target)
    config_after = target.read_bytes()
    state_path = StateStore(env.paths, target).path
    state_after = state_path.read_bytes()

    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    out = capsys.readouterr().out
    assert "No changes" in out
    assert target.read_bytes() == config_after
    assert state_path.read_bytes() == state_after
    assert len(_backups(env, target)) == 1


def test_apply_update_requires_confirmation_id_and_commits_verified_plan(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)
    assert prepared.preview.can_apply is True
    bad = apply_update(prepared, confirmed_id="wrong-plan-id", client=client)
    assert bad.status == "stale"
    assert bad.applied is False
    assert _variants(target) == []
    assert not env.paths.backup_dir.exists()

    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert isinstance(result, CommitResult)
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert result.config_written is True
    assert result.state_written is True
    assert result.backup_name is not None
    assert result.counts is not None and result.counts.added == 3
    assert not recovery_marker_path(env.paths, target).exists()
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Alpha",
        "Provider: Bravo",
        "Provider: Auto (OpenRouter)",
    ]
    assert len(_backups(env, target)) == 1
    state = StateStore(env.paths, target).load()[0]
    assert MODEL in state.models


# --------------------------------------------------------------------------- #
# Changed inputs, TTL, E7 recheck
# --------------------------------------------------------------------------- #
def test_apply_update_rejects_changed_target_settings_and_state(env: IsolatedEnv) -> None:
    # Target changed after preview.
    target_a = env.project / "a" / "opencode.jsonc"
    _write(target_a, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared_a = prepare_update(_request(env, target_a), client=client)
    _write(target_a, _config(extra='  "external": true,'))
    target_a_bytes = target_a.read_bytes()
    stale_a = apply_update(prepared_a, confirmed_id=prepared_a.preview.plan_id, client=client)
    assert stale_a.status == "stale"
    assert target_a.read_bytes() == target_a_bytes
    assert not env.paths.state_dir.exists()

    # Settings file changed after preview.
    target_b = env.project / "b" / "opencode.jsonc"
    _write(target_b, _config())
    settings_path = env.project / "settings.toml"
    settings_path.write_text("min_providers = 1\n", encoding="utf-8")
    raw = settings_path.read_bytes()
    settings = parse_settings_bytes(raw, base_dir=settings_path.parent, source=settings_path)
    version = FileVersion.from_bytes(settings_path, raw, exists=True)
    prepared_b = prepare_update(
        _request(
            env,
            target_b,
            settings=settings,
            settings_path=settings_path,
            explicit_settings=True,
            settings_version=version,
        ),
        client=client,
    )
    target_b_before = target_b.read_bytes()
    settings_path.write_text("min_providers = 1\nunknown = true\n", encoding="utf-8")
    stale_b = apply_update(prepared_b, confirmed_id=prepared_b.preview.plan_id, client=client)
    assert stale_b.status in ("stale", "failed")
    assert target_b.read_bytes() == target_b_before
    assert not env.paths.backup_dir.exists()

    # Ownership state changed after preview (state-only plan).
    target_c = env.project / "c" / "opencode.jsonc"
    _write(target_c, _config())
    _prime(env, target_c, FakeClient({MODEL: _endpoints()}))
    store = StateStore(env.paths, target_c)
    state = store.load()[0]
    state.models[MODEL].variants["Provider: Charlie"] = VariantRecord(
        tag="charlie/fp8",
        provider_name="Charlie",
        spec={
            "id": "Provider: Charlie",
            "body": {"provider": {"only": ["charlie/fp8"], "allow_fallbacks": False}},
        },
    )
    store.save(state)
    prepared_c = prepare_update(_request(env, target_c), client=FakeClient({MODEL: _endpoints()}))
    assert prepared_c.preview.state_only is True
    state_file = store.path
    external = state_file.read_text(encoding="utf-8").replace("Charlie", "External")
    state_file.write_text(external, encoding="utf-8")
    config_before = target_c.read_bytes()
    stale_c = apply_update(
        prepared_c,
        confirmed_id=prepared_c.preview.plan_id,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert stale_c.status == "stale"
    assert target_c.read_bytes() == config_before
    assert state_file.read_text(encoding="utf-8") == external
    assert len(_backups(env, target_c)) == 1


def test_apply_uses_toml_snapshot_settings_for_backup_directory(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_path = env.root / "settings.toml"
    settings_path.write_text(
        'min_providers = 1\n[backups]\ndir = "custom-backups"\nkeep = 1\n',
        encoding="utf-8",
    )
    raw = settings_path.read_bytes()
    version = FileVersion.from_bytes(settings_path, raw, exists=True)
    options = UpdateOptions(cli_models=[MODEL])
    request = UpdateRequest(
        target=target,
        target_source="test",
        paths=env.paths,
        settings=None,
        options=options,
        settings_path=settings_path,
        explicit_settings=True,
        settings_version=version,
    )
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(request, client=client)
    assert prepared.preview.can_apply is True
    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert result.status == "applied"
    custom_dir = env.root / "custom-backups"
    custom_backups = BackupManager(custom_dir, target_path=str(target)).list_backups()
    assert len(custom_backups) == 1
    assert not env.paths.backups_dir_for_target(target).exists()


def test_run_update_rejects_conflicting_settings_before_lock_or_write(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    settings_path = env.root / "settings.toml"
    settings_path.write_text("min_providers = 2\n", encoding="utf-8")
    raw = settings_path.read_bytes()
    version = FileVersion.from_bytes(settings_path, raw, exists=True)
    with pytest.raises(SettingsError):
        run_update(
            target,
            "test",
            Settings(min_providers=3),
            UpdateOptions(cli_models=[MODEL]),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
            settings_path=settings_path,
            explicit_settings=True,
            settings_version=version,
        )
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_commit_stops_when_settings_changes_during_backup(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_path = env.root / "settings.toml"
    settings_path.write_text("min_providers = 1\n", encoding="utf-8")
    raw = settings_path.read_bytes()
    settings = parse_settings_bytes(raw, base_dir=settings_path.parent, source=settings_path)
    version = FileVersion.from_bytes(settings_path, raw, exists=True)
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(
        _request(
            env,
            target,
            settings=settings,
            options=UpdateOptions(cli_models=[MODEL]),
            settings_path=settings_path,
            explicit_settings=True,
            settings_version=version,
        ),
        client=client,
    )
    config_before = target.read_bytes()
    real_verify = BackupManager.verify
    mutated = {"done": False}

    def racing_verify(self: BackupManager, info: Any) -> bytes:
        verified = real_verify(self, info)
        if not mutated["done"]:
            mutated["done"] = True
            settings_path.write_text("min_providers = 1\nmax_providers = 1\n", encoding="utf-8")
        return verified

    monkeypatch.setattr(BackupManager, "verify", racing_verify)
    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert result.status == "stale"
    assert result.applied is False
    assert target.read_bytes() == config_before
    assert not StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()


def test_commit_stops_when_state_changes_during_backup_for_reorder_only(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    order_settings = Settings(min_providers=1, max_providers=2, sort="input")
    _prime(env, target, FakeClient({MODEL: _endpoints()}), settings=order_settings)
    swapped = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000005", completion="0.000005"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.0000001", completion="0.0000001"),
    )
    client = FakeClient({MODEL: swapped})
    prepared = prepare_update(
        _request(env, target, settings=order_settings),
        client=client,
    )
    assert prepared.preview.config_changed is True
    assert prepared.preview.state_changed is False
    assert prepared.preview.models[0].reordered is True
    config_before = target.read_bytes()
    state_path = StateStore(env.paths, target).path
    state_before = state_path.read_bytes()
    mutated_state = state_before + b"\n"
    real_verify = BackupManager.verify
    mutated = {"done": False}

    def racing_verify(self: BackupManager, info: Any) -> bytes:
        verified = real_verify(self, info)
        if not mutated["done"]:
            mutated["done"] = True
            state_path.write_bytes(mutated_state)
        return verified

    monkeypatch.setattr(BackupManager, "verify", racing_verify)
    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert result.status == "stale"
    assert result.applied is False
    assert target.read_bytes() == config_before
    assert state_path.read_bytes() == mutated_state
    assert not recovery_marker_path(env.paths, target).exists()


def test_commit_stops_when_target_changes_during_backup(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)
    original = target.read_bytes()
    mutated_bytes = original + b"\n"
    real_verify = BackupManager.verify
    mutated = {"done": False}

    def racing_verify(self: BackupManager, info: Any) -> bytes:
        verified = real_verify(self, info)
        if not mutated["done"]:
            mutated["done"] = True
            target.write_bytes(mutated_bytes)
        return verified

    monkeypatch.setattr(BackupManager, "verify", racing_verify)
    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert result.status == "stale"
    assert result.applied is False
    assert target.read_bytes() == mutated_bytes
    assert not StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()


def test_apply_update_stale_when_recheck_changes_one_model_to_timeout_e7(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config([MODEL, MODEL2]))
    first_client = FakeClient({MODEL: _endpoints(MODEL), MODEL2: _endpoints(MODEL2)})
    _prime(env, target, first_client)
    config_before = target.read_bytes()
    state_before = StateStore(env.paths, target).path.read_bytes()
    backups_before = len(_backups(env, target))

    prepared = prepare_update(
        _request(env, target),
        client=FakeClient(
            {MODEL: _endpoints(MODEL, bravo_prompt="0.000001"), MODEL2: _endpoints(MODEL2)}
        ),
    )
    assert prepared.preview.can_apply is True
    # New change on reliable model + timeout on the other model invalidates confirmation.
    changed = FakeClient(
        {
            MODEL: _endpoints(MODEL, bravo_prompt="0.0000005"),
            MODEL2: NetworkError("timeout"),
        }
    )
    stale = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=changed)
    assert stale.status == "stale"
    assert stale.applied is False
    assert target.read_bytes() == config_before
    assert StateStore(env.paths, target).path.read_bytes() == state_before
    assert len(_backups(env, target)) == backups_before
    assert not recovery_marker_path(env.paths, target).exists()


def test_apply_update_cache_ttl_expiry_invalidates_plan(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings = Settings(cache=CacheSettings(enabled=True, ttl_seconds=3600))
    payload = {
        "data": {
            "id": MODEL,
            "endpoints": [
                make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"),
                make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001"),
            ],
        }
    }
    cache = ApiCache(env.paths.cache_dir, ttl_seconds=3600)
    client = OpenRouterClient(
        settings,
        cache,
        dry_run=False,
        opener=FakeOpener([FakeResponse(payload)]),
    )
    client.get_endpoints(MODEL)
    cache_files = _cache_files(env)
    assert cache_files
    options = UpdateOptions(offline=True, allow_stale_cache=True)
    prepared = prepare_update(
        _request(env, target, settings=settings, options=options),
        client=None,
    )
    assert prepared.preview.can_apply is True
    assert prepared.preview.models[0].sources == ("cache-fresh",)

    # Expire the cache entry after preview; the same offline policy now sees stale cache.
    for path in cache_files:
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["fetched_at"] = 0.0
        path.write_text(json.dumps(raw), encoding="utf-8")
    cache_after = {path.name: path.read_bytes() for path in cache_files}
    target_before = target.read_bytes()
    stale = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=None)
    assert stale.status == "stale"
    assert stale.applied is False
    assert target.read_bytes() == target_before
    assert not env.paths.backup_dir.exists()
    assert {path.name: path.read_bytes() for path in cache_files} == cache_after


# --------------------------------------------------------------------------- #
# Prices, order and state-only (P03, P04, K07)
# --------------------------------------------------------------------------- #
def test_p03_p04_price_change_invalidates_confirmation_and_reorder_commits_once(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings = Settings(min_providers=1, max_providers=1, sort="input")
    first_client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(
        _request(env, target, settings=settings),
        client=first_client,
    )
    assert "Provider: Alpha" in prepared.preview.models[0].accepted_ids
    assert "Provider: Bravo" not in prepared.preview.models[0].accepted_ids
    assert prepared.preview.models[0].selected_tags == ("alpha/fp8",)
    target_before = target.read_bytes()
    discounted = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000002", completion="0.000002"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.000003", completion="0.000003", discount=0.5),
    )
    stale = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=FakeClient({MODEL: discounted}),
    )
    assert stale.status == "stale"
    assert target.read_bytes() == target_before

    new_prepared = prepare_update(
        _request(env, target, settings=settings),
        client=FakeClient({MODEL: discounted}),
    )
    assert "Provider: Bravo" in new_prepared.preview.models[0].accepted_ids
    assert "Provider: Alpha" not in new_prepared.preview.models[0].accepted_ids
    assert new_prepared.preview.models[0].selected_tags == ("bravo/fp8",)
    applied = apply_update(
        new_prepared,
        confirmed_id=new_prepared.preview.plan_id,
        client=FakeClient({MODEL: discounted}),
    )
    assert applied.status == "applied"
    assert [v["id"] for v in _variants(target)][:1] == ["Provider: Bravo"]
    config_before = target.read_bytes()
    state_before = StateStore(env.paths, target).path.read_bytes()
    backups_before = len(_backups(env, target))

    # Same selection/order with a new price: no JSONC/state write and no new backup.
    same_choice = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.0000025", completion="0.000002"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.000003", completion="0.000003", discount=0.5),
    )
    noop = prepare_update(
        _request(env, target, settings=settings),
        client=FakeClient({MODEL: same_choice}),
    )
    assert noop.preview.can_apply is False
    noop_result = apply_update(
        noop,
        confirmed_id=noop.preview.plan_id,
        client=FakeClient({MODEL: same_choice}),
    )
    assert noop_result.status == "no_changes"
    assert target.read_bytes() == config_before
    assert StateStore(env.paths, target).path.read_bytes() == state_before
    assert len(_backups(env, target)) == backups_before

    # Order-only change: one JSONC write with reordered, second attempt no-op.
    order_settings = Settings(min_providers=1, max_providers=2, sort="input")
    _prime(
        env,
        target,
        FakeClient({MODEL: _endpoints()}),
        settings=order_settings,
    )
    order_backups = len(_backups(env, target))
    swapped = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000005", completion="0.000005"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.0000001", completion="0.0000001"),
    )
    reordered = prepare_update(
        _request(env, target, settings=order_settings),
        client=FakeClient({MODEL: swapped}),
    )
    assert reordered.preview.models[0].reordered is True
    assert reordered.preview.counts.reordered == 1
    reorder_result = apply_update(
        reordered,
        confirmed_id=reordered.preview.plan_id,
        client=FakeClient({MODEL: swapped}),
    )
    assert reorder_result.status == "applied"
    assert [v["id"] for v in _variants(target)][:2] == [
        "Provider: Bravo",
        "Provider: Alpha",
    ]
    assert len(_backups(env, target)) == order_backups + 1
    second = prepare_update(
        _request(env, target, settings=order_settings),
        client=FakeClient({MODEL: swapped}),
    )
    assert second.preview.can_apply is False


def test_k07_cache_read_and_write_price_changes_and_missing_price_protection(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings = Settings(
        min_providers=1,
        max_providers=1,
        cost=CostSettings(cache_read_percent=Decimal("50"), cache_write_percent=Decimal("50")),
    )

    def endpoints(read: str | None, write: str | None) -> list[Any]:
        alpha = make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002")
        bravo = make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001")
        if read is not None:
            alpha["pricing"]["input_cache_read"] = read
        bravo["pricing"]["input_cache_read"] = "0.0000005"
        if write is not None:
            alpha["pricing"]["input_cache_write"] = write
        bravo["pricing"]["input_cache_write"] = "0.0000005"
        return make_endpoints(MODEL, alpha, bravo)

    base = endpoints("0.0000001", "0.0000002")
    prepared = prepare_update(
        _request(env, target, settings=settings),
        client=FakeClient({MODEL: base}),
    )
    assert "Provider: Alpha" in prepared.preview.models[0].accepted_ids
    assert "Provider: Bravo" not in prepared.preview.models[0].accepted_ids

    changed_read = endpoints("0.00000001", "0.0000002")
    assert (
        prepare_update(
            _request(env, target, settings=settings),
            client=FakeClient({MODEL: changed_read}),
        ).preview.plan_id
        != prepared.preview.plan_id
    )
    changed_write = endpoints("0.0000001", "0.00000001")
    assert (
        prepare_update(
            _request(env, target, settings=settings),
            client=FakeClient({MODEL: changed_write}),
        ).preview.plan_id
        != prepared.preview.plan_id
    )
    target_before = target.read_bytes()
    stale = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=FakeClient({MODEL: changed_read}),
    )
    assert stale.status == "stale"
    assert target.read_bytes() == target_before

    # Apply a reliable plan, then remove the required read price of the previous winner.
    _prime(env, target, FakeClient({MODEL: base}), settings=settings)
    config_before = target.read_bytes()
    state_before = StateStore(env.paths, target).path.read_bytes()
    missing_prepared = prepare_update(
        _request(env, target, settings=settings),
        client=FakeClient({MODEL: endpoints(None, "0.0000002")}),
    )
    assert missing_prepared.preview.models[0].status == "failed"
    assert missing_prepared.preview.can_apply is False
    missing = apply_update(
        missing_prepared,
        confirmed_id=missing_prepared.preview.plan_id,
        client=FakeClient({MODEL: endpoints(None, "0.0000002")}),
    )
    assert missing.status == "no_changes"
    assert target.read_bytes() == config_before
    assert StateStore(env.paths, target).path.read_bytes() == state_before


# --------------------------------------------------------------------------- #
# State-only separation
# --------------------------------------------------------------------------- #
def test_state_only_commit_does_not_rewrite_jsonc_or_create_backup(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _prime(env, target, FakeClient({MODEL: _endpoints()}))
    store = StateStore(env.paths, target)
    state = store.load()[0]
    state.models[MODEL].variants["Provider: Charlie"] = VariantRecord(
        tag="charlie/fp8",
        provider_name="Charlie",
        spec={
            "id": "Provider: Charlie",
            "body": {"provider": {"only": ["charlie/fp8"], "allow_fallbacks": False}},
        },
    )
    store.save(state)
    config_before = target.read_bytes()
    config_mtime = target.stat().st_mtime_ns
    backups_before = len(_backups(env, target))

    prepared = prepare_update(_request(env, target), client=FakeClient({MODEL: _endpoints()}))
    assert prepared.preview.state_only is True
    assert prepared.preview.config_changed is False
    result = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert result.status == "applied"
    assert result.applied is True
    assert result.config_written is False
    assert result.state_written is True
    assert result.backup_name is None
    assert target.read_bytes() == config_before
    assert target.stat().st_mtime_ns == config_mtime
    assert len(_backups(env, target)) == backups_before
    variants = store.load()[0].models[MODEL].variants
    assert "Provider: Charlie" not in variants
    assert variants["Provider: Alpha"].provider_name == "Alpha"


# --------------------------------------------------------------------------- #
# Failures, rollback, markers and recovery
# --------------------------------------------------------------------------- #
def test_enospc_during_config_write_leaves_old_pair_and_no_marker(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    state_file = StateStore(env.paths, target).path

    def no_space(*_args: Any, **_kwargs: Any) -> None:
        raise TransactionError("No space left on device")

    monkeypatch.setattr(recovery, "atomic_write_bytes", no_space)
    with pytest.raises(TransactionError, match="No space"):
        run_update(
            target,
            "test",
            Settings(),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert target.read_bytes() == original.encode("utf-8")
    assert not state_file.exists()
    assert not recovery_marker_path(env.paths, target).exists()
    assert len(_backups(env, target)) == 1


def test_failure_after_config_replace_rolls_back_exact_written_bytes(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    real_write = recovery.atomic_write_bytes
    failed = {"once": False}

    def write_then_fail(path: Any, data: bytes, **kwargs: Any) -> None:
        real_write(path, data, **kwargs)
        if normalize_target_path(path) == normalize_target_path(target) and not failed["once"]:
            failed["once"] = True
            raise TransactionError("simulated post-replace verification failure")

    monkeypatch.setattr(recovery, "atomic_write_bytes", write_then_fail)
    with pytest.raises(TransactionError, match="post-replace"):
        run_update(
            target,
            "test",
            Settings(),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert target.read_bytes() == original.encode("utf-8")
    assert not StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()
    assert len(_backups(env, target)) == 1


def test_failure_after_state_replace_with_consistent_new_pair_is_applied(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    real_write = state_module.atomic_write_bytes
    failed = {"once": False}

    def write_then_fail(path: Any, data: bytes, **kwargs: Any) -> None:
        real_write(path, data, **kwargs)
        if not failed["once"]:
            failed["once"] = True
            raise TransactionError("simulated state post-replace read failure")

    monkeypatch.setattr(state_module, "atomic_write_bytes", write_then_fail)
    result = run_update(
        target,
        "test",
        Settings(),
        UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert result.applied is True
    assert result.status == "applied"
    assert [v["id"] for v in _variants(target)][:2] == [
        "Provider: Alpha",
        "Provider: Bravo",
    ]
    assert MODEL in StateStore(env.paths, target).load()[0].models
    assert not recovery_marker_path(env.paths, target).exists()


def test_external_state_edit_before_state_write_requires_recovery_and_preserves_it(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    state_file = StateStore(env.paths, target).path
    original_write = StateStore.write_prepared_bytes
    external = b'{"schema":1,"target":"x","models":{}}'

    def write_after_external_edit(
        self: StateStore,
        data: bytes,
        **kwargs: Any,
    ) -> None:
        state_file.write_bytes(external)
        original_write(self, data, **kwargs)

    monkeypatch.setattr(StateStore, "write_prepared_bytes", write_after_external_edit)
    with pytest.raises(ToolError):
        run_update(
            target,
            "test",
            Settings(),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    # The external state edit is never overwritten; the marker blocks normal updates.
    assert state_file.read_bytes() == external
    marker = recovery_marker_path(env.paths, target)
    assert marker.exists()
    with pytest.raises(RecoveryRequiredError):
        run_update(
            target,
            "test",
            Settings(),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert state_file.read_bytes() == external
    assert marker.exists()


def test_crash_between_files_blocks_until_old_pair_restored_and_new_target_not_deleted(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    state_file = StateStore(env.paths, target).path

    with monkeypatch.context() as mp:
        mp.setattr(
            StateStore,
            "save",
            lambda self, _state: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        with pytest.raises(KeyboardInterrupt):
            run_update(
                target,
                "test",
                Settings(),
                UpdateOptions(),
                env.paths,
                assume_yes=True,
                print_fn=lambda _message: None,
                client=FakeClient({MODEL: _endpoints()}),
            )
    marker = recovery_marker_path(env.paths, target)
    assert marker.exists()
    written_config = target.read_bytes()
    assert written_config != original.encode("utf-8")
    assert not state_file.exists()
    backups_before = len(_backups(env, target))

    with pytest.raises(RecoveryRequiredError):
        run_update(
            target,
            "test",
            Settings(),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert target.read_bytes() == written_config
    assert not state_file.exists()
    assert marker.exists()
    assert len(_backups(env, target)) == backups_before

    # Restoring the exact old configuration pair lets the next writer clear the marker.
    target.write_bytes(original.encode("utf-8"))
    result = run_update(
        target,
        "test",
        Settings(),
        UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert result.applied is True
    assert not marker.exists()

    # New target: crash after creating config but before state must not delete the file.
    new_target = env.project / "new" / "opencode.jsonc"
    options = UpdateOptions(cli_models=[MODEL], add_missing=True)
    with monkeypatch.context() as mp:
        mp.setattr(
            StateStore,
            "save",
            lambda self, _state: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        with pytest.raises(KeyboardInterrupt):
            run_update(
                new_target,
                "test",
                Settings(),
                options,
                env.paths,
                assume_yes=True,
                print_fn=lambda _message: None,
                client=FakeClient({MODEL: _endpoints()}),
            )
    new_marker = recovery_marker_path(env.paths, new_target)
    assert new_target.exists()
    assert not StateStore(env.paths, new_target).path.exists()
    assert new_marker.exists()
    new_bytes = new_target.read_bytes()
    with pytest.raises(RecoveryRequiredError) as exc:
        run_update(
            new_target,
            "test",
            Settings(),
            options,
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    message = str(exc.value)
    assert "No restorable verified backup" in message
    assert "manual inspection" in message
    assert "opencode-provider-sync restore --list" in message
    assert "restore <backup-name> --yes" not in message
    assert new_target.read_bytes() == new_bytes
    assert new_marker.exists()


def test_check_recovery_clears_marker_for_consistent_new_pair(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    with monkeypatch.context() as mp:
        mp.setattr(
            recovery,
            "_remove_marker",
            lambda _path: (_ for _ in ()).throw(StateError("marker unlink failed")),
        )
        result = run_update(
            target,
            "test",
            Settings(),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert result.applied is True
    marker = recovery_marker_path(env.paths, target)
    assert marker.exists()
    check = check_recovery(env.paths, target)
    assert check.status == "cleared_new"
    assert not marker.exists()
    # A subsequent update is a clean no-op.
    second = run_update(
        target,
        "test",
        Settings(),
        UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert second.status == "no_changes"
    assert second.applied is False


def test_backup_verification_failure_aborts_before_writes(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)

    def bad_verify(self: BackupManager, info: Any) -> bytes:
        return b"tampered"

    monkeypatch.setattr(BackupManager, "verify", bad_verify)
    with pytest.raises(BackupError):
        run_update(
            target,
            "test",
            Settings(),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert target.read_bytes() == original.encode("utf-8")
    assert not StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()
    assert [p.name for p in target.parent.iterdir()] == [target.name]


def test_unknown_state_schema_is_not_overwritten(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    state_file = StateStore(env.paths, target).path
    state_file.parent.mkdir(parents=True, exist_ok=True)
    original_state = json.dumps(
        {"schema": 2, "target": str(target), "models": {}}, indent=2
    ).encode("utf-8")
    state_file.write_bytes(original_state)
    config_before = target.read_bytes()
    with pytest.raises(StateError, match="cannot be safely overwritten"):
        run_update(
            target,
            "test",
            Settings(),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert target.read_bytes() == config_before
    assert state_file.read_bytes() == original_state
    assert not env.paths.backup_dir.exists()
    assert not recovery_marker_path(env.paths, target).exists()


def test_apply_update_cancellation_and_noop(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)
    cancelled = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=client,
        cancelled=lambda: True,
    )
    assert cancelled.status == "cancelled"
    assert cancelled.exit_code == 130
    assert _variants(target) == []
    assert not env.paths.state_dir.exists()

    _prime(env, target, FakeClient({MODEL: _endpoints()}))
    noop_prepared = prepare_update(_request(env, target), client=FakeClient({MODEL: _endpoints()}))
    assert noop_prepared.preview.can_apply is False
    noop = apply_update(
        noop_prepared,
        confirmed_id=noop_prepared.preview.plan_id,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert noop.status == "no_changes"
    assert noop.applied is False


def test_apply_update_waits_for_cross_process_lock_and_uses_one_lock(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    settings = replace(Settings(), lock_timeout_seconds=0.05)
    prepared = prepare_update(
        _request(env, target, settings=settings),
        client=client,
    )
    lock_path = env.paths.lock_file_for_target(target)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    ready = env.root / "ready.flag"
    stop = env.root / "stop.flag"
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
            stderr = proc.stderr.read() if proc.poll() is not None and proc.stderr else ""
            pytest.fail(f"child process did not acquire lock: {stderr}")
        blocked = apply_update(
            prepared,
            confirmed_id=prepared.preview.plan_id,
            client=client,
        )
        assert blocked.status == "failed"
        assert blocked.applied is False
        assert any(issue.code == "lock_error" for issue in blocked.issues)
        assert _variants(target) == []
        assert not env.paths.backup_dir.exists()
    finally:
        stop.write_text("stop", encoding="utf-8")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 0
    # A small timeout still succeeds: apply_update takes the target lock exactly once.
    applied = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=client,
    )
    assert applied.status == "applied"
    assert _variants(target)


def test_commit_pair_noop_direct(tmp_path: Path) -> None:
    from opencode_provider_sync.paths import AppPaths

    paths = AppPaths.resolve(env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")})
    target = tmp_path / "opencode.jsonc"
    _write(target, "{}")
    snapshot = take_snapshot(target)
    state_snapshot = take_snapshot(paths.state_file_for_target(target))
    manager = BackupManager(paths.backups_dir_for_target(target), target_path=str(target))
    result = commit_pair(
        target,
        snapshot,
        snapshot.data,
        state_snapshot,
        None,
        paths=paths,
        manager=manager,
        reason="pre-update",
    )
    assert result.status == "no_changes"
    assert result.applied is False
    assert not paths.backup_dir.exists()
    assert not recovery_marker_path(paths, target).exists()
    # Direct protected write with old/new pair still works under an existing lock.
    lock = FileLock(paths.lock_file_for_target(target), timeout=1.0)
    with lock:
        written = commit_pair(
            target,
            snapshot,
            b'{"new": true}\n',
            state_snapshot,
            None,
            paths=paths,
            manager=manager,
            reason="pre-update",
        )
    assert written.status == "applied"
    assert target.read_bytes() == b'{"new": true}\n'


# --------------------------------------------------------------------------- #
# R5: rollback attribution and post-commit results
# --------------------------------------------------------------------------- #
def _direct_commit(
    env: IsolatedEnv,
    target: Path,
    after: bytes,
    state_after: bytes | None,
    *,
    before_bytes: bytes | None = None,
) -> CommitResult:
    if before_bytes is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(before_bytes)
    before = take_snapshot(target)
    state_path = StateStore(env.paths, target).path
    state_before = take_snapshot(state_path)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    lock = FileLock(env.paths.lock_file_for_target(target), timeout=1.0)
    with lock:
        return commit_pair(
            target,
            before,
            after,
            state_before,
            state_after,
            paths=env.paths,
            manager=manager,
            reason="pre-update",
        )


def test_rollback_skipped_when_external_wrote_expected_new_config_before_replace(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    before = b'{"old": true}\n'
    after = b'{"new": true}\n'
    real_marker = recovery._write_marker

    def write_marker_then_external(paths, target_path, marker):
        marker_path = real_marker(paths, target_path, marker)
        target_path.write_bytes(after)
        return marker_path

    monkeypatch.setattr(recovery, "_write_marker", write_marker_then_external)
    result = _direct_commit(
        env,
        target,
        after,
        b'{"schema": 1}\n',
        before_bytes=before,
    )
    assert result.status == "recovery_required"
    assert result.applied is False
    assert target.read_bytes() == after
    assert recovery_marker_path(env.paths, target).exists()


def test_rollback_skipped_when_external_created_missing_target_before_replace(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "new" / "opencode.jsonc"
    after = b'{"new": true}\n'
    real_marker = recovery._write_marker

    def write_marker_then_external(paths, target_path, marker):
        marker_path = real_marker(paths, target_path, marker)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(after)
        return marker_path

    monkeypatch.setattr(recovery, "_write_marker", write_marker_then_external)
    result = _direct_commit(env, target, after, b'{"schema": 1}\n')
    assert result.status == "recovery_required"
    assert result.applied is False
    assert target.read_bytes() == after
    assert recovery_marker_path(env.paths, target).exists()


def test_external_state_change_before_rollback_prevents_config_rollback(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    state_path = StateStore(env.paths, target).path
    before = b'{"old": true}\n'
    after = b'{"new": true}\n'
    external_state = b'{"schema": 1, "external": true}\n'

    def fail_save(self: StateStore, _state: Any) -> None:
        raise StateError("simulated state failure")

    monkeypatch.setattr(StateStore, "save", fail_save)
    real_write = recovery.atomic_write_bytes
    calls = {"count": 0}

    def write_and_change_state(path: Any, data: bytes, **kwargs: Any) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_bytes(external_state)
        real_write(path, data, **kwargs)

    monkeypatch.setattr(recovery, "atomic_write_bytes", write_and_change_state)
    result = _direct_commit(env, target, after, b'{"schema": 1}\n', before_bytes=before)
    assert result.status == "recovery_required"
    assert result.applied is False
    assert target.read_bytes() == after
    assert state_path.read_bytes() == external_state
    assert recovery_marker_path(env.paths, target).exists()


def test_confirmed_rollback_with_unchanged_pair_still_works(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    before = b'{"old": true}\n'
    after = b'{"new": true}\n'

    def fail_save(self: StateStore, _state: Any) -> None:
        raise StateError("simulated state failure")

    monkeypatch.setattr(StateStore, "save", fail_save)
    result = _direct_commit(env, target, after, b'{"schema": 1}\n', before_bytes=before)
    assert result.status == "failed"
    assert result.applied is False
    assert isinstance(result.error, StateError)
    assert target.read_bytes() == before
    assert not StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()


def test_new_target_without_backup_is_preserved_when_state_write_fails(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "new" / "opencode.jsonc"
    after = b'{"new": true}\n'

    def fail_save(self: StateStore, _state: Any) -> None:
        raise StateError("simulated state failure")

    monkeypatch.setattr(StateStore, "save", fail_save)
    result = _direct_commit(env, target, after, b'{"schema": 1}\n')
    assert result.status == "recovery_required"
    assert result.applied is False
    assert result.backup_name is None
    assert target.read_bytes() == after
    assert recovery_marker_path(env.paths, target).exists()
    assert not env.paths.backup_dir.exists()


def test_update_detects_backup_manifest_target_change_before_writing(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)
    real_create = BackupManager.create

    def create_then_retarget(self: BackupManager, *args: Any, **kwargs: Any) -> Any:
        info, created = real_create(self, *args, **kwargs)
        meta = json.loads(info.meta_path.read_text(encoding="utf-8"))
        meta["target"] = str(env.project / "other" / "opencode.jsonc")
        info.meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return info, created

    monkeypatch.setattr(BackupManager, "create", create_then_retarget)
    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert result.status == "failed"
    assert result.applied is False
    assert isinstance(result.error, BackupError)
    assert target.read_bytes() == original.encode("utf-8")
    assert not StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()


def test_update_keep_one_write_failure_preserves_previous_backup(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    older, _ = manager.create(
        b'{"older": true}\n',
        target_path=str(target),
        reason="manual",
        state_data=None,
        refresh_duplicate_state=False,
    )
    older_bytes = older.path.read_bytes()
    older_meta = older.meta_path.read_bytes()

    def no_space(*_args: Any, **_kwargs: Any) -> None:
        raise TransactionError("No space left on device")

    monkeypatch.setattr(recovery, "atomic_write_bytes", no_space)
    with pytest.raises(TransactionError, match="No space"):
        run_update(
            target,
            "test",
            Settings(backups=BackupSettings(keep=1)),
            UpdateOptions(),
            env.paths,
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert target.read_bytes() == original.encode("utf-8")
    assert older.path.read_bytes() == older_bytes
    assert older.meta_path.read_bytes() == older_meta
    assert manager.verify_state(older) is None
    assert not StateStore(env.paths, target).path.exists()
    assert not recovery_marker_path(env.paths, target).exists()


def test_automatic_backup_same_config_different_state_keeps_manual_copy(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    order_settings = Settings(min_providers=1, max_providers=2, sort="input")
    _prime(env, target, FakeClient({MODEL: _endpoints()}), settings=order_settings)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    config_before = target.read_bytes()
    state_path = StateStore(env.paths, target).path
    state_before = state_path.read_bytes()
    manual, _ = manager.create(
        config_before,
        target_path=str(target),
        reason="manual",
        state_data=state_before,
        refresh_duplicate_state=False,
    )
    manual_meta = manual.meta_path.read_bytes()
    manual_bytes = manual.path.read_bytes()
    # Same configuration, different ownership-state bytes.
    state_path.write_bytes(state_before + b"\n")

    swapped = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000005", completion="0.000005"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.0000001", completion="0.0000001"),
    )
    result = run_update(
        target,
        "test",
        order_settings,
        UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=FakeClient({MODEL: swapped}),
    )
    assert result.applied is True
    assert manual.meta_path.read_bytes() == manual_meta
    assert manual.path.read_bytes() == manual_bytes
    assert manager.verify_state(manual) == state_before
    backups = _backups(env, target)
    assert len(backups) == 3  # initial priming backup, manual copy, new pre-update copy
    pre_update = next(
        info
        for info in backups
        if info.name != manual.name
        and info.reason == "pre-update"
        and manager.verify_state(info) == state_before + b"\n"
    )
    assert manager.verify(pre_update) == config_before
    assert manager.verify_state(pre_update) == state_before + b"\n"


def test_legacy_restore_resets_ownership_and_next_update_keeps_variants(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _prime(env, target, FakeClient({MODEL: _endpoints()}))
    restored_variants = _variants(target)
    assert restored_variants
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    backup_config = target.read_bytes()
    backup, _ = manager.create(
        backup_config,
        target_path=str(target),
        reason="manual",
        state_data=None,
        refresh_duplicate_state=False,
    )
    meta = json.loads(backup.meta_path.read_text(encoding="utf-8"))
    meta.pop("state_present", None)
    meta.pop("state_b64", None)
    meta.pop("state_sha256", None)
    backup.meta_path.write_text(json.dumps(meta), encoding="utf-8")

    current_config = _config(extra='  "note": "changed",')
    _write(target, current_config)
    current_state = StateStore(env.paths, target).path.read_bytes()
    settings_version = FileVersion.from_bytes(env.paths.settings_file, b"", exists=False)
    prepared = prepare_restore(
        target,
        backup.name,
        Settings(),
        env.paths,
        settings_version=settings_version,
    )
    assert prepared.state_action == "reset"
    assert "legacy_state_reset" in {issue.code for issue in prepared.issues}
    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    assert result.status == "applied"
    assert target.read_bytes() == backup_config
    assert not StateStore(env.paths, target).path.exists()
    assert result.backup_name is not None
    safety = manager.resolve(result.backup_name)
    assert manager.verify(safety) == current_config.encode("utf-8")
    assert manager.verify_state(safety) == current_state

    # The next update must not claim or rewrite restored variants without ownership proof.
    next_result = run_update(
        target,
        "test",
        Settings(),
        UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert next_result.exit_code in (0, 1)
    assert _variants(target) == restored_variants
    loaded, problems = StateStore(env.paths, target).load()
    assert problems == []
    if loaded.models:
        assert not loaded.models[MODEL].variants
    assert target.read_bytes() == backup_config


def test_apply_update_callback_cancel_after_commit_stays_applied(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)

    def progress(event: sync.Progress) -> None:
        if event.phase == "commit" and event.completed == 1:
            raise OperationCancelled("callback cancelled after commit")

    result = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=client,
        progress=progress,
    )
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert any(issue.severity == "warning" for issue in result.issues)
    assert _variants(target)
    assert not recovery_marker_path(env.paths, target).exists()


def test_apply_update_notification_error_after_commit_gives_warning(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)

    def progress(event: sync.Progress) -> None:
        if event.phase == "commit" and event.completed == 1:
            raise RuntimeError("notification channel unavailable")

    result = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=client,
        progress=progress,
    )
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    warnings = [issue for issue in result.issues if issue.severity == "warning"]
    assert warnings and "notification" in warnings[0].message.lower()


def test_apply_update_no_changes_with_model_failure_keeps_exit_code_one(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: ApiError("OpenRouter returned HTTP 503", status=503)})
    prepared = prepare_update(_request(env, target), client=client)
    assert prepared.preview.can_apply is False
    assert prepared.preview.counts.failures == 1
    result = apply_update(prepared, confirmed_id=prepared.preview.plan_id, client=client)
    assert result.applied is False
    assert result.exit_code == 1
