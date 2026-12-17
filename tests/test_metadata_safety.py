from __future__ import annotations

import copy
import json
import threading
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from conftest import (
    FakeClient,
    FakeOpener,
    FakeResponse,
    IsolatedEnv,
    http_error,
    make_endpoint,
    make_endpoints,
    make_model_entry,
    make_model_info,
    make_models_payload,
)
from opencode_provider_sync.api import (
    MetadataIssue,
    OpenRouterClient,
    endpoints_from_normalized,
    endpoints_url,
    models_url,
    normalize_endpoints_payload,
    normalize_models_payload,
)
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import IncompleteResponseError, ModelNotFoundError
from opencode_provider_sync.providers import price_per_million
from opencode_provider_sync.settings import (
    CacheSettings,
    Filters,
    ModelOverride,
    NetworkSettings,
    ReasoningOverride,
    ReasoningSettings,
    Settings,
)
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import UpdateOptions, run_update
from opencode_provider_sync.variants import AUTO_VARIANT_ID, build_variant_specs

MODEL = "deepseek/test-model"
MODEL2 = "qwen/test-model-2"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _read_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _config_text(models: list[str] | None = None) -> str:
    model_refs = models if models is not None else [MODEL]
    lines = ["{", '  "$schema": "https://opencode.ai/config.json",']
    if len(model_refs) == 1:
        lines.append(f'  "model": "openrouter/{model_refs[0]}",')
    else:
        lines.append('  "providers": {"openrouter": {"models": {')
        for model in model_refs:
            lines.append(f'    "{model}": {{}},')
        lines.append("  }}},")
    lines.append('  "theme": "my-theme"')
    lines.append("}")
    return "\n".join(lines) + "\n"


def _variants(target: Path, model: str = MODEL) -> list[dict[str, Any]]:
    doc = ConfigDocument.load(target)
    models = doc.openrouter_models_v2()
    if model not in models:
        return []
    value = models[model].get("variants", [])
    return list(value) if isinstance(value, list) else []


def _settings(
    *,
    retries: int = 0,
    ttl: int = 3600,
    allow_stale_updates: bool = False,
    **kwargs: Any,
) -> Settings:
    return replace(
        Settings(),
        cache=CacheSettings(
            enabled=True,
            ttl_seconds=ttl,
            allow_stale_updates=allow_stale_updates,
        ),
        network=NetworkSettings(
            timeout_seconds=5.0,
            retries=retries,
            backoff_base_seconds=0.0,
            backoff_max_seconds=0.0,
            max_concurrency=2,
        ),
        **kwargs,
    )


def _cache(tmp_path: Path, *, ttl: int = 3600, now: float = 1000.0) -> tuple[ApiCache, list[float]]:
    clock = [now]
    cache = ApiCache(
        tmp_path / "cache",
        ttl_seconds=ttl,
        now_fn=lambda: clock[0],
    )
    return cache, clock


def _payload(model_id: str, *endpoints: dict[str, Any]) -> dict[str, Any]:
    return {"data": {"id": model_id, "endpoints": [copy.deepcopy(e) for e in endpoints]}}


def _real_client(
    env: IsolatedEnv,
    settings: Settings,
    clock: list[float],
    opener: FakeOpener,
    *,
    offline: bool = False,
    no_cache: bool = False,
) -> OpenRouterClient:
    cache = ApiCache(
        env.paths.cache_dir,
        ttl_seconds=settings.cache.ttl_seconds,
        enabled=settings.cache.enabled and not no_cache,
        now_fn=lambda: clock[0],
    )
    return OpenRouterClient(
        settings,
        cache,
        offline=offline,
        no_cache=no_cache,
        now=lambda: clock[0],
        sleep=lambda _seconds: None,
        opener=opener,
    )


def _run(
    env: IsolatedEnv,
    target: Path,
    client: Any,
    *,
    settings: Settings | None = None,
    options: UpdateOptions | None = None,
    assume_yes: bool = True,
):
    return run_update(
        target,
        "test",
        settings or Settings(),
        options or UpdateOptions(),
        env.paths,
        assume_yes=assume_yes,
        print_fn=lambda _message: None,
        client=client,
    )


def _state_file(env: IsolatedEnv, target: Path) -> Path:
    return StateStore(env.paths, target).path


