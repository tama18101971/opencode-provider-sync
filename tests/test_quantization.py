from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from conftest import (
    FakeClient,
    FakeOpener,
    FakeResponse,
    IsolatedEnv,
    make_endpoint,
    make_endpoints,
)
from opencode_provider_sync.api import OpenRouterClient, normalize_endpoints_payload
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import SettingsError
from opencode_provider_sync.providers import (
    endpoint_exclusion_reasons,
    filter_endpoints,
    quantization_bits,
)
from opencode_provider_sync.selection import plan_selection
from opencode_provider_sync.services import RunOverrides, effective_settings
from opencode_provider_sync.settings import (
    CacheSettings,
    Filters,
    NetworkSettings,
    Settings,
    parse_settings,
)
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import UpdateOptions, run_update
from opencode_provider_sync.variants import AUTO_VARIANT_ID

MODEL = "deepseek/test-model"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _endpoint(raw: Any = "fp8", *, tag: str = "p/tag", name: str = "P") -> Any:
    payload = make_endpoint(tag, name, quantization=raw)
    return make_endpoints("a/b", payload)[0]


def _table_endpoint(raw: Any, *, missing: bool = False, tag: str = "p/tag", name: str = "P") -> Any:
    payload = make_endpoint(tag, name, quantization=raw if isinstance(raw, str) else None)
    if missing:
        payload.pop("quantization")
    elif not isinstance(raw, str) and raw is not None:
        payload["quantization"] = raw
    return make_endpoints("a/b", payload)[0]


def _quant_reason_tokens(reasons: list[str]) -> tuple[str, ...]:
    tokens: list[str] = []
    if any("not in allowed list" in reason for reason in reasons):
        tokens.append("exact")
    if any("quant_low" in reason for reason in reasons):
        tokens.append("low")
    if any("quant_unknown" in reason for reason in reasons):
        tokens.append("unknown")
    return tuple(tokens)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("fp32", 32),
        ("FP32", 32),
        (" fp32 ", 32),
        ("fp16", 16),
        ("bf16", 16),
        ("BF16", 16),
        (" bf16 ", 16),
        ("fp8", 8),
        ("FP8", 8),
        ("mxfp8", 8),
        ("int8", 8),
        ("INT8", 8),
        ("q8", 8),
        ("Q8", 8),
        ("fp6", 6),
        ("int6", 6),
        ("q6", 6),
        ("fp4", 4),
        ("mxfp4", 4),
        ("nvfp4", 4),
        ("int4", 4),
        ("q4", 4),
        ("Q4", 4),
        ("int3", 3),
        ("q3", 3),
        ("int2", 2),
        ("q2", 2),
    ],
)
def test_quantization_bits_whitelist_and_normalization(raw: str, expected: int) -> None:
    assert quantization_bits(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "unknown",
        "Q4_K_M",
        "q4_k_m",
        "fp8+fp16",
        "fp8 fp16",
        "int8/fp8",
        "fp8/int8",
        "8",
        "fp80",
        "mxfp4x",
        "e4m3",
        "gptq",
        "awq",
        "fp8-e4m3",
        "fp8\nfp16",
    ],
)
def test_quantization_bits_unknown_and_mixed_formats(raw: str | None) -> None:
    assert quantization_bits(raw) is None


def test_quantization_bits_rejects_non_string_values() -> None:
    assert quantization_bits(cast(Any, 8)) is None
    assert quantization_bits(cast(Any, True)) is None
    assert quantization_bits(cast(Any, ["fp8"])) is None


