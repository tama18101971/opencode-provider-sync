"""Test-only profile isolation installed before application imports.

This module deliberately imports only the standard library at module import time.
``conftest.py`` calls :func:`bootstrap_session_profile` before importing the
application, and generated child bootstrap code calls
:func:`apply_child_isolation` from ``sitecustomize`` before child code runs.
"""

from __future__ import annotations

import contextlib
import os
import socket
import tempfile
import urllib.request
from collections.abc import Iterator, Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_FILENAMES = ("opencode.json", "opencode.jsonc")
PROFILE_ROOT_ENV = "OCPS_TEST_PROFILE_ROOT"
_BOOTSTRAP_SITECUSTOMIZE = "import isolated_profile\nisolated_profile.apply_child_isolation()\n"
_MISSING = object()


def _tests_dir() -> Path:
    return Path(__file__).resolve().parent


@dataclass(frozen=True)
class SessionProfile:
    root: Path
    home: Path
    xdg: Path
    app_home: Path
    project: Path
    data: Path
    cache: Path
    state: Path
    appdata: Path
    localappdata: Path
    programdata: Path
    system_dir: Path
    bootstrap_dir: Path

    @classmethod
    def from_root(cls, root: Path) -> SessionProfile:
        root = Path(root).absolute()
        return cls(
            root=root,
            home=root / "home",
            xdg=root / "xdg",
            app_home=root / "apphome",
            project=root / "project",
            data=root / "data",
            cache=root / "cache",
            state=root / "state",
            appdata=root / "appdata",
            localappdata=root / "localappdata",
            programdata=root / "programdata",
            system_dir=root / "system" / "opencode",
            bootstrap_dir=root / "bootstrap",
        )

    def ensure_directories(self) -> None:
        for directory in (
            self.root,
            self.home,
            self.xdg,
            self.app_home,
            self.project,
            self.data,
            self.cache,
            self.state,
            self.appdata,
            self.localappdata,
            self.programdata,
            self.system_dir,
            self.bootstrap_dir,
            self.root / "cases",
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def environment(self) -> dict[str, str]:
        return {
            "USERPROFILE": str(self.home),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "XDG_DATA_HOME": str(self.data),
            "XDG_CACHE_HOME": str(self.cache),
            "XDG_STATE_HOME": str(self.state),
            "APPDATA": str(self.appdata),
            "LOCALAPPDATA": str(self.localappdata),
            "ProgramData": str(self.programdata),
            "PROGRAMDATA": str(self.programdata),
            "OPENCODE_PROVIDER_SYNC_HOME": str(self.app_home),
        }

    def new_case_dir(self, prefix: str) -> Path:
        cases = self.root / "cases"
        cases.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=f"{prefix}-", dir=cases))

    def child_environment(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        return child_environment(self.root, base=base)


class _PatchSet:
    def __init__(self) -> None:
        self._items: list[tuple[Any, str, Any]] = []

    def set(self, target: Any, name: str, value: Any) -> None:
        old = getattr(target, name, _MISSING)
        self._items.append((target, name, old))
        setattr(target, name, value)

    def restore(self) -> None:
        for target, name, old in reversed(self._items):
            if old is _MISSING:
                with contextlib.suppress(AttributeError):
                    delattr(target, name)
            else:
                setattr(target, name, old)
        self._items.clear()


class _Guards:
    def __init__(self) -> None:
        self.patches = _PatchSet()
        self.network_enabled = True
        self.scheduler_enabled = True

    def restore(self) -> None:
        self.patches.restore()


_SESSION: SessionProfile | None = None
_GUARDS: _Guards | None = None
_SAVED_ENV: dict[str, str | None] | None = None
_ORIGINAL_CWD: str | None = None


def _remove_inherited_opencode_env(env: MutableMapping[str, str]) -> None:
    for key in list(env):
        if key.upper().startswith("OPENCODE_"):
            env.pop(key, None)


def _pythonpath(existing: str | None, bootstrap_dir: Path) -> str:
    parts: list[str] = [str(bootstrap_dir), str(_tests_dir())]
    if existing:
        parts.extend(part for part in existing.split(os.pathsep) if part)
    unique: list[str] = []
    seen: set[str] = set()
    for part in parts:
        key = os.path.normcase(os.path.abspath(part))
        if key not in seen:
            seen.add(key)
            unique.append(part)
    return os.pathsep.join(unique)


def _apply_profile_environment(profile: SessionProfile, *, bootstrap_dir: Path) -> None:
    _remove_inherited_opencode_env(os.environ)
    os.environ.update(profile.environment())
    os.environ[PROFILE_ROOT_ENV] = str(profile.root)
    os.environ["PYTHONPATH"] = _pythonpath(os.environ.get("PYTHONPATH"), bootstrap_dir)


def _write_bootstrap_sitecustomize(profile: SessionProfile) -> None:
    profile.bootstrap_dir.mkdir(parents=True, exist_ok=True)
    (profile.bootstrap_dir / "sitecustomize.py").write_text(
        _BOOTSTRAP_SITECUSTOMIZE, encoding="utf-8"
    )


def _is_within(path: Path, root: Path) -> bool:
    try:
        candidate = os.path.normcase(os.path.abspath(os.fspath(path)))
        base = os.path.normcase(os.path.abspath(os.fspath(root)))
        return os.path.commonpath([candidate, base]) == base
    except (ValueError, OSError):
        return False


def _install_network_guard(guards: _Guards) -> None:
    original_open = urllib.request.OpenerDirector.open
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_create = socket.create_connection

    def blocked_for(original: Any) -> Any:
        def blocked(*args: Any, **kwargs: Any) -> Any:
            if not guards.network_enabled:
                return original(*args, **kwargs)
            raise AssertionError("Unexpected unmocked network access in tests")

        return blocked

    guards.patches.set(urllib.request.OpenerDirector, "open", blocked_for(original_open))
    guards.patches.set(socket.socket, "connect", blocked_for(original_connect))
    guards.patches.set(socket.socket, "connect_ex", blocked_for(original_connect_ex))
    guards.patches.set(socket, "create_connection", blocked_for(original_create))


def _install_scheduler_guard(guards: _Guards) -> None:
    from opencode_provider_sync import scheduler as scheduler_module

    original_init = scheduler_module.Scheduler.__init__

    def blocked_scheduler(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Unexpected real OS scheduler invocation in tests")

    def guarded_init(self: Any, *args: Any, **kwargs: Any) -> None:
        if guards.scheduler_enabled:
            run_fn = kwargs.get("run_fn")
            if run_fn is None or run_fn is scheduler_module.subprocess.run:
                kwargs["run_fn"] = blocked_scheduler
        original_init(self, *args, **kwargs)

    guards.patches.set(scheduler_module.Scheduler, "__init__", guarded_init)


def _install_discovery_guard(profile: SessionProfile, guards: _Guards) -> None:
    from opencode_provider_sync import discovery as discovery_module

    original_discover = discovery_module.discover_configs
    original_choose = discovery_module.choose_write_target
    original_system_dir = discovery_module._system_config_dir
    root = profile.root

    def substituted_system_dir(env: Mapping[str, str], platform: str) -> Path:
        if platform.startswith("win"):
            return original_system_dir(env, platform)
        return profile.system_dir

    @contextlib.contextmanager
    def sandbox() -> Iterator[None]:
        base_is_file = Path.is_file
        base_exists = Path.exists

        def guarded_is_file(self: Path) -> bool:
            if self.name in CONFIG_FILENAMES and not _is_within(self, root):
                return False
            return bool(base_is_file(self))

        def guarded_exists(self: Path) -> bool:
            if self.name in CONFIG_FILENAMES and not _is_within(self, root):
                return False
            return bool(base_exists(self))

        patches = _PatchSet()
        patches.set(Path, "is_file", guarded_is_file)
        patches.set(Path, "exists", guarded_exists)
        patches.set(discovery_module, "_system_config_dir", substituted_system_dir)
        try:
            yield
        finally:
            patches.restore()

    def bounded_discover(*args: Any, **kwargs: Any) -> Any:
        with sandbox():
            result = original_discover(*args, **kwargs)
        allowed_candidates = [c for c in result.candidates if _is_within(c.path, root)]
        if len(allowed_candidates) != len(result.candidates):
            result.candidates = allowed_candidates
            result.writable = [c for c in result.writable if _is_within(c.path, root)]
        return result

    def bounded_choose(*args: Any, **kwargs: Any) -> Any:
        with sandbox():
            return original_choose(*args, **kwargs)

    guards.patches.set(discovery_module, "discover_configs", bounded_discover)
    guards.patches.set(discovery_module, "choose_write_target", bounded_choose)


def _install_application_guards(profile: SessionProfile, guards: _Guards) -> None:
    _install_scheduler_guard(guards)
    _install_discovery_guard(profile, guards)


def bootstrap_session_profile() -> SessionProfile:
    """Create the session profile and install guards before application imports."""
    global _SESSION, _GUARDS, _SAVED_ENV, _ORIGINAL_CWD
    if _SESSION is not None:
        return _SESSION
    base = Path(tempfile.mkdtemp(prefix="ocps-test-session-"))
    profile = SessionProfile.from_root(base / "active-root")
    profile.ensure_directories()
    _write_bootstrap_sitecustomize(profile)
    if _SAVED_ENV is None:
        saved: dict[str, str | None] = {}
        for key in list(os.environ):
            if key.upper().startswith("OPENCODE_"):
                saved[key] = os.environ[key]
        for key in (*profile.environment().keys(), PROFILE_ROOT_ENV, "PYTHONPATH"):
            saved.setdefault(key, os.environ.get(key))
        _SAVED_ENV = saved
        _ORIGINAL_CWD = os.getcwd()
    _apply_profile_environment(profile, bootstrap_dir=profile.bootstrap_dir)
    os.chdir(profile.project)
    guards = _Guards()
    _install_network_guard(guards)
    _install_application_guards(profile, guards)
    _SESSION = profile
    _GUARDS = guards
    return profile


def apply_child_isolation() -> None:
    """Apply the same isolated profile and guards in a child Python process."""
    global _SESSION, _GUARDS
    root_text = os.environ.get(PROFILE_ROOT_ENV)
    if not root_text:
        return
    root = Path(root_text).absolute()
    if _SESSION is not None and _SESSION.root == root:
        return
    profile = SessionProfile.from_root(root)
    _apply_profile_environment(profile, bootstrap_dir=profile.bootstrap_dir)
    os.chdir(profile.project)
    guards = _Guards()
    _install_network_guard(guards)
    _install_application_guards(profile, guards)
    _SESSION = profile
    _GUARDS = guards


def child_environment(
    profile_root: Path, *, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Return an environment for a child Python process using ``profile_root``."""
    profile = SessionProfile.from_root(Path(profile_root))
    env = dict(os.environ if base is None else base)
    _remove_inherited_opencode_env(env)
    env.update(profile.environment())
    env[PROFILE_ROOT_ENV] = str(profile.root)
    bootstrap_dir = _SESSION.bootstrap_dir if _SESSION is not None else profile.bootstrap_dir
    if not (bootstrap_dir / "sitecustomize.py").is_file():
        _write_bootstrap_sitecustomize(_SESSION if _SESSION is not None else profile)
    env["PYTHONPATH"] = _pythonpath(env.get("PYTHONPATH"), bootstrap_dir)
    return env


@contextlib.contextmanager
def suspend_external_guards() -> Iterator[None]:
    """Allow opt-in integration tests to temporarily bypass session guards."""
    guards = _GUARDS
    if guards is None:
        yield
        return
    network_enabled = guards.network_enabled
    scheduler_enabled = guards.scheduler_enabled
    guards.network_enabled = False
    guards.scheduler_enabled = False
    try:
        yield
    finally:
        guards.network_enabled = network_enabled
        guards.scheduler_enabled = scheduler_enabled


def shutdown_session_profile() -> None:
    global _SESSION, _GUARDS, _SAVED_ENV, _ORIGINAL_CWD
    if _GUARDS is not None:
        _GUARDS.restore()
    _GUARDS = None
    _SESSION = None
    if _SAVED_ENV is not None:
        for key, value in _SAVED_ENV.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        _SAVED_ENV = None
    if _ORIGINAL_CWD is not None:
        with contextlib.suppress(OSError):
            os.chdir(_ORIGINAL_CWD)
        _ORIGINAL_CWD = None
