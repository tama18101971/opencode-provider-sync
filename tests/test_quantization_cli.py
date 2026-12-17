from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import (
    FakeClient,
    IsolatedEnv,
    make_endpoint,
    make_endpoints,
    make_model_info,
)
from opencode_provider_sync.config import ConfigDocument

MODEL = "deepseek/test-model"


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


def _quant_endpoints(model: str = MODEL) -> list[Any]:
    return make_endpoints(
        model,
        make_endpoint("q2/fp8", "Q2", quantization="Q2"),
        make_endpoint("q4/fp8", "Q4", quantization="Q4"),
        make_endpoint("int8/fp8", "Int8", quantization="INT8"),
        make_endpoint("fp8/fp8", "FP8", quantization="FP8"),
        make_endpoint("unknown/fp8", "Unknown", quantization="fp8+fp16"),
        make_endpoint("bf16/fp8", "BF16", quantization="BF16"),
    )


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


# --------------------------------------------------------------------------- #
# Parser contracts
# --------------------------------------------------------------------------- #
def test_quantization_flags_parse_both_positions_and_defaults() -> None:
    parser = cli.build_parser()
    for base in (["update"], ["list-providers", "--model", "a/b"]):
        defaults = parser.parse_args(base)
        assert defaults.min_quantization_bits is None
        assert defaults.allow_unknown_quantization is None

        for flags in (
            ["--min-quantization-bits", "6", "--no-allow-unknown-quantization"],
            ["--min-quantization-bits", "0", "--allow-unknown-quantization"],
        ):
            for argv in (flags + base, base + flags):
                ns = parser.parse_args(argv)
                assert ns.min_quantization_bits == int(flags[1])
                assert ns.allow_unknown_quantization is (flags[2] == "--allow-unknown-quantization")

    ns = parser.parse_args(["update", "--min-quantization-bits", "33"])
    assert ns.min_quantization_bits == 33


