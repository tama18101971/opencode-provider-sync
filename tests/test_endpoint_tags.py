"""S10: exact endpoint tag allow/deny lists in the core and CLI."""

from __future__ import annotations

import json
from dataclasses import replace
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
    make_model_info,
)
from opencode_provider_sync import services
from opencode_provider_sync.api import OpenRouterClient
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import EmptyEndpointsError, SettingsError
from opencode_provider_sync.providers import (
    endpoint_exclusion_diagnostics,
    endpoint_exclusion_reasons,
    filter_endpoints,
    missing_endpoint_tags,
    provider_matches,
)
from opencode_provider_sync.selection import plan_selection
from opencode_provider_sync.settings import (
    Filters,
    NetworkSettings,
    Settings,
    parse_settings,
)
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import (
    UpdateOptions,
    UpdateRequest,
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


def _config(*, user_variant: bool = False) -> str:
    variants = '{"variants": [{"id": "high", "body": {"mine": true}}]}' if user_variant else "{}"
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {variants}\n'
        "  }}},\n"
        '  "theme": "my-theme"\n'
        "}\n"
    )


def _variants(target: Path) -> list[dict[str, Any]]:
    doc = ConfigDocument.load(target)
    value = doc.openrouter_models_v2()[MODEL].get("variants", [])
    return list(value) if isinstance(value, list) else []


def _patch_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> None:
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)


def _list_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    settings_file: Path,
    *flags: str,
    before: bool = False,
) -> dict[str, Any]:
    command = [
        "list-providers",
        "--model",
        MODEL,
        "--settings",
        str(settings_file),
        "--json",
    ]
    argv = list(flags) + command if before else command + list(flags)
    assert cli.main(argv) == 0
    return json.loads(capsys.readouterr().out)[0]


def _excluded_reasons(payload: dict[str, Any]) -> dict[str, list[str]]:
    return {item["tag"]: list(item["reasons"]) for item in payload["excluded_providers"]}


def _run(
    env: IsolatedEnv,
    target: Path,
    client: Any,
    settings: Settings,
    *,
    options: UpdateOptions | None = None,
) -> Any:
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


def _prepare(
    env: IsolatedEnv,
    target: Path,
    client: Any,
    settings: Settings,
    *,
    options: UpdateOptions | None = None,
) -> Any:
    return prepare_update(
        UpdateRequest(
            target=target,
            target_source="test",
            paths=env.paths,
            settings=settings,
            options=options or UpdateOptions(),
        ),
        client=client,
    )


def _real_client(env: IsolatedEnv, settings: Settings, opener: FakeOpener) -> OpenRouterClient:
    return OpenRouterClient(
        settings,
        ApiCache(env.paths.cache_dir, ttl_seconds=settings.cache.ttl_seconds, enabled=False),
        sleep=lambda _seconds: None,
        opener=opener,
    )


def _payload(model_id: str, *endpoints: dict[str, Any]) -> dict[str, Any]:
    return {"data": {"id": model_id, "endpoints": [dict(item) for item in endpoints]}}


# --------------------------------------------------------------------------- #
# Core exact-tag matching
# --------------------------------------------------------------------------- #
def test_exact_tags_distinguish_a_and_a_slash_q() -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("a", "Provider A"),
        make_endpoint("a/q", "Provider AQ"),
        make_endpoint("b/q", "Provider B"),
    )
    only_a = filter_endpoints(endpoints, Filters(include_endpoint_tags=["a"]))
    assert [ep.tag for ep in only_a] == ["a"]
    only_aq = filter_endpoints(endpoints, Filters(include_endpoint_tags=["a/q"]))
    assert [ep.tag for ep in only_aq] == ["a/q"]
    without_a = filter_endpoints(endpoints, Filters(exclude_endpoint_tags=["a"]))
    assert [ep.tag for ep in without_a] == ["a/q", "b/q"]
    without_aq = filter_endpoints(endpoints, Filters(exclude_endpoint_tags=["a/q"]))
    assert [ep.tag for ep in without_aq] == ["a", "b/q"]


