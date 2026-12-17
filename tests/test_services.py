"""Services read layer, client configuration and metadata refresh tests (S05)."""

from __future__ import annotations

import hashlib
import json
import time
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
    make_model_entry,
    make_model_info,
    make_models_payload,
)
from opencode_provider_sync import services
from opencode_provider_sync.api import (
    FetchResult,
    OpenRouterClient,
    normalize_endpoints_payload,
)
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import NetworkError, ToolError
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.scheduler import ScheduleResult
from opencode_provider_sync.settings import (
    CacheSettings,
    NetworkSettings,
    Settings,
    parse_settings,
)
from opencode_provider_sync.state import (
    ModelRecord,
    StateStore,
    TargetState,
    VariantRecord,
)

MODEL = "deepseek/test-model"
MODEL2 = "qwen/test-model-2"
REF_MODEL = "meta/reference-model"


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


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


def _endpoint_payload(
    model: str = MODEL,
    *,
    provider: str = "Venice",
    tag: str = "venice/fp8",
    prompt: str = "0.000002",
    completion: str = "0.000004",
    discount: float | None = None,
    cache_read: str | None = None,
    cache_write: str | None = None,
) -> dict[str, Any]:
    endpoint = make_endpoint(
        tag, provider, prompt=prompt, completion=completion, discount=discount or 0
    )
    if discount is not None:
        endpoint["pricing"]["discount"] = discount
    if cache_read is not None:
        endpoint["pricing"]["input_cache_read"] = cache_read
    if cache_write is not None:
        endpoint["pricing"]["input_cache_write"] = cache_write
    return {"data": {"id": model, "endpoints": [endpoint]}}


