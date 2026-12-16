from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints, make_model_info
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import SettingsError
from opencode_provider_sync.providers import ModelReasoning
from opencode_provider_sync.settings import (
    parse_settings,
)
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import UpdateOptions, run_update

MODEL = "deepseek/deepseek-v4.1-flash-1214"
MODEL2 = "qwen/test-model-2"


def _base_mapping() -> dict:
    return {
        "max_providers": 6,
        "max_variants": 12,
        "sort": "request_cost",
        "always_include_providers": ["fireworks/spot"],
        "filters": {
            "min_context": 524288,
            "require_tools": True,
            "require_reasoning": True,
            "include_unavailable": False,
        },
        "cost": {"input_tokens": 50000, "output_tokens": 10000},
        "reasoning": {"mode": "fixed", "default_effort": "high", "unsupported_policy": "skip"},
        "routing": {"allow_fallbacks": False, "include_auto_variant": True},
        "cache": {"enabled": True, "ttl_hours": 6.0, "allow_stale_updates": False},
        "backups": {"keep": 10},
        "model_overrides": {
            MODEL: {
                "max_providers": 5,
                "always_include_providers": ["fireworks/spot"],
                "filters": {"min_context": 1000000, "require_reasoning": True},
                "reasoning": {"mode": "matrix", "efforts": ["high", "max"]},
            }
        },
    }


def test_effective_settings_inherit_and_override_nested_sections() -> None:
    settings = parse_settings(_base_mapping())
    effective = settings.for_model(MODEL)
    assert effective.max_providers == 5
    assert effective.max_variants == 12
    assert effective.sort == "request_cost"
    assert effective.always_include_providers == ["fireworks/spot"]
    assert effective.filters.min_context == 1000000
    assert effective.filters.require_tools is True
    assert effective.filters.require_reasoning is True
    assert effective.filters.include_unavailable is False
    assert effective.cost.input_tokens == 50000
    assert effective.cost.output_tokens == 10000
    assert effective.routing.allow_fallbacks is False
    assert effective.routing.include_auto_variant is True
    assert effective.reasoning.mode == "matrix"
    assert effective.reasoning.default_effort == "high"
    assert effective.reasoning.efforts == ["high", "max"]
    assert effective.reasoning.unsupported_policy == "skip"
    assert effective.model_overrides == {}
    # Unknown models inherit global settings unchanged.
    inherited = settings.for_model("other/model")
    assert inherited.max_providers == 6
    assert inherited.reasoning.mode == "fixed"
    assert inherited.filters.min_context == 524288


def test_partial_override_only_changes_specified_fields() -> None:
    settings = parse_settings(
        {
            "max_providers": 6,
            "sort": "name",
            "model_overrides": {MODEL: {"max_providers": 2}},
        }
    )
    effective = settings.for_model(MODEL)
    assert effective.max_providers == 2
    assert effective.sort == "name"
    assert effective.max_variants == 0
    assert effective.filters == settings.filters
    assert effective.reasoning == settings.reasoning


def test_list_overrides_replace_and_empty_list_clears() -> None:
    settings = parse_settings(
        {
            "exclude_providers": ["bad"],
            "preferred_providers": ["venice", "together"],
            "always_include_providers": ["fireworks/spot"],
            "filters": {
                "include_providers": ["venice"],
                "require_parameters": ["tools", "reasoning"],
                "quantizations": ["fp8"],
            },
            "model_overrides": {
                MODEL: {
                    "include_providers": [],
                    "exclude_providers": [],
                    "preferred_providers": [],
                    "always_include_providers": [],
                    "filters": {
                        "require_parameters": [],
                        "quantizations": [],
                    },
                }
            },
        }
    )
    effective = settings.for_model(MODEL)
    assert effective.filters.include_providers == []
    assert effective.exclude_providers == []
    assert effective.preferred_providers == []
    assert effective.always_include_providers == []
    assert effective.filters.require_parameters == []
    assert effective.filters.quantizations == []

    replaced = parse_settings(
        {
            "exclude_providers": ["bad"],
            "preferred_providers": ["venice"],
            "always_include_providers": ["a"],
            "model_overrides": {
                MODEL: {
                    "exclude_providers": ["other"],
                    "preferred_providers": ["together"],
                    "always_include_providers": ["b", "c"],
                    "include_providers": ["x"],
                }
            },
        }
    ).for_model(MODEL)
    assert replaced.exclude_providers == ["other"]
    assert replaced.preferred_providers == ["together"]
    assert replaced.always_include_providers == ["b", "c"]
    assert replaced.filters.include_providers == ["x"]


