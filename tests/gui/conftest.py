from __future__ import annotations

import importlib.util
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# The GUI tests always run offscreen. Configure this before any Qt import.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTEST_QT_API", "pyside6")
_runtime_root = (
    Path(os.environ.get("OCPS_TEST_PROFILE_ROOT") or tempfile.gettempdir()) / "xdg-runtime"
)
_runtime_root.mkdir(parents=True, exist_ok=True)
try:
    _runtime_root.chmod(0o700)
except OSError:
    pass
os.environ.setdefault("XDG_RUNTIME_DIR", str(_runtime_root))

import pytest  # noqa: E402

# The CLI test environment has no GUI dependencies. Even if a caller forgets
# to exclude tests/gui (or the relative --ignore path resolves after the test
# profile changes cwd), never collect Qt tests without PySide6/pytest-qt.
if importlib.util.find_spec("PySide6") is None or importlib.util.find_spec("pytestqt") is None:
    collect_ignore = [
        "test_gui_shell.py",
        "test_gui_jobs.py",
        "test_gui_overview.py",
    ]


@pytest.fixture(autouse=True)
def fake_scheduler_status(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Never invoke a real scheduler command from GUI tests."""
    from opencode_provider_sync.scheduler import Scheduler, ScheduleResult

    def status(self: Any, *, task_name: str) -> ScheduleResult:
        return ScheduleResult(
            True,
            "test",
            "status",
            f"Scheduled task {task_name!r}: not installed",
            installed=False,
        )

    monkeypatch.setattr(Scheduler, "status", status)
    yield


@pytest.fixture
def gui_session(isolated_env: Any) -> Any:
    # Import Qt lazily so the CLI test environment can load this conftest
    # without PySide6 installed. S12 job tests opt out of the S13 first-show
    # overview check; S13 tests exercise it explicitly.
    from opencode_provider_sync.gui.window import Session

    return Session(
        paths=isolated_env.paths,
        settings_path=isolated_env.paths.settings_file,
        language="ru",
        auto_discover=False,
    )


@pytest.fixture
def window(qtbot: Any, gui_session: Any) -> Iterator[Any]:
    from opencode_provider_sync.gui.window import MainWindow

    win = MainWindow(gui_session)
    qtbot.addWidget(win)
    win.show()
    yield win
    win.close()