def _cache_entry_path(cache_dir: Path, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return cache_dir / f"{digest}.json"


def _cache_settings(*, ttl_hours: float = 1.0) -> Settings:
    return Settings(cache=CacheSettings(ttl_seconds=int(ttl_hours * 3600)))


# --------------------------------------------------------------------------- #
# DTOs and service functions
# --------------------------------------------------------------------------- #
def test_services_module_does_not_import_cli_sync_or_gui() -> None:
    source = Path(services.__file__).read_text(encoding="utf-8")
    for forbidden in (
        "from .cli",
        "import cli",
        "from .sync",
        "import sync",
        "from .gui",
        "import gui",
    ):
        assert forbidden not in source


def test_configured_models_preserves_order_and_deduplicates(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "model": "openrouter/' + MODEL + '",\n'
        f'  "small_model": "openrouter/{REF_MODEL}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "alias-key": {{"modelID": "{MODEL}"}},\n'
        f'    "{MODEL2}": {{}}\n'
        "  }}},\n"
        '  "provider": {"openrouter": {"models": {\n'
        '    "legacy/model": {"variants": {"Old": {}}},\n'
        '    "alias-key": {"variants": {"Ignored": {}}}\n'
        "  }}}\n"
        "}\n",
    )
    doc = ConfigDocument.load(target, strict=True)
    refs = services.configured_models(doc)
    assert [(ref.key, ref.api_id, ref.origin) for ref in refs] == [
        ("alias-key", MODEL, "v2"),
        (MODEL2, MODEL2, "v2"),
        ("legacy/model", "legacy/model", "legacy"),
        (REF_MODEL, REF_MODEL, "reference"),
    ]


def test_configured_models_does_not_replace_alias_key_with_reference(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "model": "openrouter/org/claimed",\n'
        '  "providers": {"openrouter": {"models": {\n'
        '    "org/claimed": {"modelID": "org/real"}\n'
        "  }}}\n"
        "}\n",
    )
    doc = ConfigDocument.load(target, strict=True)
    refs = services.configured_models(doc)
    assert [(ref.key, ref.api_id, ref.origin) for ref in refs] == [
        ("org/claimed", "org/real", "v2")
    ]


def test_inspect_target_reads_overview_without_writing(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        json.dumps(
            {
                "model": f"openrouter/{REF_MODEL}",
                "providers": {
                    "openrouter": {
                        "models": {
                            "alias-key": {
                                "modelID": MODEL,
                                "variants": [
                                    {"id": "high", "settings": {"reasoning": {"effort": "high"}}},
                                    {
                                        "id": "Provider: Venice",
                                        "body": {"provider": {"only": ["venice/fp8"]}},
                                    },
                                ],
                            },
                            MODEL2: {"variants": [{"id": "Provider: Together"}]},
                        }
                    }
                },
                "provider": {
                    "openrouter": {
                        "models": {
                            "legacy/model": {"variants": {"Old": {"provider": {"only": ["x"]}}}}
                        }
                    }
                },
            },
            indent=2,
        ),
    )
    store = StateStore(env.paths, target)
    store.save(
        TargetState(
            target=str(target),
            models={
                MODEL: ModelRecord(
                    api_model_id=MODEL,
                    variants={
                        "Provider: Venice": VariantRecord(
                            tag="venice/fp8",
                            provider_name="Venice",
                            spec={
                                "id": "Provider: Venice",
                                "body": {
                                    "provider": {
                                        "only": ["venice/fp8"],
                                        "allow_fallbacks": False,
                                    }
                                },
                            },
                        )
                    },
                )
            },
        )
    )
    cache = ApiCache(env.paths.cache_dir, ttl_seconds=3600)
    cache.set("models", {"models": [], "incomplete_fields": []})
    before = {
        path.relative_to(env.app_home).as_posix(): (path.read_bytes() if path.is_file() else None)
        for path in sorted(env.app_home.rglob("*"))
    }

    info = services.inspect_target(target, Settings(), env.paths)
    assert info.path == target.absolute()
    assert info.exists is True
    assert info.valid is True
    assert info.encoding == "utf-8"
    assert [(ref.key, ref.api_id, ref.origin) for ref in info.model_refs] == [
        ("alias-key", MODEL, "v2"),
        (MODEL2, MODEL2, "v2"),
        ("legacy/model", "legacy/model", "legacy"),
        (REF_MODEL, REF_MODEL, "reference"),
    ]
    assert info.variant_count == 3
    assert info.legacy_models == ("legacy/model",)
    assert info.state_record_count == 1
    assert info.state_updated_at is not None
    assert info.cache_stats == {"entries": 1, "fresh": 1, "stale": 0}
    assert info.issues == ()

    after = {
        path.relative_to(env.app_home).as_posix(): (path.read_bytes() if path.is_file() else None)
        for path in sorted(env.app_home.rglob("*"))
    }
    assert after == before


def test_inspect_target_missing_invalid_and_structural_issues(env: IsolatedEnv) -> None:
    missing = env.project / "missing.jsonc"
    missing_info = services.inspect_target(missing, Settings(), env.paths)
    assert missing_info.exists is False
    assert missing_info.valid is None
    assert missing_info.encoding is None
    assert missing_info.model_refs == ()
    assert missing_info.variant_count == 0
    assert missing_info.state_record_count == 0
    assert missing_info.state_updated_at is None
    assert missing_info.issues == ()
    assert not env.paths.cache_dir.exists()

    broken = env.project / "broken.jsonc"
    _write(broken, '{"providers": {')
    broken_info = services.inspect_target(broken, Settings(), env.paths)
    assert broken_info.exists is True
    assert broken_info.valid is False
    assert broken_info.encoding is None
    assert broken_info.issues
    assert broken_info.issues[0].code == "config_invalid"
    assert broken_info.issues[0].severity == "error"

    structural = env.project / "structural.jsonc"
    _write(
        structural,
        '{"providers": {"openrouter": {"models": {"a/b": {"variants": {}}}}}}\n',
    )
    structural_info = services.inspect_target(structural, Settings(), env.paths)
    assert structural_info.exists is True
    assert structural_info.valid is False
    assert any(issue.code == "config_structure" for issue in structural_info.issues)
    assert [ref.key for ref in structural_info.model_refs] == ["a/b"]

    directory_info = services.inspect_target(env.project, Settings(), env.paths)
    assert directory_info.exists is True
    assert directory_info.valid is False
    assert any(issue.code == "config_invalid" for issue in directory_info.issues)

    # Unreadable/invalid state becomes a warning issue, not a crash.
    target = env.project / "state-warning.jsonc"
    _write(target, "{}\n")
    state_path = env.paths.state_file_for_target(target)
    _write(state_path, "{broken")
    state_info = services.inspect_target(target, Settings(), env.paths)
    assert state_info.state_record_count == 0
    assert any(issue.code == "state_warning" for issue in state_info.issues)


def test_effective_settings_inherits_then_applies_overrides_once() -> None:
    settings = parse_settings(
        {
            "sort": "name",
            "exclude_providers": ["global"],
            "model_overrides": {
                MODEL: {
                    "sort": "output",
                    "exclude_providers": ["override"],
                    "cost": {"cache_read_percent": 25},
                }
            },
        }
    )
    effective = services.effective_settings(
        settings,
        MODEL,
        MODEL,
        services.RunOverrides(sort="cache_read", exclude_providers=("cli",)),
    )
    assert effective.sort == "cache_read"
    assert effective.exclude_providers == ["override", "cli"]
    assert effective.cost.cache_read_percent == Decimal("25")

    other = services.effective_settings(
        settings, "other/model", "other/model", services.RunOverrides()
    )
    assert other.sort == "name"
    assert other.exclude_providers == ["global"]
    assert other is not settings
    assert other.exclude_providers is not settings.exclude_providers
    assert other.model_overrides is not settings.model_overrides

    cli_only = services.effective_settings(
        settings,
        "other/model",
        "other/model",
        services.RunOverrides(exclude_providers=("cli",)),
    )
    assert cli_only.exclude_providers == ["global", "cli"]


def test_make_client_flags_refresh_and_offline_rejection(env: IsolatedEnv) -> None:
    captured: dict[str, Any] = {}

    def factory(settings: Settings, cache: ApiCache, **kwargs: Any) -> Any:
        captured["settings"] = settings
        captured["cache"] = cache
        captured.update(kwargs)
        return object()

    client = services.make_client(
        Settings(cache=CacheSettings(enabled=True, ttl_seconds=123)),
        env.paths,
        offline=False,
        no_cache=False,
        dry_run=True,
        refresh=True,
        client_factory=factory,
    )
    assert client is not None
    assert captured["cache"].enabled is True
    assert captured["cache"].ttl_seconds == 123
    assert captured["offline"] is False
    assert captured["no_cache"] is False
    assert captured["dry_run"] is True
    assert captured["refresh"] is True

    captured.clear()
    services.make_client(
        Settings(cache=CacheSettings(enabled=True)),
        env.paths,
        offline=True,
        no_cache=True,
        dry_run=False,
        refresh=False,
        client_factory=factory,
    )
    assert captured["cache"].enabled is False
    assert captured["offline"] is True
    assert captured["no_cache"] is True
    assert captured["refresh"] is False

    captured.clear()
    services.make_client(
        Settings(cache=CacheSettings(enabled=False)),
        env.paths,
        offline=False,
        no_cache=False,
        dry_run=False,
        client_factory=factory,
    )
    assert captured["no_cache"] is True

    captured.clear()
    with pytest.raises(ToolError, match="offline"):
        services.make_client(
            Settings(),
            env.paths,
            offline=True,
            no_cache=False,
            dry_run=False,
            refresh=True,
            client_factory=factory,
        )
    assert captured == {}
    assert not env.paths.cache_dir.exists()

    with pytest.raises(ToolError, match="cannot be combined"):
        OpenRouterClient(Settings(), None, offline=True, refresh=True)


def test_catalog_preserves_fetch_metadata() -> None:
    fake = FakeClient(
        models=[make_model_info(MODEL)],
        source="cache-stale",
        warning="old cache",
    )
    result = services.catalog(fake, allow_stale=True)
    assert result.source == "cache-stale"
    assert result.fetched_at == 1.0
    assert result.warning == "old cache"
    assert [model.id for model in result.data] == [MODEL]
    assert fake.model_calls == 1


def test_inspect_providers_listing_only_relaxes_min_providers() -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint(
            "hidden/fp8",
            "Hidden",
            prompt="0.000001",
            completion="0.000002",
            status=-2,
        ),
    )
    result = services.catalog(FakeClient(models=[make_model_info(MODEL)]), allow_stale=True)
    model = result.data[0]
    ref = services.ModelRef(key=MODEL, api_id=MODEL, origin="catalog")
    endpoints_result: FetchResult[list[Any]] = FetchResult(endpoints, "network", fetched_at=9.0)
    listing = services.inspect_providers(
        ref, Settings(min_providers=2), endpoints_result, model, listing=True
    )
    assert listing.settings.min_providers == 1
    assert [spec.id for spec in listing.specs] == [
        "Provider: Venice",
        "Provider: Auto (OpenRouter)",
    ]
    assert listing.selected_endpoint_count == 1
    assert len(listing.diagnostics) == 2
    assert any(not diag.filter_ok for diag in listing.diagnostics)

    real = services.inspect_providers(
        ref, Settings(min_providers=2), endpoints_result, model, listing=False
    )
    assert real.settings.min_providers == 2
    assert real.specs == []
    assert real.selected_endpoint_count == 1