@pytest.mark.parametrize(
    ("raw", "allowed", "minimum", "allow", "expected"),
    [
        ("Q2", [], 8, True, ("low",)),
        ("q4", ["Q4"], 8, False, ("low",)),
        ("Q8", [], 8, False, ()),
        ("FP8", ["fp8"], 8, False, ()),
        ("INT8", ["FP8"], 8, True, ("exact",)),
        ("FP16", [], 16, False, ()),
        ("bf16", ["fp16"], 8, False, ("exact",)),
        ("BF16", ["bf16"], 16, False, ()),
        ("fp32", [], 33, True, ("low",)),
        ("fp4", [], 4, False, ()),
        ("nvfp4", [], 4, False, ()),
        ("mxfp4", [], 4, False, ()),
        ("Q6", [], 7, True, ("low",)),
        ("INT6", [], 7, True, ("low",)),
        ("fp6", [], 7, True, ("low",)),
        ("int2", [], 4, False, ("low",)),
        ("Q3", [], 4, False, ("low",)),
        ("int3", [], 4, False, ("low",)),
        ("unknown", [], 0, False, ()),
        (None, [], 8, False, ("unknown",)),
        ("", [], 8, False, ("unknown",)),
        (123, [], 8, False, ("unknown",)),
        (None, ["unknown"], 8, True, ()),
        ("Q4_K_M", ["unknown"], 8, True, ("exact",)),
        ("fp8+fp16", [], 8, False, ("unknown",)),
        ("fp8+fp16", ["fp8+fp16"], 8, True, ()),
        (" fp8 ", ["fp8"], 8, False, ("exact",)),
        ("Q4", ["fp8"], 8, False, ("exact", "low")),
    ],
)
def test_section4_quantization_filter_table(
    raw: Any,
    allowed: list[str],
    minimum: int,
    allow: bool,
    expected: tuple[str, ...],
) -> None:
    endpoint = _table_endpoint(raw, missing=raw is None and not allowed)
    filters = Filters(
        quantizations=allowed,
        min_quantization_bits=minimum,
        allow_unknown_quantization=allow,
    )
    reasons = endpoint_exclusion_reasons(endpoint, filters)
    assert _quant_reason_tokens(reasons) == expected
    if expected:
        assert all(reason for reason in reasons)
    else:
        assert reasons == []


def test_exact_quantization_filter_keeps_legacy_reason_and_semantics() -> None:
    int8 = _endpoint("INT8")
    assert endpoint_exclusion_reasons(int8, Filters(quantizations=["fp8"])) == [
        "quantization 'int8' not in allowed list"
    ]
    spaced = _endpoint(" fp8 ")
    assert endpoint_exclusion_reasons(spaced, Filters(quantizations=["fp8"])) == [
        "quantization ' fp8 ' not in allowed list"
    ]
    unknown = _endpoint("unknown")
    assert endpoint_exclusion_reasons(unknown, Filters()) == []
    assert endpoint_exclusion_reasons(unknown, Filters(quantizations=["unknown"])) == []
    assert endpoint_exclusion_reasons(unknown, Filters(quantizations=["fp8"])) == [
        "quantization 'unknown' not in allowed list"
    ]


def test_fp8_int8_and_fp16_bf16_equal_only_by_bit_width() -> None:
    assert quantization_bits("FP8") == quantization_bits("INT8") == 8
    assert quantization_bits("FP16") == quantization_bits("BF16") == 16

    int8 = _endpoint("INT8")
    assert endpoint_exclusion_reasons(int8, Filters(quantizations=["fp8"])) == [
        "quantization 'int8' not in allowed list"
    ]
    assert endpoint_exclusion_reasons(int8, Filters(min_quantization_bits=8)) == []

    bf16 = _endpoint("BF16")
    assert endpoint_exclusion_reasons(bf16, Filters(quantizations=["fp16"])) == [
        "quantization 'bf16' not in allowed list"
    ]
    assert endpoint_exclusion_reasons(bf16, Filters(min_quantization_bits=16)) == []


