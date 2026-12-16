from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints, make_model_info
from opencode_provider_sync.api import models_from_normalized, normalize_models_payload
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import NetworkError, SettingsError
from opencode_provider_sync.providers import (
    SUPPORT_SUPPORTED,
    SUPPORT_UNKNOWN,
    SUPPORT_UNSUPPORTED,
    ModelReasoning,
    endpoint_effort_support,
    model_effort_support,
)
from opencode_provider_sync.settings import ReasoningSettings, Settings, parse_settings
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import UpdateOptions, run_update

MODEL = "deepseek/test-model"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config_text() -> str:
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{MODEL}",\n'
        '  "theme": "my-theme"\n'
        "}\n"
    )


def _variants(target: Path) -> list[dict]:
    doc = ConfigDocument.load(target)
    value = doc.openrouter_models_v2().get(MODEL, {}).get("variants", [])
    return list(value) if isinstance(value, list) else []


def _reasoning(
    efforts: tuple[str, ...] = ("max", "high", "low", "none"),
    *,
    mandatory: bool = False,
) -> ModelReasoning:
    return ModelReasoning(
        efforts_specified=True,
        supported_efforts=efforts,
        mandatory=mandatory,
        default_effort="high",
        default_enabled=True,
    )


def _endpoints(model: str = MODEL) -> list:
    return make_endpoints(
        model,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _models(model: str = MODEL, reasoning: ModelReasoning | None = None) -> list:
    return [make_model_info(model, reasoning=reasoning)]


def _run(
    env: IsolatedEnv,
    target: Path,
    client: FakeClient,
    settings: Settings,
    *,
    options: UpdateOptions | None = None,
):
    return run_update(
        target,
        "test",
        settings,
        options or UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=client,
    )


def test_disabled_mode_preserves_v010_behaviour_and_does_not_fetch_models(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    client = FakeClient({MODEL: _endpoints()})
    result = _run(isolated_env, target, client, Settings())
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert ids == [
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    assert all("settings" not in v for v in _variants(target))
    assert client.model_calls == 0


def test_fixed_mode_creates_provider_and_auto_reasoning_variants(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="high"))
    client = FakeClient({MODEL: _endpoints()}, models=_models(reasoning=_reasoning()))
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    variants = _variants(target)
    assert [v["id"] for v in variants] == [
        "Provider: Venice | High",
        "Provider: Together | High",
        "Provider: Auto (OpenRouter) | High",
    ]
    assert variants[0]["settings"] == {"reasoning": {"effort": "high"}}
    assert variants[0]["body"] == {"provider": {"only": ["venice/fp8"], "allow_fallbacks": False}}
    assert variants[1]["settings"] == {"reasoning": {"effort": "high"}}
    assert variants[2]["settings"] == {"reasoning": {"effort": "high"}}
    assert variants[2]["body"] == {"provider": {"sort": "price", "require_parameters": True}}
    assert result.selected_endpoints == 2
    assert result.reasoning_variants == 2
    assert result.auto_variants == 1
    state, _ = StateStore(isolated_env.paths, target).load()
    assert set(state.models[MODEL].variants) == {
        "Provider: Venice | High",
        "Provider: Together | High",
        "Provider: Auto (OpenRouter) | High",
    }

    # Idempotent rerun.
    before_bytes = target.read_bytes()
    before_state = StateStore(isolated_env.paths, target).path.read_bytes()
    second = _run(isolated_env, target, client, settings)
    assert second.config_changed is False
    assert second.state_changed is False
    assert target.read_bytes() == before_bytes
    assert StateStore(isolated_env.paths, target).path.read_bytes() == before_state


def test_matrix_mode_generates_cartesian_product_without_duplicates(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        reasoning=ReasoningSettings(
            mode="matrix", default_effort="high", efforts=["low", "high", "max"]
        ),
    )
    client = FakeClient({MODEL: _endpoints()}, models=_models(reasoning=_reasoning()))
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert ids == [
        "Provider: Venice | Low",
        "Provider: Venice | High",
        "Provider: Venice | Max",
        "Provider: Together | Low",
        "Provider: Together | High",
        "Provider: Together | Max",
        "Provider: Auto (OpenRouter) | Low",
        "Provider: Auto (OpenRouter) | High",
        "Provider: Auto (OpenRouter) | Max",
    ]
    assert len(ids) == len(set(ids))
    assert result.reasoning_variants == 6
    assert result.auto_variants == 3


def test_mode_and_effort_switches_migrate_only_owned_variants(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    reasoning = _reasoning()
    fixed_high = replace(
        Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="high")
    )
    client = FakeClient({MODEL: _endpoints()}, models=_models(reasoning=reasoning))
    _run(isolated_env, target, client, fixed_high)
    assert "Provider: Venice | High" in [v["id"] for v in _variants(target)]

    fixed_max = replace(Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="max"))
    _run(isolated_env, target, client, fixed_max)
    ids = [v["id"] for v in _variants(target)]
    assert ids == [
        "Provider: Venice | Max",
        "Provider: Together | Max",
        "Provider: Auto (OpenRouter) | Max",
    ]
    state, _ = StateStore(isolated_env.paths, target).load()
    assert set(state.models[MODEL].variants) == set(ids)

    matrix = replace(
        Settings(),
        reasoning=ReasoningSettings(mode="matrix", efforts=["high", "max"]),
    )
    _run(isolated_env, target, client, matrix)
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Venice | High",
        "Provider: Venice | Max",
        "Provider: Together | High",
        "Provider: Together | Max",
        "Provider: Auto (OpenRouter) | High",
        "Provider: Auto (OpenRouter) | Max",
    ]

    disabled = Settings()
    _run(isolated_env, target, client, disabled)
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    state, _ = StateStore(isolated_env.paths, target).load()
    assert set(state.models[MODEL].variants) == {
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    }
    # User variants survive every transition.
    _run(isolated_env, target, client, fixed_high)
    assert len(_variants(target)) == 3