# --------------------------------------------------------------------------- #
# P01: refresh bypasses TTL and updates validated cache/time
# --------------------------------------------------------------------------- #
def test_refresh_catalog_and_endpoints_bypass_ttl_and_update_cache(tmp_path: Path) -> None:
    settings = _cache_settings()
    now = [1000.0]
    cache = ApiCache(tmp_path / "models-cache", ttl_seconds=3600, now_fn=lambda: now[0])
    first_models = make_models_payload(
        [make_model_entry(MODEL, prompt="0.000001", completion="0.000002")]
    )
    second_models = make_models_payload(
        [make_model_entry(MODEL, prompt="0.000003", completion="0.000004")]
    )
    opener = FakeOpener([FakeResponse(first_models), FakeResponse(second_models)])
    client = OpenRouterClient(
        settings, cache, now=lambda: now[0], opener=opener, sleep=lambda _s: None
    )
    first = client.get_models()
    assert first.source == "network"
    assert first.data[0].prompt_price == Decimal("0.000001")
    assert first.fetched_at == 1000.0
    assert len(opener.requests) == 1

    now[0] = 1100.0
    cached = client.get_models()
    assert cached.source == "cache-fresh"
    assert cached.fetched_at == 1000.0
    assert cached.data[0].prompt_price == Decimal("0.000001")
    assert len(opener.requests) == 1

    refreshed_client = OpenRouterClient(
        settings,
        cache,
        refresh=True,
        now=lambda: now[0],
        opener=opener,
        sleep=lambda _s: None,
    )
    refreshed = refreshed_client.get_models()
    assert refreshed.source == "network"
    assert refreshed.fetched_at == 1100.0
    assert refreshed.data[0].prompt_price == Decimal("0.000003")
    assert len(opener.requests) == 2
    payload = json.loads(_cache_entry_path(tmp_path / "models-cache", "models").read_text())
    assert payload["fetched_at"] == 1100.0
    assert payload["data"]["models"][0]["prompt_price"] == "0.000003"

    now[0] = 1200.0
    fresh_again = client.get_models()
    assert fresh_again.source == "cache-fresh"
    assert fresh_again.fetched_at == 1100.0
    assert fresh_again.data[0].prompt_price == Decimal("0.000003")
    assert len(opener.requests) == 2

    # Endpoints: same TTL bypass, discount and cache tariffs updated once.
    ep_now = [2000.0]
    ep_cache = ApiCache(tmp_path / "ep-cache", ttl_seconds=3600, now_fn=lambda: ep_now[0])
    first_payload = _endpoint_payload(
        prompt="0.000002",
        completion="0.000004",
        discount=0.25,
        cache_read="0.000001",
        cache_write="0.000003",
    )
    second_payload = _endpoint_payload(
        prompt="0.000004",
        completion="0.000008",
        discount=0.5,
        cache_read="0.000002",
        cache_write="0.000006",
    )
    ep_opener = FakeOpener([FakeResponse(first_payload), FakeResponse(second_payload)])
    ep_client = OpenRouterClient(
        settings, ep_cache, now=lambda: ep_now[0], opener=ep_opener, sleep=lambda _s: None
    )
    ep_first = ep_client.get_endpoints(MODEL)
    assert ep_first.source == "network"
    assert ep_first.fetched_at == 2000.0
    assert ep_first.data[0].input_price == Decimal("0.0000015")
    assert ep_first.data[0].cache_read_price == Decimal("0.00000075")
    assert ep_first.data[0].cache_write_price == Decimal("0.00000225")
    assert len(ep_opener.requests) == 1

    ep_now[0] = 2100.0
    ep_cached = ep_client.get_endpoints(MODEL)
    assert ep_cached.source == "cache-fresh"
    assert ep_cached.fetched_at == 2000.0
    assert len(ep_opener.requests) == 1

    ep_refresh_client = OpenRouterClient(
        settings,
        ep_cache,
        refresh=True,
        now=lambda: ep_now[0],
        opener=ep_opener,
        sleep=lambda _s: None,
    )
    ep_refreshed = ep_refresh_client.get_endpoints(MODEL)
    assert ep_refreshed.source == "network"
    assert ep_refreshed.fetched_at == 2100.0
    assert ep_refreshed.data[0].input_price == Decimal("0.000002")
    assert ep_refreshed.data[0].output_price == Decimal("0.000004")
    assert ep_refreshed.data[0].discount == Decimal("0.5")
    assert ep_refreshed.data[0].cache_read_price == Decimal("0.000001")
    assert ep_refreshed.data[0].cache_write_price == Decimal("0.000003")
    assert len(ep_opener.requests) == 2
    ep_payload = json.loads(
        _cache_entry_path(tmp_path / "ep-cache", f"endpoints:{MODEL}").read_text()
    )
    assert ep_payload["fetched_at"] == 2100.0
    assert Decimal(ep_payload["data"]["endpoints"][0]["input_price"]) == Decimal("0.000002")

    ep_now[0] = 2200.0
    ep_fresh_again = ep_client.get_endpoints(MODEL)
    assert ep_fresh_again.source == "cache-fresh"
    assert ep_fresh_again.fetched_at == 2100.0
    assert ep_fresh_again.data[0].input_price == Decimal("0.000002")
    assert len(ep_opener.requests) == 2