def _two_endpoints(model: str = MODEL) -> list[Any]:
    return make_endpoints(
        model,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _prime_target(env: IsolatedEnv, target: Path, *, model: str = MODEL) -> None:
    _write(target, _config_text([model] if model == MODEL else [MODEL, model]))
    result = _run(env, target, FakeClient({model: _two_endpoints(model)}))
    assert result.exit_code == 0
    assert result.applied is True


# --------------------------------------------------------------------------- #
# K01/K02 · cache tariffs and normalization
# --------------------------------------------------------------------------- #
def test_k01_cache_tariffs_survive_network_cache_and_offline(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    endpoint = make_endpoint("p/fp8", "P", prompt="0.000002", completion="0.000004", discount=0.25)
    endpoint["pricing"].update(
        {
            "input_cache_read": "0.000002",
            "input_cache_write": "0.000005",
            "input_cache_write_1h": "0.000008",
        }
    )
    raw = _payload("a/b", endpoint)
    settings = _settings(ttl=3600)
    client = OpenRouterClient(
        settings,
        cache,
        now=lambda: clock[0],
        opener=FakeOpener([FakeResponse(raw)]),
    )
    result = client.get_endpoints("a/b")
    assert result.source == "network"
    ep = result.data[0]
    assert price_per_million(ep.cache_read_price) == Decimal("1.5")
    assert price_per_million(ep.cache_write_price) == Decimal("3.75")
    assert price_per_million(ep.cache_write_1h_price) == Decimal("6")
    assert result.metadata_issues == ()

    entry = cache.get("endpoints:a/b")
    assert entry is not None
    stored = entry.data["endpoints"][0]
    assert Decimal(stored["cache_read_price"]) == Decimal("0.0000015")
    assert Decimal(stored["cache_write_price"]) == Decimal("0.00000375")
    assert Decimal(stored["cache_write_1h_price"]) == Decimal("0.000006")

    # Cache read must not apply the discount a second time.
    clock[0] = 1001.0
    cached_client = OpenRouterClient(
        settings,
        cache,
        now=lambda: clock[0],
        opener=FakeOpener([]),
    )
    cached = cached_client.get_endpoints("a/b")
    assert cached.source == "cache-fresh"
    assert price_per_million(cached.data[0].cache_read_price) == Decimal("1.5")
    assert price_per_million(cached.data[0].cache_write_price) == Decimal("3.75")
    assert price_per_million(cached.data[0].cache_write_1h_price) == Decimal("6")

    # Explicit offline stale cache uses the same normalized values without a second discount.
    clock[0] = 5000.0
    offline = OpenRouterClient(
        settings,
        cache,
        offline=True,
        now=lambda: clock[0],
        opener=FakeOpener([]),
    )
    stale = offline.get_endpoints("a/b", allow_stale=True)
    assert stale.source == "cache-stale"
    assert stale.fallback_reason is None
    assert price_per_million(stale.data[0].cache_read_price) == Decimal("1.5")
    assert price_per_million(stale.data[0].cache_write_price) == Decimal("3.75")
    assert price_per_million(stale.data[0].cache_write_1h_price) == Decimal("6")


@pytest.mark.parametrize(
    ("pricing_extra", "expected_write", "expected_1h", "issue_field"),
    [
        ({"input_cache_write": "0"}, Decimal("0"), None, None),
        ({}, None, None, None),
        ({"input_cache_write": None}, None, None, None),
        ({"input_cache_write": True}, None, None, "cache_write_price"),
        ({"input_cache_write": "-0.1"}, None, None, "cache_write_price"),
        ({"input_cache_write": "NaN"}, None, None, "cache_write_price"),
        ({"input_cache_write": "garbage"}, None, None, "cache_write_price"),
        ({"input_cache_write": "0.000005", "discount": 1}, Decimal("0"), None, None),
        (
            {"input_cache_write": "0.000005", "discount": "garbage"},
            Decimal("0.000005"),
            None,
            "discount",
        ),
        ({"input_cache_write_1h": "0.000008"}, None, Decimal("0.000008"), None),
        (
            {"input_cache_write_1h": "0.000008", "discount": 1},
            None,
            Decimal("0"),
            None,
        ),
    ],
)
def test_k02_optional_cache_tariffs_and_invalid_discount(
    pricing_extra: dict[str, Any],
    expected_write: Decimal | None,
    expected_1h: Decimal | None,
    issue_field: str | None,
) -> None:
    endpoint = make_endpoint("p/fp8", "P")
    endpoint["pricing"].update(pricing_extra)
    normalized = normalize_endpoints_payload(_payload("a/b", endpoint), "a/b")
    ep = endpoints_from_normalized(normalized)[0]
    assert ep.cache_write_price == expected_write
    assert ep.cache_write_1h_price == expected_1h
    stored = normalized["endpoints"][0]
    assert (
        None if stored["cache_write_price"] is None else Decimal(stored["cache_write_price"])
    ) == expected_write
    assert (
        None if stored["cache_write_1h_price"] is None else Decimal(stored["cache_write_1h_price"])
    ) == expected_1h
    if issue_field is not None:
        fields = [item["field"] for item in normalized["incomplete_fields"]]
        assert issue_field in fields
    else:
        fields = [item["field"] for item in normalized["incomplete_fields"]]
        assert "cache_write_price" not in fields
        assert "discount" not in fields


def test_old_cache_without_write_tariffs_still_reads_read_price(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    old_endpoint = {
        "tag": "p/fp8",
        "provider_name": "P",
        "input_price": "0.0000015",
        "output_price": "0.000003",
        "request_price": None,
        "cache_read_price": "0.0000015",
        "discount": "0.25",
        "context_length": 128000,
        "max_completion_tokens": 8000,
        "quantization": "fp8",
        "supported_parameters": ["tools"],
        "status": 0,
        "service_tier": None,
        "uptime_last_1d": 99.5,
    }
    old_normalized = {"model_id": "a/b", "endpoints": [old_endpoint]}
    assert cache.set("endpoints:a/b", old_normalized) is True

    old_models = {
        "models": [
            {
                "id": "a/b",
                "name": "A",
                "context_length": 128000,
                "prompt_price": "0.000001",
                "completion_price": "0.000002",
                "supported_parameters": ["tools"],
            }
        ]
    }
    assert cache.set("models", old_models) is True

    client = OpenRouterClient(
        _settings(ttl=3600),
        cache,
        offline=True,
        now=lambda: clock[0],
        opener=FakeOpener([]),
    )
    endpoints = client.get_endpoints("a/b")
    assert endpoints.source == "cache-fresh"
    assert endpoints.metadata_issues == ()
    assert endpoints.data[0].cache_read_price == Decimal("0.0000015")
    assert endpoints.data[0].cache_write_price is None
    assert endpoints.data[0].cache_write_1h_price is None

    models = client.get_models()
    assert models.source == "cache-fresh"
    assert models.metadata_issues == (
        MetadataIssue(field="reasoning", model_id="a/b", reason="legacy_cache"),
    )
    assert models.data[0].id == "a/b"

    # Corrupted new-format cache values are rejected instead of being guessed.
    bad = copy.deepcopy(old_normalized)
    bad["endpoints"][0]["cache_write_price"] = "garbage"
    with pytest.raises(IncompleteResponseError):
        endpoints_from_normalized(bad)


# --------------------------------------------------------------------------- #
# E1 · confirmed disappearance and tag reuse
# --------------------------------------------------------------------------- #
def test_e1_disappearance_preserves_user_and_modified_variants(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{{"id": "user", "body": {{"mine": true}}}}]}}\n'
        "  }}}\n"
        "}\n",
    )
    three = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice"),
        make_endpoint("together/fp8", "Together"),
        make_endpoint("morph/fp8", "Morph"),
    )
    assert _run(isolated_env, target, FakeClient({MODEL: three})).exit_code == 0
    # Modify an owned variant; it becomes user-owned and must survive removal.
    doc = ConfigDocument.load(target)
    for variant in doc.data["providers"]["openrouter"]["models"][MODEL]["variants"]:
        if variant["id"] == "Provider: Venice":
            variant["body"] = {"provider": {"only": ["venice/fp8"]}, "user": "edited"}
    _write(target, json.dumps(doc.data, indent=2) + "\n")

    result = _run(isolated_env, target, FakeClient({MODEL: _two_endpoints()}))
    assert result.exit_code == 0
    ids = [variant["id"] for variant in _variants(target)]
    assert ids == [
        "user",
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    edited = next(v for v in _variants(target) if v["id"] == "Provider: Venice")
    assert edited["body"] == {"provider": {"only": ["venice/fp8"]}, "user": "edited"}
    assert result.variants_removed == 1
    state, _ = StateStore(isolated_env.paths, target).load()
    assert "Provider: Morph" not in state.models[MODEL].variants
    assert "Provider: Venice" not in state.models[MODEL].variants


def test_e1_tag_reuse_updates_same_owned_id_without_touching_users(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{{"id": "user", "body": {{"mine": true}}}}]}}\n'
        "  }}}\n"
        "}\n",
    )
    first = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice"),
        make_endpoint("together/fp8", "Together"),
    )
    assert _run(isolated_env, target, FakeClient({MODEL: first})).exit_code == 0
    second = make_endpoints(
        MODEL,
        make_endpoint("venice/bf16", "Venice"),
        make_endpoint("together/fp8", "Together"),
    )
    result = _run(isolated_env, target, FakeClient({MODEL: second}))
    assert result.exit_code == 0
    assert result.variants_updated == 1
    variants = {v["id"]: v for v in _variants(target)}
    assert variants["Provider: Venice"]["body"] == {
        "provider": {"only": ["venice/bf16"], "allow_fallbacks": False}
    }
    assert variants["user"] == {"id": "user", "body": {"mine": True}}
    state, _ = StateStore(isolated_env.paths, target).load()
    assert state.models[MODEL].variants["Provider: Venice"].tag == "venice/bf16"


