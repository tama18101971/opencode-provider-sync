"""S06: read-only update plan preparation, fingerprints and V2 decisions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import (
    FakeClient,
    FakeOpener,
    FakeResponse,
    IsolatedEnv,
    make_endpoint,
    make_endpoints,
)
from opencode_provider_sync.api import FetchResult, OpenRouterClient
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import (
    NetworkError,
    OperationCancelled,
    PlanChanged,
    SettingsError,
    ToolError,
)
from opencode_provider_sync.logging_utils import setup_logging
from opencode_provider_sync.settings import (
    CostSettings,
    Filters,
    Settings,
    parse_settings_bytes,
)
from opencode_provider_sync.state import StateStore, VariantRecord
from opencode_provider_sync.sync import (
    FileVersion,
    Preview,
    UpdateOptions,
    UpdateRequest,
    apply_update,
    prepare_update,
    run_update,
)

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


def _endpoints(model: str = MODEL, *, discount: bool = False) -> list[Any]:
    if discount:
        return make_endpoints(
            model,
            make_endpoint("alpha/fp8", "Alpha", prompt="0.000002", completion="0.000002"),
            make_endpoint(
                "bravo/fp8", "Bravo", prompt="0.000003", completion="0.000003", discount=0.5
            ),
        )
    return make_endpoints(
        model,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001"),
    )


def _endpoints_cached(model: str = MODEL, *, alpha_read: str | None = "0.0000001") -> list[Any]:
    alpha = make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002")
    if alpha_read is not None:
        alpha["pricing"]["input_cache_read"] = alpha_read
    bravo = make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001")
    bravo["pricing"]["input_cache_read"] = "0.0000005"
    return make_endpoints(model, alpha, bravo)


def _request(
    env: IsolatedEnv,
    target: Path,
    *,
    client_settings: Settings | None = None,
    options: UpdateOptions | None = None,
    settings_path: Path | None = None,
    explicit_settings: bool = False,
    settings_version: FileVersion | None = None,
) -> UpdateRequest:
    return UpdateRequest(
        target=target,
        target_source="test",
        paths=env.paths,
        settings=client_settings or Settings(),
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
    return result


def _read_variants(target: Path, model: str = MODEL) -> list[dict[str, Any]]:
    doc = ConfigDocument.load(target)
    models = doc.openrouter_models_v2()
    if model not in models:
        return []
    variants = models[model].get("variants", [])
    return list(variants) if isinstance(variants, list) else []


# --------------------------------------------------------------------------- #
# Read-only preparation and plan identity
# --------------------------------------------------------------------------- #
def test_prepare_update_writes_nothing_and_never_prompts_or_prints(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    cache = ApiCache(env.paths.cache_dir, ttl_seconds=3600)
    payload = {
        "data": {
            "id": MODEL,
            "endpoints": [
                make_endpoint("alpha/fp8", "Alpha"),
                make_endpoint("bravo/fp8", "Bravo"),
            ],
        }
    }
    client = OpenRouterClient(
        Settings(),
        cache,
        dry_run=False,
        opener=FakeOpener([FakeResponse(payload)]),
    )

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("prepare_update must not print or prompt")

    monkeypatch.setattr("builtins.print", forbidden)
    monkeypatch.setattr("builtins.input", forbidden)
    prepared = prepare_update(
        _request(env, target, client_settings=Settings(), options=UpdateOptions()),
        client=client,
    )
    assert isinstance(prepared.preview, Preview)
    assert prepared.preview.config_changed is True
    assert prepared.preview.can_apply is True
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.cache_dir.exists()
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()
    assert not env.paths.log_dir.exists()
    assert not env.paths.last_target_file.exists()
    assert not env.paths.lock_file_for_target(target).parent.exists()
    assert "Provider: Alpha" in prepared.preview.redacted_diff
    assert "new_text" not in repr(prepared)
    assert "Alpha" not in repr(prepared)


def test_plan_id_is_reproducible_ignores_fetched_at_and_isolates_collections(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())

    class TimedClient(FakeClient):
        def __init__(self, endpoints: dict[str, Any], fetched_at: float) -> None:
            super().__init__(endpoints)
            self.fetched_at = fetched_at

        def get_endpoints(self, model_id: str, *, allow_stale: bool = False):
            self.endpoint_calls.append(model_id)
            value = self.endpoints[model_id]
            return FetchResult(value, "network", fetched_at=self.fetched_at)

    settings = Settings(
        filters=Filters(require_parameters=["tools"]),
        min_providers=2,
    )
    options = UpdateOptions(cli_models=[MODEL])
    first = prepare_update(
        _request(env, target, client_settings=settings, options=options),
        client=TimedClient({MODEL: _endpoints()}, 1.0),
    )
    second = prepare_update(
        _request(env, target, client_settings=settings, options=options),
        client=TimedClient({MODEL: _endpoints()}, 9999.0),
    )
    assert first.preview.plan_id == second.preview.plan_id
    assert first.preview.redacted_diff == second.preview.redacted_diff
    assert first.preview.counts == second.preview.counts

    plan_id = first.preview.plan_id
    models_before = first.preview.models
    decisions_before = models_before[0].decisions
    settings.filters.require_parameters.append("reasoning")
    options.cli_models.append("other/model")
    assert first.preview.plan_id == plan_id
    assert first.preview.models == models_before
    assert first.preview.models[0].decisions == decisions_before


def test_plan_parity_with_cli_dry_run(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    fake = FakeClient({MODEL: _endpoints()})
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)
    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--dry-run",
                "--diff",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    prepared = prepare_update(_request(env, target), client=FakeClient({MODEL: _endpoints()}))
    assert "Dry run: no files were modified." in out
    assert "Model deepseek/test-model: +3 variant(s)" in out
    assert prepared.preview.counts.variants_added == 3
    assert prepared.preview.config_changed is True
    assert prepared.preview.state_changed is True
    assert prepared.preview.can_apply is True
    assert not env.paths.lock_file_for_target(target).parent.exists()
    assert not env.paths.state_dir.exists()
    assert not env.paths.cache_dir.exists()


def test_state_only_preview_is_marked_and_applicable(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    _prime(env, target, client)
    store = StateStore(env.paths, target)
    state, _warnings = store.load()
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

    prepared = prepare_update(_request(env, target), client=client)
    assert prepared.preview.config_changed is False
    assert prepared.preview.state_changed is True
    assert prepared.preview.state_only is True
    assert prepared.preview.can_apply is True
    assert prepared.preview.redacted_diff == ""
    assert target.read_bytes() == config_before


def test_no_configured_models_is_noop_without_writes(env: IsolatedEnv) -> None:
    target = env.project / "missing" / "opencode.jsonc"
    prepared = prepare_update(_request(env, target), client=FakeClient({}))
    assert prepared.preview.models == ()
    assert prepared.preview.config_changed is False
    assert prepared.preview.state_changed is False
    assert prepared.preview.can_apply is False
    assert not target.exists()
    assert not env.paths.state_dir.exists()


# --------------------------------------------------------------------------- #
# Outcomes: 404, partial failure, reorder, alias mismatch
# --------------------------------------------------------------------------- #
def test_not_found_plan_and_decisions(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = _config().replace(
        f'"{MODEL}": {{}},',
        f'"{MODEL}": {{"variants": [{{"id": "user", "body": {{"mine": true}}}}]}},',
    )
    _write(target, text)
    _prime(env, target, FakeClient({MODEL: _endpoints()}))
    prepared = prepare_update(_request(env, target), client=FakeClient({}))
    delta = prepared.preview.models[0]
    assert delta.status == "not_found"
    assert delta.removed == 3
    assert prepared.preview.config_changed is True
    decisions = {item.variant_id: item for item in delta.decisions}
    assert decisions[None].action == "keep"
    assert decisions[None].reason_code == "user_owned"
    assert decisions["Provider: Alpha"].action == "remove"
    assert decisions["Provider: Alpha"].reason_code == "model_not_found"
    assert any(issue.code == "model_not_found" for issue in delta.issues)


def test_partial_failure_keeps_failed_model_and_updates_successful_one(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config([MODEL, MODEL2]))
    client = FakeClient({MODEL: _endpoints(MODEL), MODEL2: NetworkError("offline")})
    prepared = prepare_update(_request(env, target), client=client)
    deltas = {delta.key: delta for delta in prepared.preview.models}
    assert deltas[MODEL].status == "ok"
    assert deltas[MODEL2].status == "failed"
    assert prepared.preview.config_changed is True
    assert prepared.preview.counts.failures == 1
    failed_decisions = deltas[MODEL2].decisions
    assert failed_decisions == ()
    assert any(
        issue.code == "network_error" and issue.model_key == MODEL2
        for issue in deltas[MODEL2].issues
    )


def test_reorder_only_plan_sets_reordered(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _prime(env, target, FakeClient({MODEL: _endpoints()}))
    swapped = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000005", completion="0.000005"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.0000001", completion="0.0000001"),
    )
    prepared = prepare_update(_request(env, target), client=FakeClient({MODEL: swapped}))
    delta = prepared.preview.models[0]
    assert prepared.preview.config_changed is True
    assert delta.added == delta.updated == delta.removed == 0
    assert delta.reordered is True
    assert prepared.preview.counts.reordered == 1
    assert [variant["id"] for variant in _read_variants(target)][:2] == [
        "Provider: Alpha",
        "Provider: Bravo",
    ]


def test_alias_model_id_mismatch_treats_variants_as_user_owned(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        '{\n  "providers": {"openrouter": {"models": {\n'
        '    "my-alias": {"modelID": "deepseek/old-model"}\n'
        "  }}}\n}\n",
    )
    _prime(env, target, FakeClient({"deepseek/old-model": _endpoints("deepseek/old-model")}))
    doc = ConfigDocument.load(target)
    doc.data["providers"]["openrouter"]["models"]["my-alias"]["modelID"] = "deepseek/new-model"
    _write(target, json.dumps(doc.data, indent=2) + "\n")
    prepared = prepare_update(
        _request(env, target),
        client=FakeClient({"deepseek/new-model": _endpoints("deepseek/new-model")}),
    )
    delta = prepared.preview.models[0]
    assert prepared.preview.config_changed is False
    assert any(issue.code == "conflict" for issue in delta.issues)
    assert any(
        decision.action == "keep" and decision.reason_code == "user_owned"
        for decision in delta.decisions
    )
    assert any(
        decision.action == "skip" and decision.reason_code == "skip_user_owned_conflict"
        for decision in delta.decisions
    )
    assert not any(decision.action == "remove" for decision in delta.decisions)


# --------------------------------------------------------------------------- #
# Invalid TOML, changed inputs, T5
# --------------------------------------------------------------------------- #
def test_prepare_rejects_invalid_toml_and_blocks_plan(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_path = env.root / "settings.toml"
    settings_path.write_text("min_providers = 1\n", encoding="utf-8")
    raw = settings_path.read_bytes()
    settings = parse_settings_bytes(raw, base_dir=settings_path.parent, source=settings_path)
    version = FileVersion.from_bytes(settings_path, raw, exists=True)
    good = prepare_update(
        _request(
            env,
            target,
            client_settings=settings,
            settings_path=settings_path,
            explicit_settings=True,
            settings_version=version,
        ),
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert good.preview.can_apply is True

    settings_path.write_text("min_providers = 1\nunknown_key = true\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        prepare_update(
            _request(
                env,
                target,
                client_settings=settings,
                settings_path=settings_path,
                explicit_settings=True,
                settings_version=version,
            ),
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert not env.paths.state_dir.exists()


def test_prepare_detects_changed_source_lists_during_fetch(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())

    def mutate(_allow_stale: bool):
        target.write_text(_config(extra='  "external": true,'), encoding="utf-8", newline="")
        return _endpoints()

    client = FakeClient({MODEL: mutate})
    with pytest.raises(PlanChanged):
        prepare_update(_request(env, target), client=client)
    assert not env.paths.state_dir.exists()


# --------------------------------------------------------------------------- #
# Prices, cache shares and V2 price-loss protection (P03, K07)
# --------------------------------------------------------------------------- #
def test_new_prices_and_discounts_recalculate_selection(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings = Settings(min_providers=1, max_providers=1, sort="input")
    first = prepare_update(
        _request(env, target, client_settings=settings),
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert "Provider: Alpha" in first.preview.models[0].accepted_ids
    assert "Provider: Bravo" not in first.preview.models[0].accepted_ids
    discounted = prepare_update(
        _request(env, target, client_settings=settings),
        client=FakeClient({MODEL: _endpoints(discount=True)}),
    )
    assert "Provider: Bravo" in discounted.preview.models[0].accepted_ids
    assert "Provider: Alpha" not in discounted.preview.models[0].accepted_ids
    assert first.preview.plan_id != discounted.preview.plan_id

    # Crossing a filter threshold after a price change also recalculates.
    filtered_settings = Settings(
        min_providers=1,
        max_providers=1,
        sort="input",
        filters=Filters(max_input_price_per_million=Decimal("1.8")),
    )
    filtered = prepare_update(
        _request(env, target, client_settings=filtered_settings),
        client=FakeClient({MODEL: _endpoints(discount=True)}),
    )
    assert "Provider: Bravo" in filtered.preview.models[0].accepted_ids
    assert "Provider: Alpha" not in filtered.preview.models[0].accepted_ids
    assert filtered.preview.models[0].selected_tags == ("bravo/fp8",)


def test_cache_share_price_changes_plan_id(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings = Settings(
        min_providers=1,
        max_providers=1,
        cost=CostSettings(cache_read_percent=Decimal("50")),
    )
    first = prepare_update(
        _request(env, target, client_settings=settings),
        client=FakeClient({MODEL: _endpoints_cached(alpha_read="0.0000001")}),
    )
    changed_rate = prepare_update(
        _request(env, target, client_settings=settings),
        client=FakeClient({MODEL: _endpoints_cached(alpha_read="0.00000001")}),
    )
    assert first.preview.plan_id != changed_rate.preview.plan_id
    assert "Provider: Alpha" in first.preview.models[0].accepted_ids
    assert "Provider: Alpha" in changed_rate.preview.models[0].accepted_ids


def test_v2_protects_existing_variant_when_required_cache_price_disappears(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings = Settings(
        min_providers=1,
        max_providers=1,
        cost=CostSettings(cache_read_percent=Decimal("50")),
    )
    first = prepare_update(
        _request(env, target, client_settings=settings),
        client=FakeClient({MODEL: _endpoints_cached(alpha_read="0.0000001")}),
    )
    assert "Provider: Alpha" in first.preview.models[0].accepted_ids
    # Apply the reliable plan so ownership state exists.
    _prime(
        env,
        target,
        FakeClient({MODEL: _endpoints_cached(alpha_read="0.0000001")}),
        settings=settings,
    )
    config_before = target.read_bytes()
    state_before = StateStore(env.paths, target).path.read_bytes()

    missing_price = prepare_update(
        _request(env, target, client_settings=settings),
        client=FakeClient({MODEL: _endpoints_cached(alpha_read=None)}),
    )
    delta = missing_price.preview.models[0]
    assert delta.status == "failed"
    assert missing_price.preview.config_changed is False
    assert missing_price.preview.state_changed is False
    assert missing_price.preview.can_apply is False
    assert any(issue.code == "incomplete_response" for issue in delta.issues)
    assert any(
        decision.action == "skip" and decision.reason_code == "incomplete_response"
        for decision in delta.decisions
    )
    assert target.read_bytes() == config_before
    assert StateStore(env.paths, target).path.read_bytes() == state_before
    assert missing_price.preview.plan_id != first.preview.plan_id


# --------------------------------------------------------------------------- #
# E8 decisions, issues and progress/cancel
# --------------------------------------------------------------------------- #
def test_decisions_explain_removal_user_keep_filter_and_incomplete(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    text = _config().replace(
        f'"{MODEL}": {{}},',
        f'"{MODEL}": {{"variants": [{{"id": "high", "body": {{"mine": true}}}}]}},',
    )
    _write(target, text)
    _prime(env, target, FakeClient({MODEL: _endpoints()}))

    # Confirmed disappearance removes only owned variants; user variant stays.
    bravo_charlie = make_endpoints(
        MODEL,
        make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001"),
        make_endpoint("charlie/fp8", "Charlie", prompt="0.000003", completion="0.000003"),
    )
    removed = prepare_update(_request(env, target), client=FakeClient({MODEL: bravo_charlie}))
    decisions = {item.variant_id: item for item in removed.preview.models[0].decisions}
    assert decisions["Provider: Alpha"].action == "remove"
    assert decisions["Provider: Alpha"].reason_code == "endpoint_absent"
    assert decisions[None].action == "keep"
    assert decisions[None].reason_code == "user_owned"
    assert decisions["Provider: Bravo"].action == "keep"
    assert decisions["Provider: Charlie"].action == "add"

    # Filter exclusion reports its own reason.
    filtered = prepare_update(
        _request(
            env,
            target,
            options=UpdateOptions(exclude_providers=["alpha"]),
        ),
        client=FakeClient({MODEL: _endpoints()}),
    )
    filtered_decisions = {item.variant_id: item for item in filtered.preview.models[0].decisions}
    assert filtered_decisions["Provider: Alpha"].action == "remove"
    assert filtered_decisions["Provider: Alpha"].reason_code == "excluded_by_filter"

    # Incomplete metadata keeps existing variants with a skip decision.
    settings = replace(Settings(), min_providers=1, filters=Filters(require_tools=True))
    damaged_payload = {
        "data": {
            "id": MODEL,
            "endpoints": [
                make_endpoint("bravo/fp8", "Bravo", prompt="0.0000001", completion="0.0000001"),
                make_endpoint("charlie/fp8", "Charlie", prompt="0.0000001", completion="0.0000001"),
            ],
        }
    }
    for endpoint in damaged_payload["data"]["endpoints"]:
        endpoint.pop("supported_parameters")
    client = OpenRouterClient(
        settings,
        ApiCache(env.paths.cache_dir, ttl_seconds=3600),
        dry_run=False,
        opener=FakeOpener([FakeResponse(damaged_payload)]),
    )
    incomplete = prepare_update(
        _request(env, target, client_settings=settings),
        client=client,
    )
    incomplete_decisions = {
        item.variant_id: item for item in incomplete.preview.models[0].decisions
    }
    assert incomplete.preview.models[0].status == "failed"
    assert incomplete_decisions["Provider: Alpha"].action == "skip"
    assert incomplete_decisions["Provider: Alpha"].reason_code == "incomplete_response"
    assert incomplete_decisions[None].action == "keep"
    assert incomplete_decisions[None].reason_code == "user_owned"
    assert any(
        issue.code == "incomplete_response" and issue.model_key == MODEL
        for issue in incomplete.preview.issues
    )
    assert any(
        issue.code == "metadata_incomplete" and issue.field == "supported_parameters"
        for issue in incomplete.preview.issues
    )


def test_preview_issues_include_logger_only_warnings(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    text = (
        "{\n"
        '  "provider": {"openrouter": {"models": {\n'
        '    "legacy/model": {"variants": {"Old": {"provider": {"only": ["old"]}}}}\n'
        "  }}},\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{}}\n'
        "  }}}\n"
        "}\n"
    )
    _write(target, text)
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{broken state", encoding="utf-8")
    prepared = prepare_update(_request(env, target), client=FakeClient({MODEL: _endpoints()}))
    codes = {issue.code for issue in prepared.preview.issues}
    assert "legacy_model" in codes
    assert "state_warning" in codes


def test_prepare_rejects_contradictory_settings_object_for_toml_snapshot(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    settings_path = env.root / "settings.toml"
    settings_path.write_text("min_providers = 2\n", encoding="utf-8")
    raw = settings_path.read_bytes()
    version = FileVersion.from_bytes(settings_path, raw, exists=True)
    conflicting = Settings(min_providers=3)
    with pytest.raises(SettingsError):
        prepare_update(
            _request(
                env,
                target,
                client_settings=conflicting,
                settings_path=settings_path,
                explicit_settings=True,
                settings_version=version,
            ),
            client=FakeClient({MODEL: _endpoints()}),
        )
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_preview_does_not_write_connected_logger_and_collects_log_issues(
    env: IsolatedEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    log_file = env.root / "logs" / "connected.log"
    logger = setup_logging(Settings(), verbose=True, log_file=log_file, paths=env.paths)
    try:
        cache = ApiCache(env.paths.cache_dir, ttl_seconds=3600, logger=logger)
        env.paths.cache_dir.mkdir(parents=True, exist_ok=True)
        key = f"endpoints:{MODEL}"
        invalid_cache = env.paths.cache_dir / f"{hashlib.sha256(key.encode()).hexdigest()}.json"
        invalid_cache.write_text("!bad", encoding="utf-8")
        invalid_before = invalid_cache.read_bytes()
        log_before = log_file.read_bytes()
        log_mtime = log_file.stat().st_mtime_ns
        # The real client sees the malformed cache entry and logs a warning.
        wrapped = {
            "data": {
                "id": MODEL,
                "endpoints": [
                    make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"),
                    make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001"),
                ],
            }
        }
        client = OpenRouterClient(
            Settings(),
            cache,
            dry_run=False,
            logger=logger,
            opener=FakeOpener([FakeResponse(wrapped)]),
        )
        prepared = prepare_update(
            _request(env, target, client_settings=Settings()),
            client=client,
        )
        assert prepared.preview.config_changed is True
        assert log_file.read_bytes() == log_before
        assert log_file.stat().st_mtime_ns == log_mtime
        captured = capsys.readouterr()
        assert captured.err == ""
        assert invalid_cache.read_bytes() == invalid_before
        assert sorted(p.name for p in env.paths.cache_dir.iterdir()) == [invalid_cache.name]
        assert any(
            issue.severity == "warning" and "cache" in issue.message.lower()
            for issue in prepared.preview.issues
        )
    finally:
        logger.handlers.clear()


def test_preview_captures_retry_logs_without_touching_connected_logger(
    env: IsolatedEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    log_file = env.root / "logs" / "retry.log"
    settings = replace(Settings(), network=replace(Settings().network, retries=1))
    logger = setup_logging(settings, verbose=True, log_file=log_file, paths=env.paths)
    try:
        payload = {
            "data": {
                "id": MODEL,
                "endpoints": [
                    make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"),
                    make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001"),
                ],
            }
        }
        opener = FakeOpener(
            [
                NetworkError("temporary failure"),
                FakeResponse(payload),
            ]
        )
        client = OpenRouterClient(
            settings,
            None,
            dry_run=False,
            sleep=lambda _seconds: None,
            logger=logger,
            opener=opener,
        )
        log_before = log_file.read_bytes()
        log_mtime = log_file.stat().st_mtime_ns
        prepared = prepare_update(
            _request(env, target, client_settings=settings),
            client=client,
        )
        assert prepared.preview.config_changed is True
        assert log_file.read_bytes() == log_before
        assert log_file.stat().st_mtime_ns == log_mtime
        assert capsys.readouterr().err == ""
        assert any("retrying" in issue.message.lower() for issue in prepared.preview.issues)
    finally:
        logger.handlers.clear()


@pytest.mark.parametrize(
    ("options", "client_kwargs"),
    [
        (UpdateOptions(offline=True, cli_models=[MODEL]), {"offline": False}),
        (UpdateOptions(refresh=True, cli_models=[MODEL]), {"refresh": False}),
        (UpdateOptions(no_cache=True, cli_models=[MODEL]), {"no_cache": False}),
    ],
)
def test_prepare_rejects_injected_client_policy_mismatch_before_network(
    env: IsolatedEnv,
    options: UpdateOptions,
    client_kwargs: dict[str, bool],
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    opener = FakeOpener(
        [
            FakeResponse(
                {
                    "data": {
                        "id": MODEL,
                        "endpoints": [
                            make_endpoint(
                                "alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"
                            ),
                            make_endpoint(
                                "bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001"
                            ),
                        ],
                    }
                }
            )
        ]
    )
    client = OpenRouterClient(Settings(), None, dry_run=False, opener=opener, **client_kwargs)
    with pytest.raises(ToolError):
        prepare_update(
            _request(env, target, client_settings=Settings(), options=options),
            client=client,
        )
    assert opener.requests == []
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()


def test_progress_phases_and_cancellation(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    phases: list[str] = []
    prepared = prepare_update(
        _request(env, target),
        client=FakeClient({MODEL: _endpoints()}),
        progress=lambda item: phases.append(item.phase),
    )
    assert prepared.preview.can_apply is True
    assert "read" in phases and "endpoints" in phases and "plan" in phases
    assert phases[-1] == "done"

    flag = {"cancel": False}

    def cancel_during_fetch(_allow_stale: bool):
        flag["cancel"] = True
        return _endpoints()

    client = FakeClient({MODEL: cancel_during_fetch})
    with pytest.raises(OperationCancelled):
        prepare_update(
            _request(env, target),
            client=client,
            cancelled=lambda: flag["cancel"],
        )
    assert not env.paths.state_dir.exists()


def _manual_variant(marker: str) -> dict[str, Any]:
    return {
        "id": f"Provider: {marker}",
        "body": {"provider": {"only": ["org/F2_MANUAL_TAG"], "allow_fallbacks": False}},
    }


def _config_with_manual(manual: dict[str, Any]) -> str:
    return _config().replace(
        f'"{MODEL}": {{}},',
        f'"{MODEL}": {{"variants": [{json.dumps(manual)}]}},',
    )


def test_d4_manual_variant_id_hidden_from_public_preview_and_preserved(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    marker = "F2MANUALPREVIEWMARKER"
    manual = _manual_variant(marker)
    _write(target, _config_with_manual(manual))
    prepared = prepare_update(_request(env, target), client=FakeClient({MODEL: _endpoints()}))
    delta = prepared.preview.models[0]
    keep_decisions = [
        decision
        for decision in delta.decisions
        if decision.action == "keep" and decision.reason_code == "user_owned"
    ]
    assert len(keep_decisions) == 1
    assert keep_decisions[0].variant_id is None
    managed_ids = {decision.variant_id for decision in delta.decisions if decision.action == "add"}
    assert {"Provider: Alpha", "Provider: Bravo"} <= managed_ids
    assert prepared._plans[0].existing_items[0].id == f"Provider: {marker}"
    public = (
        prepared.preview.redacted_diff
        + repr(prepared.preview)
        + repr(prepared.preview.models)
        + repr(prepared.preview.issues)
        + repr(prepared.preview.counts)
        + repr(prepared)
    )
    assert marker not in public

    result = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert result.status == "applied"
    variants = _read_variants(target)
    assert manual in variants
    assert [variant for variant in variants if variant == manual] == [manual]


@pytest.mark.parametrize("outcome", ["failed", "not_found"])
def test_d4_manual_variant_id_hidden_for_failed_and_not_found_decisions(
    env: IsolatedEnv, outcome: str
) -> None:
    target = env.project / "opencode.jsonc"
    marker = f"F2MARKER{outcome.upper()}"
    _write(target, _config_with_manual(_manual_variant(marker)))
    client = FakeClient({MODEL: NetworkError("offline")}) if outcome == "failed" else FakeClient({})
    prepared = prepare_update(_request(env, target), client=client)
    delta = prepared.preview.models[0]
    assert delta.status == outcome
    keep_decisions = [
        decision
        for decision in delta.decisions
        if decision.action == "keep" and decision.reason_code == "user_owned"
    ]
    assert len(keep_decisions) == 1
    assert keep_decisions[0].variant_id is None
    public = (
        repr(prepared.preview)
        + repr(prepared.preview.models)
        + repr(prepared.preview.issues)
        + repr(prepared)
    )
    assert marker not in public


def test_d4_modified_manual_marker_hidden_from_conflict_issues(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    marker = "F2CONFLICTPREVIEWMARKER"
    manual = {
        "id": f"Provider: {marker}",
        "body": {"provider": {"only": ["org/F2_CONFLICT_TAG"], "allow_fallbacks": False}},
    }
    modified = {
        "id": manual["id"],
        "body": {
            "provider": {"only": ["org/F2_CONFLICT_TAG"], "allow_fallbacks": False},
            "user": "edited",
        },
    }
    _write(
        target,
        _config().replace(
            f'"{MODEL}": {{}},',
            f'"{MODEL}": {{"variants": [{json.dumps(modified)}]}},',
        ),
    )
    store = StateStore(env.paths, target)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "schema": 1,
        "target": str(target),
        "models": {
            MODEL: {
                "api_model_id": MODEL,
                "variants": {
                    manual["id"]: {
                        "tag": "org/F2_CONFLICT_TAG",
                        "provider_name": marker,
                        "spec": manual,
                    }
                },
            }
        },
    }
    store.path.write_bytes((json.dumps(state) + "\n").encode("utf-8"))
    prepared = prepare_update(_request(env, target), client=FakeClient({MODEL: _endpoints()}))
    delta = prepared.preview.models[0]
    assert any(issue.code == "conflict" for issue in delta.issues)
    keep_decisions = [
        decision
        for decision in delta.decisions
        if decision.action == "keep" and decision.reason_code == "user_owned"
    ]
    assert len(keep_decisions) == 1
    assert keep_decisions[0].variant_id is None
    public = (
        repr(prepared.preview)
        + repr(prepared.preview.models)
        + repr(prepared.preview.issues)
        + repr(prepared)
    )
    assert marker not in public