def test_refresh_failure_preserves_cached_snapshot_and_time(tmp_path: Path) -> None:
    settings = Settings(
        cache=CacheSettings(ttl_seconds=3600),
        network=NetworkSettings(retries=0, backoff_base_seconds=0, backoff_max_seconds=0),
    )
    now = [3000.0]
    cache = ApiCache(tmp_path / "cache", ttl_seconds=3600, now_fn=lambda: now[0])
    payload = _endpoint_payload(prompt="0.000002", completion="0.000004")
    seed_opener = FakeOpener([FakeResponse(payload)])
    seed = OpenRouterClient(
        settings, cache, now=lambda: now[0], opener=seed_opener, sleep=lambda _s: None
    )
    first = seed.get_endpoints(MODEL)
    assert first.fetched_at == 3000.0
    cache_file = _cache_entry_path(tmp_path / "cache", f"endpoints:{MODEL}")
    before_bytes = cache_file.read_bytes()

    now[0] = 3100.0
    failing_opener = FakeOpener([NetworkError("temporary outage")])
    refresh_client = OpenRouterClient(
        settings,
        cache,
        refresh=True,
        now=lambda: now[0],
        opener=failing_opener,
        sleep=lambda _s: None,
    )
    stale = refresh_client.get_endpoints(MODEL, allow_stale=True)
    assert stale.source == "cache-stale"
    assert stale.fallback_reason == "network_error"
    assert stale.fetched_at == 3000.0
    assert stale.data[0].input_price == Decimal("0.000002")
    assert cache_file.read_bytes() == before_bytes
    assert len(failing_opener.requests) == 1

    # A normal read still sees the old fresh entry with its original timestamp.
    normal = seed.get_endpoints(MODEL)
    assert normal.source == "cache-fresh"
    assert normal.fetched_at == 3000.0
    assert normal.data[0].input_price == Decimal("0.000002")