def test_duplicate_provider_labels_with_reasoning_are_unique(
    isolated_env: IsolatedEnv,
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("fireworks/fp8", "Fireworks", prompt="0.000001", completion="0.000002"),
        make_endpoint("fireworks/turbo", "Fireworks", prompt="0.000002", completion="0.000002"),
        make_endpoint("other/fp8", "Other", prompt="0.000003", completion="0.000002"),
    )
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        reasoning=ReasoningSettings(mode="matrix", efforts=["low", "high", "low"]),
    )
    client = FakeClient({MODEL: endpoints}, models=_models(reasoning=_reasoning()))
    _run(isolated_env, target, client, settings)
    ids = [v["id"] for v in _variants(target)]
    assert len(ids) == len(set(ids))
    assert "Provider: Fireworks (fireworks/fp8) | Low" in ids
    assert "Provider: Fireworks (fireworks/turbo) | High" in ids


def test_unsupported_endpoint_and_effort_are_skipped_with_warnings(
    isolated_env: IsolatedEnv,
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint(
            "no-reason/fp8",
            "NoReason",
            prompt="0.000001",
            completion="0.000002",
            supported_parameters=["tools"],
        ),
        make_endpoint(
            "legacy/fp8",
            "Legacy",
            prompt="0.000001",
            completion="0.000002",
            supported_parameters=["tools", "include_reasoning"],
        ),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        reasoning=ReasoningSettings(
            mode="matrix", efforts=["low", "max", "max"], unsupported_policy="skip"
        ),
    )
    client = FakeClient(
        {MODEL: endpoints}, models=_models(reasoning=_reasoning(efforts=("low", "high")))
    )
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    # "max" is unsupported by model metadata; "low" is generated for supporting endpoints.
    assert ids == [
        "Provider: Venice | Low",
        "Provider: Together | Low",
        "Provider: Auto (OpenRouter) | Low",
    ]
    assert any("excluded by reasoning capability" in w for w in result.warnings)
    assert any("lack support for some requested" in w for w in result.warnings)
    assert any("Auto variant" in w and "max" in w for w in result.warnings)

    # require_reasoning filter excludes non-reasoning endpoints before reasoning checks.
    filtered_settings = replace(
        settings,
        filters=replace(settings.filters, require_reasoning=True),
    )
    result2 = _run(
        isolated_env,
        target,
        FakeClient({MODEL: endpoints}, models=_models(_reasoning(efforts=("low", "high")))),
        filtered_settings,
    )
    assert result2.exit_code == 0
    ids2 = [v["id"] for v in _variants(target)]
    assert "Provider: NoReason | Low" not in ids2
    assert "Provider: Legacy | Low" not in ids2


