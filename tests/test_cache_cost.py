"""Cache token pricing, percentages, sorting and CLI output tests (S05)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints, make_model_info
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import SettingsError
from opencode_provider_sync.providers import (
    missing_cost_category,
    sort_endpoints,
    typical_request_cost,
)
from opencode_provider_sync.settings import CostSettings, load_settings, parse_settings

MODEL = "deepseek/test-model"
MODEL2 = "qwen/other-model"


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


def _endpoint(
    tag: str,
    name: str,
    *,
    prompt: str = "0.000001",
    completion: str = "0.000002",
    cache_read: str | None = None,
    cache_write: str | None = None,
    cache_write_1h: str | None = None,
    request: str | None = None,
    discount: float | None = None,
) -> Any:
    raw = make_endpoint(
        tag,
        name,
        prompt=prompt,
        completion=completion,
        request=request,
        discount=discount or 0,
    )
    if discount is not None:
        raw["pricing"]["discount"] = discount
    if cache_read is not None:
        raw["pricing"]["input_cache_read"] = cache_read
    if cache_write is not None:
        raw["pricing"]["input_cache_write"] = cache_write
    if cache_write_1h is not None:
        raw["pricing"]["input_cache_write_1h"] = cache_write_1h
    return make_endpoints(MODEL, raw)[0]


def _patch_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> None:
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)


# --------------------------------------------------------------------------- #
# K03: exact Decimal cache read calculation and order change
# --------------------------------------------------------------------------- #
def test_k03_cache_read_exact_decimal_and_order_change() -> None:
    cheap_cache = _endpoint(
        "cache/fp8",
        "Cache",
        prompt="0.000002",
        completion="0",
        cache_read="0.0000001",
    )
    low_input = _endpoint(
        "input/fp8",
        "Input",
        prompt="0.000001",
        completion="0",
        cache_read="0.0000005",
    )
    base = dict(input_tokens=10000, output_tokens=0)
    at_9988 = CostSettings(**base, cache_read_percent=Decimal("99.88"))
    at_0 = CostSettings(**base, cache_read_percent=Decimal("0"))
    at_100 = CostSettings(**base, cache_read_percent=Decimal("100"))

    assert typical_request_cost(cheap_cache, at_9988) == Decimal("0.0010228")
    assert typical_request_cost(cheap_cache, at_0) == Decimal("0.02")
    assert typical_request_cost(cheap_cache, at_100) == Decimal("0.001")
    assert typical_request_cost(low_input, at_9988) == Decimal("0.005006")

    assert [
        ep.tag for ep in sort_endpoints([cheap_cache, low_input], "request_cost", cost=at_0)
    ] == [
        "input/fp8",
        "cache/fp8",
    ]
    assert [
        ep.tag for ep in sort_endpoints([cheap_cache, low_input], "request_cost", cost=at_9988)
    ] == ["cache/fp8", "input/fp8"]


# --------------------------------------------------------------------------- #
# K04: mixed input shares, write tariff, request fee and missing tariffs
# --------------------------------------------------------------------------- #
def test_k04_mixed_input_shares_and_request_fee() -> None:
    ep = _endpoint(
        "p/fp8",
        "P",
        prompt="0.000002",
        completion="0.000004",
        cache_read="0.0000002",
        cache_write="0.000003",
        request="0.01",
    )
    cost = CostSettings(
        input_tokens=1000,
        output_tokens=100,
        cache_read_percent=Decimal("60"),
        cache_write_percent=Decimal("10"),
    )
    assert typical_request_cost(ep, cost) == Decimal("0.01142")
    assert missing_cost_category(ep, cost) is None

    write_only = CostSettings(
        input_tokens=1000,
        output_tokens=100,
        cache_read_percent=Decimal("0"),
        cache_write_percent=Decimal("100"),
    )
    assert typical_request_cost(ep, write_only) == Decimal("0.0134")

    zero_input = CostSettings(
        input_tokens=0,
        output_tokens=100,
        cache_read_percent=Decimal("100"),
        cache_write_percent=Decimal("0"),
    )
    assert typical_request_cost(ep, zero_input) == Decimal("0.0104")

    no_request = _endpoint(
        "q/fp8",
        "Q",
        prompt="0.000002",
        completion="0.000004",
        cache_read="0.0000002",
        cache_write="0.000003",
    )
    assert typical_request_cost(no_request, cost) == Decimal("0.00142")

    missing = _endpoint("m/fp8", "M", prompt="0.000002", completion="0.000004")
    no_cache_share = CostSettings(
        input_tokens=1000,
        output_tokens=100,
        cache_read_percent=Decimal("0"),
        cache_write_percent=Decimal("0"),
    )
    assert typical_request_cost(missing, no_cache_share) == Decimal("0.0024")

    read_share = CostSettings(
        input_tokens=1000,
        output_tokens=100,
        cache_read_percent=Decimal("10"),
        cache_write_percent=Decimal("0"),
    )
    assert typical_request_cost(missing, read_share) is None
    assert missing_cost_category(missing, read_share) == "cache_read_price"

    write_share = CostSettings(
        input_tokens=1000,
        output_tokens=100,
        cache_read_percent=Decimal("0"),
        cache_write_percent=Decimal("10"),
    )
    assert typical_request_cost(missing, write_share) is None
    assert missing_cost_category(missing, write_share) == "cache_write_price"

    # One-hour write tariff never substitutes for the standard write tariff.
    only_1h = _endpoint(
        "h/fp8",
        "H",
        prompt="0.000002",
        completion="0.000004",
        cache_write_1h="0.000008",
    )
    assert typical_request_cost(only_1h, write_share) is None
    assert missing_cost_category(only_1h, write_share) == "cache_write_price"

    # Confirmed zero tariffs are valid and cost zero for that category.
    zero_rates = _endpoint(
        "z/fp8",
        "Z",
        prompt="0.000002",
        completion="0.000004",
        cache_read="0",
        cache_write="0",
    )
    both_shares = CostSettings(
        input_tokens=1000,
        output_tokens=0,
        cache_read_percent=Decimal("50"),
        cache_write_percent=Decimal("50"),
    )
    assert typical_request_cost(zero_rates, both_shares) == Decimal("0")
    assert missing_cost_category(zero_rates, both_shares) is None

    # Zero input tokens skip cache tariff reads even at 100% share.
    missing_zero_input = CostSettings(
        input_tokens=0,
        output_tokens=0,
        cache_read_percent=Decimal("100"),
        cache_write_percent=Decimal("0"),
    )
    assert typical_request_cost(missing, missing_zero_input) == Decimal("0")
    assert missing_cost_category(missing, missing_zero_input) is None


# --------------------------------------------------------------------------- #
# K05: settings parsing, inheritance, explicit zero and validation
# --------------------------------------------------------------------------- #
def test_k05_old_toml_defaults_to_zero_and_keeps_old_cost() -> None:
    settings = parse_settings({"cost": {"input_tokens": 1000, "output_tokens": 100}})
    assert settings.cost.cache_read_percent == Decimal("0")
    assert settings.cost.cache_write_percent == Decimal("0")
    ep = _endpoint("p/fp8", "P", prompt="0.000002", completion="0.000004")
    assert typical_request_cost(ep, settings.cost) == Decimal("0.0024")


def test_k05_global_and_model_percentages_inherit_and_explicit_zero_resets() -> None:
    settings = parse_settings(
        {
            "cost": {
                "input_tokens": 1000,
                "output_tokens": 0,
                "cache_read_percent": 99.88,
                "cache_write_percent": 0,
            },
            "model_overrides": {
                MODEL: {"cost": {"cache_write_percent": 0.12}},
                MODEL2: {"cost": {"cache_read_percent": 0}},
            },
        }
    )
    assert settings.cost.cache_read_percent == Decimal("99.88")
    assert settings.cost.cache_write_percent == Decimal("0")

    model = settings.for_model(MODEL)
    assert model.cost.cache_read_percent == Decimal("99.88")
    assert model.cost.cache_write_percent == Decimal("0.12")

    reset_read = settings.for_model(MODEL2)
    assert reset_read.cost.cache_read_percent == Decimal("0")
    assert reset_read.cost.cache_write_percent == Decimal("0")

    unknown = settings.for_model("unknown/model")
    assert unknown.cost.cache_read_percent == Decimal("99.88")
    assert unknown.cost.cache_write_percent == Decimal("0")


def test_k05_toml_percent_preserves_decimal_precision(tmp_path: Path) -> None:
    settings_path = tmp_path / "config.toml"
    settings_path.write_text(
        "[cost]\ncache_read_percent = 99.88\ncache_write_percent = 0\n",
        encoding="utf-8",
    )
    settings = load_settings(settings_path, explicit=True)
    assert settings.cost.cache_read_percent == Decimal("99.88")
    assert settings.cost.cache_read_percent != Decimal("100")
    assert str(settings.cost.cache_read_percent) == "99.88"


@pytest.mark.parametrize(
    "data",
    [
        {"cost": {"cache_read_percent": -1}},
        {"cost": {"cache_read_percent": 101}},
        {"cost": {"cache_read_percent": True}},
        {"cost": {"cache_read_percent": "50"}},
        {"cost": {"cache_read_percent": float("inf")}},
        {"cost": {"cache_read_percent": float("nan")}},
        {"cost": {"cache_write_percent": -0.1}},
        {"cost": {"cache_write_percent": 100.1}},
        {"cost": {"cache_write_percent": False}},
        {"cost": {"cache_write_percent": "10"}},
        {"cost": {"cache_read_percent": 60, "cache_write_percent": 50}},
        {
            "cost": {"cache_read_percent": 60},
            "model_overrides": {MODEL: {"cost": {"cache_write_percent": 50}}},
        },
        {
            "cost": {"cache_write_percent": 50},
            "model_overrides": {MODEL: {"cost": {"cache_read_percent": 60}}},
        },
        {
            "model_overrides": {MODEL: {"cost": {"cache_read_percent": 101}}},
        },
        {
            "model_overrides": {
                MODEL: {"cost": {"cache_read_percent": 60, "cache_write_percent": 50}}
            }
        },
        {"model_overrides": {MODEL: {"cost": {"cache_read_percent": "10"}}}},
        {"model_overrides": {MODEL: {"cost": {"cache_write_percent": True}}}},
    ],
)
def test_k05_invalid_percentages_and_sums_are_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(SettingsError):
        parse_settings(data)


# --------------------------------------------------------------------------- #
# K06: sort modes and CLI list-providers/update parity
# --------------------------------------------------------------------------- #
def _cli_endpoints() -> list[Any]:
    return [
        _endpoint(
            "b/fp8",
            "Bravo",
            prompt="0.000002",
            completion="0.000002",
            cache_read="0.0000002",
            cache_write="0.0000004",
            cache_write_1h="0.0000008",
        ),
        _endpoint(
            "a/fp8",
            "Alpha",
            prompt="0.000001",
            completion="0.000003",
            cache_read="0.0000001",
            cache_write="0.0000006",
        ),
        _endpoint("c/fp8", "Charlie", prompt="0.000003", completion="0.000001"),
    ]


def test_cache_sort_modes_zero_before_unknown_and_tie_break() -> None:
    zero = _endpoint("z/fp8", "Zeta", cache_read="0", cache_write="0")
    known = _endpoint("a/fp8", "Alpha", cache_read="0.0000002", cache_write="0.0000003")
    tie = _endpoint("b/fp8", "Beta", cache_read="0.0000002", cache_write="0.0000003")
    unknown = _endpoint("m/fp8", "Middle")
    items = [unknown, tie, known, zero]
    assert [ep.tag for ep in sort_endpoints(items, "cache_read")] == [
        "z/fp8",
        "a/fp8",
        "b/fp8",
        "m/fp8",
    ]
    assert [ep.tag for ep in sort_endpoints(items, "cache_write")] == [
        "z/fp8",
        "a/fp8",
        "b/fp8",
        "m/fp8",
    ]
    # Priority remains the first key, then the cache-aware estimate.
    preferred = sort_endpoints(
        items,
        "priority",
        preferred_providers=["Middle"],
        cost=CostSettings(cache_read_percent=Decimal("100"), output_tokens=0),
    )
    assert preferred[0].tag == "m/fp8"


def test_k06_default_json_and_table_unchanged_without_cache_options(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeClient({MODEL: _cli_endpoints()}, models=[make_model_info(MODEL)])
    _patch_fake(monkeypatch, fake)
    assert cli.main(["list-providers", "--model", MODEL, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)[0]
    expected_top = {
        "model",
        "source",
        "reasoning_mode",
        "reasoning_efforts",
        "model_reasoning",
        "selected_endpoints",
        "max_providers",
        "max_variants",
        "always_include_providers",
        "planned_variants",
        "warnings",
        "conflicts",
        "excluded_providers",
        "providers",
    }
    assert set(payload) == expected_top
    expected_provider = {
        "variant",
        "variants",
        "provider",
        "tag",
        "quantization",
        "context_length",
        "input_price_per_million",
        "output_price_per_million",
        "estimated_request_cost_usd",
        "tools",
        "reasoning",
        "reasoning_efforts",
        "kept_reasoning_efforts",
        "filter_reasons",
        "selected",
        "favorite",
        "decision",
        "status",
        "service_tier",
        "uptime_last_1d",
    }
    for provider in payload["providers"]:
        assert set(provider) == expected_provider

    assert cli.main(["list-providers", "--model", MODEL]) == 0
    table = capsys.readouterr().out
    assert "Cache read $/M" not in table
    assert "Cache write $/M" not in table


def test_k06_cache_prices_json_and_table_fields(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeClient({MODEL: _cli_endpoints()}, models=[make_model_info(MODEL)])
    _patch_fake(monkeypatch, fake)
    assert cli.main(["list-providers", "--model", MODEL, "--json", "--cache-prices"]) == 0
    payload = json.loads(capsys.readouterr().out)[0]
    providers = {provider["tag"]: provider for provider in payload["providers"]}
    assert providers["a/fp8"]["cache_read_price_per_million"] == "0.1"
    assert providers["a/fp8"]["cache_write_price_per_million"] == "0.6"
    assert providers["a/fp8"]["cache_write_1h_price_per_million"] is None
    assert providers["b/fp8"]["cache_read_price_per_million"] == "0.2"
    assert providers["b/fp8"]["cache_write_price_per_million"] == "0.4"
    assert providers["b/fp8"]["cache_write_1h_price_per_million"] == "0.8"
    assert providers["c/fp8"]["cache_read_price_per_million"] is None
    assert providers["c/fp8"]["cache_write_price_per_million"] is None
    assert providers["c/fp8"]["cache_write_1h_price_per_million"] is None

    assert cli.main(["list-providers", "--model", MODEL, "--cache-prices"]) == 0
    table = capsys.readouterr().out
    assert "Cache read $/M" in table
    assert "Cache write $/M" in table
    assert "Cache write 1h $/M" in table
    assert "0.1" in table and "0.6" in table and "0.8" in table

    # New sort automatically enables cache columns in the ordinary table.
    assert cli.main(["list-providers", "--model", MODEL, "--sort", "cache_read"]) == 0
    sorted_table = capsys.readouterr().out
    assert "Cache read $/M" in sorted_table
    rows = [line for line in sorted_table.splitlines() if "Provider: " in line]
    assert "Alpha" in rows[0] and "Bravo" in rows[1] and "Charlie" in rows[2]

    # Non-zero configured shares also enable cache columns.
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        "[cost]\ncache_read_percent = 10\ncache_write_percent = 0\n",
        encoding="utf-8",
    )
    assert cli.main(["list-providers", "--model", MODEL, "--settings", str(settings_file)]) == 0
    shares_table = capsys.readouterr().out
    assert "Cache read $/M" in shares_table


def test_k06_cache_sorts_and_explain_shares(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeClient({MODEL: _cli_endpoints()}, models=[make_model_info(MODEL)])
    _patch_fake(monkeypatch, fake)

    assert cli.main(["list-providers", "--model", MODEL, "--sort", "cache_read", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)[0]
    assert [p["tag"] for p in payload["providers"]] == ["a/fp8", "b/fp8", "c/fp8"]

    assert cli.main(["list-providers", "--model", MODEL, "--sort", "cache_write", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)[0]
    assert [p["tag"] for p in payload["providers"]] == ["b/fp8", "a/fp8", "c/fp8"]

    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        "[cost]\ninput_tokens = 10000\noutput_tokens = 0\n"
        "cache_read_percent = 99.88\ncache_write_percent = 0\n",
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
                "--explain",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Cost shares:" in out
    assert "cache_read_percent=99.88%" in out
    assert "cache_write_percent=0%" in out


def test_k06_missing_tariff_reason_and_all_unknown_warning(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("z/fp8", "Zeta", prompt="0.000003", completion="0.000001"),
        make_endpoint("a/fp8", "Alpha", prompt="0.000002", completion="0.000001"),
    )
    fake = FakeClient({MODEL: endpoints}, models=[make_model_info(MODEL)])
    _patch_fake(monkeypatch, fake)
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        'sort = "request_cost"\n'
        "[cost]\ninput_tokens = 10000\noutput_tokens = 0\n"
        "cache_read_percent = 100\ncache_write_percent = 0\n",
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
                "--explain",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)[0]
    assert all(provider["estimated_request_cost_usd"] == "n/a" for provider in payload["providers"])
    assert any(
        "request cost estimate is unavailable for all endpoints" in warning
        for warning in payload["warnings"]
    )
    assert [provider["tag"] for provider in payload["providers"]] == ["a/fp8", "z/fp8"]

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
    assert "cache_read_percent=100%" in out
    assert "estimated request cost: n/a (missing cache_read_price)" in out
    assert "Warning: Model deepseek/test-model: request cost estimate is unavailable" in out


def test_k06_request_cost_uses_cache_estimate_and_update_uses_same_winner(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Alpha is cheap on input but expensive to read; Bravo is the opposite.
    endpoints = make_endpoints(
        MODEL,
        {
            "name": "Alpha",
            "provider_name": "Alpha",
            "tag": "a/fp8",
            "pricing": {"prompt": "0.000001", "completion": "0", "input_cache_read": "0.0000005"},
            "quantization": "fp8",
            "context_length": 128000,
            "max_completion_tokens": 8000,
            "supported_parameters": ["tools", "reasoning"],
            "status": 0,
        },
        {
            "name": "Bravo",
            "provider_name": "Bravo",
            "tag": "b/fp8",
            "pricing": {"prompt": "0.000002", "completion": "0", "input_cache_read": "0.0000001"},
            "quantization": "fp8",
            "context_length": 128000,
            "max_completion_tokens": 8000,
            "supported_parameters": ["tools", "reasoning"],
            "status": 0,
        },
    )
    fake = FakeClient({MODEL: endpoints}, models=[make_model_info(MODEL)])
    _patch_fake(monkeypatch, fake)
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        "min_providers = 1\n"
        "max_providers = 1\n"
        'sort = "request_cost"\n'
        "[cost]\n"
        "input_tokens = 10000\n"
        "output_tokens = 0\n"
        "cache_read_percent = 0\n",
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
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)[0]
    assert [p["tag"] for p in payload["providers"]] == ["a/fp8", "b/fp8"]

    # With 100% cache reads Bravo becomes cheaper and wins both list and update.
    settings_file.write_text(
        "min_providers = 1\n"
        "max_providers = 1\n"
        'sort = "request_cost"\n'
        "[cost]\n"
        "input_tokens = 10000\n"
        "output_tokens = 0\n"
        "cache_read_percent = 100\n",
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
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)[0]
    assert [p["tag"] for p in payload["providers"]] == ["b/fp8", "a/fp8"]
    assert payload["selected_endpoints"] == 1
    assert payload["providers"][0]["selected"] is True

    assert (
        cli.main(
            [
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--yes",
            ]
        )
        == 0
    )
    capsys.readouterr()
    variants = ConfigDocument.load(target, strict=True).openrouter_models_v2()[MODEL]["variants"]
    assert [item["id"] for item in variants] == [
        "Provider: Bravo",
        "Provider: Auto (OpenRouter)",
    ]