# --------------------------------------------------------------------------- #
# P02: CLI --refresh with offline / dry-run / no-cache
# --------------------------------------------------------------------------- #
def test_cli_refresh_offline_dry_run_and_no_cache(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)

    # Offline + refresh is rejected before network or any write.
    opener = FakeOpener([])
    monkeypatch.setattr("opencode_provider_sync.api.build_default_opener", lambda: opener)
    assert cli.main(["update", "--config", str(target), "--offline", "--refresh", "--yes"]) == 1
    captured = capsys.readouterr()
    assert "offline" in captured.err.lower() and "refresh" in captured.err.lower()
    assert opener.requests == []
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.cache_dir.exists()
    assert not env.paths.state_dir.exists()
    assert not env.paths.log_dir.exists()
    assert not env.paths.backup_dir.exists()

    two_endpoints_payload = {
        "data": {
            "id": MODEL,
            "endpoints": [
                make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
                make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
            ],
        }
    }
    # Dry-run refresh performs a GET but writes no cache/config/state/log.
    opener = FakeOpener([FakeResponse(two_endpoints_payload)])
    monkeypatch.setattr("opencode_provider_sync.api.build_default_opener", lambda: opener)
    assert cli.main(["update", "--config", str(target), "--refresh", "--dry-run"]) == 0
    capsys.readouterr()
    assert len(opener.requests) == 1
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.cache_dir.exists()
    assert not env.paths.state_dir.exists()
    assert not env.paths.log_dir.exists()
    assert not env.paths.backup_dir.exists()

    # No-cache refresh fetches without reading or writing the API cache.
    opener = FakeOpener([FakeResponse(two_endpoints_payload)])
    monkeypatch.setattr("opencode_provider_sync.api.build_default_opener", lambda: opener)
    assert cli.main(["update", "--config", str(target), "--refresh", "--no-cache", "--yes"]) == 0
    capsys.readouterr()
    assert len(opener.requests) == 1
    assert not env.paths.cache_dir.exists()
    assert "Provider: Venice" in target.read_text(encoding="utf-8")


