from __future__ import annotations

import json
import logging
import ssl
import urllib.request

import pytest

import opencode_provider_sync.api as api
import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import (
    FakeClient,
    FakeOpener,
    FakeResponse,
    IsolatedEnv,
    make_endpoint,
    make_endpoints,
    make_model_entry,
    make_models_payload,
)
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import NetworkError
from opencode_provider_sync.logging_utils import scheduled_log_path

MODEL = "deepseek/test-model"
SYNTHETIC_ENV_KEY = "sk-or-v1-SYNTHETICENVSECRET0123456789"
SYNTHETIC_ACME_KEY = "sk-or-v1-SYNTHETICACMESECRET9876543210"
SYNTHETIC_MCP_HEADER = "sk-or-v1-SYNTHETICMCPSECRET1122334455"
CONFIG_SENTINEL = "CONFIG-CONTENT-SENTINEL-DO-NOT-LEAK"


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


def _endpoints_payload() -> dict[str, object]:
    return {
        "data": {
            "id": MODEL,
            "endpoints": [
                make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
                make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
            ],
        }
    }


def test_default_opener_enables_tls_verification_and_redirect_restriction() -> None:
    opener = api.build_default_opener()
    https_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert https_handlers, "HTTPSHandler must be registered"
    context = https_handlers[0]._context  # noqa: SLF001 - verifying security configuration
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert any(isinstance(h, api._RestrictedRedirectHandler) for h in opener.handlers)

    handler = api._RestrictedRedirectHandler()
    request = urllib.request.Request("https://openrouter.ai/api/v1/models")
    for bad_url in (
        "http://openrouter.ai/api/v1/models",
        "https://evil.example/api/v1/models",
        "https://openrouter.ai.evil.example/api/v1/models",
        "https://user:pass@openrouter.ai/api/v1/models",
        "https://openrouter.ai:8443/api/v1/models",
    ):
        with pytest.raises(NetworkError):
            handler.redirect_request(request, None, 302, "Found", {}, bad_url)


def test_models_request_has_no_authorization_and_only_official_host() -> None:
    opener = FakeOpener(
        [FakeResponse(make_models_payload([make_model_entry(MODEL, prompt="0", completion="0")]))]
    )
    client = api.OpenRouterClient(api.Settings(), None, opener=opener)
    result = client.get_models()
    assert result.source == "network"
    request = opener.requests[0]
    headers = {key.lower(): value for key, value in request.header_items()}
    assert set(headers) == {"accept", "user-agent"}
    assert "authorization" not in headers
    assert request.full_url == "https://openrouter.ai/api/v1/models"
    assert request.get_method() == "GET"
    assert request.data is None


