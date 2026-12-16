from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints, make_model_info
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.providers import ModelReasoning, ProviderEndpoint
from opencode_provider_sync.settings import (
    Filters,
    ReasoningSettings,
    RoutingSettings,
    Settings,
)
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import UpdateOptions, run_update

MODEL = "deepseek/test-model"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config_text(user_variants: str = "") -> str:
    variants = f'"variants": [{user_variants}]' if user_variants else ""
    model_body = f"{{{variants}}}" if variants else "{}"
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{MODEL}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {model_body}\n'
        "  }}}\n"
        "}\n"
    )


def _variants(target: Path) -> list[dict]:
    doc = ConfigDocument.load(target)
    value = doc.openrouter_models_v2().get(MODEL, {}).get("variants", [])
    return list(value) if isinstance(value, list) else []


def _reasoning(efforts: tuple[str, ...] = ("max", "high", "low", "none")) -> ModelReasoning:
    return ModelReasoning(
        efforts_specified=True,
        supported_efforts=efforts,
        default_effort="high",
        default_enabled=True,
    )


def _three_eps() -> list[ProviderEndpoint]:
    return make_endpoints(
        MODEL,
        make_endpoint("cheap/fp8", "Cheap", prompt="0.0000001", completion="0.0000001"),
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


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


def test_max_providers_zero_means_unlimited(isolated_env: IsolatedEnv) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(Settings(), max_providers=0)
    client = FakeClient({MODEL: _three_eps()})
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Cheap",
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    assert result.selected_endpoints == 3
    assert result.auto_variants == 1


def test_max_providers_one_selects_after_sort_and_auto_is_not_counted(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(Settings(), min_providers=1, max_providers=1)
    client = FakeClient({MODEL: _three_eps()})
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Cheap",
        "Provider: Auto (OpenRouter)",
    ]
    assert result.selected_endpoints == 1
    assert result.auto_variants == 1

    # Limit is applied after sorting, not in API order.
    output_sorted = replace(settings, sort="output")
    _run(isolated_env, target, FakeClient({MODEL: _three_eps()}), output_sorted)
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Cheap",
        "Provider: Auto (OpenRouter)",
    ]
    # Together has the cheapest output price.
    cheapest_output = make_endpoints(
        MODEL,
        make_endpoint("aaa", "AAA", prompt="0.0000001", completion="0.000010"),
        make_endpoint("zzz", "ZZZ", prompt="0.000010", completion="0.0000001"),
    )
    settings2 = replace(Settings(), min_providers=1, max_providers=1, sort="output")
    _run(isolated_env, target, FakeClient({MODEL: cheapest_output}), settings2)
    assert [v["id"] for v in _variants(target)] == [
        "Provider: ZZZ",
        "Provider: Auto (OpenRouter)",
    ]


def test_max_providers_counts_distinct_endpoints_of_same_provider(
    isolated_env: IsolatedEnv,
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("fireworks/spot", "Fireworks", prompt="0.000001", completion="0.000002"),
        make_endpoint("fireworks/us", "Fireworks", prompt="0.000002", completion="0.000001"),
        make_endpoint("other/fp8", "Other", prompt="0.000003", completion="0.000003"),
    )
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(Settings(), min_providers=1, max_providers=2)
    result = _run(isolated_env, target, FakeClient({MODEL: endpoints}), settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert ids == [
        "Provider: Fireworks (fireworks/spot)",
        "Provider: Fireworks (fireworks/us)",
        "Provider: Auto (OpenRouter)",
    ]
    assert result.selected_endpoints == 2


def test_max_providers_applies_after_filters(isolated_env: IsolatedEnv) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint(
            "cheap-small/fp8",
            "CheapSmall",
            prompt="0.0000001",
            completion="0.0000001",
            context_length=1000,
        ),
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        min_providers=1,
        max_providers=1,
        filters=Filters(min_context=50000),
    )
    result = _run(isolated_env, target, FakeClient({MODEL: endpoints}), settings)
    assert result.exit_code == 0
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Venice",
        "Provider: Auto (OpenRouter)",
    ]
    assert result.selected_endpoints == 1


def test_equal_cost_endpoints_use_stable_deterministic_tiebreak(
    isolated_env: IsolatedEnv,
) -> None:
    endpoints_a = make_endpoints(
        MODEL,
        make_endpoint("zeta/1", "Zeta", prompt="0.000001", completion="0.000001"),
        make_endpoint("alpha/1", "Alpha", prompt="0.000001", completion="0.000001"),
        make_endpoint("mid/1", "Mid", prompt="0.000001", completion="0.000001"),
    )
    endpoints_b = list(reversed(endpoints_a))
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(Settings(), min_providers=1, max_providers=2)
    _run(isolated_env, target, FakeClient({MODEL: endpoints_a}), settings)
    ids_a = [v["id"] for v in _variants(target)]
    assert ids_a == ["Provider: Alpha", "Provider: Mid", "Provider: Auto (OpenRouter)"]
    _run(isolated_env, target, FakeClient({MODEL: endpoints_b}), settings)
    assert [v["id"] for v in _variants(target)] == ids_a