def test_manual_update_preserves_ttl_and_refresh_bypasses_it(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    normalized = normalize_endpoints_payload(
        {
            "data": {
                "id": MODEL,
                "endpoints": [
                    make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
                    make_endpoint(
                        "together/fp8",
                        "Together",
                        prompt="0.000002",
                        completion="0.000001",
                    ),
                ],
            }
        },
        MODEL,
    )
    cache_file = _cache_entry_path(env.paths.cache_dir, f"endpoints:{MODEL}")
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    old_fetched_at = time.time() - 10.0
    cache_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "key": f"endpoints:{MODEL}",
                "fetched_at": old_fetched_at,
                "data": normalized,
            }
        ),
        encoding="utf-8",
    )
    empty_opener = FakeOpener([])
    monkeypatch.setattr("opencode_provider_sync.api.build_default_opener", lambda: empty_opener)
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    assert empty_opener.requests == []
    cached_after_default = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cached_after_default["fetched_at"] == old_fetched_at

    refreshed_payload = {
        "data": {
            "id": MODEL,
            "endpoints": [
                make_endpoint("venice/fp8", "Venice", prompt="0.000003", completion="0.000006"),
                make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
            ],
        }
    }
    refresh_opener = FakeOpener([FakeResponse(refreshed_payload)])
    monkeypatch.setattr("opencode_provider_sync.api.build_default_opener", lambda: refresh_opener)
    assert cli.main(["update", "--config", str(target), "--refresh", "--yes"]) == 0
    capsys.readouterr()
    assert len(refresh_opener.requests) == 1
    refreshed_cache = json.loads(cache_file.read_text(encoding="utf-8"))
    assert refreshed_cache["fetched_at"] > old_fetched_at
    assert refreshed_cache["data"]["endpoints"][0]["input_price"] == "0.000003"