def test_filters_include_providers_can_be_overridden_inside_filters() -> None:
    settings = parse_settings(
        {
            "filters": {"include_providers": ["a"]},
            "model_overrides": {MODEL: {"filters": {"include_providers": ["b", "c"]}}},
        }
    )
    assert settings.for_model(MODEL).filters.include_providers == ["b", "c"]


def test_multiple_models_with_different_settings_and_alias_lookup() -> None:
    settings = parse_settings(
        {
            "max_providers": 6,
            "model_overrides": {
                MODEL: {"max_providers": 3, "sort": "name"},
                "alias-model": {"max_providers": 4, "sort": "output"},
            },
        }
    )
    first = settings.for_model(MODEL)
    second = settings.for_model("alias-model")
    assert (first.max_providers, first.sort) == (3, "name")
    assert (second.max_providers, second.sort) == (4, "output")
    # Matching by API model id when the config key is an alias.
    alias_by_api = settings.for_model("my-alias", MODEL)
    assert alias_by_api.max_providers == 3
    with pytest.raises(SettingsError, match="conflicting"):
        settings.for_model(MODEL, "alias-model")


@pytest.mark.parametrize(
    "data",
    [
        {"model_overrides": "not-a-table"},
        {"model_overrides": {"": {"max_providers": 1}}},
        {"model_overrides": {MODEL: "not-a-table"}},
        {"model_overrides": {MODEL: {"unknown": 1}}},
        {"model_overrides": {MODEL: {"max_providers": -1}}},
        {"model_overrides": {MODEL: {"max_providers": True}}},
        {"model_overrides": {MODEL: {"max_variants": -1}}},
        {"model_overrides": {MODEL: {"sort": "fastest"}}},
        {"model_overrides": {MODEL: {"exclude_providers": "x"}}},
        {"model_overrides": {MODEL: {"filters": {"unknown": 1}}}},
        {"model_overrides": {MODEL: {"filters": {"require_tools": 1}}}},
        {"model_overrides": {MODEL: {"cost": {"input_tokens": -1}}}},
        {"model_overrides": {MODEL: {"routing": {"allow_fallbacks": "no"}}}},
        {"model_overrides": {MODEL: {"reasoning": {"mode": "bad"}}}},
        {"model_overrides": {MODEL: {"reasoning": {"efforts": []}}}},
        {"model_overrides": {MODEL: {"reasoning": {"default_effort": "turbo"}}}},
        {
            "model_overrides": {
                MODEL: {"include_providers": ["a"], "filters": {"include_providers": ["b"]}}
            }
        },
        {"max_providers": -1},
        {"max_variants": -1},
        {"always_include_providers": "x"},
        {"reasoning": {"efforts": []}},
    ],
)
def test_invalid_model_override_settings_rejected(data: dict) -> None:
    with pytest.raises(SettingsError):
        parse_settings(data)


