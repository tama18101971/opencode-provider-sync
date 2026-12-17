"""BF1 B1: repeated endpoint tag CLI flags merge across root and subcommand."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.state import StateStore

MODEL = "lab/nebula"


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


def _endpoints() -> list[Any]:
    return make_endpoints(
        MODEL,
        make_endpoint("a", "Zulu", prompt="0.000001", completion="0.000002"),
        make_endpoint("a/q", "Echo", prompt="0.000002", completion="0.000001"),
        make_endpoint("beta", "Beta", prompt="0.000003", completion="0.000003"),
    )


def _patch_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> None:
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)


def _list_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    settings_file: Path,
    before: list[str],
    after: list[str],
) -> dict[str, Any]:
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    argv = [
        *before,
        "list-providers",
        "--model",
        MODEL,
        "--settings",
        str(settings_file),
        "--json",
        *after,
    ]
    assert cli.main(argv) == 0
    return json.loads(capsys.readouterr().out)[0]


def _tags(payload: dict[str, Any]) -> list[str]:
    return [item["tag"] for item in payload["providers"]]


def _variants(target: Path) -> list[dict[str, Any]]:
    doc = ConfigDocument.load(target)
    value = doc.openrouter_models_v2()[MODEL].get("variants", [])
    return list(value) if isinstance(value, list) else []


def _state_tags(env: IsolatedEnv, target: Path) -> dict[str, str | None]:
    state, _warnings = StateStore(env.paths, target).load()
    return {vid: record.tag for vid, record in state.models[MODEL].variants.items()}


@pytest.mark.parametrize("base", [["update"], ["list-providers", "--model", MODEL]])
def test_parser_merges_endpoint_tag_flags_before_and_after_command(base: list[str]) -> None:
    parser = cli.build_parser()
    argv = [
        "--include-endpoint-tag",
        "a",
        "--include-endpoint-tag",
        "a/q",
        "--exclude-endpoint-tag",
        "beta",
        *base,
        "--include-endpoint-tag",
        "omega",
        "--exclude-endpoint-tag",
        "a",
    ]
    ns = parser.parse_args(argv)
    assert ns.include_endpoint_tag == ["a", "a/q", "omega"]
    assert ns.exclude_endpoint_tag == ["beta", "a"]


def test_parser_preserves_absent_and_empty_endpoint_tag_flags() -> None:
    parser = cli.build_parser()
    absent = parser.parse_args(["update"])
    assert getattr(absent, "include_endpoint_tag", None) is None
    assert getattr(absent, "exclude_endpoint_tag", None) is None

    cleared = parser.parse_args(
        ["--include-endpoint-tag", "", "update", "--exclude-endpoint-tag", ""]
    )
    assert cleared.include_endpoint_tag == [""]
    assert cleared.exclude_endpoint_tag == [""]


@pytest.mark.parametrize("before_position", [True, False])
def test_list_providers_merges_repeated_flags_in_both_positions(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    before_position: bool,
) -> None:
    settings_file = env.root / "settings.toml"
    _write(settings_file, "min_providers = 1\n")
    include_flags = [
        "--include-endpoint-tag",
        "a",
        "--include-endpoint-tag",
        "a/q",
    ]
    exclude_flags = [
        "--exclude-endpoint-tag",
        "a",
        "--exclude-endpoint-tag",
        "a/q",
    ]
    if before_position:
        assert _tags(_list_json(monkeypatch, capsys, settings_file, include_flags, [])) == [
            "a",
            "a/q",
        ]
        assert _tags(_list_json(monkeypatch, capsys, settings_file, exclude_flags, [])) == ["beta"]
    else:
        assert _tags(_list_json(monkeypatch, capsys, settings_file, [], include_flags)) == [
            "a",
            "a/q",
        ]
        assert _tags(_list_json(monkeypatch, capsys, settings_file, [], exclude_flags)) == ["beta"]


def test_list_providers_merges_mixed_positions_include_and_exclude(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings_file = env.root / "settings.toml"
    _write(settings_file, "min_providers = 1\n")
    payload = _list_json(
        monkeypatch,
        capsys,
        settings_file,
        ["--include-endpoint-tag", "a", "--exclude-endpoint-tag", "beta"],
        ["--include-endpoint-tag", "a/q", "--exclude-endpoint-tag", "a/q"],
    )
    assert _tags(payload) == ["a"]


def test_list_providers_cli_mixed_list_replaces_global_and_override(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        'include_endpoint_tags = ["beta"]\n'
        'exclude_endpoint_tags = ["beta"]\n'
        f'[model_overrides."{MODEL}".filters]\n'
        'include_endpoint_tags = ["a"]\n'
        'exclude_endpoint_tags = ["a/q"]\n',
    )
    inherited = _list_json(monkeypatch, capsys, settings_file, [], [])
    assert _tags(inherited) == ["a"]

    replaced = _list_json(
        monkeypatch,
        capsys,
        settings_file,
        ["--include-endpoint-tag", "a/q", "--exclude-endpoint-tag", "a"],
        ["--include-endpoint-tag", "beta", "--exclude-endpoint-tag", "a/q"],
    )
    assert _tags(replaced) == ["beta"]


@pytest.mark.parametrize("before_position", [True, False])
def test_list_providers_empty_cli_value_clears_inherited_endpoint_tags(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    before_position: bool,
) -> None:
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        f'[model_overrides."{MODEL}".filters]\n'
        'include_endpoint_tags = ["a"]\n'
        'exclude_endpoint_tags = ["a/q"]\n',
    )
    clear_include = ["--include-endpoint-tag", ""]
    clear_exclude = ["--exclude-endpoint-tag", ""]
    if before_position:
        payload = _list_json(monkeypatch, capsys, settings_file, clear_include, clear_exclude)
    else:
        payload = _list_json(monkeypatch, capsys, settings_file, [], clear_include + clear_exclude)
    assert _tags(payload) == ["a", "a/q", "beta"]


@pytest.mark.parametrize(
    "command",
    [
        "discover",
        "list-models",
        "status",
        "validate",
        "backup",
        "restore",
        "install-schedule",
        "uninstall-schedule",
    ],
)
def test_endpoint_tag_flags_rejected_for_unsupported_commands(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for flags in (
        ["--include-endpoint-tag", "a"],
        ["--exclude-endpoint-tag", "a"],
    ):
        for argv in ([*flags, command], [command, *flags]):
            with pytest.raises(SystemExit) as info:
                cli.main(argv)
            assert info.value.code == 2
            captured = capsys.readouterr()
            assert captured.out == ""
            assert "usage:" in captured.err


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (
            [],
            [],
            {
                "high",
                "Provider: Zulu",
                "Provider: Echo",
                "Provider: Beta",
                "Provider: Auto (OpenRouter)",
            },
        ),
        (
            ["--include-endpoint-tag", "a", "--include-endpoint-tag", "a/q"],
            [],
            {"high", "Provider: Zulu", "Provider: Echo", "Provider: Auto (OpenRouter)"},
        ),
        (
            [],
            ["--include-endpoint-tag", "a", "--include-endpoint-tag", "a/q"],
            {"high", "Provider: Zulu", "Provider: Echo", "Provider: Auto (OpenRouter)"},
        ),
        (
            ["--include-endpoint-tag", "a"],
            ["--include-endpoint-tag", "a/q"],
            {"high", "Provider: Zulu", "Provider: Echo", "Provider: Auto (OpenRouter)"},
        ),
        (
            ["--exclude-endpoint-tag", "a"],
            ["--exclude-endpoint-tag", "a/q"],
            {"high", "Provider: Beta", "Provider: Auto (OpenRouter)"},
        ),
        (
            ["--include-endpoint-tag", "a", "--exclude-endpoint-tag", "beta"],
            ["--include-endpoint-tag", "a/q", "--exclude-endpoint-tag", "a/q"],
            {"high", "Provider: Zulu", "Provider: Auto (OpenRouter)"},
        ),
    ],
)
def test_update_endpoint_tag_cli_positions_absent_and_combined(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    before: list[str],
    after: list[str],
    expected: set[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    settings_file = env.root / "settings.toml"
    _write(settings_file, "min_providers = 1\n")
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    assert (
        cli.main(
            [
                *before,
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--yes",
                *after,
            ]
        )
        == 0
    )
    assert {item["id"] for item in _variants(target)} == expected


def test_update_empty_cli_value_clears_inherited_endpoint_tags(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        f'[model_overrides."{MODEL}".filters]\n'
        'include_endpoint_tags = ["a"]\n'
        'exclude_endpoint_tags = ["a/q"]\n',
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    assert (
        cli.main(
            [
                "--include-endpoint-tag",
                "",
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--yes",
                "--exclude-endpoint-tag",
                "",
            ]
        )
        == 0
    )
    assert {item["id"] for item in _variants(target)} == {
        "high",
        "Provider: Zulu",
        "Provider: Echo",
        "Provider: Beta",
        "Provider: Auto (OpenRouter)",
    }


def test_update_cli_mixed_list_replaces_global_and_override(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    settings_file = env.root / "settings.toml"
    _write(
        settings_file,
        "min_providers = 1\n"
        "[filters]\n"
        'include_endpoint_tags = ["beta"]\n'
        'exclude_endpoint_tags = ["beta"]\n'
        f'[model_overrides."{MODEL}".filters]\n'
        'include_endpoint_tags = ["a"]\n'
        'exclude_endpoint_tags = ["a/q"]\n',
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    assert (
        cli.main(
            [
                "--include-endpoint-tag",
                "a/q",
                "--exclude-endpoint-tag",
                "a",
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--yes",
                "--include-endpoint-tag",
                "beta",
                "--exclude-endpoint-tag",
                "a/q",
            ]
        )
        == 0
    )
    assert {item["id"] for item in _variants(target)} == {
        "high",
        "Provider: Beta",
        "Provider: Auto (OpenRouter)",
    }


def test_update_mixed_include_tags_keeps_all_requested_managed_variants(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    settings_file = env.root / "settings.toml"
    _write(settings_file, "min_providers = 1\n")
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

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
    initial_ids = {item["id"] for item in _variants(target)}
    assert {
        "high",
        "Provider: Zulu",
        "Provider: Echo",
        "Provider: Beta",
        "Provider: Auto (OpenRouter)",
    } <= initial_ids
    assert set(_state_tags(env, target)) >= {
        "Provider: Zulu",
        "Provider: Echo",
        "Provider: Beta",
        "Provider: Auto (OpenRouter)",
    }

    assert (
        cli.main(
            [
                "--include-endpoint-tag",
                "a",
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--yes",
                "--include-endpoint-tag",
                "a/q",
            ]
        )
        == 0
    )
    ids = {item["id"] for item in _variants(target)}
    assert ids == {
        "high",
        "Provider: Zulu",
        "Provider: Echo",
        "Provider: Auto (OpenRouter)",
    }
    state_tags = _state_tags(env, target)
    assert state_tags == {
        "Provider: Zulu": "a",
        "Provider: Echo": "a/q",
        "Provider: Auto (OpenRouter)": None,
    }


def test_update_mixed_exclude_tags_removes_both_forbidden_managed_variants(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config(user_variant=True))
    settings_file = env.root / "settings.toml"
    _write(settings_file, "min_providers = 1\n")
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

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
    assert {
        "Provider: Zulu",
        "Provider: Echo",
        "Provider: Beta",
        "Provider: Auto (OpenRouter)",
    } <= {item["id"] for item in _variants(target)}

    assert (
        cli.main(
            [
                "--exclude-endpoint-tag",
                "a",
                "update",
                "--config",
                str(target),
                "--settings",
                str(settings_file),
                "--yes",
                "--exclude-endpoint-tag",
                "a/q",
            ]
        )
        == 0
    )
    ids = {item["id"] for item in _variants(target)}
    assert ids == {"high", "Provider: Beta", "Provider: Auto (OpenRouter)"}
    assert "Provider: Zulu" not in ids
    assert _state_tags(env, target) == {
        "Provider: Beta": "beta",
        "Provider: Auto (OpenRouter)": None,
    }
