from __future__ import annotations

import email.message
import io
import json
import os
import socket
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from opencode_provider_sync.api import (
    FetchResult,
    endpoints_from_normalized,
    normalize_endpoints_payload,
)
from opencode_provider_sync.errors import ModelNotFoundError
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.providers import ModelInfo, ModelReasoning, ProviderEndpoint
from opencode_provider_sync.settings import Settings


def _clear_opencode_env(monkeypatch: Any) -> None:
    """Remove inherited OPENCODE_* variables from the live process environment."""
    for key in list(os.environ):
        if key.upper().startswith("OPENCODE_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(scope="session", autouse=True)
def isolated_process_environment(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Path]:
    """Give every test a private profile and remove inherited OpenCode variables.

    A dedicated MonkeyPatch instance is used instead of the function-scoped
    ``monkeypatch`` fixture so a test calling ``monkeypatch.undo()`` cannot
    restore host variables or remove the service guards.
    """
    root = tmp_path_factory.mktemp("process-profile")
    home = root / "home"
    xdg = root / "xdg"
    app_home = root / "apphome"
    project = root / "project"
    for directory in (
        home,
        xdg,
        app_home,
        project,
        root / "data",
        root / "cache",
        root / "state",
        root / "appdata",
        root / "localappdata",
        root / "programdata",
    ):
        directory.mkdir(parents=True, exist_ok=True)

    mp = pytest.MonkeyPatch()
    try:
        _clear_opencode_env(mp)
        mp.setenv("USERPROFILE", str(home))
        mp.setenv("HOME", str(home))
        mp.setenv("XDG_CONFIG_HOME", str(xdg))
        mp.setenv("XDG_DATA_HOME", str(root / "data"))
        mp.setenv("XDG_CACHE_HOME", str(root / "cache"))
        mp.setenv("XDG_STATE_HOME", str(root / "state"))
        mp.setenv("APPDATA", str(root / "appdata"))
        mp.setenv("LOCALAPPDATA", str(root / "localappdata"))
        mp.setenv("ProgramData", str(root / "programdata"))
        mp.setenv("PROGRAMDATA", str(root / "programdata"))
        mp.setenv("OPENCODE_PROVIDER_SYNC_HOME", str(app_home))
        mp.chdir(project)
        yield root
    finally:
        mp.undo()


@pytest.fixture(autouse=True)
def external_service_guards(request: pytest.FixtureRequest) -> Iterator[None]:
    """Block unmocked network access and real OS scheduler execution."""
    if request.node.get_closest_marker("integration") is not None:
        yield
        return

    from opencode_provider_sync import scheduler as scheduler_module

    def blocked_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Unexpected unmocked network access in tests")

    original_init = scheduler_module.Scheduler.__init__

    def guarded_scheduler_init(self: Any, *args: Any, **kwargs: Any) -> None:
        run_fn = kwargs.get("run_fn")
        if run_fn is None or run_fn is scheduler_module.subprocess.run:

            def blocked_scheduler(*_args: Any, **_kwargs: Any) -> Any:
                raise AssertionError("Unexpected real OS scheduler invocation in tests")

            kwargs["run_fn"] = blocked_scheduler
        original_init(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(urllib.request.OpenerDirector, "open", blocked_network)
        mp.setattr(socket.socket, "connect", blocked_network)
        mp.setattr(socket.socket, "connect_ex", blocked_network)
        mp.setattr(socket, "create_connection", blocked_network)
        mp.setattr(scheduler_module.Scheduler, "__init__", guarded_scheduler_init)
        yield


@dataclass
class IsolatedEnv:
    root: Path
    home: Path
    xdg: Path
    app_home: Path
    project: Path
    paths: AppPaths
    env: dict[str, str]


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> IsolatedEnv:
    root = tmp_path / "isolated"
    home = root / "home"
    xdg = root / "xdg"
    app_home = root / "apphome"
    project = root / "project"
    for directory in (
        home,
        xdg,
        app_home,
        project,
        root / "appdata",
        root / "localappdata",
        root / "programdata",
    ):
        directory.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    for key in list(env):
        if key.upper().startswith("OPENCODE_"):
            env.pop(key, None)
    env.update(
        {
            "USERPROFILE": str(home),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_STATE_HOME": str(root / "state"),
            "APPDATA": str(root / "appdata"),
            "LOCALAPPDATA": str(root / "localappdata"),
            "ProgramData": str(root / "programdata"),
            "PROGRAMDATA": str(root / "programdata"),
            "OPENCODE_PROVIDER_SYNC_HOME": str(app_home),
        }
    )
    _clear_opencode_env(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(project)
    paths = AppPaths.resolve(env=env)
    return IsolatedEnv(
        root=root,
        home=home,
        xdg=xdg,
        app_home=app_home,
        project=project,
        paths=paths,
        env=env,
    )


def make_endpoint(
    tag: str = "venice/fp8",
    provider_name: str = "Venice",
    *,
    prompt: str = "0.000001",
    completion: str = "0.000002",
    quantization: str | None = "fp8",
    context_length: int | None = 128000,
    supported_parameters: list[str] | None = None,
    status: int = 0,
    request: str | None = None,
    discount: float = 0,
    service_tier: str | None = None,
    uptime: float | None = 99.5,
) -> dict[str, Any]:
    if supported_parameters is None:
        supported_parameters = ["tools", "reasoning", "temperature"]
    pricing: dict[str, Any] = {"prompt": prompt, "completion": completion}
    if discount:
        pricing["discount"] = discount
    if request is not None:
        pricing["request"] = request
    return {
        "name": f"{provider_name} | model",
        "provider_name": provider_name,
        "tag": tag,
        "pricing": pricing,
        "quantization": quantization,
        "context_length": context_length,
        "max_completion_tokens": 8000,
        "supported_parameters": supported_parameters,
        "status": status,
        "service_tier": service_tier,
        "uptime_last_1d": uptime,
    }


def make_endpoints(model_id: str, *endpoints: dict[str, Any]) -> list[ProviderEndpoint]:
    raw = {"data": {"id": model_id, "endpoints": list(endpoints)}}
    return endpoints_from_normalized(normalize_endpoints_payload(raw, model_id))


def make_models_payload(models: list[dict[str, Any]]) -> dict[str, Any]:
    return {"data": models}


def make_model_entry(
    model_id: str,
    name: str = "Test Model",
    prompt: str = "0.000001",
    completion: str = "0.000002",
    context_length: int = 128000,
    reasoning: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": model_id,
        "name": name,
        "pricing": {"prompt": prompt, "completion": completion},
        "context_length": context_length,
        "supported_parameters": ["tools"],
    }
    if reasoning is not None:
        entry["reasoning"] = reasoning
    return entry


def make_model_info(
    model_id: str,
    *,
    prompt: str = "0.000001",
    completion: str = "0.000002",
    name: str | None = None,
    reasoning: ModelReasoning | None = None,
) -> ModelInfo:
    from decimal import Decimal

    return ModelInfo(
        id=model_id,
        name=name or model_id,
        context_length=128000,
        prompt_price=Decimal(prompt),
        completion_price=Decimal(completion),
        supported_parameters=("tools",),
        reasoning=reasoning,
    )


@dataclass
class FakeClient:
    endpoints: dict[str, Any] = field(default_factory=dict)
    models: Any = None
    source: str = "network"
    warning: str | None = None
    default_missing: bool = True
    endpoint_calls: list[str] = field(default_factory=list)
    model_calls: int = 0

    def get_endpoints(
        self, model_id: str, *, allow_stale: bool = False
    ) -> FetchResult[list[ProviderEndpoint]]:
        self.endpoint_calls.append(model_id)
        value = self.endpoints.get(model_id)
        if value is None:
            if self.default_missing:
                raise ModelNotFoundError(f"OpenRouter returned HTTP 404 for {model_id}", status=404)
            raise ModelNotFoundError(f"OpenRouter returned HTTP 404 for {model_id}", status=404)
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            value = value(allow_stale)
        return FetchResult(value, self.source, fetched_at=1.0, warning=self.warning)

    def get_models(self, *, allow_stale: bool = True) -> FetchResult[list[ModelInfo]]:
        self.model_calls += 1
        value = self.models
        if value is None:
            values = [make_model_info(model_id) for model_id in self.endpoints]
        elif isinstance(value, BaseException):
            raise value
        else:
            values = value
        return FetchResult(values, self.source, fetched_at=1.0, warning=self.warning)


class FakeResponse:
    def __init__(
        self,
        body: bytes | str | dict[str, Any] | list[Any] = b"{}",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self._body = body
        self.status = status
        self.headers = headers if headers is not None else {"Content-Type": "application/json"}

    def read(self, amount: int = -1) -> bytes:
        if amount is None or amount < 0:
            data = self._body
            self._body = b""
            return data
        data = self._body[:amount]
        self._body = self._body[amount:]
        return data

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class FakeOpener:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = deque(outcomes)
        self.requests: list[Any] = []
        self.timeouts: list[float | None] = []

    def open(self, request: Any, timeout: float | None = None) -> Any:
        self.requests.append(request)
        self.timeouts.append(timeout)
        if not self.outcomes:
            raise AssertionError("FakeOpener has no more outcomes")
        outcome = self.outcomes.popleft()
        if callable(outcome):
            outcome = outcome(request)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def http_error(
    code: int,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b'{"error":{"message":"failure"}}',
) -> urllib.error.HTTPError:
    message = email.message.Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError(
        "https://openrouter.ai/api/v1/models",
        code,
        "error",
        message,
        io.BytesIO(body),
    )


@pytest.fixture
def default_settings() -> Settings:
    return Settings()
