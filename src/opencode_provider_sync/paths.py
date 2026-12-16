"""Application paths and per-target identifiers.

Windows (primary target):
    ``%LOCALAPPDATA%\\opencode-provider-sync``
      config.toml, state/, backups/, cache/, logs/

POSIX:
    config  ``$XDG_CONFIG_HOME/opencode-provider-sync/config.toml`` (or ~/.config/...)
    state   ``$XDG_STATE_HOME/opencode-provider-sync`` (or ~/.local/state/...)
    cache   ``$XDG_CACHE_HOME/opencode-provider-sync`` (or ~/.cache/...)

``OPENCODE_PROVIDER_SYNC_HOME`` overrides everything (used by tests and portable setups):
      <root>/config.toml, <root>/state, <root>/backups, <root>/cache, <root>/logs
"""

from __future__ import annotations

import hashlib
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "opencode-provider-sync"


def _expand(value: str) -> Path:
    try:
        return Path(value).expanduser()
    except RuntimeError:  # pragma: no cover - expanduser failure for unknown user
        return Path(value)


def normalize_target_path(path: str | os.PathLike[str]) -> str:
    """Normalize a config path for comparison and hashing (case-insensitive on Windows)."""
    expanded = os.path.expanduser(os.fspath(path))
    return os.path.normcase(os.path.abspath(expanded))


def target_id(path: str | os.PathLike[str]) -> str:
    """Stable short identifier for a configuration target path."""
    normalized = normalize_target_path(path)
    return hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()[:16]


@dataclass(frozen=True)
class AppPaths:
    settings_file: Path
    state_dir: Path
    cache_dir: Path
    backup_dir: Path
    log_dir: Path

    @property
    def last_target_file(self) -> Path:
        return self.state_dir / "last_target.json"

    def state_file_for_target(self, target: str | os.PathLike[str]) -> Path:
        return self.state_dir / f"state-{target_id(target)}.json"

    def backups_dir_for_target(self, target: str | os.PathLike[str]) -> Path:
        return self.backup_dir / target_id(target)

    def lock_file_for_target(self, target: str | os.PathLike[str]) -> Path:
        return self.state_dir / "locks" / f"{target_id(target)}.lock"

    @classmethod
    def resolve(
        cls,
        env: Mapping[str, str] | None = None,
        platform: str | None = None,
    ) -> AppPaths:
        env = os.environ if env is None else env
        platform = sys.platform if platform is None else platform

        override = env.get("OPENCODE_PROVIDER_SYNC_HOME", "").strip()
        if override:
            root = _expand(override)
            return cls(
                settings_file=root / "config.toml",
                state_dir=root / "state",
                cache_dir=root / "cache",
                backup_dir=root / "backups",
                log_dir=root / "logs",
            )

        if platform.startswith("win"):
            home_raw = env.get("USERPROFILE") or env.get("HOME")
            home = _expand(home_raw) if home_raw else Path.home()
            local_raw = env.get("LOCALAPPDATA")
            local = _expand(local_raw) if local_raw else home / "AppData" / "Local"
            root = local / APP_NAME
            return cls(
                settings_file=root / "config.toml",
                state_dir=root / "state",
                cache_dir=root / "cache",
                backup_dir=root / "backups",
                log_dir=root / "logs",
            )

        home_raw = env.get("HOME") or env.get("USERPROFILE")
        home = _expand(home_raw) if home_raw else Path.home()
        xdg_config = env.get("XDG_CONFIG_HOME")
        config_base = _expand(xdg_config) if xdg_config else home / ".config"
        xdg_state = env.get("XDG_STATE_HOME")
        state_base = _expand(xdg_state) if xdg_state else home / ".local" / "state"
        xdg_cache = env.get("XDG_CACHE_HOME")
        cache_base = _expand(xdg_cache) if xdg_cache else home / ".cache"

        return cls(
            settings_file=config_base / APP_NAME / "config.toml",
            state_dir=state_base / APP_NAME,
            cache_dir=cache_base / APP_NAME,
            backup_dir=state_base / APP_NAME / "backups",
            log_dir=state_base / APP_NAME / "logs",
        )