# --------------------------------------------------------------------------- #
# Selection scenarios: aliases, legacy/reference, free_only, mock status
# --------------------------------------------------------------------------- #
def test_update_aliases_share_one_endpoint_fetch(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "alias-one": {{"modelID": "{MODEL}"}},\n'
        f'    "alias-two": {{"modelID": "{MODEL}"}}\n'
        "  }}}\n"
        "}\n",
    )
    fake = FakeClient({MODEL: _endpoints()})
    _patch_fake(monkeypatch, fake)
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    assert fake.endpoint_calls == [MODEL]
    doc = ConfigDocument.load(target, strict=True)
    for key in ("alias-one", "alias-two"):
        variants = doc.openrouter_models_v2()[key]["variants"]
        assert [item["id"] for item in variants] == [
            "Provider: Venice",
            "Provider: Together",
            "Provider: Auto (OpenRouter)",
        ]


def test_update_uses_reference_models_and_legacy_config_is_untouched(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        f'  "model": "openrouter/{REF_MODEL}",\n'
        '  "provider": {"openrouter": {"models": {\n'
        '    "legacy/model": {"variants": {"Old": {"provider": {"only": ["old"]}}}}\n'
        "  }}}\n"
        "}\n",
    )
    fake = FakeClient(
        {REF_MODEL: _endpoints(REF_MODEL), "legacy/model": _endpoints("legacy/model")}
    )
    _patch_fake(monkeypatch, fake)
    assert cli.main(["update", "--config", str(target), "--yes"]) == 0
    capsys.readouterr()
    doc = ConfigDocument.load(target, strict=True)
    assert [item["id"] for item in doc.openrouter_models_v2()[REF_MODEL]["variants"]] == [
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    assert doc.openrouter_models_legacy()["legacy/model"]["variants"] == {
        "Old": {"provider": {"only": ["old"]}}
    }


def test_update_free_only_dry_run_and_no_cache_flags(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    other = MODEL2
    target = env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{}},\n'
        f'    "{other}": {{}}\n'
        "  }}}\n"
        "}\n",
    )
    fake = FakeClient(
        {MODEL: _endpoints(MODEL), other: _endpoints(other)},
        models=[
            make_model_info(MODEL, prompt="0", completion="0"),
            make_model_info(other, prompt="0.000001", completion="0.000002"),
        ],
    )
    _patch_fake(monkeypatch, fake)
    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--free-only",
                "--dry-run",
                "--no-cache",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert fake.endpoint_calls == [MODEL]
    assert not env.paths.cache_dir.exists()
    assert not env.paths.state_dir.exists()
    assert (
        ConfigDocument.load(target, strict=True).openrouter_models_v2()[MODEL].get("variants")
        is None
    )


class _FakeScheduler:
    def __init__(self, **kwargs: Any) -> None:
        pass

    def status(self, **kwargs: Any) -> ScheduleResult:
        return ScheduleResult(True, "fake", "status", "Fake schedule status")


def test_status_uses_mock_scheduler(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "Scheduler", _FakeScheduler)
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    assert cli.main(["status", "--config", str(target)]) == 0
    out = capsys.readouterr().out
    assert "Fake schedule status" in out
    assert "Configuration: valid JSONC" in out


def test_list_providers_exclude_applied_once_with_model_override(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
        make_endpoint("other/fp8", "Other", prompt="0.000003", completion="0.000003"),
    )
    fake = FakeClient({MODEL: endpoints}, models=[make_model_info(MODEL)])
    _patch_fake(monkeypatch, fake)
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        '[model_overrides."deepseek/test-model"]\nexclude_providers = ["together"]\n',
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
                "--exclude-provider",
                "venice",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)[0]
    assert [provider["tag"] for provider in payload["providers"]] == ["other/fp8"]


def test_paths_isolated_and_cache_stats_read_only(env: IsolatedEnv) -> None:
    paths = AppPaths.resolve(env=env.env)
    assert paths.cache_dir.is_relative_to(env.app_home)
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    info = services.inspect_target(target, parse_settings({}), paths)
    assert info.exists is True
    assert info.cache_stats["entries"] == 0
    assert not paths.cache_dir.exists()