def test_unknown_reasoning_support_policies(isolated_env: IsolatedEnv) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    endpoints = _endpoints()
    fixed = replace(Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="high"))
    # Unknown model metadata (model not present with reasoning field) -> skip + warnings.
    unknown_skip = FakeClient({MODEL: endpoints}, models=_models(reasoning=None))
    result = _run(isolated_env, target, unknown_skip, fixed)
    assert result.exit_code == 0
    assert _variants(target) == []
    assert any("excluded by reasoning capability" in w for w in result.warnings)
    assert any("Auto variant" in w and "unknown" in w for w in result.warnings)

    include_unknown = replace(
        fixed,
        reasoning=replace(fixed.reasoning, unsupported_policy="include_unknown"),
    )
    result2 = _run(isolated_env, target, unknown_skip, include_unknown)
    assert result2.exit_code == 0
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Venice | High",
        "Provider: Together | High",
        "Provider: Auto (OpenRouter) | High",
    ]

    error = replace(
        fixed,
        reasoning=replace(fixed.reasoning, unsupported_policy="error"),
    )
    before = target.read_bytes()
    result3 = _run(isolated_env, target, unknown_skip, error)
    assert result3.exit_code == 1
    assert target.read_bytes() == before
    assert any("unknown" in failure for failure in result3.failures)


def test_unsupported_policy_error_rejects_endpoint_without_support(
    isolated_env: IsolatedEnv,
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint(
            "no-reason/fp8",
            "NoReason",
            prompt="0.000002",
            completion="0.000001",
            supported_parameters=["tools"],
        ),
    )
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        reasoning=ReasoningSettings(
            mode="fixed", default_effort="high", unsupported_policy="error"
        ),
    )
    client = FakeClient({MODEL: endpoints}, models=_models(reasoning=_reasoning()))
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 1
    assert _variants(target) == []
    assert any("no-reason/fp8" in failure for failure in result.failures)


def test_mandatory_model_rejects_none_effort(isolated_env: IsolatedEnv) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    mandatory = _reasoning(efforts=("high", "none"), mandatory=True)
    settings = replace(
        Settings(),
        reasoning=ReasoningSettings(mode="matrix", efforts=["none", "high"]),
    )
    client = FakeClient({MODEL: _endpoints()}, models=_models(reasoning=mandatory))
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert all("None" not in variant_id for variant_id in ids)
    assert ids == [
        "Provider: Venice | High",
        "Provider: Together | High",
        "Provider: Auto (OpenRouter) | High",
    ]
    assert any("none" in w for w in result.warnings)


def test_metadata_fetch_failure_keeps_existing_variants(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    client = FakeClient({MODEL: _endpoints()}, models=_models(reasoning=_reasoning()))
    disabled = Settings()
    _run(isolated_env, target, client, disabled)
    before = target.read_bytes()
    fixed = replace(Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="high"))
    failing = FakeClient({MODEL: _endpoints()}, models=NetworkError("metadata down"))
    result = _run(isolated_env, target, failing, fixed)
    assert result.exit_code == 1
    assert target.read_bytes() == before
    assert any("metadata unavailable" in failure for failure in result.failures)


