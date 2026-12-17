"""Safe diff/output projection and log path collision tests (S04)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.logging_utils as logging_utils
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
from opencode_provider_sync.api import OpenRouterClient
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.errors import SettingsError
from opencode_provider_sync.logging_utils import (
    make_redacted_diff,
    make_redacted_diff_with_ownership,
    scheduled_log_path,
    setup_logging,
)
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.providers import ModelReasoning
from opencode_provider_sync.settings import LoggingSettings, Settings
from opencode_provider_sync.sync import UpdateOptions, UpdateRequest, prepare_update, run_update

MODEL = "deepseek/test-model"


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _endpoints() -> list[Any]:
    return make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _reasoning_meta() -> ModelReasoning:
    return ModelReasoning(
        efforts_specified=True,
        supported_efforts=("max", "high", "low", "none"),
        default_effort="high",
        default_enabled=True,
    )


def _patch_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> None:
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)


def _config_with_markers(note: str = "SYNTHETIC_NOTE_MARKER") -> str:
    return (
        "{\n"
        "  // SYNTHETIC_COMMENT_MARKER\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{MODEL}",\n'
        f'  "note": "{note}",\n'
        '  "secret_array": [\n'
        '    "SYNTHETIC_ARRAY_MARKER"\n'
        "  ],\n"
        '  "providers": {\n'
        '    "acme": {\n'
        '      "settings": {"headers": {"Authorization": "Bearer SYNTHETIC_HEADER_MARKER"}},\n'
        '      "unknown": "SYNTHETIC_ACME_MARKER"\n'
        "    },\n"
        '    "openrouter": {\n'
        '      "settings": {"apiKey": "sk-or-v1-SYNTHETICAPIKEYMARKER"},\n'
        '      "models": {\n'
        f'        "{MODEL}": {{\n'
        '          "variants": [\n'
        '            {"id": "high", "settings": {"reasoningEffort": "SYNTHETIC_USER_MARKER"}},\n'
        "            {\n"
        '              "id": "Provider: Existing | High",\n'
        '              "settings": {"reasoning": {"effort": "high", "extra": "SYNTHETIC_EXTRA"}},\n'
        '              "body": {"provider": {\n'
        '                "only": ["venice/fp8"],\n'
        '                "allow_fallbacks": false,\n'
        '                "require_parameters": true,\n'
        '                "extra": "SYNTHETIC_BODY_MARKER"\n'
        "              }}\n"
        "            }\n"
        "          ]\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n"
    )


def test_make_redacted_diff_projects_safe_fields_and_hides_markers() -> None:
    old = _config_with_markers("SYNTHETIC_OLD_NOTE")
    new = (
        _config_with_markers("SYNTHETIC_NEW_NOTE")
        .replace(
            '"Provider: Existing | High"',
            '"Provider: Together | High"',
        )
        .replace(
            '"require_parameters": true,',
            '"require_parameters": true,\n                "sort": "price",',
        )
        .replace(
            '"only": ["venice/fp8"],',
            '"only": ["together/fp8"],',
        )
    )
    diff = make_redacted_diff_with_ownership(
        old,
        new,
        Path("opencode.jsonc"),
        old_managed={MODEL: frozenset({"Provider: Existing | High"})},
        new_managed={MODEL: frozenset({"Provider: Together | High"})},
    )
    assert "Provider: Existing | High" in diff
    assert "Provider: Together | High" in diff
    assert '"effort": "high"' in diff
    assert "together/fp8" in diff
    assert '"sort": "price"' in diff
    assert '"allow_fallbacks": false' in diff
    assert '"require_parameters": true' in diff
    assert "Hidden configuration content changed" in diff
    for marker in (
        "SYNTHETIC_COMMENT_MARKER",
        "SYNTHETIC_OLD_NOTE",
        "SYNTHETIC_NEW_NOTE",
        "SYNTHETIC_ARRAY_MARKER",
        "SYNTHETIC_HEADER_MARKER",
        "SYNTHETIC_ACME_MARKER",
        "SYNTHETICAPIKEYMARKER",
        "SYNTHETIC_USER_MARKER",
        "SYNTHETIC_EXTRA",
        "SYNTHETIC_BODY_MARKER",
    ):
        assert marker not in diff


def test_make_redacted_diff_marks_hidden_only_changes() -> None:
    old = _config_with_markers("SYNTHETIC_OLD_NOTE")
    new = _config_with_markers("SYNTHETIC_NEW_NOTE")
    diff = make_redacted_diff(old, new, Path("opencode.jsonc"))
    assert "Hidden configuration content changed" in diff
    assert "SYNTHETIC_NEW_NOTE" not in diff
    assert "SYNTHETIC_OLD_NOTE" not in diff
    # The visible projection itself did not change.
    assert "Provider: Existing | High" not in diff


def test_make_redacted_diff_invalid_jsonc_returns_summary_only() -> None:
    valid = '{"providers": {"openrouter": {"models": {}}}}\n'
    invalid = '{"secret": ["SYNTHETIC_INVALID_MARKER"], "providers": {\n'
    diff = make_redacted_diff(valid, invalid, Path("opencode.jsonc"))
    assert "Safe diff unavailable" in diff
    assert "SYNTHETIC_INVALID_MARKER" not in diff
    assert "--- " not in diff
    reverse = make_redacted_diff(invalid, valid, Path("opencode.jsonc"))
    assert "Safe diff unavailable" in reverse
    assert "SYNTHETIC_INVALID_MARKER" not in reverse


def test_make_redacted_diff_handles_crlf_and_ignores_invalid_safe_values() -> None:
    old = (
        "{\r\n"
        "  // SYNTHETIC_CRLF_COMMENT\r\n"
        '  "providers": {\r\n'
        '    "openrouter": {\r\n'
        '      "models": {\r\n'
        f'        "{MODEL}": {{\r\n'
        '          "variants": [\r\n'
        '            {"id": "Provider: Venice", "body": {"provider": {\r\n'
        '              "only": ["venice/fp8"], "allow_fallbacks": false,\r\n'
        '              "sort": "bogus"\r\n'
        "            }}}\r\n"
        "          ]\r\n"
        "        }\r\n"
        "      }\r\n"
        "    }\r\n"
        "  }\r\n"
        "}\r\n"
    )
    new = old.replace('"only": ["venice/fp8"]', '"only": ["together/fp8"]')
    diff = make_redacted_diff_with_ownership(
        old,
        new,
        Path("opencode.jsonc"),
        old_managed={MODEL: frozenset({"Provider: Venice"})},
        new_managed={MODEL: frozenset({"Provider: Venice"})},
    )
    assert "Provider: Venice" in diff
    assert "together/fp8" in diff
    assert "bogus" not in diff
    assert "SYNTHETIC_CRLF_COMMENT" not in diff


def test_make_redacted_diff_requires_ownership_evidence_and_redacts_references() -> None:
    old = '{"providers": {"openrouter": {"models": {}}}}\n'
    new = (
        "{\n"
        '  "providers": {\n'
        '    "openrouter": {\n'
        '      "models": {\n'
        f'        "{MODEL}": {{\n'
        '          "variants": [\n'
        "            {\n"
        '              "id": "Provider: {env:AUDIT_DIFF_NAME}",\n'
        '              "body": {"provider": {"only": ["org/AUDIT_TAG_42"]}}\n'
        "            },\n"
        "            {\n"
        '              "id": "{file:AUDIT_PRIVATE_PATH}",\n'
        '              "body": {"provider": {"only": ["org/PRIVATE_TAG"]}}\n'
        "            }\n"
        "          ]\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n"
    )
    # The public three-argument signature stays compatible and without ownership
    # evidence it must not project any variant data.
    diff = make_redacted_diff(old, new, Path("opencode.jsonc"))
    for marker in (
        "AUDIT_DIFF_NAME",
        "AUDIT_TAG_42",
        "AUDIT_PRIVATE_PATH",
        "PRIVATE_TAG",
    ):
        assert marker not in diff
    assert "Hidden configuration content changed" in diff

    # Supplying an unrelated managed id is not ownership for this variant either.
    unrelated = make_redacted_diff_with_ownership(
        old,
        new,
        Path("opencode.jsonc"),
        old_managed={},
        new_managed={MODEL: frozenset({"Provider: Other"})},
    )
    for marker in ("AUDIT_DIFF_NAME", "AUDIT_TAG_42", "AUDIT_PRIVATE_PATH"):
        assert marker not in unrelated


def test_make_redacted_diff_checks_ownership_separately_for_each_side() -> None:
    old = _config_with_markers()
    new = old.replace('"only": ["venice/fp8"]', '"only": ["org/SYNTHETIC_NEW_TAG"]').replace(
        '"effort": "high"', '"effort": "low"'
    )
    diff = make_redacted_diff_with_ownership(
        old,
        new,
        Path("opencode.jsonc"),
        old_managed={MODEL: frozenset({"Provider: Existing | High"})},
        new_managed={},
    )
    assert "Provider: Existing | High" in diff
    assert "SYNTHETIC_NEW_TAG" not in diff
    assert '"effort": "low"' not in diff
    assert "Hidden configuration content changed" in diff


def test_update_preview_hides_unowned_provider_variant_and_keeps_managed_diff(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    original = (
        "{\n"
        '  "providers": {\n'
        '    "openrouter": {\n'
        '      "models": {\n'
        f'        "{MODEL}": {{\n'
        '          "variants": [\n'
        "            {\n"
        '              "id": "Provider: {env:SYNTHETIC_PREVIEW_ENV}",\n'
        '              "body": {"provider": {"only": ["org/SYNTHETIC_PREVIEW_TAG"]}}\n'
        "            },\n"
        "            {\n"
        '              "id": "{file:SYNTHETIC_PREVIEW_FILE}",\n'
        '              "body": {"provider": {"only": ["org/SYNTHETIC_PREVIEW_TAG"]}}\n'
        "            }\n"
        "          ]\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n"
    )
    _write(target, original)
    request = UpdateRequest(
        target=target,
        target_source="test",
        paths=env.paths,
        settings=Settings(min_providers=2),
        options=UpdateOptions(),
    )
    prepared = prepare_update(request, client=FakeClient({MODEL: _endpoints()}))
    assert "Provider: Venice" in prepared.preview.redacted_diff
    public_preview = (
        prepared.preview.redacted_diff
        + repr(prepared.preview)
        + repr(prepared.preview.models)
        + repr(prepared.preview.issues)
        + repr(prepared)
    )
    for marker in (
        "SYNTHETIC_PREVIEW_ENV",
        "SYNTHETIC_PREVIEW_TAG",
        "SYNTHETIC_PREVIEW_FILE",
    ):
        assert marker not in public_preview


def test_cli_update_hides_manual_provider_secret_from_all_channels(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{{\n'
        '      "id": "Provider: {env:SYNTHETIC_MANUAL_ENV}",\n'
        '      "body": {"provider": {"only": ["org/SYNTHETIC_MANUAL_TAG"]}}\n'
        "    }]}\n"
        "  }}}\n"
        "}\n",
    )
    log_file = env.root / "logs" / "manual-safe.log"
    settings_file = env.root / "manual-settings.toml"
    settings_file.write_text(
        f'min_providers = 2\n[logging]\nlevel = "DEBUG"\nfile = "{log_file.as_posix()}"\n',
        encoding="utf-8",
    )
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--settings",
            str(settings_file),
            "--yes",
            "--no-cache",
            "--diff",
            "--verbose",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "Provider: Venice" in captured.out
    channels = [captured.out, captured.err]
    if log_file.is_file():
        channels.append(log_file.read_text(encoding="utf-8"))
    if scheduled_log_path(env.paths).is_file():
        channels.append(scheduled_log_path(env.paths).read_text(encoding="utf-8"))
    for channel in channels:
        for marker in (
            "SYNTHETIC_MANUAL_ENV",
            "SYNTHETIC_MANUAL_TAG",
            "{env:",
        ):
            assert marker not in channel


def test_cli_update_hides_http_error_content_from_all_channels(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    _write(
        target,
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": []}}\n'
        "  }}}\n"
        "}\n",
    )
    log_file = env.root / "logs" / "http-safe.log"
    settings_file = env.root / "http-settings.toml"
    settings_file.write_text(
        f'min_providers = 2\n[logging]\nlevel = "DEBUG"\nfile = "{log_file.as_posix()}"\n',
        encoding="utf-8",
    )
    payload = {
        "data": {
            "id": {"value": "{file:SYNTHETIC_HTTP_SECRET}"},
            "endpoints": [],
        }
    }
    client = OpenRouterClient(
        Settings(),
        None,
        no_cache=True,
        dry_run=True,
        opener=FakeOpener([FakeResponse(payload)]),
    )
    _patch_fake(monkeypatch, client)
    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--settings",
            str(settings_file),
            "--yes",
            "--no-cache",
            "--verbose",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    channels = [captured.out, captured.err]
    if log_file.is_file():
        channels.append(log_file.read_text(encoding="utf-8"))
    if scheduled_log_path(env.paths).is_file():
        channels.append(scheduled_log_path(env.paths).read_text(encoding="utf-8"))
    for channel in channels:
        assert "SYNTHETIC_HTTP_SECRET" not in channel
        assert "{file:" not in channel


def test_make_redacted_diff_swallows_parse_exception_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(_text: str) -> Any:
        raise RuntimeError("SYNTHETIC_EXCEPTION_MARKER")

    monkeypatch.setattr(logging_utils, "parse", boom)
    diff = make_redacted_diff("{}", "{}", Path("opencode.jsonc"))
    assert "Safe diff unavailable" in diff
    assert "SYNTHETIC_EXCEPTION_MARKER" not in diff


def test_setup_logging_refuses_protected_log_paths_without_opening_file(
    tmp_path: Path,
) -> None:
    target = tmp_path / "opencode.jsonc"
    target.write_text('{"providers": {}}\n', encoding="utf-8")
    settings_file = tmp_path / "config.toml"
    settings_file.write_text("", encoding="utf-8")
    paths = AppPaths(
        settings_file=settings_file,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        backup_dir=tmp_path / "backups",
        log_dir=tmp_path / "logs",
    )
    state_file = paths.state_file_for_target(target)
    original_target = target.read_bytes()

    for candidate in (target, settings_file, state_file, paths.last_target_file):
        settings = Settings(logging=LoggingSettings(file=str(candidate)))
        with pytest.raises(SettingsError):
            setup_logging(
                settings,
                paths=paths,
                protected_paths=[target, settings_file],
            )
        if candidate != target and candidate != settings_file:
            assert not candidate.exists()
    assert target.read_bytes() == original_target

    # Dry-run viewing never opens a handler and therefore never creates the log file.
    dry_log = tmp_path / "logs" / "dry.log"
    settings_dry = Settings(logging=LoggingSettings(file=str(dry_log)))
    logger = setup_logging(settings_dry, dry_run=True, paths=paths)
    logger.info("no file should be created")
    for handler in logger.handlers:
        handler.close()
    logger.handlers.clear()
    assert not dry_log.exists()


def test_cli_refuses_log_path_collisions(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    original = '{"providers": {"openrouter": {"models": {}}}}\n'
    _write(target, original)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))

    # logging.file pointing at the OpenCode target.
    settings_target = env.root / "log-target.toml"
    settings_target.write_text(
        f'[logging]\nfile = "{target.as_posix()}"\n',
        encoding="utf-8",
    )
    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--settings",
            str(settings_target),
            "--yes",
            "--no-cache",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "logging" in captured.err.lower()
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_file_for_target(target).exists()

    # logging.file pointing at the ownership state file.
    state_file = env.paths.state_file_for_target(target)
    settings_state = env.root / "log-state.toml"
    settings_state.write_text(
        f'[logging]\nfile = "{state_file.as_posix()}"\n',
        encoding="utf-8",
    )
    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--settings",
            str(settings_state),
            "--yes",
            "--no-cache",
        ]
    )
    assert rc == 1
    assert "logging" in capsys.readouterr().err.lower()
    assert target.read_text(encoding="utf-8") == original
    assert not state_file.exists()

    # logging.file pointing at the settings file itself.
    settings_self = env.root / "settings-self.toml"
    settings_self.write_text(
        f'[logging]\nfile = "{settings_self.as_posix()}"\n',
        encoding="utf-8",
    )
    settings_bytes = settings_self.read_bytes()
    rc = cli.main(["validate", "--config", str(target), "--settings", str(settings_self)])
    assert rc == 1
    assert "logging" in capsys.readouterr().err.lower()
    assert settings_self.read_bytes() == settings_bytes

    # The scheduled log path must not collide with the selected target either.
    scheduled_target = logging_utils.scheduled_log_path(env.paths)
    _write(scheduled_target, original)
    rc = cli.main(
        [
            "update",
            "--config",
            str(scheduled_target),
            "--settings",
            str(settings_target),
            "--yes",
            "--no-cache",
        ]
    )
    assert rc == 1
    assert scheduled_target.read_text(encoding="utf-8") == original


def test_cli_update_diff_and_all_channels_hide_markers(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config_with_markers()
    _write(target, original)
    log_file = env.root / "logs" / "safe.log"
    settings_file = env.root / "settings.toml"
    settings_file.write_text(
        "min_providers = 2\n"
        "[reasoning]\n"
        'mode = "fixed"\n'
        'default_effort = "high"\n'
        "[logging]\n"
        'level = "DEBUG"\n'
        f'file = "{log_file.as_posix()}"\n',
        encoding="utf-8",
    )
    fake = FakeClient(
        {MODEL: _endpoints()},
        models=[make_model_info(MODEL, reasoning=_reasoning_meta())],
    )
    _patch_fake(monkeypatch, fake)
    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--settings",
            str(settings_file),
            "--yes",
            "--no-cache",
            "--diff",
            "--verbose",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "Provider: Venice | High" in captured.out
    assert '"effort": "high"' in captured.out
    assert log_file.is_file()
    channels = [captured.out, captured.err, log_file.read_text(encoding="utf-8")]
    for marker in (
        "SYNTHETIC_COMMENT_MARKER",
        "SYNTHETIC_NOTE_MARKER",
        "SYNTHETIC_ARRAY_MARKER",
        "SYNTHETIC_HEADER_MARKER",
        "SYNTHETIC_ACME_MARKER",
        "SYNTHETICAPIKEYMARKER",
        "SYNTHETIC_USER_MARKER",
        "SYNTHETIC_EXTRA",
        "SYNTHETIC_BODY_MARKER",
    ):
        for channel in channels:
            assert marker not in channel
    # Hidden content is preserved byte-for-byte in the configuration.
    updated = target.read_text(encoding="utf-8")
    assert "SYNTHETIC_ARRAY_MARKER" in updated
    assert "SYNTHETIC_HEADER_MARKER" in updated
    assert "SYNTHETIC_ACME_MARKER" in updated


def test_run_update_result_does_not_expose_raw_config_text(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    original = _config_with_markers()
    _write(target, original)
    result = run_update(
        target,
        "test",
        Settings(min_providers=2),
        UpdateOptions(dry_run=True, show_diff=True),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=FakeClient({MODEL: _endpoints()}),
    )
    assert result.old_text is None
    assert result.new_text is None
    assert "SYNTHETIC_ARRAY_MARKER" not in result.diff
    assert "SYNTHETIC_NOTE_MARKER" not in repr(result)
    assert "Provider: Venice" in result.diff


def test_restore_diff_marks_hidden_only_changes_without_leaking(
    env: IsolatedEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    template = (
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        '    "MODEL": {"variants": [{"id": "Provider: Venice", '
        '"body": {"provider": {"only": ["venice/fp8"]}}}]}\n'
        "  }}},\n"
        '  "note": "NOTE"\n'
        "}\n"
    )
    current = template.replace("MODEL", MODEL).replace("NOTE", "SYNTHETIC_CURRENT_HIDDEN")
    backup = template.replace("MODEL", MODEL).replace("NOTE", "SYNTHETIC_BACKUP_HIDDEN")
    _write(target, current)
    manager = BackupManager(env.paths.backups_dir_for_target(target), target_path=str(target))
    info, _created = manager.create(
        backup.encode("utf-8"), target_path=str(target), reason="manual"
    )
    rc = cli.main(
        [
            "restore",
            "--config",
            str(target),
            info.name,
            "--dry-run",
            "--diff",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "Hidden configuration content changed" in captured.out
    assert "SYNTHETIC_CURRENT_HIDDEN" not in captured.out
    assert "SYNTHETIC_BACKUP_HIDDEN" not in captured.out
    assert target.read_text(encoding="utf-8") == current


def test_cli_update_preview_hides_arbitrary_manual_marker(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = "F2CLIMANUALMARKER"
    target = env.project / "opencode.jsonc"
    original = (
        "{\n"
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{{\n'
        f'      "id": "Provider: {marker}",\n'
        '      "body": {"provider": {"only": ["org/F2_CLI_TAG"], "allow_fallbacks": false}}\n'
        "    }]}\n"
        "  }}}\n"
        "}\n"
    )
    _write(target, original)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    rc = cli.main(
        [
            "update",
            "--config",
            str(target),
            "--dry-run",
            "--diff",
            "--verbose",
            "--no-cache",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert marker not in captured.out
    assert marker not in captured.err
    assert "Provider: Venice" in captured.out
    assert target.read_text(encoding="utf-8") == original