def test_provider_name_equal_to_tag_does_not_affect_exact_tag_lists() -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "a"),
        make_endpoint("a", "Other"),
        make_endpoint("b/q", "a"),
    )
    included = filter_endpoints(endpoints, Filters(include_endpoint_tags=["a"]))
    assert [ep.tag for ep in included] == ["a"]
    excluded = filter_endpoints(endpoints, Filters(exclude_endpoint_tags=["a"]))
    assert [ep.tag for ep in excluded] == ["venice/fp8", "b/q"]


def test_exact_tag_comparison_is_case_sensitive_and_list_values_are_trimmed() -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("A/q", "Upper"),
        make_endpoint("a/q", "Lower"),
    )
    wrong_case = filter_endpoints(endpoints, Filters(include_endpoint_tags=["a/q"]))
    assert [ep.tag for ep in wrong_case] == ["a/q"]
    trimmed = filter_endpoints(endpoints, Filters(include_endpoint_tags=[" A/q "]))
    assert [ep.tag for ep in trimmed] == ["A/q"]
    excluded_wrong_case = filter_endpoints(endpoints, Filters(exclude_endpoint_tags=[" a/q "]))
    assert [ep.tag for ep in excluded_wrong_case] == ["A/q"]
    excluded_trimmed = filter_endpoints(endpoints, Filters(exclude_endpoint_tags=[" A/q "]))
    assert [ep.tag for ep in excluded_trimmed] == ["a/q"]


def test_endpoint_tag_lists_combine_with_all_existing_filters() -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint(
            "a/q",
            "A",
            context_length=1000,
            quantization="Q4",
            supported_parameters=["reasoning"],
        ),
        make_endpoint("b/q", "B", context_length=100000, quantization="FP8"),
    )
    filters = Filters(
        include_endpoint_tags=["a/q", "b/q"],
        min_context=50000,
        min_quantization_bits=8,
        require_tools=True,
    )
    assert [ep.tag for ep in filter_endpoints(endpoints, filters)] == ["b/q"]
    diagnostics = {ep.tag: endpoint_exclusion_diagnostics(ep, filters) for ep in endpoints}
    a_reasons = [reason.code for reason in diagnostics["a/q"]]
    assert "min_context" in a_reasons
    assert "require_tools" in a_reasons
    assert "quant_low(actual=4,minimum=8)" in a_reasons
    assert "not_included_endpoint_tag" not in a_reasons
    b_reasons = endpoint_exclusion_reasons(endpoints[1], filters)
    assert b_reasons == []


def test_include_and_exclude_conflict_exclusion_wins_and_reason_is_visible() -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A"),
        make_endpoint("b/q", "B"),
    )
    settings = replace(
        Settings(),
        min_providers=1,
        filters=Filters(
            include_endpoint_tags=["a/q", "b/q"],
            exclude_endpoint_tags=[" a/q "],
        ),
    )
    plan = plan_selection(endpoints, settings, model_key=MODEL, model_reasoning=None)
    assert [ep.tag for ep in plan.filtered] == ["b/q"]
    diag = next(item for item in plan.diagnostics if item.endpoint.tag == "a/q")
    assert not diag.filter_ok
    assert "endpoint_tag_conflict" in diag.filter_codes
    joined = "; ".join(diag.filter_reasons)
    assert "include_endpoint_tags" in joined
    assert "exclude_endpoint_tags" in joined
    assert "exclusion wins" in joined
    assert any("a/q" in warning and "exclusion wins" in warning for warning in plan.warnings)


