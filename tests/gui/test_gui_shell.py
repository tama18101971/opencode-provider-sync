from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QPushButton

from opencode_provider_sync.gui import app as gui_app
from opencode_provider_sync.gui.i18n import CATALOGS, tr
from opencode_provider_sync.gui.window import MainWindow, Session

if TYPE_CHECKING:
    from conftest import IsolatedEnv


def _snapshot(root: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        key = path.relative_to(root).as_posix()
        if path.is_dir():
            result[key + "/"] = None
        else:
            result[key] = path.read_bytes()
    return result


def test_shell_has_six_navigation_pages_in_both_languages(
    isolated_env: IsolatedEnv, qtbot: Any
) -> None:
    expected = {
        "ru": [
            "Обзор",
            "Модели и провайдеры",
            "Синхронизация",
            "Настройки",
            "Резервные копии",
            "Журнал",
        ],
        "en": [
            "Overview",
            "Models and providers",
            "Synchronization",
            "Settings",
            "Backups",
            "Journal",
        ],
    }
    for language, labels in expected.items():
        session = Session(paths=isolated_env.paths, language=language)
        window = MainWindow(session)
        qtbot.addWidget(window)
        try:
            assert window.navigation.count() == 6
            assert window.stack.count() == 6
            assert window.PAGE_KEYS == (
                "overview",
                "models",
                "sync",
                "settings",
                "backups",
                "journal",
            )
            for row, key in enumerate(window.PAGE_KEYS):
                item = window.navigation.item(row)
                assert item is not None
                assert item.text() == labels[row]
                assert item.text() == tr(f"nav.{key}", language=language)
                page = window.stack.widget(row)
                assert page is not None
                assert page.objectName() == f"page_{key}"
                if key == "overview":
                    assert page is window.overview
                    placeholder = page.findChild(
                        type(window.target_label), "page_overview_placeholder"
                    )
                    assert placeholder is None
                    continue
                placeholder = page.findChild(type(window.target_label))
                assert placeholder is not None
                assert labels[row] in placeholder.text()
                assert tr("page.placeholder", language=language, section=labels[row]) in (
                    placeholder.text()
                )
            assert window.windowTitle() == tr("window.title", language=language)
            assert window.target_label.text() == tr("target.none", language=language)
            assert window.status_label.text() == tr("status.ready", language=language)
            assert window.cancel_button.text() == tr("action.cancel", language=language)
            assert window.navigation.accessibleName() == tr(
                "navigation.accessible", language=language
            )
            for row in range(window.navigation.count()):
                window.navigation.setCurrentRow(row)
                assert window.stack.currentIndex() == row
        finally:
            window.close()


def test_common_status_row_and_unavailable_actions_are_hidden(window: MainWindow) -> None:
    assert window.target_label.objectName() == "targetLabel"
    assert window.status_label.objectName() == "statusLabel"
    assert window.progress_bar.objectName() == "progressBar"
    assert window.cancel_button.objectName() == "cancelButton"
    assert window.progress_bar.isHidden()
    assert window.cancel_button.isHidden()
    assert not window.progress_bar.isVisible()
    assert not window.cancel_button.isVisible()
    assert window.progress_bar.accessibleName() == CATALOGS["ru"]["progress.accessible"]
    assert window.navigation.accessibleName() == CATALOGS["ru"]["navigation.accessible"]
    assert window.target_label.text() == "Цель: не выбрана"
    assert window.status_label.text() == "Готово"
    assert window.navigation.currentRow() == 0
    assert window.stack.currentIndex() == 0
    overview = window.overview
    assert overview is not None
    working_buttons = {
        overview.choose_target_button,
        overview.choose_settings_button,
        overview.refresh_button,
    }
    visible_buttons = {button for button in window.findChildren(QPushButton) if button.isVisible()}
    assert visible_buttons == working_buttons


def test_session_shows_selected_target_and_defaults_settings_path(
    isolated_env: IsolatedEnv, qtbot: Any
) -> None:
    target = isolated_env.project / "opencode.jsonc"
    session = Session(paths=isolated_env.paths, selected_target=target)
    assert session.settings_path == isolated_env.paths.settings_file
    window = MainWindow(session)
    qtbot.addWidget(window)
    try:
        assert window.target_label.text() == tr("target.selected", target=str(target))
        assert str(target) in window.target_label.text()
    finally:
        window.close()


def test_windows_have_independent_sessions(isolated_env: IsolatedEnv, qtbot: Any) -> None:
    first = MainWindow(Session(paths=isolated_env.paths, language="ru"))
    second = MainWindow(Session(paths=isolated_env.paths, language="en"))
    qtbot.addWidget(first)
    qtbot.addWidget(second)
    try:
        first.navigation.setCurrentRow(3)
        assert first.stack.currentIndex() == 3
        assert second.stack.currentIndex() == 0
        assert second.navigation.currentRow() == 0
        assert first.session is not second.session
        assert first.navigation.item(3).text() == "Настройки"
        assert second.navigation.item(3).text() == "Settings"
    finally:
        first.close()
        second.close()


def test_window_show_and_close_offscreen_writes_nothing(
    isolated_env: IsolatedEnv,
    qtbot: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _snapshot(isolated_env.root)
    session = Session(paths=isolated_env.paths, language="ru")
    window = MainWindow(session)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: not window.jobs.is_busy, timeout=5000)
    assert window.isVisible()
    assert window.stack.count() == 6
    window.close()
    assert not window.isVisible()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert _snapshot(isolated_env.root) == before


def test_app_main_creates_and_closes_window_offscreen_without_writes(
    isolated_env: IsolatedEnv,
    qtbot: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _snapshot(isolated_env.root)
    observed: list[MainWindow] = []

    def close_windows() -> None:
        windows = [
            widget for widget in QApplication.topLevelWidgets() if isinstance(widget, MainWindow)
        ]
        if any(widget.jobs.is_busy for widget in windows):
            QTimer.singleShot(10, close_windows)
            return
        for widget in windows:
            if widget not in observed:
                observed.append(widget)
        for widget in observed:
            widget.close()
        QApplication.quit()

    QTimer.singleShot(0, close_windows)
    assert gui_app.main(["opencode-provider-sync-gui"]) == 0
    assert observed
    assert all(not widget.isVisible() for widget in observed)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert _snapshot(isolated_env.root) == before


def test_gui_entry_script_does_not_create_profile_files(
    isolated_env: IsolatedEnv,
) -> None:
    """Start the real GUI entry in a child, close it offscreen, verify no writes/stderr."""
    before = _snapshot(isolated_env.root)
    env = isolated_env.child_env()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTEST_QT_API"] = "pyside6"
    script = (
        "import os, sys\n"
        "from PySide6.QtCore import QTimer\n"
        "from PySide6.QtWidgets import QApplication\n"
        "from opencode_provider_sync.scheduler import ScheduleResult, Scheduler\n"
        "from opencode_provider_sync import gui_entry\n"
        "Scheduler.status = lambda self, *, task_name: ScheduleResult(\n"
        "    True, 'test', 'status', 'mocked', installed=False\n"
        ")\n"
        "def stop():\n"
        "    windows = list(QApplication.topLevelWidgets())\n"
        "    if any(getattr(w, 'jobs', None) is not None and w.jobs.is_busy for w in windows):\n"
        "        QTimer.singleShot(10, stop)\n"
        "        return\n"
        "    for widget in windows:\n"
        "        widget.close()\n"
        "    QApplication.quit()\n"
        "QTimer.singleShot(0, stop)\n"
        "rc = gui_entry.main(['opencode-provider-sync-gui'])\n"
        "print('RC', rc)\n"
        "sys.exit(rc)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=isolated_env.project,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "RC 0"
    assert proc.stderr == ""
    assert _snapshot(isolated_env.root) == before


def test_app_paths_resolution_does_not_create_directories(
    isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _snapshot(isolated_env.root)
    session = gui_app.create_session(paths=None, language="en")
    assert session.paths == isolated_env.paths
    assert session.settings_path == isolated_env.paths.settings_file
    assert session.language == "en"
    assert not os.path.exists(isolated_env.paths.state_dir)
    assert _snapshot(isolated_env.root) == before
    monkeypatch.setenv("OPENCODE_PROVIDER_SYNC_HOME", str(isolated_env.app_home))
    assert gui_app.create_session().paths.settings_file == isolated_env.paths.settings_file
