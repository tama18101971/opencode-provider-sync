"""Opt-in end-to-end capture test with the real OpenCode CLI and a local HTTP server.

Skipped unless ``OPENCODE_PROVIDER_SYNC_RUN_OPENCODE_CAPTURE=1`` is set and the
``opencode`` executable is installed. It never contacts OpenRouter: all requests
are redirected to a local capture server, and only temporary HOME/XDG paths are
used. No paid inference request is made.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeClient, make_endpoint, make_endpoints, make_model_info
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.providers import ModelReasoning
from opencode_provider_sync.settings import ReasoningSettings, Settings
from opencode_provider_sync.sync import UpdateOptions, run_update

pytestmark = pytest.mark.integration

MODEL = "deepseek/deepseek-v4.1-flash-1214"


def _enabled() -> bool:
    return os.environ.get("OPENCODE_PROVIDER_SYNC_RUN_OPENCODE_CAPTURE") == "1"


class _CaptureServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        return None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    captured: list[dict[str, Any]] = []

    def log_message(self, *args: Any) -> None:
        return None

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/v1/models"):
            body = json.dumps({"data": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw.decode("utf-8", errors="replace")}
        self.__class__.captured.append({"path": self.path, "body": body})
        model = body.get("model", "model") if isinstance(body, dict) else "model"
        chunks = [
            {
                "id": "chatcmpl-capture",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "ok"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-capture",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        ]
        payload = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
        payload += "data: [DONE]\n\n"
        data = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _isolated_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("OPENCODE_"):
            env.pop(key, None)
    env.update(
        {
            "USERPROFILE": str(home),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        }
    )
    return env


@pytest.mark.skipif(
    not _enabled(),
    reason="set OPENCODE_PROVIDER_SYNC_RUN_OPENCODE_CAPTURE=1 to run the real OpenCode capture test",
)
def test_real_opencode_cli_sends_provider_reasoning_and_no_variant_conflicts(
    tmp_path: Path,
) -> None:
    opencode = shutil.which("opencode")
    if not opencode:
        pytest.skip("opencode CLI is not installed")

    server = _CaptureServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        home = tmp_path / "home"
        cfgdir = home / ".config" / "opencode"
        cfgdir.mkdir(parents=True)
        work = tmp_path / "work"
        work.mkdir()
        target = cfgdir / "opencode.jsonc"
        target.write_text(
            json.dumps(
                {
                    "$schema": "https://opencode.ai/config.json",
                    "providers": {
                        "openrouter": {
                            "name": "OpenRouter",
                            "settings": {
                                "baseURL": f"http://127.0.0.1:{port}/api/v1",
                                "apiKey": "test-key-no-real-secret",
                            },
                            "models": {
                                MODEL: {
                                    "name": "DeepSeek V4.1 Flash 1214",
                                    "modelID": MODEL,
                                    "capabilities": {
                                        "reasoning": {
                                            "supported": True,
                                            "effort": ["none", "low", "high", "max"],
                                            "toggle": True,
                                        }
                                    },
                                    "variants": [
                                        {"id": "high", "settings": {"reasoningEffort": "high"}}
                                    ],
                                }
                            },
                        }
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        endpoints = make_endpoints(
            MODEL,
            make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
            make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
        )
        reasoning = ModelReasoning(
            efforts_specified=True,
            supported_efforts=("max", "high", "low", "none"),
            default_effort="high",
        )
        settings = Settings(
            min_providers=2,
            max_providers=2,
            reasoning=ReasoningSettings(mode="fixed", default_effort="high"),
        )
        result = run_update(
            target,
            "capture-test",
            settings,
            UpdateOptions(),
            _paths_for(tmp_path),
            assume_yes=True,
            print_fn=lambda _message: None,
            client=FakeClient(
                {MODEL: endpoints}, models=[make_model_info(MODEL, reasoning=reasoning)]
            ),
        )
        assert result.exit_code == 0
        doc = ConfigDocument.load(target)
        # The user variant and generated managed variants coexist, while the API
        # settings (baseURL/apiKey) are preserved verbatim.
        assert doc.data["providers"]["openrouter"]["settings"]["baseURL"].startswith(
            "http://127.0.0.1:"
        )
        ids = [
            item["id"] for item in doc.data["providers"]["openrouter"]["models"][MODEL]["variants"]
        ]
        assert "high" in ids
        assert "Provider: Venice | High" in ids
        assert "Provider: Together | High" in ids
        assert "Provider: Auto (OpenRouter) | High" in ids

        env = _isolated_env(home)

        def run_variant(variant: str) -> dict[str, Any]:
            _Handler.captured.clear()
            proc = subprocess.run(
                [
                    opencode,
                    "--standalone",
                    "run",
                    "--model",
                    f"openrouter/{MODEL}#{variant}",
                    "Say ok",
                ],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                encoding="utf-8",
                errors="replace",
            )
            assert proc.returncode == 0, proc.stdout[-1000:] + "\n" + proc.stderr[-2000:]
            requests = [
                item["body"]
                for item in _Handler.captured
                if isinstance(item["body"], dict) and item["body"].get("model") == MODEL
            ]
            assert len(requests) == 1, _Handler.captured
            return requests[0]

        pinned = run_variant("Provider: Venice | High")
        assert pinned.get("model") == MODEL
        assert pinned.get("provider") == {
            "only": ["venice/fp8"],
            "allow_fallbacks": False,
        }
        assert pinned.get("reasoning") == {"effort": "high"}
        assert "reasoning_effort" not in pinned

        auto = run_variant("Provider: Auto (OpenRouter) | High")
        assert auto.get("provider") == {
            "sort": "price",
            "require_parameters": True,
        }
        assert auto.get("reasoning") == {"effort": "high"}

        # Built-in max variant still works and is not shadowed by managed ids.
        builtin_max = run_variant("max")
        assert builtin_max.get("reasoning") == {"effort": "max"}

        # The user variant with id "high" still resolves (no conflict with managed ids).
        user_high = run_variant("high")
        assert user_high.get("reasoning_effort") == "high"
    finally:
        server.shutdown()


def _paths_for(tmp_path: Path):
    from opencode_provider_sync.paths import AppPaths

    env = {
        "OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "apphome"),
        "USERPROFILE": str(tmp_path / "theoretical-home"),
        "HOME": str(tmp_path / "theoretical-home"),
    }
    return AppPaths.resolve(env=env)