def test_missing_endpoint_tags_are_reported_separately_even_for_empty_response() -> None:
    filters = Filters(
        include_endpoint_tags=["present/q", "ghost/q"],
        exclude_endpoint_tags=["gone/q", "ghost/q"],
    )
    endpoints = make_endpoints(MODEL, make_endpoint("present/q", "Present"))
    assert missing_endpoint_tags(filters, [ep.tag for ep in endpoints]) == [
        "ghost/q",
        "gone/q",
    ]
    plan = plan_selection(
        endpoints, replace(Settings(), filters=filters), model_key=MODEL, model_reasoning=None
    )
    assert plan.missing_endpoint_tags == ("ghost/q", "gone/q")
    ghost_warnings = [
        warning for warning in plan.warnings if "ghost/q" in warning and "absent" in warning
    ]
    gone_warnings = [
        warning for warning in plan.warnings if "gone/q" in warning and "absent" in warning
    ]
    assert len(ghost_warnings) == 1
    assert len(gone_warnings) == 1
    assert "kept in settings" in ghost_warnings[0]
    assert "include_endpoint_tags" in ghost_warnings[0]
    assert "exclude_endpoint_tags" in ghost_warnings[0]
    assert any("ghost/q" in warning and "exclusion wins" in warning for warning in plan.warnings)

    empty_plan = plan_selection(
        [], replace(Settings(), filters=filters), model_key=MODEL, model_reasoning=None
    )
    assert empty_plan.missing_endpoint_tags == ("present/q", "ghost/q", "gone/q")
    assert all(
        any(tag in warning for warning in empty_plan.warnings)
        for tag in ("present/q", "ghost/q", "gone/q")
    )


def test_provider_matches_is_unchanged_and_independent_from_exact_tags() -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice"),
        make_endpoint("venice/other", "Venice"),
        make_endpoint("together/fp8", "Together"),
    )
    venice = endpoints[0]
    assert provider_matches(venice, "venice")
    assert provider_matches(venice, "Venice")
    assert provider_matches(venice, "venice/fp8")
    assert not provider_matches(venice, "venice/other")
    assert not provider_matches(venice, "")

    filters = Filters(include_providers=["venice"], include_endpoint_tags=["venice/other"])
    assert [ep.tag for ep in filter_endpoints(endpoints, filters)] == ["venice/other"]
    old_pattern_only = Filters(include_providers=["venice"])
    assert [ep.tag for ep in filter_endpoints(endpoints, old_pattern_only)] == [
        "venice/fp8",
        "venice/other",
    ]
    old_exclude = Filters(include_endpoint_tags=["venice/fp8"])
    assert filter_endpoints(endpoints, old_exclude, exclude_providers=["venice"]) == []
    reasons = endpoint_exclusion_reasons(endpoints[0], old_exclude, exclude_providers=["venice"])
    assert any("exclude_providers" in reason for reason in reasons)


# --------------------------------------------------------------------------- #
# Settings: global, overrides and both include_providers forms
# --------------------------------------------------------------------------- #
def test_settings_global_and_model_override_endpoint_tags() -> None:
    settings = parse_settings(
        {
            "filters": {
                "include_endpoint_tags": [" global/q ", "", "Other/Q"],
                "exclude_endpoint_tags": ["bad/q"],
            },
            "model_overrides": {
                MODEL: {
                    "filters": {
                        "include_endpoint_tags": [" override/q ", "Second/q"],
                        "exclude_endpoint_tags": [],
                    }
                },
                MODEL2: {
                    "filters": {
                        "include_endpoint_tags": [],
                    }
                },
            },
        }
    )
    assert settings.filters.include_endpoint_tags == ["global/q", "Other/Q"]
    assert settings.filters.exclude_endpoint_tags == ["bad/q"]
    overridden = settings.for_model(MODEL)
    assert overridden.filters.include_endpoint_tags == ["override/q", "Second/q"]
    assert overridden.filters.exclude_endpoint_tags == []
    inherited = settings.for_model("other/model")
    assert inherited.filters.include_endpoint_tags == ["global/q", "Other/Q"]
    assert inherited.filters.exclude_endpoint_tags == ["bad/q"]
    cleared = settings.for_model(MODEL2)
    assert cleared.filters.include_endpoint_tags == []
    assert cleared.filters.exclude_endpoint_tags == ["bad/q"]


