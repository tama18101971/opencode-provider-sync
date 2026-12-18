"""S12: cancellation checks, interruptible retry waits and commit boundary safety."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.sync as sync
from conftest import (
    FakeClient,
    FakeOpener,
    FakeResponse,
    IsolatedEnv,
    http_error,
    make_endpoint,
    make_endpoints,
)
from opencode_provider_sync.api import FetchResult, OpenRouterClient
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import OperationCancelled
from opencode_provider_sync.settings import NetworkSettings, Settings
from opencode_provider_sync.state import StateStore
from opencode_provider_sync.sync import (
    UpdateOptions,
    UpdateRequest,
    _fetch_all_endpoints,
    apply_update,
    prepare_update,
)

MODEL = "deepseek/test-model"
MODEL2 = "qwen/test-model-2"
MODEL3 = "meta/test-model-3"
MODELS = (MODEL, MODEL2, MODEL3, "google/test-model-4", "mistral/test-model-5")


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config(models: list[str] | tuple[str, ...] | None = None) -> str:
    names = list(models or [MODEL])
    lines = ["{", '  "$schema": "https://opencode.ai/config.json",']
    if len(names) == 1:
        lines.append(f'  "model": "openrouter/{names[0]}",')
    lines.append('  "providers": {"openrouter": {"models": {')
    for name in names:
        lines.append(f'    "{name}": {{}},')
    lines.append("  }}},")
    lines.append('  "theme": "my-theme"')
    lines.append("}")
    return "\n".join(lines) + "\n"


def _endpoints(model: str = MODEL) -> list[Any]:
    return make_endpoints(
        model,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"),
        make_endpoint("bravo/fp8", "Bravo", prompt="0.000002", completion="0.000001"),
    )


def _request(
    env: IsolatedEnv,
    target: Path,
    *,
    settings: Settings | None = None,
    options: UpdateOptions | None = None,
) -> UpdateRequest:
    return UpdateRequest(
        target=target,
        target_source="test",
        paths=env.paths,
        settings=settings or Settings(),
        options=options or UpdateOptions(),
    )


def _variants(target: Path, model: str = MODEL) -> list[dict[str, Any]]:
    doc = ConfigDocument.load(target)
    models = doc.openrouter_models_v2()
    if model not in models:
        return []
    value = models[model].get("variants", [])
    return list(value) if isinstance(value, list) else []


def _backups(env: IsolatedEnv, target: Path) -> list[Any]:
    return BackupManager(env.paths.backups_dir_for_target(target)).list_backups()


def _state_file(env: IsolatedEnv, target: Path) -> Path:
    return StateStore(env.paths, target).path


def test_prepare_cancelled_before_request_calls_no_client_and_writes_nothing(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    client = FakeClient({MODEL: _endpoints()})
    event = threading.Event()
    event.set()
    phases: list[str] = []

    with pytest.raises(OperationCancelled):
        prepare_update(
            _request(env, target),
            client=client,
            progress=lambda item: phases.append(item.phase),
            cancelled=event.is_set,
        )

    assert client.endpoint_calls == []
    assert client.model_calls == 0
    assert "done" not in phases
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()
    assert not env.paths.cache_dir.exists()


def test_cancel_between_preparation_stages_stops_before_selection(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    client = FakeClient({MODEL: _endpoints()})
    event = threading.Event()

    def progress(item: sync.Progress) -> None:
        if item.phase == "read" and item.completed == 1:
            event.set()

    with pytest.raises(OperationCancelled):
        prepare_update(
            _request(env, target),
            client=client,
            progress=progress,
            cancelled=event.is_set,
        )

    assert client.endpoint_calls == []
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_cancel_during_fetch_waits_for_current_io_and_writes_nothing(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    started = threading.Event()
    release = threading.Event()
    cancel = threading.Event()
    outcome: dict[str, BaseException] = {}

    def fetch(_allow_stale: bool) -> list[Any]:
        started.set()
        assert release.wait(10)
        return _endpoints()

    client = FakeClient({MODEL: fetch})

    def run() -> None:
        try:
            prepare_update(
                _request(env, target),
                client=client,
                cancelled=cancel.is_set,
            )
        except BaseException as exc:  # recorded for the main thread
            outcome["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(10)
        cancel.set()
        assert worker.is_alive()
        release.set()
        worker.join(10)
    finally:
        release.set()
        worker.join(10)

    assert not worker.is_alive()
    assert isinstance(outcome.get("error"), OperationCancelled)
    assert client.endpoint_calls == [MODEL]
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_cancel_during_retry_backoff_interrupts_event_wait(env: IsolatedEnv) -> None:
    class SignalingEvent(threading.Event):
        def __init__(self) -> None:
            super().__init__()
            self.wait_started = threading.Event()

        def wait(self, timeout: float | None = None) -> bool:
            self.wait_started.set()
            return super().wait(timeout)

    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    cancel = SignalingEvent()
    network = NetworkSettings(
        timeout_seconds=5.0,
        retries=2,
        backoff_base_seconds=5.0,
        backoff_max_seconds=30.0,
        max_concurrency=2,
    )
    settings = Settings(network=network)
    opener = FakeOpener([http_error(500)])
    client = OpenRouterClient(settings, None, opener=opener)
    outcome: dict[str, BaseException] = {}

    def run() -> None:
        try:
            prepare_update(
                _request(env, target, settings=settings),
                client=client,
                cancelled=cancel.is_set,
            )
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert cancel.wait_started.wait(10)
        cancel.set()
        worker.join(2.0)
    finally:
        cancel.set()
        worker.join(5.0)

    assert not worker.is_alive()
    assert isinstance(outcome.get("error"), OperationCancelled)
    assert len(opener.requests) == 1
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_cancel_before_retry_attempt_skips_next_request(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    cancel = threading.Event()

    def first_response(_request: Any) -> Any:
        cancel.set()
        return http_error(500)

    network = NetworkSettings(
        timeout_seconds=5.0,
        retries=3,
        backoff_base_seconds=0.0,
        backoff_max_seconds=0.0,
        max_concurrency=1,
    )
    settings = Settings(network=network)
    opener = FakeOpener([first_response, FakeResponse({"data": {}})])
    client = OpenRouterClient(settings, None, cancel_event=cancel, opener=opener)

    with pytest.raises(OperationCancelled):
        prepare_update(
            _request(env, target, settings=settings),
            client=client,
            cancelled=cancel.is_set,
        )

    assert len(opener.requests) == 1
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_client_does_not_cache_response_after_cancel_during_fetch(env: IsolatedEnv) -> None:
    payload = {
        "data": {
            "id": MODEL,
            "endpoints": [
                make_endpoint("alpha/fp8", "Alpha"),
            ],
        }
    }
    cancel = threading.Event()

    def response(_request: Any) -> Any:
        cancel.set()
        return FakeResponse(payload)

    client = OpenRouterClient(
        Settings(),
        None,
        cancel_event=cancel,
        opener=FakeOpener([response]),
    )
    with pytest.raises(OperationCancelled):
        client.get_endpoints(MODEL)
    assert not env.paths.cache_dir.exists()


def test_cancel_with_multiple_pending_fetches_limits_queue_and_stops_scheduling(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    original = _config(MODELS)
    _write(target, original)
    cancel = threading.Event()

    class BlockingClient(FakeClient):
        def __init__(self) -> None:
            super().__init__({})
            self.calls: list[str] = []
            self.lock = threading.Lock()
            self.started = threading.Event()
            self.release = threading.Event()

        def get_endpoints(
            self, model_id: str, *, allow_stale: bool = False
        ) -> FetchResult[list[Any]]:
            with self.lock:
                self.calls.append(model_id)
                if len(self.calls) >= 2:
                    self.started.set()
            assert self.release.wait(10)
            return FetchResult(_endpoints(model_id), "network", fetched_at=1.0)

    client = BlockingClient()
    settings = Settings(
        network=NetworkSettings(
            retries=0,
            backoff_base_seconds=0.0,
            backoff_max_seconds=0.0,
            max_concurrency=2,
        )
    )
    outcome: dict[str, BaseException] = {}

    def run() -> None:
        try:
            prepare_update(
                _request(env, target, settings=settings),
                client=client,
                cancelled=cancel.is_set,
            )
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert client.started.wait(10)
        assert len(client.calls) <= 2
        cancel.set()
        release = client.release
        release.set()
        worker.join(10)
    finally:
        client.release.set()
        worker.join(10)

    assert not worker.is_alive()
    assert isinstance(outcome.get("error"), OperationCancelled)
    assert len(client.calls) == 2
    assert set(client.calls) <= set(MODELS[:2])
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_fetch_all_endpoints_cancel_stops_new_submissions() -> None:
    cancel = threading.Event()
    calls: list[str] = []
    release = threading.Event()
    started = threading.Event()

    class BlockingClient:
        def get_endpoints(
            self, model_id: str, *, allow_stale: bool = False
        ) -> FetchResult[list[Any]]:
            calls.append(model_id)
            if len(calls) >= 2:
                started.set()
            assert release.wait(10)
            return FetchResult(_endpoints(model_id), "network", fetched_at=1.0)

    client = BlockingClient()
    outcome: dict[str, BaseException] = {}

    def run() -> None:
        try:
            _fetch_all_endpoints(
                client,
                {MODEL: MODEL, MODEL2: MODEL2, MODEL3: MODEL3},
                allow_stale=False,
                max_concurrency=2,
                cancelled=cancel.is_set,
            )
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(10)
        cancel.set()
        release.set()
        worker.join(10)
    finally:
        release.set()
        worker.join(10)

    assert not worker.is_alive()
    assert isinstance(outcome.get("error"), OperationCancelled)
    assert len(calls) == 2
    assert MODEL3 not in calls


def test_cancel_between_models_during_planning_writes_nothing(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    original = _config([MODEL, MODEL2, MODEL3])
    _write(target, original)
    client = FakeClient(
        {
            MODEL: _endpoints(MODEL),
            MODEL2: _endpoints(MODEL2),
            MODEL3: _endpoints(MODEL3),
        }
    )
    cancel = threading.Event()

    def progress(item: sync.Progress) -> None:
        if item.phase == "plan" and item.completed == 1:
            cancel.set()

    with pytest.raises(OperationCancelled):
        prepare_update(
            _request(env, target),
            client=client,
            progress=progress,
            cancelled=cancel.is_set,
        )

    assert sorted(client.endpoint_calls) == sorted([MODEL, MODEL2, MODEL3])
    assert target.read_text(encoding="utf-8") == original
    assert not env.paths.state_dir.exists()
    assert not env.paths.backup_dir.exists()


def test_cancel_before_commit_keeps_existing_config_state_and_backups(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    seed_client = FakeClient({MODEL: _endpoints()})
    seeded = sync.run_update(
        target,
        "test",
        Settings(),
        UpdateOptions(),
        env.paths,
        assume_yes=True,
        print_fn=lambda _message: None,
        client=seed_client,
    )
    assert seeded.applied is True
    config_before = target.read_bytes()
    state_file = _state_file(env, target)
    state_before = state_file.read_bytes()
    backups_before = [backup.name for backup in _backups(env, target)]
    assert backups_before

    changed = make_endpoints(
        MODEL,
        make_endpoint("alpha/fp8", "Alpha", prompt="0.000001", completion="0.000002"),
        make_endpoint("charlie/fp8", "Charlie", prompt="0.000003", completion="0.000003"),
    )
    client = FakeClient({MODEL: changed})
    prepared = prepare_update(_request(env, target), client=client)
    cancel = threading.Event()

    def progress(item: sync.Progress) -> None:
        if item.phase == "plan" and item.completed == item.total:
            cancel.set()

    result = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=FakeClient({MODEL: changed}),
        progress=progress,
        cancelled=cancel.is_set,
    )

    assert result.status == "cancelled"
    assert result.applied is False
    assert result.exit_code == 130
    assert target.read_bytes() == config_before
    assert state_file.read_bytes() == state_before
    assert [backup.name for backup in _backups(env, target)] == backups_before


def test_cancel_at_commit_phase_boundary_stays_applied(env: IsolatedEnv) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)
    cancel = threading.Event()

    def progress(item: sync.Progress) -> None:
        if item.phase == "commit" and item.completed == 0:
            cancel.set()

    result = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=FakeClient({MODEL: _endpoints()}),
        progress=progress,
        cancelled=cancel.is_set,
    )

    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert cancel.is_set()
    assert _variants(target)
    assert _state_file(env, target).exists()
    assert _backups(env, target)


def test_cancel_during_commit_is_ignored_and_applied_result_preserved(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)
    cancel = threading.Event()
    original_commit = sync._commit_prepared_update
    observed: dict[str, bool] = {}

    def commit_with_cancel(prepared_update: Any, **kwargs: Any) -> Any:
        cancel.set()
        observed["called"] = True
        return original_commit(prepared_update, **kwargs)

    monkeypatch.setattr(sync, "_commit_prepared_update", commit_with_cancel)
    result = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=FakeClient({MODEL: _endpoints()}),
        cancelled=cancel.is_set,
    )

    assert observed.get("called") is True
    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert _variants(target)
    assert _state_file(env, target).exists()
    assert _backups(env, target)


def test_commit_phase_progress_failure_does_not_cancel_successful_write(
    env: IsolatedEnv,
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    client = FakeClient({MODEL: _endpoints()})
    prepared = prepare_update(_request(env, target), client=client)

    def progress(item: sync.Progress) -> None:
        if item.phase == "commit" and item.completed == 0:
            raise OperationCancelled("callback tried to cancel at commit boundary")

    result = apply_update(
        prepared,
        confirmed_id=prepared.preview.plan_id,
        client=FakeClient({MODEL: _endpoints()}),
        progress=progress,
    )

    assert result.status == "applied"
    assert result.applied is True
    assert result.exit_code == 0
    assert _variants(target)
    assert any(issue.severity == "warning" for issue in result.issues)
    assert _backups(env, target)
