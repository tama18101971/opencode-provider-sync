"""Discover OpenCode configuration files and choose a write target.

Mirrors the documented OpenCode loading locations without silently choosing
between multiple candidates.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .errors import DiscoveryError
from .paths import AppPaths, normalize_target_path
from .state import LastTargetStore

CONFIG_FILENAMES = ("opencode.json", "opencode.jsonc")


@dataclass(frozen=True)
class ConfigCandidate:
    path: Path
    kind: str  # global | project | env-file | system | explicit
    scope: str
    source: str
    writable: bool
    exists: bool
    precedence: int = 0
    note: str | None = None
    read_only_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "kind": self.kind,
            "scope": self.scope,
            "source": self.source,
            "writable": self.writable,
            "exists": self.exists,
            "precedence": self.precedence,
            "note": self.note,
            "read_only_reason": self.read_only_reason,
        }


@dataclass
class DiscoveryResult:
    cwd: Path
    global_dir: Path
    platform: str
    candidates: list[ConfigCandidate] = field(default_factory=list)
    writable: list[ConfigCandidate] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    saved_target: str | None = None
    default_new_path: Path | None = None
    system_paths: tuple[Path, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "cwd": str(self.cwd),
            "global_dir": str(self.global_dir),
            "platform": self.platform,
            "candidates": [c.to_dict() for c in self.candidates],
            "writable": [c.to_dict() for c in self.writable],
            "notes": self.notes,
            "saved_target": self.saved_target,
            "default_new_path": str(self.default_new_path) if self.default_new_path else None,
        }


def _env_flag(value: str | None) -> bool:
    return value is not None and value.strip().lower() in ("1", "true", "yes", "on")


def _home(env: Mapping[str, str], platform: str) -> Path:
    if platform.startswith("win"):
        raw = env.get("USERPROFILE") or env.get("HOME")
    else:
        raw = env.get("HOME") or env.get("USERPROFILE")
    path = Path(raw).expanduser() if raw else Path.home()
    return path


def _system_config_dir(env: Mapping[str, str], platform: str) -> Path:
    if platform.startswith("win"):
        program_data = env.get("ProgramData") or env.get("PROGRAMDATA") or r"C:\ProgramData"
        return Path(program_data) / "opencode"
    if platform == "darwin":
        return Path("/Library/Application Support/opencode")
    return Path("/etc/opencode")


def discover_configs(
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    paths: AppPaths | None = None,
) -> DiscoveryResult:
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    cwd_path = Path(cwd if cwd is not None else os.getcwd()).expanduser().absolute()
    home = _home(env, platform)
    xdg_config = env.get("XDG_CONFIG_HOME", "").strip()
    config_base = Path(xdg_config).expanduser() if xdg_config else home / ".config"
    config_dir_env = env.get("OPENCODE_CONFIG_DIR", "").strip()
    global_dir = Path(config_dir_env).expanduser() if config_dir_env else config_base / "opencode"
    if not global_dir.is_absolute():
        global_dir = cwd_path / global_dir

    # Discover project files from cwd up to the filesystem root.
    project_disabled = _env_flag(env.get("OPENCODE_DISABLE_PROJECT_CONFIG")) or _env_flag(
        env.get("OPENCODE_CONFIG_PROJECT_DISABLE")
    )
    dirs: list[Path] = []
    current = cwd_path
    while True:
        dirs.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    load_order_dirs = list(reversed(dirs))  # farthest first

    raw_candidates: list[ConfigCandidate] = []
    precedence_counter = 0

    # Global directory files.
    for name in CONFIG_FILENAMES:
        p = global_dir / name
        if p.is_file():
            raw_candidates.append(
                ConfigCandidate(
                    path=p.absolute(),
                    kind="global",
                    scope="global",
                    source=f"global directory ({global_dir})",
                    writable=True,
                    exists=True,
                    precedence=precedence_counter,
                )
            )
            precedence_counter += 1

    # OPENCODE_CONFIG explicit file (loaded after global config).
    env_config = env.get("OPENCODE_CONFIG", "").strip()
    if env_config:
        env_path = Path(env_config).expanduser()
        if not env_path.is_absolute():
            env_path = cwd_path / env_path
        raw_candidates.append(
            ConfigCandidate(
                path=env_path.absolute(),
                kind="env-file",
                scope="explicit",
                source="OPENCODE_CONFIG environment variable",
                writable=True,
                exists=env_path.is_file(),
                precedence=precedence_counter,
                note=None if env_path.exists() else "file does not exist yet",
            )
        )
        precedence_counter += 1
    else:
        env_config = ""

    # Project files: direct configs farthest->closest, then .opencode configs farthest->closest.
    if not project_disabled:
        for directory in load_order_dirs:
            for name in CONFIG_FILENAMES:
                p = directory / name
                if p.is_file():
                    raw_candidates.append(
                        ConfigCandidate(
                            path=p.absolute(),
                            kind="project",
                            scope="project",
                            source=f"project directory ({directory})",
                            writable=True,
                            exists=True,
                            precedence=precedence_counter,
                        )
                    )
                    precedence_counter += 1
        for directory in load_order_dirs:
            dot_dir = directory / ".opencode"
            for name in CONFIG_FILENAMES:
                p = dot_dir / name
                if p.is_file():
                    raw_candidates.append(
                        ConfigCandidate(
                            path=p.absolute(),
                            kind="project",
                            scope="project",
                            source=f"project .opencode directory ({dot_dir})",
                            writable=True,
                            exists=True,
                            precedence=precedence_counter,
                        )
                    )
                    precedence_counter += 1
    notes: list[str] = []
    if project_disabled:
        notes.append(
            "Project configuration discovery is disabled by an OpenCode environment variable"
        )

    # System configuration (read-only for this tool).
    system_dir = _system_config_dir(env, platform)
    system_paths = tuple((system_dir / name).absolute() for name in CONFIG_FILENAMES)
    for p in system_paths:
        if p.is_file():
            raw_candidates.append(
                ConfigCandidate(
                    path=p.absolute(),
                    kind="system",
                    scope="system",
                    source=f"system directory ({system_dir})",
                    writable=False,
                    exists=True,
                    precedence=precedence_counter,
                    read_only_reason="system configuration is managed by administrators",
                )
            )
            precedence_counter += 1

    if env.get("OPENCODE_CONFIG_CONTENT", "").strip():
        notes.append("OPENCODE_CONFIG_CONTENT is set (inline config is read-only for this tool)")
    if env.get("OPENCODE_CLI_CONFIG_CONTENT", "").strip():
        notes.append(
            "OPENCODE_CLI_CONFIG_CONTENT is set (inline config is read-only for this tool)"
        )

    # Deduplicate by normalized path, keeping the first (more explicit) description.
    deduped: list[ConfigCandidate] = []
    seen: dict[str, int] = {}
    for candidate in raw_candidates:
        key = normalize_target_path(candidate.path)
        if key in seen:
            index = seen[key]
            existing = deduped[index]
            # If a duplicate is explicit (OPENCODE_CONFIG), keep explicit kind/source.
            if candidate.kind == "env-file" and existing.kind != "env-file":
                deduped[index] = ConfigCandidate(
                    path=existing.path,
                    kind="env-file",
                    scope="explicit",
                    source=candidate.source,
                    writable=existing.writable,
                    exists=existing.exists,
                    precedence=min(existing.precedence, candidate.precedence),
                    note=existing.note or candidate.note,
                    read_only_reason=existing.read_only_reason,
                )
            continue
        seen[key] = len(deduped)
        deduped.append(candidate)

    writable = [c for c in deduped if c.writable]
    default_new_path = global_dir / "opencode.jsonc"

    saved_target: str | None = None
    try:
        store = LastTargetStore(paths or AppPaths.resolve(env=env, platform=platform))
        saved_target = store.load()
    except Exception:
        saved_target = None

    return DiscoveryResult(
        cwd=cwd_path,
        global_dir=global_dir.absolute(),
        platform=platform,
        candidates=deduped,
        writable=writable,
        notes=notes,
        saved_target=saved_target,
        default_new_path=default_new_path.absolute(),
        system_paths=system_paths,
    )


def _as_absolute(path_value: str | os.PathLike[str], cwd: Path) -> Path:
    p = Path(path_value).expanduser()
    if not p.is_absolute():
        p = cwd / p
    return p.absolute()


def choose_write_target(
    discovery: DiscoveryResult,
    *,
    cli_config: str | os.PathLike[str] | None = None,
    settings_config: str | os.PathLike[str] | None = None,
    interactive: bool = False,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    allow_prompt: bool = True,
) -> tuple[Path, str]:
    """Choose the file to write. Returns ``(absolute_path, selection_source)``.

    Never silently picks among multiple existing writable candidates.
    """
    if cli_config is not None:
        target = _as_absolute(cli_config, discovery.cwd)
        if target.is_dir():
            raise DiscoveryError(f"--config points to a directory, not a file: {target}")
        return target, "command line --config"

    if settings_config is not None:
        target = _as_absolute(settings_config, discovery.cwd)
        if target.is_dir():
            raise DiscoveryError(f"config_path in tool settings is a directory: {target}")
        return target, "tool settings config_path"

    # OPENCODE_CONFIG is an explicit environment choice.
    env_candidate = next((c for c in discovery.writable if c.kind == "env-file"), None)
    if env_candidate is not None:
        if env_candidate.path.is_dir():
            raise DiscoveryError(f"OPENCODE_CONFIG points to a directory: {env_candidate.path}")
        return env_candidate.path, "OPENCODE_CONFIG environment variable"

    saved = discovery.saved_target
    saved_missing_with_others = False
    if saved:
        saved_path = Path(saved).expanduser()
        if not saved_path.is_absolute():
            saved_path = discovery.cwd / saved_path
        saved_path = saved_path.absolute()
        if saved_path.is_dir():
            raise DiscoveryError(f"Saved target path is a directory: {saved_path}")
        normalized_saved = normalize_target_path(saved_path)
        matching = [
            c for c in discovery.writable if normalize_target_path(c.path) == normalized_saved
        ]
        if matching:
            return matching[0].path, "saved target"
        # A previously selected explicit target that still exists is trusted.
        if saved_path.is_file():
            return saved_path, "saved target"
        # If nothing else exists, remember the previously chosen path for a new file.
        if not discovery.writable:
            return saved_path, "saved target (new file)"
        saved_missing_with_others = True

    writable = discovery.writable
    if len(writable) == 1 and not saved_missing_with_others:
        return writable[0].path, f"only discovered writable config ({writable[0].source})"

    if len(writable) >= 1 and (len(writable) > 1 or saved_missing_with_others):
        lines = ["Multiple OpenCode configuration files were found:"]
        if saved_missing_with_others:
            lines.insert(0, f"Saved target no longer exists: {saved}")
        for index, candidate in enumerate(writable, start=1):
            lines.append(f"  {index}. {candidate.path}  [{candidate.source}]")
        if interactive and allow_prompt:
            print_fn("\n".join(lines))
            answer = input_fn(
                "Select configuration file number (or press Enter to cancel): "
            ).strip()
            if answer.isdigit() and 1 <= int(answer) <= len(writable):
                chosen = writable[int(answer) - 1]
                return chosen.path, "selected interactively"
            raise DiscoveryError("No configuration file selected; nothing was changed")
        raise DiscoveryError(
            "\n".join(lines)
            + "\nRefusing to choose silently. Re-run with --config PATH or set config_path in tool settings."
        )

    if discovery.default_new_path is None:  # pragma: no cover - always set by discovery
        raise DiscoveryError("Could not determine a default configuration path")
    if discovery.default_new_path.is_dir():
        raise DiscoveryError(
            f"Default configuration path is a directory: {discovery.default_new_path}"
        )
    return discovery.default_new_path, "default new global config"