def test_min_providers_max_providers_conflict_aborts_without_changes(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    _run(isolated_env, target, FakeClient({MODEL: _three_eps()}), Settings())
    before = target.read_bytes()
    before_state = StateStore(isolated_env.paths, target).path.read_bytes()
    settings = replace(Settings(), min_providers=2, max_providers=1)
    result = _run(isolated_env, target, FakeClient({MODEL: _three_eps()}), settings)
    assert result.exit_code == 1
    assert target.read_bytes() == before
    assert StateStore(isolated_env.paths, target).path.read_bytes() == before_state
    assert any(
        "max_providers=1" in failure and "min_providers=2" in failure for failure in result.failures
    )


def test_max_variants_in_matrix_mode_and_truncation_diagnostics(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        max_variants=5,
        reasoning=ReasoningSettings(
            mode="matrix", efforts=["low", "high", "max"], unsupported_policy="skip"
        ),
    )
    client = FakeClient(
        {MODEL: _three_eps()}, models=[make_model_info(MODEL, reasoning=_reasoning())]
    )
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert ids == [
        "Provider: Cheap | Low",
        "Provider: Cheap | High",
        "Provider: Cheap | Max",
        "Provider: Venice | Low",
        "Provider: Venice | High",
    ]
    assert len(ids) == 5
    assert result.reasoning_variants == 5
    assert result.auto_variants == 0
    assert any("max_variants=5 truncated 7" in warning for warning in result.warnings)


def test_max_variants_counts_auto_and_can_leave_below_min_providers(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    fixed = replace(
        Settings(),
        max_variants=2,
        min_providers=2,
        reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
    )
    two = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )
    client = FakeClient({MODEL: two}, models=[make_model_info(MODEL, reasoning=_reasoning())])
    result = _run(isolated_env, target, client, fixed)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert ids == ["Provider: Venice | High", "Provider: Together | High"]
    assert "Provider: Auto (OpenRouter) | High" not in ids
    assert any("truncated 1" in warning for warning in result.warnings)

    # max_variants=1 cannot preserve min_providers=2 -> constraint conflict, no changes.
    before = target.read_bytes()
    conflict = replace(fixed, max_variants=1)
    result2 = _run(isolated_env, target, client, conflict)
    assert result2.exit_code == 1
    assert target.read_bytes() == before
    assert any(
        "max_variants=1" in failure and "min_providers=2" in failure for failure in result2.failures
    )


def test_user_variants_preserved_and_warned_when_over_max_variants(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(
        target,
        _config_text(
            '{"id": "high", "settings": {"reasoningEffort": "high"}}, '
            '{"id": "my-custom", "body": {"user": "me"}}'
        ),
    )
    settings = replace(
        Settings(),
        max_variants=2,
        min_providers=2,
        reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
    )
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )
    client = FakeClient({MODEL: endpoints}, models=[make_model_info(MODEL, reasoning=_reasoning())])
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    variants = _variants(target)
    assert {"id": "high", "settings": {"reasoningEffort": "high"}} in variants
    assert {"id": "my-custom", "body": {"user": "me"}} in variants
    managed = [v for v in variants if v["id"].startswith("Provider: ")]
    assert len(managed) == 2
    assert any(
        "exceeding max_variants=2" in warning and "user variants are preserved" in warning
        for warning in result.warnings
    )


def test_long_variant_list_warning_without_max_variants(isolated_env: IsolatedEnv) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    endpoints = make_endpoints(
        MODEL,
        *[
            make_endpoint(f"p{i}/fp8", f"P{i}", prompt="0.000001", completion="0.000002")
            for i in range(5)
        ],
    )
    settings = replace(
        Settings(),
        reasoning=ReasoningSettings(mode="matrix", efforts=["low", "high", "max"]),
    )
    client = FakeClient({MODEL: endpoints}, models=[make_model_info(MODEL, reasoning=_reasoning())])
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    assert len(_variants(target)) == 18
    assert any("may not fit OpenCode Desktop" in warning for warning in result.warnings)


def test_always_include_reserves_expensive_provider_and_dedupes(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        min_providers=1,
        max_providers=2,
        always_include_providers=["Together", "together/fp8"],
    )
    result = _run(isolated_env, target, FakeClient({MODEL: _three_eps()}), settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    # Cheap selected by order, expensive Together reserved; duplicate pattern counts once.
    assert ids == ["Provider: Cheap", "Provider: Together", "Provider: Auto (OpenRouter)"]
    assert result.selected_endpoints == 2
    assert result.warnings == []


def test_always_include_multiple_favorites_and_favorite_cheaper_than_rest(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("fav/fp8", "Fav", prompt="0.0000001", completion="0.0000001"),
        make_endpoint("other1/fp8", "Other1", prompt="0.000001", completion="0.000002"),
        make_endpoint("other2/fp8", "Other2", prompt="0.000002", completion="0.000001"),
        make_endpoint("fav2/fp8", "Fav2", prompt="0.000003", completion="0.000003"),
    )
    settings = replace(
        Settings(),
        min_providers=2,
        max_providers=3,
        always_include_providers=["Fav", "Fav2"],
    )
    result = _run(isolated_env, target, FakeClient({MODEL: endpoints}), settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert ids == [
        "Provider: Fav",
        "Provider: Other1",
        "Provider: Fav2",
        "Provider: Auto (OpenRouter)",
    ]
    assert result.selected_endpoints == 3


def test_always_include_reports_unavailable_and_filter_conflicts(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        min_providers=1,
        max_providers=1,
        always_include_providers=["missing-provider", "Together"],
        exclude_providers=["together"],
        filters=Filters(include_providers=["cheap"]),
    )
    result = _run(isolated_env, target, FakeClient({MODEL: _three_eps()}), settings)
    assert result.exit_code == 0
    assert [v["id"] for v in _variants(target)] == [
        "Provider: Cheap",
        "Provider: Auto (OpenRouter)",
    ]
    joined = "\n".join(result.warnings)
    assert "missing-provider" in joined and "did not match any OpenRouter endpoint" in joined
    assert "Together" in joined and "excluded by filters" in joined
    assert "exclude_providers" in joined
    assert "include_providers" in joined


def test_always_include_does_not_bypass_context_tools_or_reasoning(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    endpoints = make_endpoints(
        MODEL,
        make_endpoint(
            "small/fp8", "Small", context_length=1000, prompt="0.000001", completion="0.000002"
        ),
        make_endpoint(
            "notools/fp8",
            "NoTools",
            context_length=100000,
            supported_parameters=["reasoning"],
            prompt="0.000001",
            completion="0.000002",
        ),
        make_endpoint(
            "noreason/fp8",
            "NoReason",
            context_length=100000,
            supported_parameters=["tools"],
            prompt="0.000001",
            completion="0.000002",
        ),
        make_endpoint(
            "good/fp8",
            "Good",
            context_length=100000,
            supported_parameters=["tools", "reasoning"],
            prompt="0.000001",
            completion="0.000002",
        ),
    )
    settings = replace(
        Settings(),
        min_providers=1,
        max_providers=1,
        always_include_providers=["Small", "NoTools", "NoReason"],
        filters=Filters(min_context=50000, require_tools=True),
        reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
    )
    client = FakeClient({MODEL: endpoints}, models=[make_model_info(MODEL, reasoning=_reasoning())])
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert ids == ["Provider: Good | High", "Provider: Auto (OpenRouter) | High"]
    joined = "\n".join(result.warnings)
    assert "Small" in joined and "min_context" in joined
    assert "NoTools" in joined and "require_tools" in joined
    assert "NoReason" in joined and "reasoning support" in joined


def test_always_include_exceeding_max_providers_is_conflict(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        min_providers=1,
        max_providers=1,
        always_include_providers=["Cheap", "Together"],
    )
    result = _run(isolated_env, target, FakeClient({MODEL: _three_eps()}), settings)
    assert result.exit_code == 1
    assert _variants(target) == []
    assert any(
        "always_include_providers matches" in failure and "max_providers=1" in failure
        for failure in result.failures
    )


def test_always_include_variants_prioritized_under_max_variants(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        max_variants=2,
        min_providers=2,
        always_include_providers=["Together"],
        reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
    )
    client = FakeClient(
        {MODEL: _three_eps()}, models=[make_model_info(MODEL, reasoning=_reasoning())]
    )
    result = _run(isolated_env, target, client, settings)
    assert result.exit_code == 0
    ids = [v["id"] for v in _variants(target)]
    assert ids == ["Provider: Cheap | High", "Provider: Together | High"]
    assert any("truncated" in warning for warning in result.warnings)

    # Mandatory favorite variants alone exceeding max_variants is a conflict.
    both = replace(settings, always_include_providers=["Cheap", "Together"], max_variants=1)
    before = target.read_bytes()
    result2 = _run(
        isolated_env,
        target,
        FakeClient({MODEL: _three_eps()}, models=[make_model_info(MODEL, reasoning=_reasoning())]),
        both,
    )
    assert result2.exit_code == 1
    assert target.read_bytes() == before
    assert any(
        "mandatory variants are never silently dropped" in failure for failure in result2.failures
    )


def test_auto_reasoning_requires_parameters_and_routing_fallbacks_require_parameters(
    isolated_env: IsolatedEnv,
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config_text())
    settings = replace(
        Settings(),
        routing=RoutingSettings(allow_fallbacks=True, include_auto_variant=True),
        reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
        min_providers=2,
    )
    two = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )
    client = FakeClient({MODEL: two}, models=[make_model_info(MODEL, reasoning=_reasoning())])
    _run(isolated_env, target, client, settings)
    variants = {v["id"]: v for v in _variants(target)}
    pinned = variants["Provider: Venice | High"]
    assert pinned["body"]["provider"] == {
        "only": ["venice/fp8"],
        "allow_fallbacks": True,
        "require_parameters": True,
    }
    auto = variants["Provider: Auto (OpenRouter) | High"]
    assert auto["body"]["provider"] == {
        "sort": "price",
        "require_parameters": True,
    }