@pytest.mark.parametrize(
    "data",
    [
        {"filters": {"include_endpoint_tags": "a/q"}},
        {"filters": {"include_endpoint_tags": [1]}},
        {"filters": {"exclude_endpoint_tags": "a/q"}},
        {"filters": {"exclude_endpoint_tags": [1]}},
        {"model_overrides": {MODEL: {"filters": {"include_endpoint_tags": "a/q"}}}},
        {"model_overrides": {MODEL: {"filters": {"include_endpoint_tags": [1]}}}},
        {"model_overrides": {MODEL: {"filters": {"exclude_endpoint_tags": "a/q"}}}},
        {"model_overrides": {MODEL: {"filters": {"exclude_endpoint_tags": [1]}}}},
    ],
)
def test_invalid_endpoint_tag_settings_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(SettingsError):
        parse_settings(data)


def test_both_override_include_providers_forms_are_supported_and_not_combined() -> None:
    root_form = parse_settings(
        {"model_overrides": {MODEL: {"include_providers": ["venice"]}}}
    ).for_model(MODEL)
    nested_form = parse_settings(
        {"model_overrides": {MODEL: {"filters": {"include_providers": ["together"]}}}}
    ).for_model(MODEL)
    assert root_form.filters.include_providers == ["venice"]
    assert nested_form.filters.include_providers == ["together"]
    with pytest.raises(SettingsError, match="both"):
        parse_settings(
            {
                "model_overrides": {
                    MODEL: {
                        "include_providers": ["venice"],
                        "filters": {"include_providers": ["together"]},
                    }
                }
            }
        )


def test_old_toml_without_endpoint_tags_keeps_previous_results() -> None:
    old = parse_settings(
        {
            "min_providers": 1,
            "filters": {"include_providers": ["venice"], "quantizations": ["fp8"]},
        }
    )
    assert old.filters.include_endpoint_tags == []
    assert old.filters.exclude_endpoint_tags == []
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", quantization="fp8"),
        make_endpoint("venice/other", "Venice", quantization="fp16"),
        make_endpoint("together/fp8", "Together", quantization="fp8"),
    )
    assert [ep.tag for ep in filter_endpoints(endpoints, old.filters)] == ["venice/fp8"]


# --------------------------------------------------------------------------- #
# Effective settings: global -> override -> explicit CLI
# --------------------------------------------------------------------------- #
def test_effective_settings_priority_and_empty_override_cancels_inherited_list() -> None:
    settings = parse_settings(
        {
            "filters": {
                "include_endpoint_tags": ["global/q"],
                "exclude_endpoint_tags": ["global-bad/q"],
            },
            "model_overrides": {
                MODEL: {
                    "filters": {
                        "include_endpoint_tags": ["override/q"],
                        "exclude_endpoint_tags": ["override-bad/q"],
                    }
                }
            },
        }
    )
    inherited = services.effective_settings(settings, MODEL, MODEL, services.RunOverrides())
    assert inherited.filters.include_endpoint_tags == ["override/q"]
    assert inherited.filters.exclude_endpoint_tags == ["override-bad/q"]

    cli_values = services.effective_settings(
        settings,
        MODEL,
        MODEL,
        services.RunOverrides(
            include_endpoint_tags=(" cli-one/q ", "cli-two/q", ""),
            exclude_endpoint_tags=(),
        ),
    )
    assert cli_values.filters.include_endpoint_tags == ["cli-one/q", "cli-two/q"]
    assert cli_values.filters.exclude_endpoint_tags == []

    only_include = services.effective_settings(
        settings,
        MODEL,
        MODEL,
        services.RunOverrides(include_endpoint_tags=()),
    )
    assert only_include.filters.include_endpoint_tags == []
    assert only_include.filters.exclude_endpoint_tags == ["override-bad/q"]

    only_exclude = services.effective_settings(
        settings,
        MODEL,
        MODEL,
        services.RunOverrides(exclude_endpoint_tags=("cli-bad/q",)),
    )
    assert only_exclude.filters.include_endpoint_tags == ["override/q"]
    assert only_exclude.filters.exclude_endpoint_tags == ["cli-bad/q"]

    global_cleared = services.effective_settings(
        settings,
        "other/model",
        "other/model",
        services.RunOverrides(include_endpoint_tags=(), exclude_endpoint_tags=()),
    )
    assert global_cleared.filters.include_endpoint_tags == []
    assert global_cleared.filters.exclude_endpoint_tags == []