def test_settings_override_defaults_and_empty_reasoning_efforts_rejected() -> None:
    settings = parse_settings({})
    assert settings.max_providers == 0
    assert settings.max_variants == 0
    assert settings.always_include_providers == []
    assert settings.reasoning.mode == "disabled"
    assert settings.reasoning.default_effort == "high"
    assert settings.reasoning.efforts == ["low", "high", "max"]
    assert settings.reasoning.unsupported_policy == "skip"
    assert settings.model_overrides == {}
    with pytest.raises(SettingsError, match="at least one effort"):
        parse_settings({"reasoning": {"mode": "matrix", "efforts": []}})


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _variants(target: Path, model: str) -> list[dict]:
    doc = ConfigDocument.load(target)
    value = doc.openrouter_models_v2().get(model, {}).get("variants", [])
    return list(value) if isinstance(value, list) else []


def test_update_applies_per_model_overrides_and_removal_restores_global(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{}},\n'
        f'    "{MODEL2}": {{}}\n'
        "  }}}\n"
        "}\n",
    )
    first_eps = make_endpoints(
        MODEL,
        make_endpoint("cheap/fp8", "Cheap", prompt="0.0000001", completion="0.0000001"),
        make_endpoint("expensive/fp8", "Expensive", prompt="0.000003", completion="0.000003"),
        make_endpoint("mid/fp8", "Mid", prompt="0.000001", completion="0.000002"),
    )
    second_eps = make_endpoints(
        MODEL2,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )
    reasoning = ModelReasoning(
        efforts_specified=True,
        supported_efforts=("high", "max", "low"),
        default_effort="high",
    )
    settings = parse_settings(
        {
            "sort": "name",
            "max_providers": 0,
            "model_overrides": {
                MODEL: {
                    "max_providers": 2,
                    "always_include_providers": ["Expensive"],
                    "reasoning": {"mode": "fixed", "default_effort": "high"},
                }
            },
        }
    )
    client = FakeClient(
        {MODEL: first_eps, MODEL2: second_eps},
        models=[make_model_info(MODEL, reasoning=reasoning)],
    )
    result = run_update(
        target,
        "test",
        settings,
        UpdateOptions(),
        isolated_env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=client,
    )
    assert result.exit_code == 0
    # NAME sort would pick Cheap, Expensive first; mid excluded by max_providers,
    # Auto excluded? max_providers=2, selected Cheap+Expensive, auto still added.
    assert [v["id"] for v in _variants(target, MODEL)] == [
        "Provider: Cheap | High",
        "Provider: Expensive | High",
        "Provider: Auto (OpenRouter) | High",
    ]
    # Second model inherits global disabled reasoning and unlimited providers.
    assert [v["id"] for v in _variants(target, MODEL2)] == [
        "Provider: Together",
        "Provider: Venice",
        "Provider: Auto (OpenRouter)",
    ]

    # Removing the per-model override reverts the model to global settings.
    global_settings = replace(settings, model_overrides={})
    result2 = run_update(
        target,
        "test",
        global_settings,
        UpdateOptions(),
        isolated_env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=FakeClient({MODEL: first_eps, MODEL2: second_eps}),
    )
    assert result2.exit_code == 0
    assert [v["id"] for v in _variants(target, MODEL)] == [
        "Provider: Cheap",
        "Provider: Expensive",
        "Provider: Mid",
        "Provider: Auto (OpenRouter)",
    ]
    state, _ = StateStore(isolated_env.paths, target).load()
    assert "Provider: Cheap | High" not in state.models[MODEL].variants


def test_cost_and_routing_overrides_change_sorting_and_body() -> None:
    settings = parse_settings(
        {
            "cost": {"input_tokens": 1, "output_tokens": 1},
            "routing": {"allow_fallbacks": False, "include_auto_variant": True},
            "model_overrides": {
                MODEL: {
                    "cost": {"input_tokens": 1000000},
                    "routing": {"allow_fallbacks": True, "include_auto_variant": False},
                }
            },
        }
    )
    effective = settings.for_model(MODEL)
    assert effective.cost.input_tokens == 1000000
    assert effective.cost.output_tokens == 1
    assert effective.routing.allow_fallbacks is True
    assert effective.routing.include_auto_variant is False
