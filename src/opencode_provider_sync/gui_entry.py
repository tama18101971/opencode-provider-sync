"""Lazy entry point for the optional desktop GUI.

Importing this module must stay cheap and must never import Qt or TOMLKit. The GUI
dependencies are optional and are only loaded when :func:`main` runs.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence

_INSTALL_MESSAGE = (
    "The opencode-provider-sync desktop GUI requires the optional 'gui' dependencies "
    "(PySide6 and TOMLKit).\n"
    'Install them with: pip install "opencode-provider-sync[gui]"\n'
    'or from a checkout: python -m pip install ".[gui]"'
)
_MISSING_GUI_MODULES = frozenset({"PySide6", "shiboken6", "tomlkit"})
_WINDOW_TITLE = "opencode-provider-sync"


def _import_gui_main() -> Callable[[Sequence[str] | None], int]:
    """Import the Qt application lazily and return its ``main`` function."""
    from .gui.app import main as gui_main

    return gui_main


def _is_missing_gui_extra(exc: ModuleNotFoundError) -> bool:
    """Return True only when the missing module is one of the GUI extra packages."""
    return (exc.name or "") in _MISSING_GUI_MODULES


def _show_native_error(message: str) -> None:
    """Show a standard OS error dialog on Windows when stderr is unavailable."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            windll.user32.MessageBoxW(0, message, _WINDOW_TITLE, 0x00000010)
    except Exception:
        # A missing message box is not allowed to turn a clean error into a crash.
        pass


def _report_missing_gui_extra() -> None:
    stream = sys.stderr
    if stream is not None:
        try:
            stream.write(_INSTALL_MESSAGE + "\n")
            stream.flush()
            return
        except Exception:
            pass
    _show_native_error(_INSTALL_MESSAGE)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the GUI entry point, returning a process exit code."""
    try:
        gui_main = _import_gui_main()
    except ModuleNotFoundError as exc:
        if _is_missing_gui_extra(exc):
            _report_missing_gui_extra()
            return 1
        raise
    return int(gui_main(argv))