@pytest.mark.parametrize(
    "argv",
    [
        ["--min-quantization-bits", "8", "discover"],
        ["--allow-unknown-quantization", "discover"],
        ["--no-allow-unknown-quantization", "status"],
        ["--min-quantization-bits", "8", "validate"],
        ["discover", "--min-quantization-bits", "8"],
        ["status", "--allow-unknown-quantization"],
    ],
)
def test_quantization_flags_rejected_for_other_commands(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(argv)
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err


@pytest.mark.parametrize("value", ["-1", "true", "1.5", "8.0", "abc"])
@pytest.mark.parametrize("before", [True, False])
def test_invalid_cli_min_quantization_bits_rejected(
    value: str, before: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    flags = ["--min-quantization-bits", value]
    argv = flags + ["update"] if before else ["update"] + flags
    with pytest.raises(SystemExit) as info:
        cli.main(argv)
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err


# --------------------------------------------------------------------------- #
# list-providers: priority, zero/false, diagnostics and JSON
# --------------------------------------------------------------------------- #
def test_list_providers_global_override_and_cli_priority(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_fake(monkeypatch, FakeClient({MODEL: _quant_endpoints()}))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        "min_quantization_bits = 8\n"
        "allow_unknown_quantization = false\n"
        f'[model_overrides."{MODEL}".filters]\n'
        "min_quantization_bits = 4\n"
        "allow_unknown_quantization = true\n",
    )

    payload = _list_json(monkeypatch, capsys, settings_file)
    assert {provider["tag"] for provider in payload["providers"]} == {
        "q4/fp8",
        "int8/fp8",
        "fp8/fp8",
        "unknown/fp8",
        "bf16/fp8",
    }
    reasons = _excluded_reasons(payload)
    assert set(reasons) == {"q2/fp8"}
    assert any("quant_low(actual=2,minimum=4)" in reason for reason in reasons["q2/fp8"])

    flags = ["--min-quantization-bits", "8", "--no-allow-unknown-quantization"]
    for before in (True, False):
        payload = _list_json(monkeypatch, capsys, settings_file, *flags, before=before)
        assert {provider["tag"] for provider in payload["providers"]} == {
            "int8/fp8",
            "fp8/fp8",
            "bf16/fp8",
        }
        reasons = _excluded_reasons(payload)
        assert set(reasons) == {"q2/fp8", "q4/fp8", "unknown/fp8"}
        assert any("quant_low(actual=4,minimum=8)" in r for r in reasons["q4/fp8"])
        assert any("quant_unknown(minimum=8)" in r for r in reasons["unknown/fp8"])


def test_list_providers_override_zero_false_cancels_global(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_fake(monkeypatch, FakeClient({MODEL: _quant_endpoints()}))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        "min_quantization_bits = 8\n"
        "allow_unknown_quantization = true\n"
        f'[model_overrides."{MODEL}".filters]\n'
        "min_quantization_bits = 0\n"
        "allow_unknown_quantization = false\n",
    )
    payload = _list_json(monkeypatch, capsys, settings_file)
    assert {provider["tag"] for provider in payload["providers"]} == {
        "q2/fp8",
        "q4/fp8",
        "int8/fp8",
        "fp8/fp8",
        "unknown/fp8",
        "bf16/fp8",
    }
    assert payload["excluded_providers"] == []


def test_list_providers_cli_explicit_zero_and_false_override_global(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_fake(monkeypatch, FakeClient({MODEL: _quant_endpoints()}))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        "min_quantization_bits = 8\n"
        "allow_unknown_quantization = true\n",
    )

    default = _list_json(monkeypatch, capsys, settings_file)
    assert {provider["tag"] for provider in default["providers"]} == {
        "int8/fp8",
        "fp8/fp8",
        "unknown/fp8",
        "bf16/fp8",
    }

    zero = _list_json(monkeypatch, capsys, settings_file, "--min-quantization-bits", "0")
    assert {provider["tag"] for provider in zero["providers"]} == {
        "q2/fp8",
        "q4/fp8",
        "int8/fp8",
        "fp8/fp8",
        "unknown/fp8",
        "bf16/fp8",
    }

    no_unknown = _list_json(
        monkeypatch,
        capsys,
        settings_file,
        "--no-allow-unknown-quantization",
    )
    assert {provider["tag"] for provider in no_unknown["providers"]} == {
        "int8/fp8",
        "fp8/fp8",
        "bf16/fp8",
    }
    reasons = _excluded_reasons(no_unknown)
    assert "unknown/fp8" in reasons
    assert any("quant_unknown(minimum=8)" in r for r in reasons["unknown/fp8"])

    allow_unknown = _list_json(
        monkeypatch,
        capsys,
        settings_file,
        "--allow-unknown-quantization",
        before=True,
    )
    assert "unknown/fp8" in {provider["tag"] for provider in allow_unknown["providers"]}


def test_list_providers_quantization_diagnostics_json_and_explain(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("q4/fp8", "Q4", quantization="Q4"),
        make_endpoint("int8/fp8", "INT8", quantization="INT8"),
        make_endpoint("mixed/fp8", "Mixed", quantization="fp8+fp16"),
        make_endpoint("fp8/fp8", "FP8", quantization="FP8"),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: endpoints}))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "[filters]\n"
        'quantizations = ["fp8"]\n'
        "min_quantization_bits = 8\n"
        "allow_unknown_quantization = false\n",
    )

    payload = _list_json(monkeypatch, capsys, settings_file)
    assert [provider["tag"] for provider in payload["providers"]] == ["fp8/fp8"]
    reasons = _excluded_reasons(payload)
    assert set(reasons) == {"q4/fp8", "int8/fp8", "mixed/fp8"}

    assert any(
        "not in allowed list" in reason and "quant_exact" in reason for reason in reasons["q4/fp8"]
    )
    assert any(
        "quant_low(actual=4,minimum=8)" in reason and "'Q4'" in reason
        for reason in reasons["q4/fp8"]
    )

    assert any(
        "not in allowed list" in reason and "quant_exact" in reason
        for reason in reasons["int8/fp8"]
    )
    assert not any("quant_low" in reason for reason in reasons["int8/fp8"])

    assert any("quant_exact" in reason for reason in reasons["mixed/fp8"])
    assert any(
        "quant_unknown(minimum=8)" in reason and "'fp8+fp16'" in reason
        for reason in reasons["mixed/fp8"]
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
    assert "q4/fp8" in out and "excluded by filters" in out
    assert "quant_exact" in out
    assert "quant_low(actual=4,minimum=8)" in out and "'Q4'" in out
    assert "quant_unknown(minimum=8)" in out and "'fp8+fp16'" in out


def test_list_providers_missing_quantization_unknown_diagnostic(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = make_endpoint("missing/fp8", "Missing")
    missing.pop("quantization")
    endpoints = make_endpoints(
        MODEL,
        missing,
        make_endpoint("fp8/fp8", "FP8", quantization="FP8"),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: endpoints}))
    settings_file = env.root / "settings.toml"
    _write(settings_file, "[filters]\nmin_quantization_bits = 8\n")
    payload = _list_json(monkeypatch, capsys, settings_file)
    reasons = _excluded_reasons(payload)["missing/fp8"]
    assert any("quant_unknown(minimum=8)" in reason for reason in reasons)
    assert any("missing" in reason for reason in reasons)
    assert not any("None" in reason for reason in reasons)