def test_allow_unknown_does_not_bypass_exact_or_low_known_formats() -> None:
    q4 = _endpoint("Q4")
    filters = Filters(
        quantizations=["fp8"],
        min_quantization_bits=8,
        allow_unknown_quantization=True,
    )
    reasons = endpoint_exclusion_reasons(q4, filters)
    assert _quant_reason_tokens(reasons) == ("exact", "low")

    int8 = _endpoint("INT8")
    reasons = endpoint_exclusion_reasons(
        int8,
        Filters(
            quantizations=["fp8"],
            min_quantization_bits=8,
            allow_unknown_quantization=True,
        ),
    )
    assert _quant_reason_tokens(reasons) == ("exact",)


def test_endpoint_diagnostic_codes_raw_and_reason_accumulation() -> None:
    settings = replace(
        Settings(),
        min_providers=1,
        filters=Filters(
            quantizations=["fp8"],
            min_quantization_bits=8,
            allow_unknown_quantization=False,
        ),
    )
    q4 = _endpoint("Q4")
    mixed = _endpoint("fp8+fp16", tag="mixed/tag", name="Mixed")
    missing = _table_endpoint(None, missing=True, tag="missing/tag", name="Missing")
    plan = plan_selection(
        [q4, mixed, missing],
        settings,
        model_key="a/b",
        model_reasoning=None,
    )
    by_tag = {diag.endpoint.tag: diag for diag in plan.diagnostics}

    q4_diag = by_tag["p/tag"]
    assert q4_diag.endpoint.quantization == "Q4"
    assert q4_diag.filter_ok is False
    assert q4_diag.filter_reasons == (
        "quantization 'q4' not in allowed list (quant_exact)",
        "quant_low(actual=4,minimum=8): quantization 'Q4' is below min_quantization_bits=8",
    )
    assert q4_diag.filter_codes == (
        "quant_exact",
        "quant_low(actual=4,minimum=8)",
    )

    mixed_diag = by_tag["mixed/tag"]
    assert mixed_diag.endpoint.quantization == "fp8+fp16"
    assert any("quant_unknown(minimum=8)" in reason for reason in mixed_diag.filter_reasons)
    assert any("'fp8+fp16'" in reason for reason in mixed_diag.filter_reasons)
    assert any("quant_exact" in reason for reason in mixed_diag.filter_reasons)
    assert mixed_diag.filter_codes == (
        "quant_exact",
        "quant_unknown(minimum=8)",
    )

    missing_diag = by_tag["missing/tag"]
    assert missing_diag.endpoint.quantization is None
    assert any("quant_exact" in reason for reason in missing_diag.filter_reasons)
    assert any("quant_unknown(minimum=8)" in reason for reason in missing_diag.filter_reasons)
    assert missing_diag.filter_codes == (
        "quant_exact",
        "quant_unknown(minimum=8)",
    )


def test_missing_null_empty_and_number_quantization_are_unknown() -> None:
    settings = replace(
        Settings(),
        min_providers=1,
        filters=Filters(min_quantization_bits=8, allow_unknown_quantization=False),
    )
    endpoints = [
        _table_endpoint(None, missing=True, tag="missing/tag", name="Missing"),
        _table_endpoint(None, tag="null/tag", name="Null"),
        _table_endpoint("", tag="empty/tag", name="Empty"),
        _table_endpoint(123, tag="number/tag", name="Number"),
    ]
    for endpoint in endpoints:
        assert endpoint.quantization is None
    plan = plan_selection(endpoints, settings, model_key="a/b", model_reasoning=None)
    assert len(plan.filtered) == 0
    for diag in plan.diagnostics:
        assert diag.filter_ok is False
        assert _quant_reason_tokens(list(diag.filter_reasons)) == ("unknown",)
        assert "quant_unknown(minimum=8)" in diag.filter_reasons[0]


