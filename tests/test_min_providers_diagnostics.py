"""BF1 B2: public diagnostics for min_providers shortfall consequences."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.settings import Filters, Settings
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import (
    UpdateOptions,
    UpdateRequest,
    apply_update,
    prepare_update,
    run_update,
)

MODEL = "lab/nebula"


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config() -> str:
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{{"id": "manual", "body": {{"mine": true}}}}]}}\n'
        "  }}},\n"
        '  "theme": "my-theme"\n'
        "}\n"
    )


def _endpoints(*, first_quantization: str = "fp8") -> list[Any]:
    return make_endpoints(
        MODEL,
        make_endpoint(
            "a/q",
            "Alpha Q",
            prompt="0.000001",
            completion="0.000002",
            quantization=first_quantization,
        ),
        make_endpoint("beta", "Beta", prompt="0.000002", completion="0.000001"),
    )


def _variants(target: Path) -> list[dict[str, Any]]:
    doc = ConfigDocument.load(target)
    value = doc.openrouter_models_v2()[MODEL].get("variants", [])
    return list(value) if isinstance(value, list) else []


def _run(
    env: IsolatedEnv,
    target: Path,
    client: Any,
    settings: Settings,
) -> Any:
    return run_update(
        target,
        "test",
        settings,
        UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=client,
    )


def _prepare(
    env: IsolatedEnv,
    target: Path,
    client: Any,
    settings: Settings,
) -> Any:
    return prepare_update(
        UpdateRequest(
            target=target,
            target_source="test",
            paths=env.paths,
            settings=settings,
            options=UpdateOptions(),
        ),
        client=client,
    )


def _seed_managed_variants(
    env: IsolatedEnv,
    target: Path,
    *,
    first_quantization: str = "fp8",
) -> tuple[list[Any], Settings]:
    _write(target, _config())
    endpoints = _endpoints(first_quantization=first_quantization)
    initial = replace(Settings(), min_providers=1, sort="name")
    result = _run(env, target, FakeClient({MODEL: endpoints}), initial)
    assert result.exit_code == 0
    ids = {item["id"] for item in _variants(target)}
    assert ids == {
        "manual",
        "Provider: Alpha Q",
        "Provider: Beta",
        "Provider: Auto (OpenRouter)",
    }
    return endpoints, initial


def _decision_map(delta: Any) -> dict[str | None, Any]:
    return {decision.variant_id: decision for decision in delta.decisions}


def test_min_providers_shortfall_after_filter_removes_passing_variants_and_auto(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    endpoints, initial = _seed_managed_variants(env, target)
    settings = replace(
        initial,
        min_providers=2,
        filters=Filters(exclude_endpoint_tags=["beta"]),
    )
    client = FakeClient({MODEL: endpoints})
    prepared = _prepare(env, target, client, settings)
    delta = prepared.preview.models[0]

    assert delta.status == "ok"
    assert delta.selected_tags == ("a/q",)
    assert delta.spec_ids == ()
    assert delta.removed == 3
    assert prepared.preview.counts.variants_removed == 3

    decisions = _decision_map(delta)
    passing = decisions["Provider: Alpha Q"]
    assert passing.action == "remove"
    assert passing.old_tag == "a/q"
    assert passing.new_tag is None
    assert passing.reason_code == "min_providers_not_met"
    assert dict(passing.params) == {"actual": "1", "minimum": "2"}

    filtered = decisions["Provider: Beta"]
    assert filtered.action == "remove"
    assert filtered.old_tag == "beta"
    assert filtered.reason_code == "excluded_by_filter"

    auto = decisions["Provider: Auto (OpenRouter)"]
    assert auto.action == "remove"
    assert auto.old_tag is None
    assert auto.reason_code == "min_providers_not_met"
    assert dict(auto.params) == {"actual": "1", "minimum": "2"}

    manual = decisions[None]
    assert manual.action == "keep"
    assert manual.reason_code == "user_owned"
    assert all(decision.reason_code != "endpoint_absent" for decision in delta.decisions)

    shortfall_issues = [
        issue for issue in prepared.preview.issues if issue.code == "min_providers_not_met"
    ]
    assert len(shortfall_issues) == 1
    issue = shortfall_issues[0]
    assert issue.model_key == MODEL
    assert dict(issue.params) == {"actual": "1", "minimum": "2"}
    assert "min_providers=2" in issue.message
    assert "passed filters" in issue.message
    assert "Auto" in issue.message
    assert "removed" in issue.message

    applied = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=client,
    )
    assert applied.applied is True
    assert applied.exit_code == 0
    assert applied.counts.variants_removed == prepared.preview.counts.variants_removed == 3
    assert _variants(target) == [{"id": "manual", "body": {"mine": True}}]
    state, _warnings = StateStore(env.paths, target).load()
    assert MODEL not in state.models


def test_min_providers_shortfall_after_quantization_filter_preserves_primary_reason(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    endpoints, initial = _seed_managed_variants(env, target, first_quantization="fp4")
    settings = replace(
        initial,
        min_providers=2,
        filters=Filters(min_quantization_bits=8),
    )
    prepared = _prepare(env, target, FakeClient({MODEL: endpoints}), settings)
    delta = prepared.preview.models[0]

    assert delta.status == "ok"
    assert delta.selected_tags == ("beta",)
    assert delta.spec_ids == ()
    assert delta.removed == 3
    decisions = _decision_map(delta)
    assert decisions["Provider: Alpha Q"].reason_code == "excluded_by_filter"
    assert decisions["Provider: Beta"].reason_code == "min_providers_not_met"
    assert dict(decisions["Provider: Beta"].params) == {"actual": "1", "minimum": "2"}
    assert decisions["Provider: Auto (OpenRouter)"].reason_code == "min_providers_not_met"
    assert dict(decisions["Provider: Auto (OpenRouter)"].params) == {
        "actual": "1",
        "minimum": "2",
    }
    assert decisions[None].action == "keep"
    assert decisions[None].reason_code == "user_owned"
    assert all(decision.reason_code != "endpoint_absent" for decision in delta.decisions)
    assert any(
        issue.code == "min_providers_not_met"
        and dict(issue.params) == {"actual": "1", "minimum": "2"}
        for issue in prepared.preview.issues
    )


@pytest.mark.parametrize("mode", ["exclude", "quantization"])
def test_audit_b2_three_endpoints_min_providers_three(env: IsolatedEnv, mode: str) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("a", "Alpha", quantization="fp4"),
        make_endpoint("a/q", "Alpha Q", quantization="fp8"),
        make_endpoint("beta", "Beta", quantization="fp8"),
    )
    initial = replace(Settings(), min_providers=1, sort="name")
    result = _run(env, target, FakeClient({MODEL: endpoints}), initial)
    assert result.exit_code == 0
    assert {item["id"] for item in _variants(target)} == {
        "manual",
        "Provider: Alpha",
        "Provider: Alpha Q",
        "Provider: Beta",
        "Provider: Auto (OpenRouter)",
    }
    filters = (
        Filters(exclude_endpoint_tags=["a"])
        if mode == "exclude"
        else Filters(min_quantization_bits=8)
    )
    settings = replace(initial, min_providers=3, filters=filters)
    prepared = _prepare(env, target, FakeClient({MODEL: endpoints}), settings)
    delta = prepared.preview.models[0]

    assert delta.status == "ok"
    assert set(delta.selected_tags) == {"a/q", "beta"}
    assert delta.spec_ids == ()
    assert delta.removed == 4
    decisions = _decision_map(delta)
    assert decisions["Provider: Alpha"].reason_code == "excluded_by_filter"
    for variant_id in (
        "Provider: Alpha Q",
        "Provider: Beta",
        "Provider: Auto (OpenRouter)",
    ):
        decision = decisions[variant_id]
        assert decision.action == "remove"
        assert decision.reason_code == "min_providers_not_met"
        assert dict(decision.params) == {"actual": "2", "minimum": "3"}
    assert decisions[None].action == "keep"
    assert decisions[None].reason_code == "user_owned"
    assert all(decision.reason_code != "endpoint_absent" for decision in delta.decisions)
    issue = next(
        issue for issue in prepared.preview.issues if issue.code == "min_providers_not_met"
    )
    assert dict(issue.params) == {"actual": "2", "minimum": "3"}
    assert "min_providers=3" in issue.message


def test_min_providers_met_keeps_managed_variants_auto_and_manual(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    endpoints, initial = _seed_managed_variants(env, target)
    settings = replace(initial, min_providers=2)
    prepared = _prepare(env, target, FakeClient({MODEL: endpoints}), settings)
    delta = prepared.preview.models[0]

    assert delta.status == "ok"
    assert set(delta.selected_tags) == {"a/q", "beta"}
    assert delta.removed == 0
    assert prepared.preview.counts.variants_removed == 0
    decisions = _decision_map(delta)
    assert decisions["Provider: Alpha Q"].action == "keep"
    assert decisions["Provider: Beta"].action == "keep"
    assert decisions["Provider: Auto (OpenRouter)"].action == "keep"
    assert decisions[None].action == "keep"
    assert decisions[None].reason_code == "user_owned"
    assert not any(issue.code == "min_providers_not_met" for issue in prepared.preview.issues)


def test_update_explain_reports_min_providers_shortfall(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    endpoints, _initial = _seed_managed_variants(env, target)
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        'min_providers = 2\nsort = "name"\n[filters]\nexclude_endpoint_tags = ["beta"]\n',
    )
    fake = FakeClient({MODEL: endpoints})
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)
    config_before = target.read_bytes()
    state_before = StateStore(env.paths, target).path.read_bytes()

    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--dry-run",
                "--explain",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "min_providers=2 is not met" in out
    assert "only 1 provider endpoint(s) selected" in out
    assert "managed variants for endpoints that passed filters" in out
    assert "managed Auto variant will be removed" in out
    assert target.read_bytes() == config_before
    assert StateStore(env.paths, target).path.read_bytes() == state_before