# --------------------------------------------------------------------------- #
# CLI parser, repeated flags and replacement semantics
# --------------------------------------------------------------------------- #
def test_endpoint_tag_flags_parse_both_positions_and_are_repeatable() -> None:
    parser = cli.build_parser()
    for base in (["update"], ["list-providers", "--model", "a/b"]):
        defaults = parser.parse_args(base)
        assert getattr(defaults, "include_endpoint_tag", None) is None
        assert getattr(defaults, "exclude_endpoint_tag", None) is None
        flags = [
            "--include-endpoint-tag",
            "a/q",
            "--include-endpoint-tag",
            "B/q",
            "--exclude-endpoint-tag",
            "bad/q",
            "--exclude-endpoint-tag",
            "other/q",
        ]
        for argv in (flags + base, base + flags):
            ns = parser.parse_args(argv)
            assert ns.include_endpoint_tag == ["a/q", "B/q"]
            assert ns.exclude_endpoint_tag == ["bad/q", "other/q"]


@pytest.mark.parametrize(
    "argv",
    [
        ["--include-endpoint-tag", "a/q", "discover"],
        ["--exclude-endpoint-tag", "a/q", "discover"],
        ["--include-endpoint-tag", "a/q", "status"],
        ["--exclude-endpoint-tag", "a/q", "validate"],
        ["discover", "--include-endpoint-tag", "a/q"],
        ["status", "--exclude-endpoint-tag", "a/q"],
    ],
)
def test_endpoint_tag_flags_rejected_for_other_commands(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(argv)
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err


def test_cli_repeated_flags_replace_inherited_lists_and_empty_value_cancels(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A"),
        make_endpoint("b/q", "B"),
        make_endpoint("c/q", "C"),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: endpoints}))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        'include_endpoint_tags = ["b/q"]\n'
        'exclude_endpoint_tags = ["c/q"]\n',
    )

    inherited = _list_json(monkeypatch, capsys, settings_file)
    assert [item["tag"] for item in inherited["providers"]] == ["b/q"]

    for before in (True, False):
        replaced = _list_json(
            monkeypatch,
            capsys,
            settings_file,
            "--include-endpoint-tag",
            "a/q",
            "--include-endpoint-tag",
            "c/q",
            "--exclude-endpoint-tag",
            "b/q",
            before=before,
        )
        assert [item["tag"] for item in replaced["providers"]] == ["a/q", "c/q"]
        reasons = _excluded_reasons(replaced)
        assert set(reasons) == {"b/q"}
        assert any("exclude_endpoint_tags" in reason for reason in reasons["b/q"])

    cancelled = _list_json(
        monkeypatch,
        capsys,
        settings_file,
        "--include-endpoint-tag",
        "",
        "--exclude-endpoint-tag",
        "",
    )
    assert [item["tag"] for item in cancelled["providers"]] == ["a/q", "b/q", "c/q"]
    assert cancelled["excluded_providers"] == []