def test_missing_raw_is_diagnosed_without_inventing_value_and_control_chars_are_safe() -> None:
    settings = replace(
        Settings(),
        min_providers=1,
        filters=Filters(min_quantization_bits=8, allow_unknown_quantization=False),
    )
    missing = _table_endpoint(None, missing=True)
    assert missing.quantization is None
    missing_plan = plan_selection([missing], settings, model_key="a/b", model_reasoning=None)
    missing_reason = missing_plan.diagnostics[0].filter_reasons[0]
    assert "quant_unknown(minimum=8)" in missing_reason
    assert "missing" in missing_reason
    assert "None" not in missing_reason

    unsafe_raw = "Q4\nforged\traw"
    unsafe = _endpoint(unsafe_raw, tag="unsafe/tag", name="Unsafe")
    unsafe_plan = plan_selection([unsafe], settings, model_key="a/b", model_reasoning=None)
    unsafe_reason = unsafe_plan.diagnostics[0].filter_reasons[0]
    assert unsafe.quantization == unsafe_raw
    assert "\n" not in unsafe_reason
    assert "\t" not in unsafe_reason
    assert "Q4" in unsafe_reason


def test_quantization_settings_defaults_parse_and_overrides() -> None:
    defaults = parse_settings({})
    assert defaults.filters.min_quantization_bits == 0
    assert defaults.filters.allow_unknown_quantization is False
    assert Filters() == Filters(min_quantization_bits=0, allow_unknown_quantization=False)

    parsed = parse_settings(
        {
            "filters": {"min_quantization_bits": 33, "allow_unknown_quantization": True},
            "model_overrides": {
                MODEL: {
                    "filters": {
                        "min_quantization_bits": 0,
                        "allow_unknown_quantization": False,
                    }
                },
                "other/model": {"filters": {"min_quantization_bits": 6}},
                "only-false": {"filters": {"allow_unknown_quantization": False}},
            },
        }
    )
    assert parsed.filters.min_quantization_bits == 33
    assert parsed.filters.allow_unknown_quantization is True

    cancelled = parsed.for_model(MODEL)
    assert cancelled.filters.min_quantization_bits == 0
    assert cancelled.filters.allow_unknown_quantization is False

    other = parsed.for_model("other/model")
    assert other.filters.min_quantization_bits == 6
    assert other.filters.allow_unknown_quantization is True

    only_false = parsed.for_model("only-false")
    assert only_false.filters.min_quantization_bits == 33
    assert only_false.filters.allow_unknown_quantization is False

    inherited = parsed.for_model("inherited/model")
    assert inherited.filters.min_quantization_bits == 33
    assert inherited.filters.allow_unknown_quantization is True


@pytest.mark.parametrize(
    "data",
    [
        {"filters": {"min_quantization_bits": -1}},
        {"filters": {"min_quantization_bits": True}},
        {"filters": {"min_quantization_bits": 1.5}},
        {"filters": {"min_quantization_bits": "8"}},
        {"filters": {"allow_unknown_quantization": "true"}},
        {"filters": {"allow_unknown_quantization": 1}},
        {"filters": {"allow_unknown_quantization": 0}},
        {"model_overrides": {MODEL: {"filters": {"min_quantization_bits": -1}}}},
        {"model_overrides": {MODEL: {"filters": {"min_quantization_bits": True}}}},
        {"model_overrides": {MODEL: {"filters": {"min_quantization_bits": 1.5}}}},
        {"model_overrides": {MODEL: {"filters": {"min_quantization_bits": "8"}}}},
        {"model_overrides": {MODEL: {"filters": {"allow_unknown_quantization": "false"}}}},
        {"model_overrides": {MODEL: {"filters": {"allow_unknown_quantization": 1}}}},
    ],
)
def test_invalid_quantization_settings_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(SettingsError):
        parse_settings(data)