# --------------------------------------------------------------------------- #
# E2 · 404 endpoint vs catalog
# --------------------------------------------------------------------------- #
def test_e2_404_endpoint_is_authoritative_and_never_falls_back_to_stale(
    tmp_path: Path,
) -> None:
    cache, clock = _cache(tmp_path)
    settings = _settings(ttl=3600)
    payload = _payload("a/b", make_endpoint("p/fp8", "P"))
    first = OpenRouterClient(
        settings,
        cache,
        now=lambda: clock[0],
        opener=FakeOpener([FakeResponse(payload)]),
    )
    assert first.get_endpoints("a/b").source == "network"
    clock[0] = 5000.0
    client = OpenRouterClient(
        settings,
        cache,
        now=lambda: clock[0],
        opener=FakeOpener([http_error(404, url=endpoints_url("a/b"))]),
    )
    with pytest.raises(ModelNotFoundError):
        client.get_endpoints("a/b", allow_stale=True)


def test_e2_catalog_404_protects_reasoning_model_and_processes_independent_model(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text([MODEL, MODEL2]))
    endpoints = {
        MODEL: _two_endpoints(MODEL),
        MODEL2: _two_endpoints(MODEL2),
    }
    assert _run(isolated_env, target, FakeClient(endpoints)).exit_code == 0
    model_before = copy.deepcopy(_variants(target, MODEL))
    state_before = StateStore(isolated_env.paths, target).load()[0].models[MODEL].to_json()

    settings = replace(
        Settings(),
        reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
        model_overrides={MODEL2: ModelOverride(reasoning=ReasoningOverride(mode="disabled"))},
    )
    extra = make_endpoints(
        MODEL2,
        make_endpoint("venice/fp8", "Venice"),
        make_endpoint("together/fp8", "Together"),
        make_endpoint("cheap/fp8", "Cheap", prompt="0.0000001", completion="0.0000001"),
    )
    failing_catalog = FakeClient(
        {MODEL: _two_endpoints(MODEL), MODEL2: extra},
        models=ModelNotFoundError("catalog 404", status=404),
    )
    result = _run(isolated_env, target, failing_catalog, settings=settings)
    assert result.exit_code == 1
    assert any(MODEL in failure for failure in result.failures)
    assert _variants(target, MODEL) == model_before
    state_after = StateStore(isolated_env.paths, target).load()[0]
    assert state_after.models[MODEL].to_json() == state_before
    # Independent non-reasoning model still receives its reliable update.
    assert "Provider: Cheap" in [v["id"] for v in _variants(target, MODEL2)]