def test_cli_conflict_and_missing_tag_diagnostics_json_and_explain(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A"),
        make_endpoint("b/q", "B"),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: endpoints}))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        'include_endpoint_tags = ["a/q"]\n'
        'exclude_endpoint_tags = ["a/q"]\n',
    )
    payload = _list_json(monkeypatch, capsys, settings_file)
    assert payload["providers"] == []
    reasons = _excluded_reasons(payload)
    assert set(reasons) == {"a/q", "b/q"}
    conflict_text = "\n".join(reasons["a/q"])
    assert "include_endpoint_tags" in conflict_text
    assert "exclude_endpoint_tags" in conflict_text
    assert "exclusion wins" in conflict_text
    assert any("include_endpoint_tags" in reason for reason in reasons["b/q"])
    assert any("exclusion wins" in warning for warning in payload["warnings"])

    assert (
        cli.main(
            [
                "list-providers",
                "--model",
                MODEL,
                "--settings",
                str(settings_file),
                "--explain",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "a/q" in out and "excluded by filters" in out
    assert "exclusion wins" in out
    assert "b/q" in out and "include_endpoint_tags" in out

    missing_file = env.root / "missing-tag.toml"
    _write(
        missing_file,
        'min_providers = 1\n[filters]\ninclude_endpoint_tags = ["a/q", "ghost/q"]\n',
    )
    missing_payload = _list_json(monkeypatch, capsys, missing_file)
    missing_warnings = [w for w in missing_payload["warnings"] if "ghost/q" in w]
    assert len(missing_warnings) == 1
    assert "absent" in missing_warnings[0] and "kept in settings" in missing_warnings[0]

    assert (
        cli.main(
            [
                "list-providers",
                "--model",
                MODEL,
                "--settings",
                str(missing_file),
            ]
        )
        == 0
    )
    standard = capsys.readouterr().out
    ghost_lines = [line for line in standard.splitlines() if "ghost/q" in line]
    assert len(ghost_lines) == 1
    assert "absent" in ghost_lines[0]


def test_list_providers_empty_api_response_reports_missing_tags(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        'include_endpoint_tags = ["ghost/q"]\n'
        'exclude_endpoint_tags = ["gone/q"]\n',
    )
    fake = FakeClient({MODEL: EmptyEndpointsError("OpenRouter returned an empty endpoints list")})
    _patch_fake(monkeypatch, fake)
    assert (
        cli.main(
            [
                "list-providers",
                "--model",
                MODEL,
                "--settings",
                str(settings_file),
                "--json",
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)[0]
    assert payload["providers"] == []
    assert "empty endpoints list" in captured.err
    assert any("ghost/q" in warning and "absent" in warning for warning in payload["warnings"])
    assert any("gone/q" in warning and "absent" in warning for warning in payload["warnings"])

    empty_list_fake = FakeClient({MODEL: []})
    _patch_fake(monkeypatch, empty_list_fake)
    payload2 = _list_json(monkeypatch, capsys, settings_file)
    assert payload2["providers"] == []
    assert any("ghost/q" in warning for warning in payload2["warnings"])


# --------------------------------------------------------------------------- #
# Update: parity, removal consequences, empty response and V2
# --------------------------------------------------------------------------- #
def test_update_and_list_providers_have_same_endpoint_tag_reasons_and_selection(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A", prompt="0.000001", completion="0.000002"),
        make_endpoint("b/q", "B", prompt="0.000002", completion="0.000001"),
        make_endpoint("c/q", "C", prompt="0.000003", completion="0.000003"),
    )
    _patch_fake(
        monkeypatch,
        FakeClient({MODEL: endpoints}, models=[make_model_info(MODEL)]),
    )
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        'include_endpoint_tags = ["a/q", "b/q", "ghost/q"]\n'
        'exclude_endpoint_tags = ["b/q"]\n',
    )
    list_payload = _list_json(monkeypatch, capsys, settings_file)
    assert [item["tag"] for item in list_payload["providers"]] == ["a/q"]
    list_reasons = _excluded_reasons(list_payload)
    assert set(list_reasons) == {"b/q", "c/q"}
    assert any("include_endpoint_tags" in warning for warning in list_payload["warnings"])
    assert any("ghost/q" in warning for warning in list_payload["warnings"])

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
    update_reasons: dict[str, list[str]] = {}
    for line in out.splitlines():
        stripped = line.strip()
        marker = "): excluded by filters: "
        if marker not in stripped:
            continue
        head, reasons_text = stripped.split(marker, 1)
        tag = head.split(" (", 1)[0]
        update_reasons[tag] = reasons_text.split("; ")
    assert update_reasons == list_reasons
    assert "ghost/q" in out and "absent" in out
    assert "3 endpoint(s) fetched, 1 passed filters, 1 selected" in out


def test_update_selects_only_allowed_tags_and_preserves_user_variant_and_auto(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A", prompt="0.000001", completion="0.000002"),
        make_endpoint("b/q", "B", prompt="0.000002", completion="0.000001"),
    )
    settings = replace(
        Settings(),
        min_providers=1,
        filters=Filters(include_endpoint_tags=["a/q"]),
    )
    result = _run(env, target, FakeClient({MODEL: endpoints}), settings)
    assert result.exit_code == 0
    variants = _variants(target)
    ids = [item["id"] for item in variants]
    assert "high" in ids
    assert "Provider: A" in ids
    assert "Provider: B" not in ids
    auto = next(item for item in variants if item["id"] == "Provider: Auto (OpenRouter)")
    assert auto["body"] == {"provider": {"sort": "price"}}


def test_removal_of_managed_endpoint_by_absent_tag_and_by_exclude_tag(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    initial = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A", prompt="0.000001", completion="0.000002"),
        make_endpoint("b/q", "B", prompt="0.000002", completion="0.000001"),
    )
    settings = replace(
        Settings(),
        min_providers=1,
        filters=Filters(include_endpoint_tags=["a/q", "b/q"]),
    )
    first = _run(env, target, FakeClient({MODEL: initial}), settings)
    assert first.exit_code == 0
    assert {item["id"] for item in _variants(target)} >= {
        "high",
        "Provider: A",
        "Provider: B",
        "Provider: Auto (OpenRouter)",
    }
    # Confirmed disappearance from the API removes only the owned variant and keeps
    # the manual tag in settings; the missing tag is diagnosed.
    only_b = make_endpoints(
        MODEL,
        make_endpoint("b/q", "B", prompt="0.000002", completion="0.000001"),
    )
    absent = _prepare(env, target, FakeClient({MODEL: only_b}), settings)
    decisions = {item.variant_id: item for item in absent.preview.models[0].decisions}
    assert decisions["Provider: A"].action == "remove"
    assert decisions["Provider: A"].reason_code == "endpoint_absent"
    assert decisions[None].reason_code == "user_owned"
    assert any(
        "a/q" in issue.message and "absent" in issue.message for issue in absent.preview.issues
    )
    applied = _run(env, target, FakeClient({MODEL: only_b}), settings)
    assert applied.exit_code == 0
    ids = {item["id"] for item in _variants(target)}
    assert "Provider: A" not in ids
    assert {"high", "Provider: B", "Provider: Auto (OpenRouter)"} <= ids
    assert settings.filters.include_endpoint_tags == ["a/q", "b/q"]

    # Excluding a previously managed endpoint by exact tag removes it with the
    # filter reason while preserving the user variant and Auto.
    excluded_settings = replace(
        settings,
        filters=Filters(
            include_endpoint_tags=["a/q", "b/q"],
            exclude_endpoint_tags=["b/q"],
        ),
    )
    excluded = _prepare(env, target, FakeClient({MODEL: only_b}), excluded_settings)
    excluded_decisions = {item.variant_id: item for item in excluded.preview.models[0].decisions}
    assert excluded_decisions["Provider: B"].action == "remove"
    assert excluded_decisions["Provider: B"].reason_code == "excluded_by_filter"
    assert excluded_decisions[None].reason_code == "user_owned"
    excluded_applied = _run(env, target, FakeClient({MODEL: only_b}), excluded_settings)
    assert excluded_applied.exit_code == 0
    ids_after = {item["id"] for item in _variants(target)}
    assert ids_after == {"high"}


def test_update_empty_response_keeps_variants_and_reports_missing_tags(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    initial = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A", prompt="0.000001", completion="0.000002"),
        make_endpoint("b/q", "B", prompt="0.000002", completion="0.000001"),
    )
    settings = replace(
        Settings(),
        min_providers=1,
        filters=Filters(include_endpoint_tags=["a/q", "b/q", "ghost/q"]),
    )
    assert _run(env, target, FakeClient({MODEL: initial}), settings).exit_code == 0
    config_before = target.read_bytes()
    state_before = StateStore(env.paths, target).path.read_bytes()

    for empty_client in (
        FakeClient({MODEL: EmptyEndpointsError("OpenRouter returned an empty endpoints list")}),
        FakeClient({MODEL: []}),
    ):
        result = _run(env, target, empty_client, settings)
        assert result.exit_code == 0
        assert result.failures == []
        assert target.read_bytes() == config_before
        assert StateStore(env.paths, target).path.read_bytes() == state_before
        ghost_warnings = [warning for warning in result.warnings if "ghost/q" in warning]
        assert len(ghost_warnings) == 1
        assert "absent" in ghost_warnings[0] and "kept in settings" in ghost_warnings[0]
        assert any("a/q" in warning for warning in result.warnings)
        assert any("b/q" in warning for warning in result.warnings)


def test_v2_protects_previous_variants_when_metadata_is_incomplete(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    initial = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A", prompt="0.000001", completion="0.000002"),
        make_endpoint("b/q", "B", prompt="0.000002", completion="0.000001"),
    )
    settings = replace(
        Settings(),
        min_providers=1,
        network=NetworkSettings(
            timeout_seconds=5.0,
            retries=0,
            backoff_base_seconds=0.0,
            backoff_max_seconds=0.0,
            max_concurrency=2,
        ),
        filters=Filters(
            require_tools=True,
            include_endpoint_tags=["a/q", "b/q"],
        ),
    )
    assert _run(env, target, FakeClient({MODEL: initial}), settings).exit_code == 0
    config_before = target.read_bytes()
    state_before = StateStore(env.paths, target).path.read_bytes()

    damaged = make_endpoint("a/q", "A", prompt="0.000001", completion="0.000002")
    damaged.pop("supported_parameters")
    good = make_endpoint("b/q", "B", prompt="0.000002", completion="0.000001")
    client = _real_client(
        env,
        settings,
        FakeOpener([FakeResponse(_payload(MODEL, damaged, good))]),
    )
    result = _run(env, target, client, settings)
    assert result.exit_code == 1
    assert any("incomplete" in failure for failure in result.failures)
    assert target.read_bytes() == config_before
    assert StateStore(env.paths, target).path.read_bytes() == state_before


# --------------------------------------------------------------------------- #
# Favorites, limits and max_variants remain unchanged
# --------------------------------------------------------------------------- #
def test_favorites_and_limits_are_not_bypassed_by_endpoint_tags(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("a/q", "A", prompt="0.000001", completion="0.000002"),
        make_endpoint("b/q", "B", prompt="0.000002", completion="0.000001"),
        make_endpoint("c/q", "C", prompt="0.000003", completion="0.000003"),
    )
    settings = replace(
        Settings(),
        min_providers=1,
        max_providers=1,
        always_include_providers=["B"],
        filters=Filters(
            include_endpoint_tags=["a/q", "b/q", "c/q"],
            exclude_endpoint_tags=["b/q"],
        ),
    )
    result = _run(env, target, FakeClient({MODEL: endpoints}), settings)
    assert result.exit_code == 0
    assert [item["id"] for item in _variants(target)] == [
        "Provider: A",
        "Provider: Auto (OpenRouter)",
    ]
    assert any(
        "B" in warning and "excluded by filters" in warning and "exclude_endpoint_tags" in warning
        for warning in result.warnings
    )

    one_tag = replace(
        Settings(),
        min_providers=2,
        filters=Filters(include_endpoint_tags=["a/q"]),
    )
    no_managed = _run(env, target, FakeClient({MODEL: endpoints}), one_tag)
    assert no_managed.exit_code == 0
    # min_providers=2 is still enforced after exact-tag filtering.
    assert [item["id"] for item in _variants(target)] == []

    limited_variants = replace(
        Settings(),
        min_providers=1,
        max_variants=1,
        filters=Filters(include_endpoint_tags=["a/q", "b/q"]),
    )
    truncated = _run(env, target, FakeClient({MODEL: endpoints}), limited_variants)
    assert truncated.exit_code == 0
    assert [item["id"] for item in _variants(target)] == ["Provider: A"]
    assert any("truncated" in warning for warning in truncated.warnings)
