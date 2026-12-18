from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

from opencode_provider_sync import gui_entry
from opencode_provider_sync.gui import i18n

if TYPE_CHECKING:
    from conftest import IsolatedEnv

ROOT = Path(__file__).resolve().parent.parent
INSTALL_HINT = 'pip install "opencode-provider-sync[gui]"'
CHECKOUT_HINT = 'python -m pip install ".[gui]"'


def _snapshot(root: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        key = path.relative_to(root).as_posix()
        if path.is_dir():
            result[key + "/"] = None
        else:
            result[key] = path.read_bytes()
    return result


def _missing_module(name: str) -> Any:
    def fail() -> Any:
        raise ModuleNotFoundError(f"No module named '{name}'", name=name)

    return fail


def test_gui_entry_import_does_not_load_qt_or_gui_package(isolated_env: IsolatedEnv) -> None:
    script = (
        "import json, sys\n"
        "import opencode_provider_sync.gui_entry\n"
        "blocked_roots = {'PySide6', 'PyQt6', 'PyQt5', 'PySide2', 'shiboken6', "
        "'shiboken2', 'tomlkit'}\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules\n"
        "    if name.split('.')[0] in blocked_roots\n"
        "    or name == 'opencode_provider_sync.gui'\n"
        "    or name.startswith('opencode_provider_sync.gui.')\n"
        ")\n"
        "print(json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=isolated_env.project,
        env=isolated_env.child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == []


def test_cli_workflow_leaves_qt_and_gui_entry_unloaded(isolated_env: IsolatedEnv) -> None:
    before = _snapshot(isolated_env.root)
    script = (
        "import contextlib, io, json, sys\n"
        "from opencode_provider_sync import cli\n"
        "out, err = io.StringIO(), io.StringIO()\n"
        "with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):\n"
        "    rc = cli.main(['discover', '--json'])\n"
        "blocked_roots = {'PySide6', 'PyQt6', 'PyQt5', 'PySide2', 'shiboken6', "
        "'shiboken2', 'tomlkit'}\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules\n"
        "    if name.split('.')[0] in blocked_roots\n"
        "    or name == 'opencode_provider_sync.gui_entry'\n"
        "    or name == 'opencode_provider_sync.gui'\n"
        "    or name.startswith('opencode_provider_sync.gui.')\n"
        ")\n"
        "print(json.dumps({'rc': rc, 'loaded': loaded, 'err': err.getvalue()}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=isolated_env.project,
        env=isolated_env.child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result == {"rc": 0, "loaded": [], "err": ""}
    assert _snapshot(isolated_env.root) == before


def test_cli_module_does_not_import_gui_entry(isolated_env: IsolatedEnv) -> None:
    script = (
        "import sys\n"
        "from opencode_provider_sync import cli\n"
        "assert 'opencode_provider_sync.gui_entry' not in sys.modules\n"
        "assert 'opencode_provider_sync.gui' not in sys.modules\n"
        "assert 'PySide6' not in sys.modules\n"
        "assert 'tomlkit' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=isolated_env.project,
        env=isolated_env.child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("module_name", ["PySide6", "shiboken6", "tomlkit"])
def test_missing_gui_extra_reports_install_instructions(
    module_name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(gui_entry, "_import_gui_main", _missing_module(module_name))
    assert gui_entry.main([]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert module_name in captured.err or "PySide6" in captured.err
    assert INSTALL_HINT in captured.err
    assert CHECKOUT_HINT in captured.err


def test_missing_gui_extra_diagnostic_does_not_write_profile(
    isolated_env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _snapshot(isolated_env.root)
    monkeypatch.setattr(gui_entry, "_import_gui_main", _missing_module("PySide6"))
    assert gui_entry.main([]) == 1
    capsys.readouterr()
    assert _snapshot(isolated_env.root) == before


def test_unrelated_import_errors_are_not_masked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gui_entry, "_import_gui_main", _missing_module("unrelated_dependency"))
    with pytest.raises(ModuleNotFoundError, match="unrelated_dependency"):
        gui_entry.main([])
    assert capsys.readouterr().err == ""

    def broken_qt_import() -> Any:
        raise ImportError("DLL load failed while importing QtCore")

    monkeypatch.setattr(gui_entry, "_import_gui_main", broken_qt_import)
    with pytest.raises(ImportError, match="DLL load failed"):
        gui_entry.main([])
    assert capsys.readouterr().err == ""


def test_windows_without_stderr_uses_native_error_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages: list[str] = []
    monkeypatch.setattr(gui_entry, "_import_gui_main", _missing_module("PySide6"))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(gui_entry, "_show_native_error", messages.append)
    assert gui_entry.main([]) == 1
    assert len(messages) == 1
    assert INSTALL_HINT in messages[0]


def test_missing_gui_extra_end_to_end_with_blocked_qt_import(
    isolated_env: IsolatedEnv,
) -> None:
    before = _snapshot(isolated_env.root)
    script = (
        "import builtins, json, sys\n"
        "real_import = builtins.__import__\n"
        "def blocked(name, globals=None, locals=None, fromlist=(), level=0):\n"
        "    if name == 'PySide6' or name.startswith('PySide6.'):\n"
        "        raise ModuleNotFoundError(\"No module named 'PySide6'\", name='PySide6')\n"
        "    return real_import(name, globals, locals, fromlist, level)\n"
        "builtins.__import__ = blocked\n"
        "from opencode_provider_sync import gui_entry\n"
        "rc = gui_entry.main([])\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules\n"
        "    if name.split('.')[0] in {'PySide6', 'shiboken6'}\n"
        "    or name == 'opencode_provider_sync.gui.app'\n"
        ")\n"
        "print(json.dumps({'rc': rc, 'loaded': loaded}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=isolated_env.project,
        env=isolated_env.child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result == {"rc": 1, "loaded": []}
    assert INSTALL_HINT in proc.stderr
    assert CHECKOUT_HINT in proc.stderr
    assert _snapshot(isolated_env.root) == before


def test_main_delegates_argv_and_returns_int(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    def fake_gui_main(argv: Any) -> int:
        calls.append(argv)
        return 7

    monkeypatch.setattr(gui_entry, "_import_gui_main", lambda: fake_gui_main)
    assert gui_entry.main(["gui-arg"]) == 7
    assert calls == [["gui-arg"]]


def test_pyproject_gui_extras_entry_point_and_mypy_configuration() -> None:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        data = tomllib.load(handle)
    project = data["project"]
    assert project["version"] == "0.2.0"
    dependencies = project["dependencies"]
    assert dependencies == ['tomli>=2.0.1; python_version < "3.11"']
    assert all("PySide6" not in item and "tomlkit" not in item for item in dependencies)

    optional = project["optional-dependencies"]
    assert any("PySide6" in item for item in optional["gui"])
    assert any("tomlkit" in item for item in optional["gui"])
    assert any("pytest-qt" in item for item in optional["gui-test"])
    assert "dev" in optional
    assert project["scripts"] == {"opencode-provider-sync": "opencode_provider_sync.cli:main"}
    assert project["gui-scripts"] == {
        "opencode-provider-sync-gui": "opencode_provider_sync.gui_entry:main"
    }

    mypy = data["tool"]["mypy"]
    assert mypy.get("ignore_missing_imports") is not True
    assert "ignore_missing_imports" not in mypy
    modules: set[str] = set()
    for override in mypy["overrides"]:
        module = override.get("module")
        if isinstance(module, str):
            modules.add(module)
        elif isinstance(module, list):
            modules.update(module)
    assert "tomli" in modules


def test_i18n_catalogues_have_matching_keys_and_placeholders() -> None:
    ru = i18n.CATALOGS["ru"]
    en = i18n.CATALOGS["en"]
    assert set(ru) == set(en)
    assert all(ru[key] and en[key] for key in ru)
    for key in ru:
        assert i18n.placeholder_names(ru[key]) == i18n.placeholder_names(en[key]), key
    assert i18n.tr("target.selected", target="C:/x") == "Цель: C:/x"
    assert i18n.tr("target.selected", language="en", target="C:/x") == "Target: C:/x"
    assert i18n.tr("missing.key") == "missing.key"
    assert i18n.tr("status.ready", language="unknown") == "Готово"
