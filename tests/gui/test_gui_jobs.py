"""S12: GUI background jobs, progress, cancellation, generations and close lifecycle."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QThread, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from opencode_provider_sync.api import (  # noqa: E402
    FetchResult,
    endpoints_from_normalized,
    normalize_endpoints_payload,
)
from opencode_provider_sync.errors import OperationCancelled  # noqa: E402
from opencode_provider_sync.gui.i18n import tr  # noqa: E402
from opencode_provider_sync.gui.window import MainWindow  # noqa: E402
from opencode_provider_sync.settings import Settings  # noqa: E402
from opencode_provider_sync.state import StateStore  # noqa: E402
from opencode_provider_sync.sync import (  # noqa: E402
    Progress,
    UpdateRequest,
    apply_update,
    prepare_update,
)

MODEL = "deepseek/test-model"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config(model: str = MODEL) -> str:
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{model}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{model}": {{}}\n'
        "  }}},\n"
        '  "theme": "my-theme"\n'
        "}\n"
    )


def _endpoints(model_id: str) -> list[Any]:
    raw = {
        "data": {
            "id": model_id,
            "endpoints": [
                {
                    "name": "Alpha | model",
                    "provider_name": "Alpha",
                    "tag": "alpha/fp8",
                    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                    "quantization": "fp8",
                    "context_length": 128000,
                    "max_completion_tokens": 8000,
                    "supported_parameters": ["tools", "reasoning"],
                    "status": 0,
                    "uptime_last_1d": 99.5,
                },
                {
                    "name": "Bravo | model",
                    "provider_name": "Bravo",
                    "tag": "bravo/fp8",
                    "pricing": {"prompt": "0.000002", "completion": "0.000001"},
                    "quantization": "fp8",
                    "context_length": 128000,
                    "max_completion_tokens": 8000,
                    "supported_parameters": ["tools", "reasoning"],
                    "status": 0,
                    "uptime_last_1d": 99.0,
                },
            ],
        }
    }
    return endpoints_from_normalized(normalize_endpoints_payload(raw, model_id))


class StubClient:
    def __init__(self, *, block_fetch: bool = False) -> None:
        self.block_fetch = block_fetch
        self.endpoint_calls: list[str] = []
        self.model_calls = 0
        self.started = threading.Event()
        self.release = threading.Event()

    def get_models(self, *, allow_stale: bool = True) -> FetchResult[list[Any]]:
        self.model_calls += 1
        return FetchResult([], "network", fetched_at=1.0)

    def get_endpoints(self, model_id: str, *, allow_stale: bool = False) -> FetchResult[list[Any]]:
        self.endpoint_calls.append(model_id)
        if self.block_fetch:
            self.started.set()
            assert self.release.wait(10)
        return FetchResult(_endpoints(model_id), "network", fetched_at=1.0)


def _request(env: Any, target: Path) -> UpdateRequest:
    return UpdateRequest(
        target=target,
        target_source="test",
        paths=env.paths,
        settings=Settings(),
    )


def _wait_idle(qtbot: Any, window: MainWindow, timeout: int = 5000) -> None:
    qtbot.waitUntil(
        lambda: not window.jobs.is_busy and not window.jobs.has_active_job,
        timeout=timeout,
    )
    qtbot.waitUntil(lambda: window.session.active_job is None, timeout=timeout)


def _thread_finished(thread: QThread) -> bool:
    try:
        return not thread.isRunning()
    except RuntimeError:
        return True


def test_event_loop_stays_responsive_with_qtimer_during_background_work(
    window: MainWindow, qtbot: Any
) -> None:
    started = threading.Event()
    release = threading.Event()
    timer_fired = threading.Event()

    def work(_progress: Any, _cancelled: Any) -> str:
        started.set()
        assert release.wait(10)
        return "done"

    window.start_job("delayed", window.session.generation, work)
    try:
        assert started.wait(10)
        QTimer.singleShot(0, timer_fired.set)
        qtbot.waitUntil(timer_fired.is_set, timeout=2000)
        assert timer_fired.is_set()
        assert window.jobs.is_busy
        assert window.progress_bar.isVisible()
        assert window.cancel_button.isVisible()
        assert window.cancel_button.isEnabled()
        assert window.status_label.text() == tr("status.running", language="ru", kind="delayed")
        release.set()
        _wait_idle(qtbot, window)
    finally:
        release.set()
    assert window.status_label.text() == tr("status.completed", language="ru")


def test_worker_runs_off_gui_thread_and_results_arrive_on_gui_thread(
    window: MainWindow, qtbot: Any
) -> None:
    gui_thread = QApplication.instance().thread()
    observed: dict[str, object] = {}

    def work(progress: Any, _cancelled: Any) -> str:
        observed["worker_thread"] = QThread.currentThread()
        progress(Progress(phase="plan", completed=1, total=2))
        return "result"

    progress_threads: list[object] = []
    completed: list[object] = []
    window.job_progress.connect(lambda _item: progress_threads.append(QThread.currentThread()))
    window.job_completed.connect(lambda item: completed.append(item))
    window.start_job("threads", window.session.generation, work)
    _wait_idle(qtbot, window)

    assert observed["worker_thread"] is not gui_thread
    assert progress_threads and all(thread is gui_thread for thread in progress_threads)
    assert completed == ["result"]


def test_successful_completion_cleans_progress_cancel_and_thread(
    window: MainWindow, qtbot: Any
) -> None:
    completed: list[object] = []
    failed: list[object] = []
    finished: list[int] = []
    window.job_completed.connect(completed.append)
    window.job_failed.connect(failed.append)
    window.job_finished.connect(finished.append)

    def work(_progress: Any, _cancelled: Any) -> int:
        return 42

    window.start_job("success", window.session.generation, work)
    active = window.jobs._active
    assert active is not None and active.thread is not None
    thread = active.thread
    _wait_idle(qtbot, window)

    assert completed == [42]
    assert failed == []
    assert finished == [window.session.generation]
    assert _thread_finished(thread)
    assert window.jobs.active_job is None
    assert window.session.active_job is None
    assert window.progress_bar.isHidden()
    assert window.cancel_button.isHidden()
    assert not window.cancel_button.isEnabled()
    assert window.status_label.text() == tr("status.completed", language="ru")


def test_progress_updates_bar_and_status(window: MainWindow, qtbot: Any) -> None:
    release = threading.Event()
    seen: list[Progress] = []
    window.job_progress.connect(lambda item: seen.append(item))

    def work(progress: Any, _cancelled: Any) -> str:
        progress(Progress(phase="plan", completed=1, total=3, model_key=MODEL))
        assert release.wait(10)
        return "ok"

    window.start_job("prep", window.session.generation, work)
    try:
        qtbot.waitUntil(lambda: window.progress_bar.value() == 1, timeout=3000)
        assert window.progress_bar.maximum() == 3
        assert window.status_label.text() == tr(
            "status.running_phase", language="ru", kind="prep", phase="plan"
        )
        assert len(seen) == 1 and seen[0].phase == "plan"
        assert window.cancel_button.isEnabled()
    finally:
        release.set()
    _wait_idle(qtbot, window)
    assert window.progress_bar.isHidden()


def test_worker_exception_fails_safely_and_next_job_still_runs(
    window: MainWindow, qtbot: Any
) -> None:
    failed: list[object] = []
    window.job_failed.connect(failed.append)

    def broken(_progress: Any, _cancelled: Any) -> str:
        raise RuntimeError("boom with unsafe details")

    window.start_job("broken", window.session.generation, broken)
    active = window.jobs._active
    assert active is not None and active.thread is not None
    thread = active.thread
    _wait_idle(qtbot, window)

    assert len(failed) == 1 and isinstance(failed[0], RuntimeError)
    assert _thread_finished(thread)
    assert window.status_label.text() == tr("status.failed", language="ru")
    assert "Traceback" not in window.status_label.text()
    assert "unsafe details" not in window.status_label.text()
    assert window.progress_bar.isHidden()
    assert window.cancel_button.isHidden()
    assert window.session.active_job is None

    completed: list[object] = []
    window.job_completed.connect(completed.append)
    window.start_job("second", window.session.generation, lambda _p, _c: "second-ok")
    _wait_idle(qtbot, window)
    assert completed == ["second-ok"]
    assert window.status_label.text() == tr("status.completed", language="ru")


def test_cancel_before_request_stops_core_network_and_writes(
    window: MainWindow, qtbot: Any, isolated_env: Any
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    client = StubClient()
    gate = threading.Event()
    failed: list[object] = []
    window.job_failed.connect(failed.append)

    def work(progress: Any, cancelled: Any) -> object:
        assert gate.wait(10)
        return prepare_update(
            _request(isolated_env, target),
            client=client,
            progress=progress,
            cancelled=cancelled,
        )

    window.start_job("prepare", window.session.generation, work)
    try:
        assert window.cancel_button.isVisible()
        assert window.cancel_button.isEnabled()
        window.cancel_button.click()
        assert window.status_label.text() == tr("status.cancelling", language="ru")
        assert not window.cancel_button.isEnabled()
        assert not window.jobs.can_cancel
        gate.set()
        _wait_idle(qtbot, window)
    finally:
        gate.set()

    assert len(failed) == 1 and isinstance(failed[0], OperationCancelled)
    assert client.endpoint_calls == []
    assert target.read_text(encoding="utf-8") == original
    assert not isolated_env.paths.state_dir.exists()
    assert not isolated_env.paths.backup_dir.exists()
    assert window.status_label.text() == tr("status.cancelled", language="ru")


def test_cancel_during_fetch_waits_for_io_and_writes_nothing(
    window: MainWindow, qtbot: Any, isolated_env: Any
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    original = _config()
    _write(target, original)
    client = StubClient(block_fetch=True)
    failed: list[object] = []

    def work(progress: Any, cancelled: Any) -> object:
        return prepare_update(
            _request(isolated_env, target),
            client=client,
            progress=progress,
            cancelled=cancelled,
        )

    window.job_failed.connect(failed.append)
    window.start_job("prepare", window.session.generation, work)
    active = window.jobs._active
    assert active is not None and active.thread is not None
    thread = active.thread
    try:
        qtbot.waitUntil(client.started.is_set, timeout=3000)
        window.cancel_button.click()
        assert window.status_label.text() == tr("status.cancelling", language="ru")
        assert window.jobs.is_busy
        client.release.set()
        _wait_idle(qtbot, window)
    finally:
        client.release.set()

    assert len(failed) == 1 and isinstance(failed[0], OperationCancelled)
    assert _thread_finished(thread)
    assert client.endpoint_calls == [MODEL]
    assert target.read_text(encoding="utf-8") == original
    assert not isolated_env.paths.state_dir.exists()
    assert not isolated_env.paths.backup_dir.exists()
    assert window.status_label.text() == tr("status.cancelled", language="ru")


def test_commit_phase_disables_cancel_and_keeps_applied_result(
    window: MainWindow, qtbot: Any, isolated_env: Any
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    _write(target, _config())
    client = StubClient()
    prepared = prepare_update(_request(isolated_env, target), client=client)
    commit_started = threading.Event()
    release = threading.Event()
    completed: list[object] = []

    def work(progress: Any, cancelled: Any) -> object:
        def gated_progress(item: Progress) -> None:
            progress(item)
            if item.phase == "commit" and item.completed == 0:
                commit_started.set()
                assert release.wait(10)

        return apply_update(
            prepared,
            confirmed_id=prepared.preview.plan_id,
            client=client,
            progress=gated_progress,
            cancelled=cancelled,
        )

    window.job_completed.connect(completed.append)
    window.start_job("apply", window.session.generation, work)
    try:
        assert commit_started.wait(10)
        qtbot.waitUntil(lambda: not window.cancel_button.isEnabled(), timeout=3000)
        assert not window.jobs.can_cancel
        assert window.request_cancel() is False
        assert window.status_label.text() == tr(
            "status.running_phase", language="ru", kind="apply", phase="commit"
        )
        release.set()
        _wait_idle(qtbot, window)
    finally:
        release.set()

    assert len(completed) == 1
    result = completed[0]
    assert getattr(result, "status", None) == "applied"
    assert getattr(result, "applied", None) is True
    assert window.status_label.text() == tr("status.completed", language="ru")
    doc_text = target.read_text(encoding="utf-8")
    assert "Provider: Alpha" in doc_text
    assert StateStore(isolated_env.paths, target).path.exists()
    assert isolated_env.paths.backups_dir_for_target(target).exists()


def test_close_during_work_requests_cancel_defers_close_and_cleans_thread(
    window: MainWindow, qtbot: Any
) -> None:
    window.show()
    started = threading.Event()
    release = threading.Event()
    saw_cancel = threading.Event()
    failed: list[object] = []

    def work(_progress: Any, cancelled: Any) -> str:
        started.set()
        assert release.wait(10)
        if cancelled():
            saw_cancel.set()
            raise OperationCancelled("cancelled on close")
        return "late"

    window.job_failed.connect(failed.append)
    window.start_job("closable", window.session.generation, work)
    active = window.jobs._active
    assert active is not None and active.thread is not None
    thread = active.thread
    try:
        assert started.wait(10)
        window.close()
        assert window.isVisible()
        assert window.status_label.text() == tr("status.cancelling", language="ru")
        release.set()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
        _wait_idle(qtbot, window)
    finally:
        release.set()

    assert saw_cancel.is_set()
    assert len(failed) == 1 and isinstance(failed[0], OperationCancelled)
    assert _thread_finished(thread)
    assert not window.jobs.has_active_job
    assert window.jobs.active_job is None


def test_close_during_commit_does_not_cancel_and_closes_after_result(
    window: MainWindow, qtbot: Any
) -> None:
    window.show()
    commit_started = threading.Event()
    release = threading.Event()
    completed: list[object] = []

    def work(progress: Any, cancelled: Any) -> object:
        progress(Progress(phase="commit", completed=0, total=1))
        commit_started.set()
        assert release.wait(10)
        return ("applied", cancelled())

    window.job_completed.connect(completed.append)
    window.start_job("commit", window.session.generation, work)
    active = window.jobs._active
    assert active is not None and active.thread is not None
    thread = active.thread
    try:
        assert commit_started.wait(10)
        qtbot.waitUntil(lambda: not window.cancel_button.isEnabled(), timeout=3000)
        window.close()
        assert window.isVisible()
        release.set()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
        _wait_idle(qtbot, window)
    finally:
        release.set()

    assert completed == [("applied", False)]
    assert _thread_finished(thread)
    assert window.jobs.active_job is None


def test_close_drops_pending_request_and_waits_for_active(window: MainWindow, qtbot: Any) -> None:
    window.show()
    started = threading.Event()
    release = threading.Event()
    pending_called: list[str] = []

    def active_work(_progress: Any, _cancelled: Any) -> str:
        started.set()
        assert release.wait(10)
        return "active"

    def pending_work(_progress: Any, _cancelled: Any) -> str:
        pending_called.append("called")
        return "pending"

    window.start_job("active", window.session.generation, active_work)
    assert started.wait(10)
    window.start_job("pending", window.session.generation, pending_work)
    assert window.jobs.has_pending_job
    try:
        window.close()
        assert window.isVisible()
        release.set()
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
        _wait_idle(qtbot, window)
    finally:
        release.set()

    assert pending_called == []
    assert not window.jobs.has_pending_job
    assert not window.jobs.has_active_job


def test_late_result_old_generation_ignored_and_only_latest_pending_runs(
    window: MainWindow, qtbot: Any
) -> None:
    first_started = threading.Event()
    first_release = threading.Event()
    called: list[str] = []
    completed: list[object] = []
    started_kinds: list[str] = []
    window.job_completed.connect(completed.append)
    window.job_started.connect(lambda kind, _generation: started_kinds.append(kind))

    def first(_progress: Any, _cancelled: Any) -> str:
        first_started.set()
        assert first_release.wait(10)
        return "late-first"

    def second(_progress: Any, _cancelled: Any) -> str:
        called.append("second")
        return "second-result"

    def third(_progress: Any, _cancelled: Any) -> str:
        called.append("third")
        return "third-result"

    window.start_job("first", window.session.generation, first)
    active = window.jobs._active
    assert active is not None and active.thread is not None
    first_thread = active.thread
    try:
        assert first_started.wait(10)
        window.session.generation += 1
        window.start_job("second", window.session.generation, second)
        window.session.generation += 1
        window.start_job("third", window.session.generation, third)
        assert window.jobs.has_pending_job
        assert called == []
        first_release.set()
        _wait_idle(qtbot, window)
    finally:
        first_release.set()

    assert called == ["third"]
    assert completed == ["third-result"]
    assert started_kinds == ["first", "third"]
    assert _thread_finished(first_thread)
    assert window.status_label.text() == tr("status.completed", language="ru")


def test_late_result_ignored_when_generation_changes_without_new_job(
    window: MainWindow, qtbot: Any
) -> None:
    started = threading.Event()
    release = threading.Event()
    completed: list[object] = []
    failed: list[object] = []
    window.job_completed.connect(completed.append)
    window.job_failed.connect(failed.append)

    def work(_progress: Any, _cancelled: Any) -> str:
        started.set()
        assert release.wait(10)
        return "late"

    window.start_job("stale", window.session.generation, work)
    active = window.jobs._active
    assert active is not None and active.thread is not None
    thread = active.thread
    try:
        assert started.wait(10)
        window.session.generation += 1
        release.set()
        _wait_idle(qtbot, window)
    finally:
        release.set()

    assert completed == []
    assert failed == []
    assert _thread_finished(thread)
    assert window.status_label.text() == tr("status.ready", language="ru")


def test_threads_released_after_success_failure_and_cancellation(
    window: MainWindow, qtbot: Any
) -> None:
    release_fail = threading.Event()

    def success(_progress: Any, _cancelled: Any) -> str:
        return "ok"

    def failure(_progress: Any, _cancelled: Any) -> str:
        assert release_fail.wait(10)
        raise ValueError("failure")

    def cancelled_work(_progress: Any, cancelled: Any) -> str:
        if cancelled():
            raise OperationCancelled("cancelled")
        return "unexpected"

    for kind, work in (
        ("success", success),
        ("failure", failure),
        ("cancel", cancelled_work),
    ):
        window.start_job(kind, window.session.generation, work)
        active = window.jobs._active
        assert active is not None and active.thread is not None
        thread = active.thread
        if kind == "failure":
            QTimer.singleShot(0, release_fail.set)
        if kind == "cancel":
            assert window.request_cancel() is True
        _wait_idle(qtbot, window)
        assert _thread_finished(thread)
        assert window.jobs.active_job is None
        assert window.jobs._active is None


def test_cancel_after_job_already_finished_is_rejected(window: MainWindow, qtbot: Any) -> None:
    window.start_job("quick", window.session.generation, lambda _p, _c: "ok")
    _wait_idle(qtbot, window)
    assert window.request_cancel() is False
    assert window.cancel_button.isHidden()