def test_e2_catalog_missing_model_protects_only_affected_model(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text([MODEL, MODEL2]))
    endpoints = {MODEL: _two_endpoints(MODEL), MODEL2: _two_endpoints(MODEL2)}
    assert _run(isolated_env, target, FakeClient(endpoints)).exit_code == 0
    model_before = copy.deepcopy(_variants(target, MODEL))
    state_before = StateStore(isolated_env.paths, target).load()[0].models[MODEL].to_json()

    settings = replace(
        Settings(),
        reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
        model_overrides={MODEL2: ModelOverride(reasoning=ReasoningOverride(mode="disabled"))},
    )
    changed_model2 = make_endpoints(
        MODEL2,
        make_endpoint("venice/fp8", "Venice"),
        make_endpoint("together/fp8", "Together"),
        make_endpoint("new/fp8", "New", prompt="0.0000001", completion="0.0000001"),
    )
    client = FakeClient(
        {MODEL: _two_endpoints(MODEL), MODEL2: changed_model2},
        models=[make_model_info(MODEL2, reasoning=None)],
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert _variants(target, MODEL) == model_before
    state_after = StateStore(isolated_env.paths, target).load()[0]
    assert state_after.models[MODEL].to_json() == state_before
    assert "Provider: New" in [v["id"] for v in _variants(target, MODEL2)]


# --------------------------------------------------------------------------- #
# E3 · transport failures and retry
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "outcomes",
    [
        [ConnectionError("refused")],
        [TimeoutError("timed out")],
        [http_error(429, headers={"Retry-After": "0"})],
        [http_error(500)],
    ],
    ids=["connection", "timeout", "429", "500"],
)
def test_e3_transport_failures_never_remove_or_replace(
    isolated_env: IsolatedEnv,
    outcomes: list[Any],
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    assert _run(isolated_env, target, FakeClient({MODEL: _two_endpoints()})).exit_code == 0
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    settings = _settings(retries=0)
    client = _real_client(isolated_env, settings, [1000.0], FakeOpener(outcomes))
    result = _run(
        isolated_env,
        target,
        client,
        settings=replace(settings, min_providers=1),
    )
    assert result.exit_code == 1
    assert result.failures
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before


def test_e3_429_then_verified_200_allows_recalculation(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    assert _run(isolated_env, target, FakeClient({MODEL: _two_endpoints()})).exit_code == 0
    settings = _settings(retries=1)
    replacement = _payload(
        MODEL,
        make_endpoint("venice/bf16", "Venice"),
        make_endpoint("together/fp8", "Together"),
    )
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([http_error(429, headers={"Retry-After": "0"}), FakeResponse(replacement)]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 0
    assert result.applied is True
    ids = [v["id"] for v in _variants(target)]
    assert "Provider: Venice" in ids
    assert next(v for v in _variants(target) if v["id"] == "Provider: Venice")["body"] == {
        "provider": {"only": ["venice/bf16"], "allow_fallbacks": False}
    }


# --------------------------------------------------------------------------- #
# E4 · malformed/incomplete responses
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(b"{not json"),
        FakeResponse(
            json.dumps(_payload(MODEL, make_endpoint())).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(
                    len(json.dumps(_payload(MODEL, make_endpoint())).encode("utf-8")) + 10
                ),
            },
        ),
        FakeResponse({"data": {"endpoints": [make_endpoint()]}}),
        FakeResponse({"data": {"id": "other/model", "endpoints": [make_endpoint()]}}),
        FakeResponse(
            _payload(
                MODEL,
                make_endpoint("x/fp8", "X"),
                make_endpoint("x/fp8", "X2"),
            )
        ),
        FakeResponse(
            {
                "data": {
                    "id": MODEL,
                    "endpoints": [make_endpoint(), {"tag": "broken"}],
                }
            }
        ),
    ],
    ids=["invalid_json", "length", "missing_id", "foreign_id", "duplicate_tag", "broken_row"],
)
def test_e4_defective_responses_are_not_cached_and_preserve_variants(
    isolated_env: IsolatedEnv,
    response: FakeResponse,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    assert _run(isolated_env, target, FakeClient({MODEL: _two_endpoints()})).exit_code == 0
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    settings = _settings()
    client = _real_client(isolated_env, settings, [1000.0], FakeOpener([response]))
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert result.failures
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    assert (
        ApiCache(
            isolated_env.paths.cache_dir,
            ttl_seconds=3600,
            now_fn=lambda: 1000.0,
        ).stats()["entries"]
        == 0
    )


def test_e4_empty_endpoints_is_nonfatal_skip_and_not_cached(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    assert _run(isolated_env, target, FakeClient({MODEL: _two_endpoints()})).exit_code == 0
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    settings = _settings()
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([FakeResponse({"data": {"id": MODEL, "endpoints": []}})]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 0
    assert result.failures == []
    assert result.config_changed is False
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    assert any("no endpoints" in line.lower() for line in result.lines)
    assert (
        ApiCache(
            isolated_env.paths.cache_dir,
            ttl_seconds=3600,
            now_fn=lambda: 1000.0,
        ).stats()["entries"]
        == 0
    )


# --------------------------------------------------------------------------- #
# E5 · metadata loss protection and reliable filters
# --------------------------------------------------------------------------- #
def test_e5_missing_supported_parameters_blocks_destructive_filtering(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    assert _run(isolated_env, target, FakeClient({MODEL: _two_endpoints()})).exit_code == 0
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()

    damaged = []
    for endpoint in (
        make_endpoint("venice/fp8", "Venice"),
        make_endpoint("together/fp8", "Together"),
    ):
        endpoint.pop("supported_parameters")
        damaged.append(endpoint)
    settings = replace(_settings(), filters=Filters(require_tools=True))
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([FakeResponse(_payload(MODEL, *damaged))]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert any("incomplete" in failure for failure in result.failures)
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before


def test_e5_missing_context_length_blocks_min_context_destruction(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    assert _run(isolated_env, target, FakeClient({MODEL: _two_endpoints()})).exit_code == 0
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    damaged = []
    for endpoint in (
        make_endpoint("venice/fp8", "Venice"),
        make_endpoint("together/fp8", "Together"),
    ):
        endpoint.pop("context_length")
        damaged.append(endpoint)
    settings = replace(_settings(), filters=Filters(min_context=1000))
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([FakeResponse(_payload(MODEL, *damaged))]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before


def test_e5_reasoning_metadata_loss_blocks_replacement(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    reasoning = ReasoningSettings(mode="fixed", default_effort="high")
    settings = replace(Settings(), reasoning=reasoning)
    # Create initial reasoning variants with valid model metadata via FakeClient.
    from opencode_provider_sync.providers import ModelReasoning

    valid_reasoning = ModelReasoning(
        efforts_specified=True,
        supported_efforts=("high", "low"),
        default_effort="high",
        default_enabled=True,
    )
    initial_client = FakeClient(
        {MODEL: _two_endpoints()},
        models=[make_model_info(MODEL, reasoning=valid_reasoning)],
    )
    assert _run(isolated_env, target, initial_client, settings=settings).exit_code == 0
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()

    # Catalog record exists but its reasoning metadata is malformed.
    models_payload = make_models_payload(
        [
            {
                "id": MODEL,
                "name": "Test Model",
                "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                "supported_parameters": ["tools"],
                "context_length": 128000,
                "reasoning": {"supported_efforts": "not-a-list"},
            }
        ]
    )
    endpoints_payload = _payload(
        MODEL,
        make_endpoint("venice/bf16", "Venice"),
        make_endpoint("together/fp8", "Together"),
    )
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([FakeResponse(models_payload), FakeResponse(endpoints_payload)]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before


def test_e5_unknown_quantization_and_unused_optional_fields_are_not_fatal(
    isolated_env: IsolatedEnv,
) -> None:
    endpoint = make_endpoint("p/fp8", "P", quantization="unknown")
    endpoint.pop("uptime_last_1d")
    endpoint.pop("service_tier")
    endpoint.pop("max_completion_tokens")
    normalized = normalize_endpoints_payload(_payload("a/b", endpoint), "a/b")
    fields = {item["field"] for item in normalized["incomplete_fields"]}
    assert "uptime_last_1d" not in fields
    assert "service_tier" not in fields
    assert "max_completion_tokens" not in fields
    assert "quantization" not in fields
    assert endpoints_from_normalized(normalized)[0].quantization == "unknown"

    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        _settings(),
        min_providers=1,
        filters=Filters(quantizations=["unknown"]),
    )
    client = FakeClient({MODEL: make_endpoints(MODEL, endpoint)})
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 0
    assert [v["id"] for v in _variants(target)] == [
        "Provider: P",
        "Provider: Auto (OpenRouter)",
    ]


# --------------------------------------------------------------------------- #
# E6 · stale fallback and offline rules
# --------------------------------------------------------------------------- #
def test_fetch_result_fallback_reason_codes(tmp_path: Path) -> None:
    settings = _settings(retries=0, ttl=3600)
    cache, clock = _cache(tmp_path)
    good_payload = _payload("a/b", make_endpoint("p/fp8", "P"))
    first = OpenRouterClient(
        settings,
        cache,
        now=lambda: clock[0],
        opener=FakeOpener([FakeResponse(good_payload)]),
    )
    assert first.get_endpoints("a/b").source == "network"
    clock[0] = 5000.0

    cases: list[tuple[Any, str]] = [
        (TimeoutError("timed out"), "timeout"),
        (ConnectionError("refused"), "network_error"),
        (http_error(429, headers={"Retry-After": "0"}), "rate_limited"),
        (http_error(500), "http_error"),
        (FakeResponse(b"{not json"), "invalid_response"),
        (FakeResponse({"data": {"id": "a/b", "endpoints": [{"tag": "x"}]}}), "incomplete_response"),
    ]
    for outcome, expected in cases:
        client = OpenRouterClient(
            settings,
            cache,
            now=lambda: clock[0],
            sleep=lambda _seconds: None,
            opener=FakeOpener([outcome]),
        )
        result = client.get_endpoints("a/b", allow_stale=True)
        assert result.source == "cache-stale"
        assert result.fallback_reason == expected

    offline = OpenRouterClient(
        settings,
        cache,
        offline=True,
        now=lambda: clock[0],
        opener=FakeOpener([]),
    )
    explicit = offline.get_endpoints("a/b", allow_stale=True)
    assert explicit.source == "cache-stale"
    assert explicit.fallback_reason is None


def _stale_cache_setup(env: IsolatedEnv, target: Path) -> tuple[list[float], ApiCache]:
    _write(target, _config_text())
    assert _run(env, target, FakeClient({MODEL: _two_endpoints()})).exit_code == 0
    clock = [1000.0]
    cache = ApiCache(
        env.paths.cache_dir,
        ttl_seconds=3600,
        now_fn=lambda: clock[0],
    )
    settings = _settings(ttl=3600)
    client = OpenRouterClient(
        settings,
        cache,
        now=lambda: clock[0],
        opener=FakeOpener(
            [
                FakeResponse(
                    _payload(
                        MODEL,
                        make_endpoint("venice/fp8", "Venice"),
                    )
                )
            ]
        ),
    )
    assert client.get_endpoints(MODEL).source == "network"
    clock[0] = 5000.0
    return clock, cache


def test_e6_offline_stale_requires_permission_and_allows_explicit_snapshot(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    clock, _cache_obj = _stale_cache_setup(isolated_env, target)
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    settings = _settings(ttl=3600)

    client = _real_client(
        isolated_env, settings, clock, FakeOpener([]), offline=True, no_cache=False
    )
    denied = _run(isolated_env, target, client, settings=settings)
    assert denied.exit_code == 1
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before

    client2 = _real_client(
        isolated_env, settings, clock, FakeOpener([]), offline=True, no_cache=False
    )
    allowed = _run(
        isolated_env,
        target,
        client2,
        settings=settings,
        options=UpdateOptions(allow_stale_cache=True),
    )
    assert allowed.exit_code == 0
    assert "Provider: Together" not in [v["id"] for v in _variants(target)]


@pytest.mark.parametrize(
    "outcome,expected_code",
    [
        (TimeoutError("timed out"), "timeout"),
        (http_error(429, headers={"Retry-After": "0"}), "rate_limited"),
        (FakeResponse(b"{not json"), "invalid_response"),
    ],
    ids=["timeout", "429", "damage"],
)
def test_e6_network_failure_with_stale_fallback_still_protects_variants(
    isolated_env: IsolatedEnv,
    outcome: Any,
    expected_code: str,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    clock, cache = _stale_cache_setup(isolated_env, target)
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    entry_before = cache.get(f"endpoints:{MODEL}")
    assert entry_before is not None
    settings = _settings(ttl=3600)
    client = _real_client(isolated_env, settings, clock, FakeOpener([outcome]))
    result = _run(
        isolated_env,
        target,
        client,
        settings=settings,
        options=UpdateOptions(allow_stale_cache=True),
    )
    assert result.exit_code == 1
    assert any(expected_code in failure for failure in result.failures)
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    entry_after = cache.get(f"endpoints:{MODEL}")
    assert entry_after is not None
    assert entry_after.fetched_at == entry_before.fetched_at
    assert entry_after.data == entry_before.data


def test_e6_empty_response_does_not_fall_back_to_stale(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    clock, cache = _stale_cache_setup(isolated_env, target)
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    entry_before = cache.get(f"endpoints:{MODEL}")
    settings = _settings(ttl=3600)
    client = _real_client(
        isolated_env,
        settings,
        clock,
        FakeOpener([FakeResponse({"data": {"id": MODEL, "endpoints": []}})]),
    )
    result = _run(
        isolated_env,
        target,
        client,
        settings=settings,
        options=UpdateOptions(allow_stale_cache=True),
    )
    assert result.exit_code == 0
    assert result.failures == []
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    entry_after = cache.get(f"endpoints:{MODEL}")
    assert entry_after is not None and entry_before is not None
    assert entry_after.fetched_at == entry_before.fetched_at


# --------------------------------------------------------------------------- #
# R3 · untrusted OpenRouter responses and cache
# --------------------------------------------------------------------------- #
def _raw_two_endpoints(model: str = MODEL) -> dict[str, Any]:
    return _payload(
        model,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _assert_state_model_unchanged(
    isolated_env: IsolatedEnv, target: Path, model: str, before: dict[str, Any]
) -> None:
    state_after = StateStore(isolated_env.paths, target).load()[0]
    assert state_after.models[model].to_json() == before


def test_r3_foreign_404_preserves_variants_and_state(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _prime_target(isolated_env, target)
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    model_state_before = StateStore(isolated_env.paths, target).load()[0].models[MODEL].to_json()
    settings = _settings(retries=0)
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([http_error(404, url=models_url())]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert any("404" in failure for failure in result.failures)
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    _assert_state_model_unchanged(isolated_env, target, MODEL, model_state_before)


@pytest.mark.parametrize("kind", ["invalid_length", "duplicate_keys"])
def test_r3_damaged_http_response_preserves_variants_and_state(
    isolated_env: IsolatedEnv,
    kind: str,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _prime_target(isolated_env, target)
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    model_state_before = StateStore(isolated_env.paths, target).load()[0].models[MODEL].to_json()
    only_venice = _payload(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
    )
    if kind == "invalid_length":
        response = FakeResponse(
            json.dumps(only_venice),
            headers={"Content-Type": "application/json", "Content-Length": "x"},
        )
    else:
        both_text = json.dumps(_raw_two_endpoints())
        duplicate = both_text[:-1] + ', "data": ' + json.dumps(only_venice["data"]) + "}"
        response = FakeResponse(duplicate)
    settings = _settings(retries=0)
    client = _real_client(isolated_env, settings, [1000.0], FakeOpener([response]))
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert result.failures
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    _assert_state_model_unchanged(isolated_env, target, MODEL, model_state_before)
    assert (
        ApiCache(
            isolated_env.paths.cache_dir,
            ttl_seconds=3600,
            now_fn=lambda: 1000.0,
        ).stats()["entries"]
        == 0
    )


def test_r3_whitespace_supported_parameters_preserve_variants_and_state(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _prime_target(isolated_env, target)
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    model_state_before = StateStore(isolated_env.paths, target).load()[0].models[MODEL].to_json()
    damaged = _payload(
        MODEL,
        make_endpoint(
            "venice/fp8",
            "Venice",
            prompt="0.000001",
            completion="0.000002",
            supported_parameters=["tools"],
        ),
        make_endpoint(
            "together/fp8",
            "Together",
            prompt="0.000002",
            completion="0.000001",
            supported_parameters=[" "],
        ),
    )
    settings = replace(_settings(retries=0), filters=Filters(require_tools=True))
    client = _real_client(isolated_env, settings, [1000.0], FakeOpener([FakeResponse(damaged)]))
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert any("incomplete" in failure for failure in result.failures)
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    _assert_state_model_unchanged(isolated_env, target, MODEL, model_state_before)


@pytest.mark.parametrize("kind", ["wrong_type", "legacy_empty"])
def test_r3_legacy_or_suspicious_cache_preserves_variants_and_state(
    isolated_env: IsolatedEnv,
    kind: str,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _prime_target(isolated_env, target)
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    model_state_before = StateStore(isolated_env.paths, target).load()[0].models[MODEL].to_json()
    clock = [1000.0]
    cache = ApiCache(
        isolated_env.paths.cache_dir,
        ttl_seconds=3600,
        now_fn=lambda: clock[0],
    )
    normalized = normalize_endpoints_payload(_raw_two_endpoints(), MODEL)
    if kind == "wrong_type":
        normalized["endpoints"][1]["supported_parameters"] = False
    else:
        normalized.pop("incomplete_fields")
        normalized["endpoints"][1]["supported_parameters"] = []
    assert cache.set(f"endpoints:{MODEL}", normalized) is True
    settings = replace(_settings(ttl=3600), filters=Filters(require_tools=True))
    client = _real_client(isolated_env, settings, clock, FakeOpener([]), offline=True)
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert result.failures
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    _assert_state_model_unchanged(isolated_env, target, MODEL, model_state_before)


def test_r3_catalog_fallback_protects_free_only_variants_and_state(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _prime_target(isolated_env, target)
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()
    model_state_before = StateStore(isolated_env.paths, target).load()[0].models[MODEL].to_json()
    clock = [1000.0]
    cache = ApiCache(
        isolated_env.paths.cache_dir,
        ttl_seconds=3600,
        now_fn=lambda: clock[0],
    )
    catalog = normalize_models_payload(
        make_models_payload([make_model_entry(MODEL, prompt="0", completion="0")])
    )
    assert cache.set("models", catalog) is True
    clock[0] = 5000.0
    settings = _settings(retries=0, ttl=3600)
    only_venice = _payload(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
    )
    client = OpenRouterClient(
        settings,
        cache,
        now=lambda: clock[0],
        sleep=lambda _seconds: None,
        opener=FakeOpener([http_error(503), FakeResponse(only_venice)]),
    )
    result = _run(
        isolated_env,
        target,
        client,
        settings=settings,
        options=UpdateOptions(free_only=True, allow_stale_cache=True),
    )
    assert result.exit_code == 1
    assert any("http_error" in failure for failure in result.failures)
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before
    _assert_state_model_unchanged(isolated_env, target, MODEL, model_state_before)


def test_r3_explicit_offline_stale_catalog_still_allows_update(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _prime_target(isolated_env, target)
    clock = [1000.0]
    cache = ApiCache(
        isolated_env.paths.cache_dir,
        ttl_seconds=3600,
        now_fn=lambda: clock[0],
    )
    catalog = normalize_models_payload(
        make_models_payload([make_model_entry(MODEL, prompt="0", completion="0")])
    )
    assert cache.set("models", catalog) is True
    only_venice = _payload(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
    )
    assert cache.set(
        f"endpoints:{MODEL}",
        normalize_endpoints_payload(only_venice, MODEL),
    )
    clock[0] = 5000.0
    settings = replace(_settings(ttl=3600), min_providers=1)
    client = _real_client(
        isolated_env, settings, clock, FakeOpener([]), offline=True, no_cache=False
    )
    result = _run(
        isolated_env,
        target,
        client,
        settings=settings,
        options=UpdateOptions(free_only=True, allow_stale_cache=True),
    )
    assert result.exit_code == 0
    assert result.applied is True
    assert "Provider: Together" not in [v["id"] for v in _variants(target)]
    state, _ = StateStore(isolated_env.paths, target).load()
    assert "Provider: Together" not in state.models[MODEL].variants


def test_r3_foreign_404_does_not_block_independent_model(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text([MODEL, MODEL2]))
    initial = {MODEL: _two_endpoints(MODEL), MODEL2: _two_endpoints(MODEL2)}
    assert _run(isolated_env, target, FakeClient(initial)).exit_code == 0
    model_before = copy.deepcopy(_variants(target, MODEL))
    state_before = StateStore(isolated_env.paths, target).load()[0].models[MODEL].to_json()
    updated_model2 = _payload(
        MODEL2,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
        make_endpoint("cheap/fp8", "Cheap", prompt="0.0000001", completion="0.0000001"),
    )
    settings = _settings(retries=0)
    settings = replace(settings, network=replace(settings.network, max_concurrency=1))
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([http_error(404, url=models_url()), FakeResponse(updated_model2)]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert _variants(target, MODEL) == model_before
    _assert_state_model_unchanged(isolated_env, target, MODEL, state_before)
    assert "Provider: Cheap" in [v["id"] for v in _variants(target, MODEL2)]
    state_after = StateStore(isolated_env.paths, target).load()[0]
    assert "Provider: Cheap" in state_after.models[MODEL2].variants


def test_r3_confirmed_404_still_removes_owned_variants_and_state(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _prime_target(isolated_env, target)
    settings = _settings(retries=0)
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([http_error(404, url=endpoints_url(MODEL))]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 0
    assert result.applied is True
    assert _variants(target) == []
    state, _ = StateStore(isolated_env.paths, target).load()
    assert MODEL not in state.models


# --------------------------------------------------------------------------- #
# Long-id collision completion
# --------------------------------------------------------------------------- #
def test_long_id_collision_reserves_space_for_numeric_suffix() -> None:
    long_provider = "Provider " + "X" * 120
    long_tag_prefix = "shared/" + "y" * 120
    endpoints = make_endpoints(
        "a/b",
        make_endpoint(f"{long_tag_prefix}1", long_provider, quantization="fp8"),
        make_endpoint(f"{long_tag_prefix}2", long_provider, quantization="fp8"),
        make_endpoint(f"{long_tag_prefix}3", long_provider, quantization="fp8"),
    )
    outcome: dict[str, Any] = {}

    def build() -> None:
        outcome["specs"] = build_variant_specs(endpoints, Settings())

    thread = threading.Thread(target=build, daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(5.0)
    assert not thread.is_alive(), "variant id generation did not finish within the time limit"
    assert time.monotonic() - started < 5.0
    specs = outcome["specs"]
    ids = [spec.id for spec in specs]
    assert len(ids) == 4  # three providers + Auto
    assert len(set(ids)) == len(ids)
    assert AUTO_VARIANT_ID in ids
    provider_labels = [spec.label for spec in specs if not spec.is_auto]
    assert all(len(label) <= 80 for label in provider_labels)
    assert any(label.endswith(" 2") for label in provider_labels)
