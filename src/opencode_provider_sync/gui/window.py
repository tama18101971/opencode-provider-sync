"""Main Qt window shell and the single per-window session state (S11)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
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

from ..paths import AppPaths
from .i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, tr

if TYPE_CHECKING:
    from ..api import FetchResult
    from ..providers import ModelInfo, ProviderEndpoint
    from ..services import ModelRef
    from ..sync import PreparedUpdate


@dataclass
class Session:
    """Mutable state owned by exactly one main window.

    No module-level mutable state is shared between windows. Future stages add
    their operations as methods on :class:`MainWindow` that update this object.
    """

    paths: AppPaths
    settings_path: Path | None = None
    draft: Any = None
    selected_target: Path | None = None
    selected_source: str | None = None
    selected_model: ModelRef | None = None
    catalog: FetchResult[list[ModelInfo]] | None = None
    endpoints: FetchResult[list[ProviderEndpoint]] | None = None
    generation: int = 0
    active_job: Any = None
    last_prepared_update: PreparedUpdate | None = None
    language: str = DEFAULT_LANGUAGE

    def __post_init__(self) -> None:
        if self.settings_path is None:
            self.settings_path = self.paths.settings_file
        if self.language not in SUPPORTED_LANGUAGES:
            self.language = DEFAULT_LANGUAGE


class MainWindow(QMainWindow):
    """Application shell with six navigation pages and a common status row."""

    PAGE_KEYS = ("overview", "models", "sync", "settings", "backups", "journal")

    def __init__(self, session: Session, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.session = session
        self._page_labels: dict[str, QLabel] = {}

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
        for key in self.PAGE_KEYS:
            self.navigation.addItem("")
            page = QWidget(self.stack)
            page.setObjectName(f"page_{key}")
            page_layout = QVBoxLayout(page)
            label = QLabel(page)
            label.setObjectName(f"page_{key}_placeholder")
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            page_layout.addWidget(label)
            self.stack.addWidget(page)
            self._page_labels[key] = label
        self.navigation.currentRowChanged.connect(self.stack.setCurrentIndex)
        body.addWidget(self.navigation)
        body.addWidget(self.stack, 1)
        root_layout.addLayout(body, 1)
        self.setCentralWidget(central)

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
            self._page_labels[key].setText(
                tr("page.placeholder", language=language, section=section)
            )
        target = self.session.selected_target
        if target is None:
            self.target_label.setText(tr("target.none", language=language))
        else:
            self.target_label.setText(tr("target.selected", language=language, target=str(target)))
        self.status_label.setText(tr("status.ready", language=language))
        self.progress_bar.setAccessibleName(tr("progress.accessible", language=language))
        self.cancel_button.setText(tr("action.cancel", language=language))
