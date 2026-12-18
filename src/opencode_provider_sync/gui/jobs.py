"""Background job worker, cancellation token and Qt lifecycle management (S12).

Exactly one long-running operation may be active at a time.  The worker is a
plain :class:`QObject` moved to a :class:`QThread`; only queued Qt signals cross
the thread boundary, so widgets are never touched from the worker thread.
Cancellation is a thread-safe :class:`CancelToken` wrapping a
:class:`threading.Event`.  The event may be set from the GUI thread without
posting a queued slot to the busy worker.  Once the irreversible ``commit``
phase is announced the token is closed and further cancellation requests are
rejected.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot

from ..errors import OperationCancelled
from ..sync import CancelFn, ProgressFn


class CancelToken:
    """Thread-safe cancellation gate backed by :class:`threading.Event`."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._cancellable = True

    @property
    def event(self) -> threading.Event:
        return self._event

    def is_set(self) -> bool:
        return self._event.is_set()

    def __call__(self) -> bool:
        return self.is_set()

    def request(self) -> bool:
        """Request cancellation if the current phase still allows it."""
        with self._lock:
            if not self._cancellable:
                return False
            self._event.set()
            return True

    def close(self) -> None:
        """Close the cancellation gate for the irreversible commit phase."""
        with self._lock:
            self._cancellable = False

    @property
    def cancellable(self) -> bool:
        with self._lock:
            return self._cancellable

    @property
    def can_request(self) -> bool:
        with self._lock:
            return self._cancellable and not self._event.is_set()


class JobWorker(QObject):
    """QObject executed inside a QThread; emits only Qt signals."""

    progress = Signal(object)
    completed = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(
        self,
        work: Callable[[ProgressFn, CancelFn], object],
        token: CancelToken,
    ) -> None:
        super().__init__()
        self._work = work
        self._token = token

    def _report_progress(self, item: object) -> None:
        if getattr(item, "phase", None) == "commit":
            self._token.close()
        self.progress.emit(item)

    @Slot()
    def run(self) -> None:
        """Run one job and emit exactly one terminal result before ``finished``."""
        try:
            if self._token.is_set():
                raise OperationCancelled("Operation cancelled")
            result = self._work(self._report_progress, self._token.is_set)
        except OperationCancelled as exc:
            self.failed.emit(exc)
        except BaseException as exc:  # worker boundary: report safely, never hang
            self.failed.emit(exc)
        else:
            self.completed.emit(result)
        finally:
            self.finished.emit()


@dataclass(frozen=True)
class ActiveJobInfo:
    """Safe public description of the active background operation."""

    kind: str
    generation: int


@dataclass
class _PendingJob:
    kind: str
    generation: int
    work: Callable[[ProgressFn, CancelFn], object]


@dataclass
class _ActiveJob:
    info: ActiveJobInfo
    work: Callable[[ProgressFn, CancelFn], object]
    token: CancelToken = field(default_factory=CancelToken)
    worker: JobWorker | None = None
    thread: QThread | None = None
    terminal_emitted: bool = False
    worker_finished: bool = False
    thread_finished: bool = False
    finished_emitted: bool = False