def test_effective_settings_cli_overrides_zero_and_false_once() -> None:
    settings = parse_settings(
        {
            "exclude_providers": ["global"],
            "filters": {"min_quantization_bits": 8, "allow_unknown_quantization": True},
            "model_overrides": {
                MODEL: {
                    "exclude_providers": ["override"],
                    "filters": {
                        "min_quantization_bits": 6,
                        "allow_unknown_quantization": False,
                    },
                }
            },
        }
    )
    inherited = effective_settings(settings, MODEL, MODEL, RunOverrides())
    assert inherited.filters.min_quantization_bits == 6
    assert inherited.filters.allow_unknown_quantization is False
    assert inherited.exclude_providers == ["override"]

    cli_zero = effective_settings(
        settings,
        MODEL,
        MODEL,
        RunOverrides(
            min_quantization_bits=0,
            allow_unknown_quantization=False,
            exclude_providers=("cli",),
        ),
    )
    assert cli_zero.filters.min_quantization_bits == 0
    assert cli_zero.filters.allow_unknown_quantization is False
    assert cli_zero.exclude_providers == ["override", "cli"]

    cli_true = effective_settings(
        settings,
        MODEL,
        MODEL,
        RunOverrides(allow_unknown_quantization=True),
    )
    assert cli_true.filters.min_quantization_bits == 6
    assert cli_true.filters.allow_unknown_quantization is True

    global_cancelled = effective_settings(
        settings,
        "other/model",
        "other/model",
        RunOverrides(min_quantization_bits=0, allow_unknown_quantization=False),
    )
    assert global_cancelled.filters.min_quantization_bits == 0
    assert global_cancelled.filters.allow_unknown_quantization is False
    assert settings.filters.min_quantization_bits == 8
    assert settings.filters.allow_unknown_quantization is True


def test_min_bits_above_known_max_is_accepted_and_warns_empty_result() -> None:
    settings = parse_settings({"min_providers": 1, "filters": {"min_quantization_bits": 33}})
    assert settings.filters.min_quantization_bits == 33
    endpoints = make_endpoints(
        "a/b",
        make_endpoint("p/fp32", "P", quantization="fp32"),
        make_endpoint("q/unknown", "Q", quantization="unknown"),
    )
    plan = plan_selection(endpoints, settings, model_key="a/b", model_reasoning=None)
    assert plan.filtered == []
    assert any("33" in warning and "empty" in warning.casefold() for warning in plan.warnings)


def test_old_toml_without_new_fields_keeps_previous_filter_results() -> None:
    old = parse_settings(
        {
            "min_providers": 1,
            "filters": {"quantizations": ["fp8"]},
        }
    )
    assert old.filters.min_quantization_bits == 0
    assert old.filters.allow_unknown_quantization is False
    endpoints = make_endpoints(
        "a/b",
        make_endpoint("fp8/fp8", "FP8", quantization="fp8"),
        make_endpoint("int8/fp8", "INT8", quantization="INT8"),
        make_endpoint("q4/fp8", "Q4", quantization="Q4"),
        make_endpoint("unknown/fp8", "Unknown", quantization="unknown"),
    )
    assert [ep.tag for ep in filter_endpoints(endpoints, old.filters)] == ["fp8/fp8"]
    reasons = {
        ep.tag: endpoint_exclusion_reasons(ep, old.filters)
        for ep in endpoints
        if ep.tag != "fp8/fp8"
    }
    assert reasons["int8/fp8"] == ["quantization 'int8' not in allowed list"]
    assert reasons["q4/fp8"] == ["quantization 'q4' not in allowed list"]
    assert reasons["unknown/fp8"] == ["quantization 'unknown' not in allowed list"]


def test_auto_variant_body_not_constrained_by_local_quantization_filters() -> None:
    settings = replace(
        Settings(),
        min_providers=1,
        filters=Filters(min_quantization_bits=8, allow_unknown_quantization=False),
    )
    endpoints = make_endpoints(
        "a/b",
        make_endpoint("q4/fp8", "Q4", quantization="Q4"),
        make_endpoint("fp8/fp8", "FP8", quantization="FP8"),
    )
    plan = plan_selection(endpoints, settings, model_key="a/b", model_reasoning=None)
    auto = [spec for spec in plan.specs if spec.is_auto]
    assert [spec.id for spec in plan.specs] == ["Provider: FP8", AUTO_VARIANT_ID]
    assert len(auto) == 1
    assert auto[0].body == {"provider": {"sort": "price"}}