def test_update_cli_sends_no_secrets_or_config_content_and_preserves_env_refs(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    log_file = env.root / "logs" / "security.log"
    settings_file = env.root / "settings.toml"
    config_text = f"""{{
  // realistic synthetic user configuration
  "$schema": "https://opencode.ai/config.json",
  "model": "openrouter/{MODEL}",
  "providers": {{
    "acme": {{
      "name": "Acme Third Party",
      "settings": {{
        "apiKey": "{{env:ACME_API_KEY}}",
        "headers": {{"Authorization": "Bearer {{env:ACME_TOKEN}}"}}
      }},
      "note": "{CONFIG_SENTINEL}"
    }},
    "openrouter": {{
      "settings": {{"apiKey": "{{env:OPENROUTER_API_KEY}}"}},
      "models": {{
        "{MODEL}": {{
          "variants": [
            {{"id": "high", "settings": {{"reasoningEffort": "high"}}}}
          ]
        }}
      }}
    }}
  }},
  "mcp": {{
    "servers": {{
      "synthetic": {{
        "type": "remote",
        "url": "https://mcp.example.invalid",
        "headers": {{"X-Api-Key": "{SYNTHETIC_MCP_HEADER}"}}
      }}
    }}
  }}
}}
"""
    target.write_text(config_text, encoding="utf-8", newline="")
    settings_file.write_text(
        f'[logging]\nlevel = "DEBUG"\nfile = "{log_file.as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", SYNTHETIC_ENV_KEY)
    monkeypatch.setenv("ACME_API_KEY", SYNTHETIC_ACME_KEY)
    monkeypatch.setenv("ACME_TOKEN", "SYNTHETIC-ACME-TOKEN-VALUE")
    opener = FakeOpener([FakeResponse(_endpoints_payload())])
    monkeypatch.setattr(api, "build_default_opener", lambda: opener)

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
    assert opener.requests, "expected at least one API request"
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.get_method() == "GET"
    assert request.full_url == f"https://openrouter.ai/api/v1/models/{MODEL}/endpoints"
    assert request.data is None
    headers = {key.lower(): value for key, value in request.header_items()}
    assert set(headers) == {"accept", "user-agent"}
    assert headers["accept"] == "application/json"
    assert headers["user-agent"].startswith("opencode-provider-sync/")
    assert "authorization" not in headers

    secrets = [
        SYNTHETIC_ENV_KEY,
        SYNTHETIC_ACME_KEY,
        SYNTHETIC_MCP_HEADER,
        "SYNTHETIC-ACME-TOKEN-VALUE",
    ]
    wire_data = request.full_url + json.dumps(headers)
    for secret in secrets + [CONFIG_SENTINEL]:
        assert secret not in wire_data
    for secret in secrets:
        assert secret not in captured.out
        assert secret not in captured.err
    assert CONFIG_SENTINEL not in captured.out
    assert CONFIG_SENTINEL not in captured.err
    assert log_file.is_file()
    log_text = log_file.read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in log_text
    assert CONFIG_SENTINEL not in log_text
    assert "Provider: Venice" in captured.out

    updated = ConfigDocument.load(target)
    acme = updated.data["providers"]["acme"]
    assert acme["settings"]["apiKey"] == "{env:ACME_API_KEY}"
    assert acme["settings"]["headers"]["Authorization"] == "Bearer {env:ACME_TOKEN}"
    assert acme["note"] == CONFIG_SENTINEL
    openrouter = updated.data["providers"]["openrouter"]
    assert openrouter["settings"]["apiKey"] == "{env:OPENROUTER_API_KEY}"
    assert (
        updated.data["mcp"]["servers"]["synthetic"]["headers"]["X-Api-Key"] == SYNTHETIC_MCP_HEADER
    )
    assert {"id": "high", "settings": {"reasoningEffort": "high"}} in openrouter["models"][MODEL][
        "variants"
    ]

    # Backups live outside the project directory and manifests contain no config secrets.
    backup_dir = env.paths.backups_dir_for_target(target)
    backups = BackupManager(backup_dir).list_backups()
    assert len(backups) == 1
    assert backup_dir.is_relative_to(env.app_home)
    assert not backup_dir.is_relative_to(env.project)
    assert backups[0].path.read_bytes() == config_text.encode("utf-8")
    meta_text = backups[0].meta_path.read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in meta_text
    assert CONFIG_SENTINEL not in meta_text


def test_cli_error_output_redacts_synthetic_secret_patterns(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = env.project / "opencode.jsonc"
    original = f'{{\n  "model": "openrouter/{MODEL}",\n  "note": "{CONFIG_SENTINEL}"\n}}\n'
    target.write_text(original, encoding="utf-8", newline="")
    secret = "sk-or-v1-SYNTHETICERRORLEAK0123456789"
    fake = FakeClient({MODEL: NetworkError(f"request failed with token {secret}")})
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *a, **k: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *a, **k: fake)
    rc = cli.main(["update", "--config", str(target), "--yes", "--no-cache", "--verbose"])
    captured = capsys.readouterr()
    assert rc == 1
    combined = captured.out + captured.err
    assert secret not in combined
    assert "***" in combined
    assert CONFIG_SENTINEL not in combined
    assert target.read_text(encoding="utf-8") == original


def test_cli_refuses_config_colliding_with_last_target_and_log_rotation(
    env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = (
        "{\n"
        f'  "model": "openrouter/{MODEL}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{}}\n'
        "  }}}\n"
        "}\n"
    )
    fake = FakeClient(
        {
            MODEL: make_endpoints(
                MODEL,
                make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
                make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
            )
        }
    )
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *a, **k: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *a, **k: fake)

    last_target = env.paths.last_target_file
    last_target.parent.mkdir(parents=True, exist_ok=True)
    last_target.write_text(original, encoding="utf-8", newline="")
    rc = cli.main(["update", "--config", str(last_target), "--yes", "--no-cache"])
    assert rc == 1
    assert "error:" in capsys.readouterr().err.lower()
    assert last_target.read_text(encoding="utf-8") == original

    log = scheduled_log_path(env.paths)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"x" * 1_100_000)
    rotation = log.with_name(log.name + ".1")
    rotation.write_text(original, encoding="utf-8", newline="")
    rc = cli.main(["update", "--config", str(rotation), "--yes", "--no-cache"])
    assert rc == 1
    assert rotation.read_text(encoding="utf-8") == original
    assert log.stat().st_size == 1_100_000
    assert "error:" in capsys.readouterr().err.lower()


def test_redacting_filter_removes_token_from_exception_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("opencode_provider_sync.test_security")
    record = logger.makeRecord(
        logger.name,
        logging.ERROR,
        __file__,
        1,
        "failed: %s",
        (SYNTHETIC_ENV_KEY,),
        None,
    )
    from opencode_provider_sync.logging_utils import RedactingFilter

    assert RedactingFilter().filter(record) is True
    assert SYNTHETIC_ENV_KEY not in record.getMessage()