class JobManager(QObject):
    """Owns one active QThread job and a single-slot latest pending request."""

    jobStarted = Signal(str, int)
    jobProgress = Signal(int, object)
    jobCompleted = Signal(int, object)
    jobFailed = Signal(int, object)
    jobFinished = Signal(int)
    idle = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        generation_getter: Callable[[], int] | None = None,
    ) -> None:
        super().__init__(parent)
        self._generation_getter = generation_getter
        self._latest_generation = 0
        self._active: _ActiveJob | None = None
        self._pending: _PendingJob | None = None
        self._closing = False

    def _current_generation(self) -> int:
        if self._generation_getter is not None:
            return int(self._generation_getter())
        return self._latest_generation

    def _is_current(self, generation: int) -> bool:
        return generation == self._current_generation()

    @property
    def active_job(self) -> ActiveJobInfo | None:
        return None if self._active is None else self._active.info

    @property
    def active_generation(self) -> int | None:
        return None if self._active is None else self._active.info.generation

    @property
    def has_active_job(self) -> bool:
        return self._active is not None

    @property
    def has_pending_job(self) -> bool:
        return self._pending is not None

    @property
    def is_busy(self) -> bool:
        return self._active is not None or self._pending is not None

    @property
    def can_cancel(self) -> bool:
        active = self._active
        if active is None or active.worker_finished:
            return False
        return active.token.can_request

    def start_job(
        self,
        kind: str,
        generation: int,
        work: Callable[[ProgressFn, CancelFn], object],
    ) -> None:
        """Start *work* in a worker thread or keep it as the latest pending request."""
        if self._closing:
            return
        if not isinstance(kind, str) or not isinstance(generation, int):
            raise TypeError("kind must be str and generation must be int")
        if self._generation_getter is None:
            if generation < self._latest_generation:
                return
            self._latest_generation = generation
        elif generation < self._current_generation():
            return

        pending = _PendingJob(kind=kind, generation=generation, work=work)
        if self._active is not None:
            # Keep only the latest selection waiting; cancel the stale active job
            # only if its phase still allows cancellation (never during commit).
            self._pending = pending
            if not self._active.worker_finished:
                self._active.token.request()
            return
        self._launch(pending)

    def request_cancel(self) -> bool:
        """Request cancellation of the active job if its phase allows it."""
        active = self._active
        if active is None or active.worker_finished:
            return False
        return active.token.request()

    def shutdown(self) -> None:
        """Non-blocking close request: cancel allowed phase and drop pending work."""
        self._closing = True
        self._pending = None
        active = self._active
        if active is not None and not active.worker_finished:
            active.token.request()

    def _launch(self, request: _PendingJob) -> None:
        token = CancelToken()
        active = _ActiveJob(
            info=ActiveJobInfo(kind=request.kind, generation=request.generation),
            work=request.work,
            token=token,
        )
        worker = JobWorker(request.work, token)
        thread = QThread()
        active.worker = worker
        active.thread = thread
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_worker_progress, Qt.ConnectionType.QueuedConnection)
        worker.completed.connect(self._on_worker_completed, Qt.ConnectionType.QueuedConnection)
        worker.failed.connect(self._on_worker_failed, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(self._on_worker_finished, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_thread_finished, Qt.ConnectionType.QueuedConnection)
        self._active = active
        self.jobStarted.emit(active.info.kind, active.info.generation)
        thread.start()

    def _active_matches_sender(self) -> _ActiveJob | None:
        active = self._active
        if active is None:
            return None
        sender = self.sender()
        if sender is not None and active.worker is not sender:
            return None
        return active

    @Slot(object)
    def _on_worker_progress(self, item: object) -> None:
        active = self._active_matches_sender()
        if active is None or active.worker_finished:
            return
        if not self._is_current(active.info.generation):
            return
        self.jobProgress.emit(active.info.generation, item)

    @Slot(object)
    def _on_worker_completed(self, result: object) -> None:
        active = self._active_matches_sender()
        if active is None or active.terminal_emitted:
            return
        active.terminal_emitted = True
        if not self._is_current(active.info.generation):
            return
        self.jobCompleted.emit(active.info.generation, result)

    @Slot(object)
    def _on_worker_failed(self, error: object) -> None:
        active = self._active_matches_sender()
        if active is None or active.terminal_emitted:
            return
        active.terminal_emitted = True
        if not self._is_current(active.info.generation):
            return
        self.jobFailed.emit(active.info.generation, error)

    @Slot()
    def _on_worker_finished(self) -> None:
        active = self._active_matches_sender()
        if active is None:
            return
        active.worker_finished = True
        if not active.finished_emitted:
            active.finished_emitted = True
            self.jobFinished.emit(active.info.generation)
        if active.thread_finished:
            self._finalize_job(active)

    @Slot()
    def _on_thread_finished(self) -> None:
        active = self._active
        if active is None:
            return
        active.thread_finished = True
        if active.worker_finished:
            self._finalize_job(active)

    def _finalize_job(self, active: _ActiveJob) -> None:
        if self._active is not active:
            return
        self._active = None
        active.worker = None
        active.thread = None
        if self._closing:
            self._pending = None
            self.idle.emit()
            return
        pending = self._pending
        self._pending = None
        if pending is not None and self._is_current(pending.generation):
            self._launch(pending)
            return
        self.idle.emit()