# --------------------------------------------------------------------------- #
# E5 and V2 integration scenarios with real normalized metadata/cache
# --------------------------------------------------------------------------- #
def _config_text(*, user_variant: bool = False) -> str:
    variants = ', "variants": [{"id": "high", "body": {"mine": true}}]' if user_variant else ""
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{MODEL}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{{variants[2:] if variants else ""}}}\n'
        "  }}},\n"
        '  "theme": "my-theme"\n'
        "}\n"
    )


def _settings(*, ttl: int = 3600) -> Settings:
    return replace(
        Settings(),
        cache=CacheSettings(enabled=True, ttl_seconds=ttl),
        network=NetworkSettings(
            timeout_seconds=5.0,
            retries=0,
            backoff_base_seconds=0.0,
            backoff_max_seconds=0.0,
            max_concurrency=2,
        ),
    )


def _payload(model_id: str, *endpoints: dict[str, Any]) -> dict[str, Any]:
    return {"data": {"id": model_id, "endpoints": [copy.deepcopy(e) for e in endpoints]}}


def _real_client(
    env: IsolatedEnv,
    settings: Settings,
    clock: list[float],
    opener: FakeOpener,
    *,
    offline: bool = False,
) -> OpenRouterClient:
    cache = ApiCache(
        env.paths.cache_dir,
        ttl_seconds=settings.cache.ttl_seconds,
        enabled=settings.cache.enabled,
        now_fn=lambda: clock[0],
    )
    return OpenRouterClient(
        settings,
        cache,
        offline=offline,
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
) -> Any:
    return run_update(
        target,
        "test",
        settings or Settings(),
        options or UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=client,
    )


def _state_file(env: IsolatedEnv, target: Path) -> Path:
    return StateStore(env.paths, target).path


def _variants(target: Path) -> list[dict[str, Any]]:
    doc = ConfigDocument.load(target)
    value = doc.openrouter_models_v2()[MODEL].get("variants", [])
    return list(value) if isinstance(value, list) else []


def test_e5_missing_quantization_metadata_with_min_bits_protects_variants_and_state(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text(user_variant=True))
    initial = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", quantization="fp8"),
        make_endpoint("together/fp8", "Together", quantization="fp8"),
    )
    first = _run(
        isolated_env,
        target,
        FakeClient({MODEL: initial}),
        settings=_settings(),
    )
    assert first.exit_code == 0
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()

    damaged = []
    for tag, name in (("venice/fp8", "Venice"), ("together/fp8", "Together")):
        item = make_endpoint(tag, name, quantization="fp8")
        item.pop("quantization")
        damaged.append(item)
    settings = replace(
        _settings(),
        filters=Filters(min_quantization_bits=8, allow_unknown_quantization=False),
    )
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