def test_old_toml_cli_output_unchanged(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("fp8/fp8", "FP8", quantization="fp8"),
        make_endpoint("int8/fp8", "INT8", quantization="INT8"),
        make_endpoint("q4/fp8", "Q4", quantization="Q4"),
        make_endpoint("unknown/fp8", "Unknown", quantization="unknown"),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: endpoints}))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        'min_providers = 1\n[filters]\nquantizations = ["fp8"]\n',
    )
    payload = _list_json(monkeypatch, capsys, settings_file)
    assert [provider["tag"] for provider in payload["providers"]] == ["fp8/fp8"]
    reasons = _excluded_reasons(payload)
    assert reasons["int8/fp8"] == ["quantization 'int8' not in allowed list"]
    assert reasons["q4/fp8"] == ["quantization 'q4' not in allowed list"]
    assert reasons["unknown/fp8"] == ["quantization 'unknown' not in allowed list"]
    assert "quant_exact" not in json.dumps(payload)


def test_min_bits_above_32_warns_about_empty_result_in_cli(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("fp32/fp8", "FP32", quantization="fp32"),
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: endpoints}))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n[filters]\nmin_quantization_bits = 33\n",
    )
    payload = _list_json(monkeypatch, capsys, settings_file)
    assert payload["providers"] == []
    assert any("33" in warning and "empty" in warning.casefold() for warning in payload["warnings"])


@pytest.mark.parametrize(
    "text",
    [
        "[filters]\nmin_quantization_bits = -1\n",
        "[filters]\nmin_quantization_bits = true\n",
        "[filters]\nmin_quantization_bits = 1.5\n",
        '[filters]\nmin_quantization_bits = "8"\n',
        '[filters]\nallow_unknown_quantization = "true"\n',
        "[filters]\nallow_unknown_quantization = 1\n",
    ],
)
def test_invalid_quantization_toml_rejected_by_cli(
    env: IsolatedEnv,
    capsys: pytest.CaptureFixture[str],
    text: str,
) -> None:
    settings_file = env.root / "settings.toml"
    _write(settings_file, text)
    assert (
        cli.main(
            [
                "list-providers",
                "--model",
                MODEL,
                "--settings",
                str(settings_file),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err
    assert "min_quantization_bits" in captured.err or "allow_unknown_quantization" in captured.err


# --------------------------------------------------------------------------- #
# update: parity, CLI overrides, user variants and Auto
# --------------------------------------------------------------------------- #
def test_update_and_list_providers_have_same_filter_reasons(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("q4/fp8", "Q4", quantization="Q4"),
        make_endpoint("fp8/fp8", "FP8", quantization="FP8"),
        make_endpoint("mixed/fp8", "Mixed", quantization="fp8+fp16"),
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
        "min_quantization_bits = 8\n"
        "allow_unknown_quantization = true\n",
    )
    flags = ["--min-quantization-bits", "8", "--no-allow-unknown-quantization"]

    assert (
        cli.main(
            flags
            + [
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
    list_reasons = _excluded_reasons(payload)
    assert set(list_reasons) == {"q4/fp8", "mixed/fp8"}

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
                *flags,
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


def test_update_cli_explicit_zero_and_false_override_global(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("q4/fp8", "Q4", quantization="Q4"),
        make_endpoint("unknown/fp8", "Unknown", quantization="unknown"),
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
        "min_quantization_bits = 8\n"
        "allow_unknown_quantization = true\n",
    )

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
                "--min-quantization-bits",
                "0",
                "--no-allow-unknown-quantization",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "2 endpoint(s) selected" in out
    assert "excluded by filters" not in out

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
                "--no-allow-unknown-quantization",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "0 endpoint(s) selected" in out
    assert "q4/fp8" in out and "quant_low(actual=4,minimum=8)" in out
    assert "unknown/fp8" in out and "quant_unknown(minimum=8)" in out


def test_update_with_min_bits_preserves_user_variant_and_auto_body(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    endpoints = make_endpoints(
        MODEL,
        make_endpoint("q4/fp8", "Q4", quantization="Q4"),
        make_endpoint("fp8/fp8", "FP8", quantization="FP8"),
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
        "min_quantization_bits = 8\n"
        "allow_unknown_quantization = false\n",
    )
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
    variants = _variants(target)
    assert [variant["id"] for variant in variants] == [
        "high",
        "Provider: FP8",
        "Provider: Auto (OpenRouter)",
    ]
    assert variants[0]["body"] == {"mine": True}
    assert variants[2]["body"] == {"provider": {"sort": "price"}}
