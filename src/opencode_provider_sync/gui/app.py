"""Qt application bootstrap and local preferences entry for the GUI."""

from __future__ import annotations

import sys
from collections.abc import Sequence

import tomlkit  # noqa: F401  # required gui extra; validated when the GUI starts
from PySide6.QtWidgets import QApplication

from ..paths import AppPaths
from .window import MainWindow, Session


def create_session(
    paths: AppPaths | None = None,
    *,
    language: str = "ru",
    auto_discover: bool = True,
) -> Session:
    """Create the single session for one GUI window without touching files."""
    resolved = AppPaths.resolve() if paths is None else paths
    return Session(
        paths=resolved,
        settings_path=resolved.settings_file,
        language=language,
        auto_discover=auto_discover,
    )


def create_application(argv: Sequence[str] | None = None) -> QApplication:
    """Return the existing QApplication or create a new one."""
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    app = QApplication(list(argv) if argv is not None else sys.argv)
    app.setApplicationName("opencode-provider-sync")
    return app


def main(argv: Sequence[str] | None = None) -> int:
    """Start the Qt event loop and return its exit code."""
    app = create_application(argv)
    window = MainWindow(create_session())
    window.show()
    try:
        return int(app.exec())
    finally:
        window.close()