def test_e5_missing_only_uptime_does_not_block_min_bits_filtering(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    low = make_endpoint("low/fp8", "Low", quantization="Q4")
    good = make_endpoint("good/fp8", "Good", quantization="FP8")
    low.pop("uptime_last_1d")
    good.pop("uptime_last_1d")
    settings = replace(
        _settings(),
        min_providers=1,
        filters=Filters(min_quantization_bits=8, allow_unknown_quantization=False),
    )
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener([FakeResponse(_payload(MODEL, low, good))]),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 0
    assert [variant["id"] for variant in _variants(target)] == [
        "Provider: Good",
        AUTO_VARIANT_ID,
    ]


def test_e5_unknown_quantization_is_valid_data_and_filters_work_without_heuristics(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text(user_variant=True))
    initial = make_endpoints(
        MODEL,
        make_endpoint("low/fp8", "Low", quantization="Q4"),
        make_endpoint("good/fp8", "Good", quantization="FP8"),
    )
    first = _run(isolated_env, target, FakeClient({MODEL: initial}), settings=_settings())
    assert first.exit_code == 0
    assert [variant["id"] for variant in _variants(target)] == [
        "high",
        "Provider: Good",
        "Provider: Low",
        AUTO_VARIANT_ID,
    ]

    settings = replace(
        _settings(),
        min_providers=1,
        filters=Filters(min_quantization_bits=8, allow_unknown_quantization=False),
    )
    client = _real_client(
        isolated_env,
        settings,
        [1000.0],
        FakeOpener(
            [
                FakeResponse(
                    _payload(
                        MODEL,
                        make_endpoint("low/fp8", "Low", quantization="Q4"),
                        make_endpoint("good/fp8", "Good", quantization="FP8"),
                    )
                )
            ]
        ),
    )
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 0
    variants = _variants(target)
    assert [variant["id"] for variant in variants] == [
        "high",
        "Provider: Good",
        AUTO_VARIANT_ID,
    ]
    auto = next(variant for variant in variants if variant["id"] == AUTO_VARIANT_ID)
    assert auto["body"] == {"provider": {"sort": "price"}}


def test_old_cache_missing_quantization_with_min_bits_is_protected(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text(user_variant=True))
    initial = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", quantization="fp8"),
        make_endpoint("together/fp8", "Together", quantization="fp8"),
    )
    first = _run(isolated_env, target, FakeClient({MODEL: initial}), settings=_settings())
    assert first.exit_code == 0
    config_before = target.read_bytes()
    state_before = _state_file(isolated_env, target).read_bytes()

    clock = [1000.0]
    cache = ApiCache(
        isolated_env.paths.cache_dir,
        ttl_seconds=3600,
        now_fn=lambda: clock[0],
    )
    raw = _payload(
        MODEL,
        make_endpoint("venice/fp8", "Venice", quantization="fp8"),
        make_endpoint("together/fp8", "Together", quantization="fp8"),
    )
    old_normalized = normalize_endpoints_payload(raw, MODEL)
    old_normalized.pop("incomplete_fields")
    for item in old_normalized["endpoints"]:
        item.pop("quantization")
    assert cache.set(f"endpoints:{MODEL}", old_normalized) is True

    settings = replace(
        _settings(),
        filters=Filters(min_quantization_bits=8, allow_unknown_quantization=False),
    )
    client = _real_client(isolated_env, settings, clock, FakeOpener([]), offline=True)
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 1
    assert any("incomplete" in failure for failure in result.failures)
    assert target.read_bytes() == config_before
    assert _state_file(isolated_env, target).read_bytes() == state_before


def test_old_cache_with_known_quantization_filters_normally(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    initial = make_endpoints(
        MODEL,
        make_endpoint("low/fp8", "Low", quantization="Q4"),
        make_endpoint("good/fp8", "Good", quantization="FP8"),
    )
    first = _run(isolated_env, target, FakeClient({MODEL: initial}), settings=_settings())
    assert first.exit_code == 0

    clock = [1000.0]
    cache = ApiCache(
        isolated_env.paths.cache_dir,
        ttl_seconds=3600,
        now_fn=lambda: clock[0],
    )
    raw = _payload(
        MODEL,
        make_endpoint("low/fp8", "Low", quantization="Q4"),
        make_endpoint("good/fp8", "Good", quantization="FP8"),
    )
    old_normalized = normalize_endpoints_payload(raw, MODEL)
    old_normalized.pop("incomplete_fields")
    assert cache.set(f"endpoints:{MODEL}", old_normalized) is True

    settings = replace(
        _settings(),
        min_providers=1,
        filters=Filters(min_quantization_bits=8, allow_unknown_quantization=False),
    )
    client = _real_client(isolated_env, settings, clock, FakeOpener([]), offline=True)
    result = _run(isolated_env, target, client, settings=settings)
    assert result.exit_code == 0
    assert [variant["id"] for variant in _variants(target)] == [
        "Provider: Good",
        AUTO_VARIANT_ID,
    ]
