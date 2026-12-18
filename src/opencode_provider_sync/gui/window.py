"""Main Qt window shell and the single per-window session state (S11)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent, QShowEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..errors import OperationCancelled
from ..paths import AppPaths
from .i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, tr, tr_phase
from .jobs import JobManager
from .overview import OverviewPage

if TYPE_CHECKING:
    from ..api import FetchResult
    from ..providers import ModelInfo, ProviderEndpoint
    from ..services import ModelRef
    from ..sync import CancelFn, PreparedUpdate, ProgressFn
    from .draft import SettingsDraft


@dataclass
class Session:
    """Mutable state owned by exactly one main window.

    No module-level mutable state is shared between windows. Future stages add
    their operations as methods on :class:`MainWindow` that update this object.
    """

    paths: AppPaths
    settings_path: Path | None = None
    settings_explicit: bool = False
    draft: SettingsDraft | None = None
    selected_target: Path | None = None
    selected_source: str | None = None
    selected_model: ModelRef | None = None
    catalog: FetchResult[list[ModelInfo]] | None = None
    endpoints: FetchResult[list[ProviderEndpoint]] | None = None
    generation: int = 0
    active_job: Any = None
    last_prepared_update: PreparedUpdate | None = None
    language: str = DEFAULT_LANGUAGE
    auto_discover: bool = True

    def __post_init__(self) -> None:
        if self.settings_path is None:
            self.settings_path = self.paths.settings_file
        if self.language not in SUPPORTED_LANGUAGES:
            self.language = DEFAULT_LANGUAGE


class MainWindow(QMainWindow):
    """Application shell with six navigation pages and a common status row."""

    PAGE_KEYS = ("overview", "models", "sync", "settings", "backups", "journal")
    job_started = Signal(str, int)
    job_progress = Signal(object)
    job_completed = Signal(object)
    job_failed = Signal(object)
    job_finished = Signal(int)

    def __init__(self, session: Session, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.session = session
        self._page_labels: dict[str, QLabel] = {}
        self._status_key = "status.ready"
        self._status_params: dict[str, object] = {}
        self._current_job_kind: str | None = None
        self._result_shown = False
        self._closing = False

        central = QWidget(self)
        root_layout = QVBoxLayout(central)

        header = QHBoxLayout()
        self.target_label = QLabel(central)
        self.target_label.setObjectName("targetLabel")
        header.addWidget(self.target_label, 1)
        self.status_label = QLabel(central)
        self.status_label.setObjectName("statusLabel")
        header.addWidget(self.status_label)
        self.progress_bar = QProgressBar(central)
        self.progress_bar.setObjectName("progressBar")
        self.progress_bar.setVisible(False)
        header.addWidget(self.progress_bar)
        self.cancel_button = QPushButton(central)
        self.cancel_button.setObjectName("cancelButton")
        self.cancel_button.setVisible(False)
        header.addWidget(self.cancel_button)
        root_layout.addLayout(header)

        body = QHBoxLayout()
        self.navigation = QListWidget(central)
        self.navigation.setObjectName("navigation")
        self.stack = QStackedWidget(central)
        self.stack.setObjectName("pages")
        self.overview: OverviewPage | None = None
        for key in self.PAGE_KEYS:
            self.navigation.addItem("")
            if key == "overview":
                overview_page = OverviewPage(self.session, self)
                self.overview = overview_page
                self.stack.addWidget(overview_page)
                continue
            page = QWidget(self.stack)
            page.setObjectName(f"page_{key}")
            page_layout = QVBoxLayout(page)
            label = QLabel(page)
            label.setObjectName(f"page_{key}_placeholder")
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            page_layout.addWidget(label)
            self._page_labels[key] = label
            self.stack.addWidget(page)
        self.navigation.currentRowChanged.connect(self.stack.setCurrentIndex)
        body.addWidget(self.navigation)
        body.addWidget(self.stack, 1)
        root_layout.addLayout(body, 1)
        self.setCentralWidget(central)

        self.cancel_button.clicked.connect(self._request_cancel)
        self.jobs = JobManager(self, generation_getter=lambda: self.session.generation)
        self.jobs.jobStarted.connect(self._on_job_started)
        self.jobs.jobProgress.connect(self._on_job_progress)
        self.jobs.jobCompleted.connect(self._on_job_completed)
        self.jobs.jobFailed.connect(self._on_job_failed)
        self.jobs.jobFinished.connect(self._on_job_finished)
        self.jobs.idle.connect(self._on_jobs_idle)

        self.navigation.setCurrentRow(0)
        self.retranslate()

    @property
    def language(self) -> str:
        return self.session.language

    def retranslate(self) -> None:
        """Apply the session language to all static shell labels."""
        language = self.session.language
        self.setWindowTitle(tr("window.title", language=language))
        self.navigation.setAccessibleName(tr("navigation.accessible", language=language))
        for row, key in enumerate(self.PAGE_KEYS):
            section = tr(f"nav.{key}", language=language)
            item = self.navigation.item(row)
            if item is not None:
                item.setText(section)
            placeholder = self._page_labels.get(key)
            if placeholder is not None:
                placeholder.setText(tr("page.placeholder", language=language, section=section))
        self.update_target_label()
        self._apply_status()
        self.progress_bar.setAccessibleName(tr("progress.accessible", language=language))
        self.cancel_button.setText(tr("action.cancel", language=language))
        if self.overview is not None:
            self.overview.retranslate()

    def update_target_label(self) -> None:
        """Refresh the common target row from the single session selection."""
        language = self.session.language
        target = self.session.selected_target
        if target is None:
            self.target_label.setText(tr("target.none", language=language))
        else:
            self.target_label.setText(tr("target.selected", language=language, target=str(target)))

    def _set_status(self, key: str, **params: object) -> None:
        self._status_key = key
        self._status_params = dict(params)
        self._apply_status()

    def _apply_status(self) -> None:
        self.status_label.setText(
            tr(self._status_key, language=self.session.language, **self._status_params)
        )

    def start_job(
        self,
        kind: str,
        generation: int,
        work: Callable[[ProgressFn, CancelFn], object],
    ) -> None:
        """Start one background operation through the single-job manager."""
        self.jobs.start_job(kind, generation, work)

    def request_cancel(self) -> bool:
        """Ask the active job to cancel when its current phase allows it."""
        accepted = self.jobs.request_cancel()
        if accepted:
            self._set_status("status.cancelling")
            self.cancel_button.setEnabled(False)
        return accepted

    @Slot()
    def _request_cancel(self) -> None:
        self.request_cancel()

    @Slot(str, int)
    def _on_job_started(self, kind: str, generation: int) -> None:
        self._current_job_kind = kind
        self._result_shown = False
        self.session.active_job = self.jobs.active_job
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.cancel_button.setVisible(True)
        self.cancel_button.setEnabled(self.jobs.can_cancel)
        self._set_status("status.running", kind=kind)
        self.job_started.emit(kind, generation)

    @Slot(int, object)
    def _on_job_progress(self, generation: int, item: object) -> None:
        if generation != self.session.generation:
            return
        phase = getattr(item, "phase", None)
        completed = getattr(item, "completed", 0)
        total = getattr(item, "total", None)
        if isinstance(total, int) and total > 0 and isinstance(completed, int):
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(max(0, min(completed, total)))
        else:
            self.progress_bar.setRange(0, 0)
        if phase == "commit":
            self.cancel_button.setEnabled(False)
        else:
            self.cancel_button.setEnabled(self.jobs.can_cancel)
        kind = self._current_job_kind or ""
        if isinstance(phase, str) and phase:
            phase_text = tr_phase(phase, language=self.session.language)
            self._set_status("status.running_phase", kind=kind, phase=phase_text)
        else:
            self._set_status("status.running", kind=kind)
        self.job_progress.emit(item)

    @Slot(int, object)
    def _on_job_completed(self, generation: int, result: object) -> None:
        if generation != self.session.generation:
            return
        self._result_shown = True
        self.cancel_button.setEnabled(False)
        self._set_status("status.completed")
        self.job_completed.emit(result)

    @Slot(int, object)
    def _on_job_failed(self, generation: int, error: object) -> None:
        if generation != self.session.generation:
            return
        self._result_shown = True
        self.cancel_button.setEnabled(False)
        if isinstance(error, OperationCancelled):
            self._set_status("status.cancelled")
        else:
            self._set_status("status.failed")
        self.job_failed.emit(error)

    @Slot(int)
    def _on_job_finished(self, generation: int) -> None:
        self.progress_bar.setVisible(False)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setValue(0)
        self.cancel_button.setVisible(False)
        self.cancel_button.setEnabled(False)
        self.session.active_job = None
        if not self._result_shown:
            self._set_status("status.ready")
        self._current_job_kind = None
        self.job_finished.emit(generation)

    @Slot()
    def _on_jobs_idle(self) -> None:
        if self.jobs.active_job is None:
            self.session.active_job = None
        if self._closing:
            self._closing = False
            self.close()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self.overview is not None:
            self.overview.ensure_initial_inspection()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.jobs.has_active_job:
            self._closing = True
            self.request_cancel()
            self.jobs.shutdown()
            event.ignore()
            return
        if self.jobs.has_pending_job:
            self.jobs.shutdown()
        self._closing = False
        super().closeEvent(event)