def test_v010_to_v020_state_migration_preserves_user_variants(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{MODEL}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [\n'
        '      {"id": "high", "settings": {"reasoningEffort": "high"}},\n'
        '      {"id": "Provider: Venice | High", "body": {"user": "custom"}}\n'
        "    ]}\n"
        "  }}}\n"
        "}\n",
    )
    client = FakeClient({MODEL: _endpoints()}, models=_models(reasoning=_reasoning()))
    # v0.1-style disabled update creates legacy Provider: <name> ids.
    _run(isolated_env, target, client, Settings())
    ids = [v["id"] for v in _variants(target)]
    assert "Provider: Venice" in ids and "Provider: Together" in ids
    assert {"id": "high", "settings": {"reasoningEffort": "high"}} in _variants(target)
    assert {"id": "Provider: Venice | High", "body": {"user": "custom"}} in _variants(target)

    # Switching to fixed reasoning migrates only tool-owned legacy ids.
    fixed = replace(Settings(), reasoning=ReasoningSettings(mode="fixed", default_effort="high"))
    result = _run(isolated_env, target, client, fixed)
    assert result.exit_code == 0
    variants = _variants(target)
    ids = [v["id"] for v in variants]
    assert "Provider: Venice" not in ids
    assert "Provider: Together" not in ids
    assert "Provider: Together | High" in ids
    assert "Provider: Auto (OpenRouter) | High" in ids
    # The pre-existing user variant with the same id as a managed candidate is untouched.
    assert {"id": "Provider: Venice | High", "body": {"user": "custom"}} in variants
    assert any(
        "conflict" in line and "Provider: Venice | High" in line for line in result.conflicts
    )
    assert {"id": "high", "settings": {"reasoningEffort": "high"}} in variants
    state, _ = StateStore(isolated_env.paths, target).load()
    assert "Provider: Venice | High" not in state.models[MODEL].variants
    assert "Provider: Together | High" in state.models[MODEL].variants


def test_api_reasoning_metadata_normalization_and_cache_compatibility() -> None:
    raw = {
        "data": [
            {
                "id": "a/null",
                "name": "A",
                "pricing": {"prompt": "0", "completion": "0"},
                "reasoning": {
                    "supported_efforts": None,
                    "mandatory": False,
                    "default_effort": "high",
                    "default_enabled": True,
                    "supports_max_tokens": True,
                    "persistent": True,
                },
            },
            {
                "id": "a/omitted",
                "name": "B",
                "pricing": {"prompt": "0", "completion": "0"},
                "reasoning": {"mandatory": True},
            },
            {
                "id": "a/list",
                "name": "C",
                "pricing": {"prompt": "0", "completion": "0"},
                "reasoning": {"supported_efforts": ["MAX", "high"], "mandatory": False},
            },
            {
                "id": "a/malformed",
                "name": "D",
                "pricing": {"prompt": "0", "completion": "0"},
                "reasoning": {"supported_efforts": "not-a-list"},
            },
        ]
    }
    normalized = normalize_models_payload(raw)
    models = {model.id: model for model in models_from_normalized(normalized)}
    null_model = models["a/null"].reasoning
    assert null_model is not None
    assert null_model.efforts_specified and null_model.supported_efforts is None
    assert null_model.accepts_all_efforts
    assert null_model.supports_effort("max")
    assert null_model.default_effort == "high"
    assert null_model.supports_max_tokens and null_model.persistent

    omitted = models["a/omitted"].reasoning
    assert omitted is not None
    assert omitted.efforts_specified is False
    assert omitted.supports_effort("high") is False
    assert omitted.mandatory is True

    listed = models["a/list"].reasoning
    assert listed is not None
    assert listed.supported_efforts == ("max", "high")
    assert listed.supports_effort("high") and not listed.supports_effort("low")

    assert models["a/malformed"].reasoning is None
    # Cached normalized data from v0.1 (no reasoning key) remains readable.
    legacy = {
        "models": [
            {
                "id": "a/legacy",
                "name": "Legacy",
                "context_length": 128000,
                "prompt_price": "0.000001",
                "completion_price": "0.000002",
                "supported_parameters": ["tools"],
            }
        ]
    }
    legacy_model = models_from_normalized(legacy)[0]
    assert legacy_model.reasoning is None


def test_capability_classification_helpers() -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("good", "Good", supported_parameters=["tools", "reasoning"]),
        make_endpoint("legacy", "Legacy", supported_parameters=["tools", "include_reasoning"]),
        make_endpoint("none", "None", supported_parameters=["tools"]),
    )
    good, legacy, none = endpoints
    known = _reasoning(efforts=("low", "high"))
    assert endpoint_effort_support(good, known, "high") == SUPPORT_SUPPORTED
    assert endpoint_effort_support(good, known, "max") == SUPPORT_UNSUPPORTED
    assert endpoint_effort_support(legacy, known, "high") == SUPPORT_UNSUPPORTED
    assert endpoint_effort_support(none, known, "high") == SUPPORT_UNSUPPORTED
    assert endpoint_effort_support(good, None, "high") == SUPPORT_UNKNOWN
    assert model_effort_support(None, "high") == SUPPORT_UNKNOWN
    assert model_effort_support(known, "high") == SUPPORT_SUPPORTED
    assert model_effort_support(known, "max") == SUPPORT_UNSUPPORTED
    assert model_effort_support(_reasoning(mandatory=True), "none") == SUPPORT_UNSUPPORTED


@pytest.mark.parametrize(
    "reasoning",
    [
        {"mode": "unknown"},
        {"mode": "fixed", "default_effort": "turbo"},
        {"mode": "matrix", "efforts": []},
        {"mode": "matrix", "efforts": ["high", "turbo"]},
        {"mode": "matrix", "efforts": [1]},
        {"unsupported_policy": "guess"},
        {"unknown": True},
    ],
)
def test_invalid_reasoning_settings_rejected(reasoning: dict[str, object]) -> None:
    with pytest.raises(SettingsError):
        parse_settings({"reasoning": reasoning})


def test_reasoning_settings_duplicate_efforts_are_deduplicated() -> None:
    settings = parse_settings(
        {"reasoning": {"mode": "matrix", "efforts": ["low", "high", "low", "max"]}}
    )
    assert settings.reasoning.efforts == ["low", "high", "max"]
