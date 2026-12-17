"""Command line interface for opencode-provider-sync."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import TOOL_NAME, __version__, services
from .api import FetchResult, OpenRouterClient, validate_model_id
from .backup import BackupInfo, BackupManager
from .cache import ApiCache
from .config import (
    ConfigDocument,
    check_config_structure,
)
from .discovery import DiscoveryResult, choose_write_target, discover_configs
from .errors import (
    BackupError,
    ConfigError,
    EmptyEndpointsError,
    SettingsError,
    ToolError,
)
from .logging_utils import (
    read_last_scheduled_log_result,
    safe_display_text,
    scheduled_log_path,
    setup_logging,
    validate_scheduled_log_paths,
    validate_target_path,
    write_scheduled_log_result,
    write_scheduled_log_start,
)
from .paths import AppPaths
from .providers import (
    ModelInfo,
    ModelReasoning,
    format_price_per_million,
    format_usd,
    missing_cost_category,
    sort_endpoints,
    typical_request_cost,
)
from .recovery import (
    CopyRow,
    apply_restore,
    create_copy,
    list_copies,
    prepare_restore,
)
from .scheduler import Scheduler, build_scheduled_command, validate_time
from .selection import SelectionPlan
from .settings import SORT_CHOICES, CostSettings, Settings, load_settings, parse_settings_bytes
from .state import StateStore
from .sync import FileVersion, UpdateOptions, run_update
from .variants import build_variant_specs

_LOGGER = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Argument parser
# --------------------------------------------------------------------------- #
def _parse_min_quantization_bits(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from None
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return parsed


def _add_quantization_flags(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument(
        "--min-quantization-bits",
        type=_parse_min_quantization_bits,
        default=default,
        metavar="N",
        help="Minimum quantization bit width (0 disables; unknown formats are excluded unless allowed)",
    )
    parser.add_argument(
        "--allow-unknown-quantization",
        action=argparse.BooleanOptionalAction,
        default=default,
        help="Allow unknown/mixed quantization formats when a minimum bit width is set",
    )


def _add_endpoint_tag_flags(parser: argparse.ArgumentParser, *, subcommand: bool) -> None:
    suffix = "sub" if subcommand else "root"
    parser.add_argument(
        "--include-endpoint-tag",
        dest=f"_include_endpoint_tag_{suffix}",
        action="append",
        default=argparse.SUPPRESS,
        metavar="TAG",
        help="Allow only this exact endpoint tag (case-sensitive, repeatable; replaces settings list)",
    )
    parser.add_argument(
        "--exclude-endpoint-tag",
        dest=f"_exclude_endpoint_tag_{suffix}",
        action="append",
        default=argparse.SUPPRESS,
        metavar="TAG",
        help="Exclude this exact endpoint tag (case-sensitive, repeatable; replaces settings list)",
    )


class _CLIArgumentParser(argparse.ArgumentParser):
    """Merge repeated endpoint tag flags parsed at root and subcommand levels."""

    def parse_args(
        self,
        args: Iterable[str] | None = None,
        namespace: Any = None,
    ) -> Any:
        parsed = super().parse_args(args, namespace)
        for name in ("include_endpoint_tag", "exclude_endpoint_tag"):
            root_attr = f"_{name}_root"
            sub_attr = f"_{name}_sub"
            root = getattr(parsed, root_attr, None)
            sub = getattr(parsed, sub_attr, None)
            if root is not None or sub is not None:
                setattr(parsed, name, list(root or []) + list(sub or []))
            for attr in (root_attr, sub_attr):
                if hasattr(parsed, attr):
                    delattr(parsed, attr)
        return parsed


def _endpoint_tag_override(args: argparse.Namespace, attribute: str) -> tuple[str, ...] | None:
    value = getattr(args, attribute, None)
    if value is None:
        return None
    return tuple(value)


def _add_common(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    def default(value: Any) -> Any:
        return argparse.SUPPRESS if suppress else value

    parser.add_argument(
        "--config", default=default(None), help="Path to OpenCode configuration file"
    )
    parser.add_argument("--settings", default=default(None), help="Path to tool TOML settings file")
    parser.add_argument(
        "--sort",
        choices=SORT_CHOICES,
        default=default(None),
        help="Provider sort order (default from settings: request_cost)",
    )
    parser.add_argument(
        "--exclude-provider",
        action="append",
        default=default([]),
        metavar="PATTERN",
        help="Exclude provider by name or endpoint tag slug (repeatable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=default(False),
        help="Show plan without changing config, backups, state or cache",
    )
    parser.add_argument(
        "--diff",
        action="store_true",
        default=default(False),
        help="Show redacted unified diff of configuration changes",
    )
    parser.add_argument(
        "--allow-stale-cache",
        action="store_true",
        default=default(False),
        help="Explicitly allow stale cache to be used for updates (including removals)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        default=default(False),
        help="Do not use the network; use only cached API data",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        default=default(False),
        help="Disable reading and writing the API cache",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        default=default(False),
        help="Assume yes for confirmations (required in non-interactive mode)",
    )
    parser.add_argument(
        "--verbose", action="store_true", default=default(False), help="Verbose logging"
    )
    parser.add_argument(
        "--quiet", action="store_true", default=default(False), help="Quiet normal output"
    )
    parser.add_argument(
        "--lock-timeout",
        type=float,
        default=default(None),
        metavar="SECONDS",
        help="Seconds to wait for another running instance",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _CLIArgumentParser(
        prog=TOOL_NAME,
        description="Safely manage OpenRouter provider-choice variants in OpenCode configuration.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_common(parser, suppress=False)
    _add_quantization_flags(parser, suppress=False)
    _add_endpoint_tag_flags(parser, subcommand=False)
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p_discover = sub.add_parser("discover", help="Discover OpenCode configuration files and target")
    _add_common(p_discover, suppress=True)
    p_discover.add_argument("--json", action="store_true", help="Print discovery result as JSON")
    p_discover.set_defaults(func=cmd_discover)

    p_list_models = sub.add_parser(
        "list-models", help="List OpenRouter models from public API/cache"
    )
    _add_common(p_list_models, suppress=True)
    p_list_models.add_argument("--free-only", action="store_true", help="Only show free models")
    p_list_models.add_argument(
        "--exclude-model",
        action="append",
        default=[],
        metavar="MODEL",
        help="Exclude model id/pattern (repeatable)",
    )
    p_list_models.add_argument("--json", action="store_true", help="Print as JSON")
    p_list_models.set_defaults(func=cmd_list_models)

    p_list_providers = sub.add_parser("list-providers", help="List providers/endpoints for a model")
    _add_common(p_list_providers, suppress=True)
    _add_quantization_flags(p_list_providers, suppress=True)
    _add_endpoint_tag_flags(p_list_providers, subcommand=True)
    p_list_providers.add_argument(
        "--model",
        action="append",
        required=True,
        metavar="MODEL",
        help="OpenRouter model id (author/model), repeatable",
    )
    p_list_providers.add_argument("--json", action="store_true", help="Print as JSON")
    p_list_providers.add_argument(
        "--explain",
        action="store_true",
        help="Show detailed include/exclude, selected, favorite and reasoning diagnostics",
    )
    p_list_providers.add_argument(
        "--cache-prices",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Show cache read/write tariffs and include them in JSON output",
    )
    p_list_providers.set_defaults(func=cmd_list_providers)

    p_update = sub.add_parser("update", help="Update managed provider variants in OpenCode config")
    _add_common(p_update, suppress=True)
    _add_quantization_flags(p_update, suppress=True)
    _add_endpoint_tag_flags(p_update, subcommand=True)
    p_update.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="MODEL",
        help="Update only this OpenRouter model (repeatable)",
    )
    p_update.add_argument(
        "--free-only", action="store_true", help="Update only free OpenRouter models"
    )
    p_update.add_argument(
        "--exclude-model",
        action="append",
        default=[],
        metavar="MODEL",
        help="Exclude model id/pattern (repeatable)",
    )
    p_update.add_argument(
        "--add-missing",
        action="store_true",
        help="Allow adding explicitly selected models that are not configured yet",
    )
    p_update.add_argument(
        "--explain",
        action="store_true",
        help="Show per-model endpoint selection and reasoning diagnostics",
    )
    p_update.add_argument(
        "--refresh",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Ignore fresh cache and fetch current OpenRouter metadata",
    )
    p_update.set_defaults(func=cmd_update)

    p_status = sub.add_parser(
        "status", help="Show target config, ownership, backup, cache and schedule status"
    )
    _add_common(p_status, suppress=True)
    p_status.set_defaults(func=cmd_status)

    p_validate = sub.add_parser("validate", help="Validate the target OpenCode configuration")
    _add_common(p_validate, suppress=True)
    p_validate.set_defaults(func=cmd_validate)

    p_backup = sub.add_parser("backup", help="Create or list configuration backups")
    _add_common(p_backup, suppress=True)
    p_backup.add_argument(
        "--list", action="store_true", dest="list_backups", help="List available backups"
    )
    p_backup.set_defaults(func=cmd_backup)

    p_restore = sub.add_parser("restore", help="Restore a configuration backup")
    _add_common(p_restore, suppress=True)
    p_restore.add_argument("backup", nargs="?", help="Backup file name or stem to restore")
    p_restore.add_argument(
        "--list", action="store_true", dest="list_backups", help="List available backups"
    )
    p_restore.add_argument("--latest", action="store_true", help="Restore the newest backup")
    p_restore.set_defaults(func=cmd_restore)

    p_install = sub.add_parser("install-schedule", help="Install optional daily scheduled update")
    _add_common(p_install, suppress=True)
    p_install.add_argument(
        "--time", default=None, metavar="HH:MM", help="Local time (default 08:00)"
    )
    p_install.add_argument("--task-name", default=None, help="Scheduled task name")
    p_install.set_defaults(func=cmd_install_schedule)

    p_uninstall = sub.add_parser("uninstall-schedule", help="Remove scheduled update")
    _add_common(p_uninstall, suppress=True)
    p_uninstall.add_argument("--task-name", default=None, help="Scheduled task name")
    p_uninstall.set_defaults(func=cmd_uninstall_schedule)
    return parser


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _emit(args: argparse.Namespace) -> Any:
    if getattr(args, "quiet", False):
        return lambda _message: None
    return print


def _target_candidates(
    args: argparse.Namespace, settings: Settings | None, paths: AppPaths
) -> list[Path]:
    target_candidates: list[Path] = []
    if getattr(args, "config", None):
        target_candidates.append(Path(args.config).expanduser())
    settings_config = settings.resolved_config_path() if settings is not None else None
    if settings_config is not None:
        target_candidates.append(settings_config)
    try:
        discovery = discover_configs(paths=paths)
    except Exception:
        discovery = None
    if discovery is not None:
        for candidate in discovery.candidates:
            target_candidates.append(candidate.path)
        if discovery.default_new_path is not None:
            target_candidates.append(discovery.default_new_path)
        if discovery.saved_target:
            saved = Path(discovery.saved_target).expanduser()
            if not saved.is_absolute():
                saved = discovery.cwd / saved
            target_candidates.append(saved)
    return target_candidates


def _configured_settings_path(args: argparse.Namespace, paths: AppPaths) -> Path:
    if getattr(args, "settings", None):
        return Path(args.settings).expanduser()
    return paths.settings_file


def _protected_log_paths(
    args: argparse.Namespace, settings: Settings | None, paths: AppPaths
) -> list[Path]:
    protected: list[Path] = []
    settings_path = _configured_settings_path(args, paths)
    protected.append(settings_path)
    protected.append(paths.last_target_file)
    for target in _target_candidates(args, settings, paths):
        protected.append(target)
        state_path = paths.state_file_for_target(target)
        protected.append(state_path)
        protected.append(state_path.with_name(state_path.stem + ".recovery.json"))
        protected.append(paths.lock_file_for_target(target))
    return protected


def _validate_target_candidates(
    args: argparse.Namespace, settings: Settings, paths: AppPaths
) -> None:
    settings_path = _configured_settings_path(args, paths)
    for target in _target_candidates(args, settings, paths):
        validate_target_path(target, paths, settings=settings, settings_path=settings_path)


def _scheduled_log_is_safe(
    args: argparse.Namespace, settings: Settings | None, paths: AppPaths
) -> bool:
    try:
        validate_scheduled_log_paths(paths, _protected_log_paths(args, settings, paths))
    except ToolError:
        return False
    return True


def _load(args: argparse.Namespace, paths: AppPaths) -> tuple[Settings, logging.Logger]:
    settings_path = Path(args.settings).expanduser() if getattr(args, "settings", None) else None
    settings = load_settings(settings_path, paths=paths, explicit=settings_path is not None)
    _validate_target_candidates(args, settings, paths)
    protected = _protected_log_paths(args, settings, paths)
    if not getattr(args, "dry_run", False):
        validate_scheduled_log_paths(paths, protected)
    logger = setup_logging(
        settings,
        verbose=getattr(args, "verbose", False),
        quiet=getattr(args, "quiet", False),
        dry_run=getattr(args, "dry_run", False),
        paths=paths,
        protected_paths=protected,
    )
    return settings, logger


def _load_update_settings(
    args: argparse.Namespace, paths: AppPaths
) -> tuple[Settings, logging.Logger, Path, bool, FileVersion]:
    explicit = bool(getattr(args, "settings", None))
    settings_path = Path(args.settings).expanduser() if explicit else paths.settings_file
    if not settings_path.exists():
        if explicit:
            raise SettingsError(f"Settings file not found: {settings_path}")
        settings = Settings()
        version = FileVersion.from_bytes(settings_path, b"", exists=False)
    else:
        if not settings_path.is_file():
            raise SettingsError(f"Settings path is not a file: {settings_path}")
        try:
            raw = settings_path.read_bytes()
        except OSError as exc:
            raise SettingsError(f"Cannot read settings file {settings_path}: {exc}") from None
        version = FileVersion.from_bytes(settings_path, raw, exists=True)
        settings = parse_settings_bytes(raw, base_dir=settings_path.parent, source=settings_path)
    _validate_target_candidates(args, settings, paths)
    protected = _protected_log_paths(args, settings, paths)
    if not getattr(args, "dry_run", False):
        validate_scheduled_log_paths(paths, protected)
    logger = setup_logging(
        settings,
        verbose=getattr(args, "verbose", False),
        quiet=getattr(args, "quiet", False),
        dry_run=getattr(args, "dry_run", False),
        paths=paths,
        protected_paths=protected,
    )
    return settings, logger, settings_path, explicit, version


def _common_overrides(args: argparse.Namespace) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if getattr(args, "lock_timeout", None) is not None:
        updates["lock_timeout_seconds"] = float(args.lock_timeout)
    return updates


def _apply_common_overrides(settings: Settings, args: argparse.Namespace) -> Settings:
    updates = _common_overrides(args)
    return replace(settings, **updates) if updates else settings


def _make_client(
    args: argparse.Namespace,
    settings: Settings,
    paths: AppPaths,
    logger: logging.Logger,
    *,
    dry_run: bool = False,
) -> OpenRouterClient:
    return services.make_client(
        settings,
        paths,
        offline=bool(getattr(args, "offline", False)),
        no_cache=bool(getattr(args, "no_cache", False)),
        dry_run=dry_run or bool(getattr(args, "dry_run", False)),
        logger=logger,
        client_factory=OpenRouterClient,
    )


def _select_target(
    args: argparse.Namespace,
    settings: Settings,
    paths: AppPaths,
    *,
    allow_prompt: bool = True,
) -> tuple[Path, str, DiscoveryResult]:
    discovery = discover_configs(paths=paths)
    interactive = allow_prompt and sys.stdin.isatty() and not bool(getattr(args, "yes", False))
    target, source = choose_write_target(
        discovery,
        cli_config=getattr(args, "config", None),
        settings_config=settings.resolved_config_path(),
        interactive=interactive,
        print_fn=print,
    )
    return target, source, discovery


def _backup_manager(settings: Settings, paths: AppPaths, target: Path) -> BackupManager:
    backup_dir = settings.resolved_backup_dir(paths.backups_dir_for_target(target))
    return BackupManager(backup_dir, keep=settings.backups.keep, target_path=str(target))


def _print_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    safe_headers = [safe_display_text(header) for header in headers]
    safe_rows = [[safe_display_text(value) for value in row] for row in rows]
    widths = [len(h) for h in safe_headers]
    for row in safe_rows:
        for index, value in enumerate(row):
            if index < len(widths):
                widths[index] = max(widths[index], len(value))
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(safe_headers)).rstrip())
    for row in safe_rows:
        print("  ".join(str(value).ljust(widths[i]) for i, value in enumerate(row)).rstrip())


def _print_backups(backups: Sequence[BackupInfo]) -> None:
    if not backups:
        print("No backups found.")
        return
    rows = [
        [
            safe_display_text(info.name),
            safe_display_text(info.created_at),
            str(info.size),
            safe_display_text(info.sha256)[:12],
            safe_display_text(info.reason),
        ]
        for info in backups
    ]
    _print_table(["Name", "Created", "Bytes", "SHA-256", "Reason"], rows)


def _print_copy_rows(rows: Sequence[CopyRow]) -> None:
    infos = [row.info for row in rows if row.info is not None]
    _print_backups(infos)
    for row in rows:
        for issue in row.issues:
            print(f"warning: {safe_display_text(issue.message)}", file=sys.stderr)


def _print_restore_issues(issues: Sequence[Any], *, skip_codes: Sequence[str] = ()) -> None:
    skipped = set(skip_codes)
    for issue in issues:
        if issue.code in skipped:
            continue
        print(f"warning: {safe_display_text(issue.message)}", file=sys.stderr)


def _model_excluded_by(args: argparse.Namespace, settings: Settings, model: ModelInfo) -> bool:
    import fnmatch

    patterns = list(settings.exclude_models) + list(getattr(args, "exclude_model", []) or [])
    for pattern in patterns:
        needle = pattern.strip().casefold()
        if not needle:
            continue
        value = model.id.casefold()
        if needle == value or (
            any(c in needle for c in "*?[") and fnmatch.fnmatchcase(value, needle)
        ):
            return True
    return False


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_discover(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, _logger = _load(args, paths)
    discovery = discover_configs(paths=paths)
    if getattr(args, "json", False):
        print(json.dumps(discovery.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(f"Working directory: {discovery.cwd}")
    print(f"Global configuration directory: {discovery.global_dir}")
    print("Configuration sources (OpenCode load order, lowest to highest precedence):")
    if not discovery.candidates:
        print("  (no configuration files found)")
    for candidate in discovery.candidates:
        writable = "writable" if candidate.writable else "read-only"
        state = "exists" if candidate.exists else "missing"
        extra = f" [{candidate.read_only_reason}]" if candidate.read_only_reason else ""
        note = f" ({candidate.note})" if candidate.note else ""
        print(
            f"  [{candidate.kind}, {writable}, {state}, precedence {candidate.precedence}] "
            f"{candidate.path} <- {candidate.source}{extra}{note}"
        )
    for note in discovery.notes:
        print(f"Note: {note}")
    if discovery.saved_target:
        print(f"Saved target from previous runs: {discovery.saved_target}")
    if discovery.default_new_path:
        print(f"Default new global config path: {discovery.default_new_path}")
    try:
        target, source = choose_write_target(
            discovery,
            cli_config=getattr(args, "config", None),
            settings_config=settings.resolved_config_path(),
            interactive=False,
            allow_prompt=False,
        )
        print(f"Selected target: {target} ({source})")
    except ToolError as exc:
        print(f"Target selection: {exc}")
    return 0


def cmd_list_models(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, logger = _load(args, paths)
    settings = _apply_common_overrides(settings, args)
    client = _make_client(args, settings, paths, logger, dry_run=bool(args.dry_run))
    result = services.catalog(client, allow_stale=True)
    if result.source == "cache-stale":
        logger.warning("Using stale cached model list")
    models = [
        model
        for model in result.data
        if not _model_excluded_by(args, settings, model)
        and (not getattr(args, "free_only", False) or model.is_free)
    ]
    models.sort(key=lambda model: model.id.casefold())
    if getattr(args, "json", False):
        payload = [
            {
                "id": model.id,
                "name": model.name,
                "context_length": model.context_length,
                "prompt_price_per_million": format_price_per_million(model.prompt_price),
                "completion_price_per_million": format_price_per_million(model.completion_price),
                "free": model.is_free,
            }
            for model in models
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    _emit(args)(f"OpenRouter models ({len(models)}, source: {result.source}):")
    if not models:
        _emit(args)("No models matched the filters.")
        return 0
    if getattr(args, "quiet", False):
        return 0
    rows = [
        [
            model.id,
            "yes" if model.is_free else "no",
            "-" if model.context_length is None else str(model.context_length),
            format_price_per_million(model.prompt_price),
            format_price_per_million(model.completion_price),
            model.name,
        ]
        for model in models
    ]
    _print_table(["ID", "Free", "Context", "In $/M", "Out $/M", "Name"], rows)
    return 0


def _reasoning_metadata_dict(reasoning: ModelReasoning | None) -> dict[str, Any] | None:
    if reasoning is None:
        return None
    return {
        "efforts_specified": reasoning.efforts_specified,
        "supported_efforts": list(reasoning.supported_efforts)
        if reasoning.supported_efforts is not None
        else None,
        "accepts_all_efforts": reasoning.accepts_all_efforts,
        "mandatory": reasoning.mandatory,
        "default_effort": reasoning.default_effort,
        "default_enabled": reasoning.default_enabled,
        "supports_max_tokens": reasoning.supports_max_tokens,
        "persistent": reasoning.persistent,
    }


def _emit_selection_explain(
    model_id: str,
    plan: SelectionPlan,
    model_reasoning: ModelReasoning | None,
    emit: Any,
    *,
    cost: CostSettings,
) -> None:
    emit("Diagnostics:")
    emit(
        f"  Endpoints: {len(plan.diagnostics)} fetched, {len(plan.filtered)} passed filters, "
        f"{len(plan.selected)} selected after max_providers; "
        f"{plan.reasoning_variants} provider reasoning variant(s), "
        f"{plan.auto_variants} auto variant(s)"
    )
    emit(
        "  Cost shares: "
        f"input_tokens={cost.input_tokens}, output_tokens={cost.output_tokens}, "
        f"cache_read_percent={format_usd(cost.cache_read_percent)}%, "
        f"cache_write_percent={format_usd(cost.cache_write_percent)}%"
    )
    if model_reasoning is not None:
        efforts = (
            "null (all gateway efforts)"
            if model_reasoning.accepts_all_efforts
            else (
                ", ".join(model_reasoning.supported_efforts)
                if model_reasoning.supported_efforts is not None
                else "not exposed"
                if not model_reasoning.efforts_specified
                else "none"
            )
        )
        emit(
            f"  Model reasoning metadata: supported_efforts={efforts}, "
            f"mandatory={model_reasoning.mandatory}, "
            f"default_effort={model_reasoning.default_effort or 'n/a'}"
        )
    else:
        emit("  Model reasoning metadata: unknown (not present in /models response)")
    if plan.diagnostics:
        emit("  Endpoint decisions:")
        for diag in plan.diagnostics:
            emit(
                f"    {diag.endpoint.tag} ({diag.endpoint.provider_name}): "
                f"{'selected' if diag.selected else 'not selected'}; {diag.decision}"
            )
            if diag.reasoning_support:
                support = ", ".join(
                    f"{effort}={status}" for effort, status in diag.reasoning_support.items()
                )
                emit(
                    f"      reasoning support: {support}; kept: {', '.join(diag.kept_efforts) or '-'}"
                )
            if typical_request_cost(diag.endpoint, cost) is None:
                missing = missing_cost_category(diag.endpoint, cost)
                emit(f"      estimated request cost: n/a (missing {missing})")
    if plan.auto_support:
        emit(
            "  Auto reasoning support: "
            + ", ".join(f"{effort}={status}" for effort, status in plan.auto_support.items())
        )
    if plan.favorite_patterns:
        emit(
            "  Always-include patterns: "
            + ", ".join(plan.favorite_patterns)
            + "; matched selected endpoints: "
            + (", ".join(sorted(plan.favorite_tags)) or "none")
        )
    for warning in plan.favorite_warnings:
        emit(f"  Warning: {warning}")
    for warning in plan.warnings:
        emit(f"  Warning: {warning}")
    for conflict in plan.conflicts:
        emit(f"  Conflict: {conflict}")


def cmd_list_providers(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, logger = _load(args, paths)
    settings = _apply_common_overrides(settings, args)
    client = _make_client(args, settings, paths, logger, dry_run=bool(args.dry_run))
    cache_prices = bool(getattr(args, "cache_prices", False))
    exit_code = 0
    json_payload: list[dict[str, Any]] = []
    for raw_model in args.model:
        model_id = validate_model_id(raw_model.strip())
        try:
            result = client.get_endpoints(model_id, allow_stale=True)
        except EmptyEndpointsError as exc:
            print(f"error: {safe_display_text(str(exc))}", file=sys.stderr)
            exit_code = 1
            result = FetchResult([], "empty", fetched_at=None)
        except ToolError as exc:
            print(f"error: {safe_display_text(str(exc))}", file=sys.stderr)
            exit_code = 1
            continue
        if result.source == "cache-stale":
            logger.warning("Using stale cached endpoints for %s", model_id)
        try:
            effective = services.effective_settings(
                settings,
                model_id,
                model_id,
                services.RunOverrides(
                    sort=args.sort,
                    exclude_providers=tuple(getattr(args, "exclude_provider", []) or []),
                    min_quantization_bits=getattr(args, "min_quantization_bits", None),
                    allow_unknown_quantization=getattr(args, "allow_unknown_quantization", None),
                    include_endpoint_tags=_endpoint_tag_override(args, "include_endpoint_tag"),
                    exclude_endpoint_tags=_endpoint_tag_override(args, "exclude_endpoint_tag"),
                ),
            )
        except ToolError as exc:
            print(f"error: {safe_display_text(str(exc))}", file=sys.stderr)
            exit_code = 1
            continue
        model_info: ModelInfo | None = None
        model_reasoning: ModelReasoning | None = None
        model_metadata_warning: str | None = None
        try:
            models_result = client.get_models(allow_stale=True)
        except ToolError as exc:
            model_metadata_warning = (
                f"model metadata unavailable; reasoning support is unknown: "
                f"{safe_display_text(str(exc))}"
            )
        else:
            model_info = next((m for m in models_result.data if m.id == model_id), None)
            if model_info is not None:
                model_reasoning = model_info.reasoning
        ref = services.ModelRef(key=model_id, api_id=model_id, origin="catalog")
        plan = services.inspect_providers(ref, effective, result, model_info, listing=True)
        diagnostic_by_tag = {diag.endpoint.tag: diag for diag in plan.diagnostics}
        filtered_sorted = sort_endpoints(
            plan.filtered,
            effective.sort,
            preferred_providers=effective.preferred_providers,
            cost=effective.cost,
        )
        label_settings = replace(
            effective,
            min_providers=1,
            routing=replace(effective.routing, include_auto_variant=False),
        )
        label_specs = build_variant_specs(
            plan.sorted_eligible,
            label_settings,
            efforts_by_tag=plan.efforts_by_tag if effective.reasoning.mode != "disabled" else None,
            auto_efforts=plan.auto_efforts if effective.reasoning.mode != "disabled" else None,
        )
        labels_by_tag: dict[str, list[str]] = {}
        for spec in label_specs:
            if spec.tag:
                labels_by_tag.setdefault(spec.tag, []).append(spec.id)
        if getattr(args, "json", False):
            excluded_providers = [
                {
                    "provider": diag.endpoint.provider_name,
                    "tag": diag.endpoint.tag,
                    "reasons": list(diag.filter_reasons),
                }
                for diag in plan.diagnostics
                if not diag.filter_ok
            ]
            providers_payload: list[dict[str, Any]] = []
            for ep in filtered_sorted:
                diag = diagnostic_by_tag.get(ep.tag)
                provider_payload: dict[str, Any] = {
                    "variant": labels_by_tag.get(ep.tag, [ep.tag])[0],
                    "variants": labels_by_tag.get(ep.tag, []),
                    "provider": ep.provider_name,
                    "tag": ep.tag,
                    "quantization": ep.quantization,
                    "context_length": ep.context_length,
                    "input_price_per_million": format_price_per_million(ep.input_price),
                    "output_price_per_million": format_price_per_million(ep.output_price),
                    "estimated_request_cost_usd": format_usd(
                        typical_request_cost(ep, effective.cost)
                    ),
                    "tools": ep.supports_tools,
                    "reasoning": ep.supports_reasoning,
                    "reasoning_efforts": dict(diag.reasoning_support) if diag else {},
                    "kept_reasoning_efforts": list(diag.kept_efforts) if diag else [],
                    "filter_reasons": list(diag.filter_reasons) if diag else [],
                    "selected": bool(diag and diag.selected),
                    "favorite": bool(diag and diag.favorite),
                    "decision": diag.decision if diag else "",
                    "status": ep.status,
                    "service_tier": ep.service_tier,
                    "uptime_last_1d": ep.uptime_last_1d,
                }
                if cache_prices:
                    provider_payload.update(
                        {
                            "cache_read_price_per_million": None
                            if ep.cache_read_price is None
                            else format_price_per_million(ep.cache_read_price),
                            "cache_write_price_per_million": None
                            if ep.cache_write_price is None
                            else format_price_per_million(ep.cache_write_price),
                            "cache_write_1h_price_per_million": None
                            if ep.cache_write_1h_price is None
                            else format_price_per_million(ep.cache_write_1h_price),
                        }
                    )
                providers_payload.append(provider_payload)
            json_payload.append(
                {
                    "model": model_id,
                    "source": result.source,
                    "reasoning_mode": effective.reasoning.mode,
                    "reasoning_efforts": (
                        [effective.reasoning.default_effort]
                        if effective.reasoning.mode == "fixed"
                        else list(effective.reasoning.efforts)
                        if effective.reasoning.mode == "matrix"
                        else []
                    ),
                    "model_reasoning": _reasoning_metadata_dict(model_reasoning),
                    "selected_endpoints": plan.selected_endpoint_count,
                    "max_providers": effective.max_providers,
                    "max_variants": effective.max_variants,
                    "always_include_providers": list(effective.always_include_providers),
                    "planned_variants": {
                        "provider_reasoning": plan.reasoning_variants,
                        "auto": plan.auto_variants,
                        "total": len(plan.specs),
                    },
                    "warnings": list(plan.favorite_warnings) + list(plan.warnings),
                    "conflicts": list(plan.conflicts),
                    "excluded_providers": excluded_providers,
                    "providers": providers_payload,
                }
            )
            continue
        emit = _emit(args)
        emit(
            f"Model: {model_id} - {len(filtered_sorted)} provider endpoint(s) after filters, "
            f"{plan.selected_endpoint_count} selected "
            f"(source: {result.source})"
        )
        if model_metadata_warning:
            emit(f"Warning: {model_metadata_warning}")
        if plan.conflicts:
            for conflict in plan.conflicts:
                emit(f"Conflict: {conflict}")
        if not filtered_sorted:
            emit("  No providers matched the configured filters.")
        elif not getattr(args, "quiet", False):
            show_cache_columns = (
                cache_prices
                or effective.sort in ("cache_read", "cache_write")
                or effective.cost.cache_read_percent != 0
                or effective.cost.cache_write_percent != 0
            )
            show_1h_column = show_cache_columns and any(
                ep.cache_write_1h_price is not None for ep in filtered_sorted
            )
            rows = []
            for ep in filtered_sorted:
                label_list = labels_by_tag.get(ep.tag, [])
                label_text = ", ".join(label_list) if label_list else ep.tag
                diag = diagnostic_by_tag.get(ep.tag)
                row = [
                    label_text,
                    ep.provider_name,
                    ep.tag,
                    ep.quantization or "-",
                    "-" if ep.context_length is None else str(ep.context_length),
                    format_price_per_million(ep.input_price),
                    format_price_per_million(ep.output_price),
                ]
                if show_cache_columns:
                    row.extend(
                        [
                            format_price_per_million(ep.cache_read_price),
                            format_price_per_million(ep.cache_write_price),
                        ]
                    )
                    if show_1h_column:
                        row.append(format_price_per_million(ep.cache_write_1h_price))
                row.extend(
                    [
                        format_usd(typical_request_cost(ep, effective.cost)),
                        "yes" if ep.supports_tools else "no",
                        "yes" if ep.supports_reasoning else "no",
                        "-" if ep.status is None else str(ep.status),
                        "-" if ep.uptime_last_1d is None else f"{ep.uptime_last_1d:.1f}",
                        "yes" if diag and diag.selected else "no",
                        "yes" if diag and diag.favorite else "no",
                    ]
                )
                rows.append(row)
            headers = [
                "Variant",
                "Provider",
                "Tag",
                "Quant",
                "Context",
                "In $/M",
                "Out $/M",
            ]
            if show_cache_columns:
                headers.extend(["Cache read $/M", "Cache write $/M"])
                if show_1h_column:
                    headers.append("Cache write 1h $/M")
            headers.extend(
                [
                    f"Est ${effective.cost.input_tokens}in/{effective.cost.output_tokens}out",
                    "Tools",
                    "Reason",
                    "Status",
                    "Uptime1d%",
                    "Selected",
                    "Fav",
                ]
            )
            _print_table(headers, rows)
        for warning in plan.favorite_warnings:
            emit(f"Warning: {warning}")
        for warning in plan.warnings:
            emit(f"Warning: {warning}")
        if getattr(args, "explain", False):
            _emit_selection_explain(model_id, plan, model_reasoning, emit, cost=effective.cost)
    if getattr(args, "json", False):
        print(json.dumps(json_payload, ensure_ascii=False, indent=2))
    return exit_code


def _scheduled_result_status(result: Any) -> str:
    if result.exit_code != 0:
        return "failed"
    status = getattr(result, "status", "")
    if status == "aborted":
        return "aborted"
    if status == "cancelled":
        return "cancelled"
    if status in ("no_changes", "dry_run"):
        return "no_changes"
    if not result.config_changed and not result.state_changed and not result.failures:
        return "no_changes"
    return "success"


def _format_cache_sources(sources: dict[str, int]) -> str:
    if not sources:
        return "not used (no API data requested)"
    used = any("cache" in key for key in sources)
    details = ", ".join(f"{key}={value}" for key, value in sorted(sources.items()))
    return f"{'used' if used else 'not used'} ({details})"


def _write_scheduled_failure_log(
    paths: AppPaths,
    settings: Settings | None,
    *,
    started_at: datetime,
    started_monotonic: float,
    exit_code: int,
    result: str,
    error: str,
) -> None:
    try:
        finished_at = datetime.now().astimezone()
        duration = max(0.0, time.monotonic() - started_monotonic)
        write_scheduled_log_result(
            paths,
            settings=settings,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration,
            version=__version__,
            exit_code=exit_code,
            result=result,
            no_changes=False,
            cache_info="not used (no API data requested)",
            errors=[error],
        )
    except Exception:  # pragma: no cover - logging must never mask the update error
        return


def cmd_update(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    refresh = bool(getattr(args, "refresh", False))
    if bool(args.offline) and refresh:
        raise ToolError("--offline cannot be combined with --refresh")
    started_at = datetime.now().astimezone()
    started_monotonic = time.monotonic()
    dry_run = bool(args.dry_run)
    settings: Settings | None = None
    protected: list[Path] = []
    try:
        settings, logger, settings_path, explicit_settings, settings_version = (
            _load_update_settings(args, paths)
        )
        settings = _apply_common_overrides(settings, args)
        settings_overrides = _common_overrides(args)
        protected = _protected_log_paths(args, settings, paths)
        if not dry_run:
            write_scheduled_log_start(
                paths,
                settings=settings,
                started_at=started_at,
                version=__version__,
                protected_paths=protected,
            )
        target, source, _discovery = _select_target(args, settings, paths, allow_prompt=True)
        options = UpdateOptions(
            dry_run=dry_run,
            show_diff=bool(args.diff),
            assume_yes=bool(args.yes),
            offline=bool(args.offline),
            no_cache=bool(args.no_cache),
            allow_stale_cache=bool(args.allow_stale_cache),
            free_only=bool(args.free_only),
            cli_models=list(args.model or []),
            exclude_models=list(args.exclude_model or []),
            exclude_providers=list(args.exclude_provider or []),
            add_missing=bool(args.add_missing),
            sort=args.sort,
            min_quantization_bits=getattr(args, "min_quantization_bits", None),
            allow_unknown_quantization=getattr(args, "allow_unknown_quantization", None),
            include_endpoint_tags=(
                None
                if getattr(args, "include_endpoint_tag", None) is None
                else list(args.include_endpoint_tag)
            ),
            exclude_endpoint_tags=(
                None
                if getattr(args, "exclude_endpoint_tag", None) is None
                else list(args.exclude_endpoint_tag)
            ),
            explain=bool(getattr(args, "explain", False)),
            refresh=refresh,
        )
        emit = _emit(args)
        result = run_update(
            target,
            source,
            settings,
            options,
            paths,
            interactive=sys.stdin.isatty(),
            assume_yes=bool(args.yes),
            print_fn=emit,
            logger=logger,
            settings_path=settings_path,
            explicit_settings=explicit_settings,
            settings_version=settings_version,
            settings_overrides=settings_overrides,
        )
        if not dry_run:
            finished_at = datetime.now().astimezone()
            duration = max(0.0, time.monotonic() - started_monotonic)
            status = _scheduled_result_status(result)
            message = next(
                (
                    line
                    for line in reversed(result.lines)
                    if line.startswith("No changes") or "nothing to do" in line
                ),
                None,
            )
            warnings = list(result.warnings) + [
                f"Conflict: {conflict}" for conflict in result.conflicts
            ]
            try:
                logged = write_scheduled_log_result(
                    paths,
                    settings=settings,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_seconds=duration,
                    version=__version__,
                    exit_code=result.exit_code,
                    result=status,
                    models_processed=result.models_processed,
                    variants_added=result.variants_added,
                    variants_changed=result.variants_updated,
                    variants_removed=result.variants_removed,
                    no_changes=status == "no_changes",
                    message=message,
                    cache_info=_format_cache_sources(result.cache_sources),
                    warnings=warnings,
                    errors=list(result.failures),
                    target=str(target),
                    protected_paths=protected,
                )
                if result.applied and not logged:
                    raise OSError("scheduled update log could not be written")
            except Exception as exc:
                if not result.applied:
                    raise
                warning = safe_display_text(f"Scheduled log maintenance failed after update: {exc}")
                result.warnings.append(warning)
                print(f"Warning: {warning}", file=sys.stderr)
        return int(result.exit_code)
    except KeyboardInterrupt:
        if not dry_run:
            _write_scheduled_failure_log(
                paths,
                settings,
                started_at=started_at,
                started_monotonic=started_monotonic,
                exit_code=130,
                result="interrupted",
                error="KeyboardInterrupt",
            )
        raise
    except Exception as exc:
        if not dry_run and _scheduled_log_is_safe(args, settings, paths):
            _write_scheduled_failure_log(
                paths,
                settings,
                started_at=started_at,
                started_monotonic=started_monotonic,
                exit_code=1,
                result="failed",
                error=safe_display_text(str(exc)),
            )
        raise


def cmd_validate(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, _logger = _load(args, paths)
    target, source, _discovery = _select_target(args, settings, paths, allow_prompt=True)
    if not target.is_file():
        print(f"Configuration not found: {target}", file=sys.stderr)
        return 1
    try:
        doc = ConfigDocument.load(target, strict=False)
    except ConfigError as exc:
        print(
            f"INVALID: {safe_display_text(target)}: {safe_display_text(exc)}",
            file=sys.stderr,
        )
        return 1
    problems = check_config_structure(doc.data)
    if problems:
        print(f"INVALID: {safe_display_text(target)}", file=sys.stderr)
        for problem in problems:
            print(f"  - {safe_display_text(problem)}", file=sys.stderr)
        return 1
    models = doc.openrouter_models_v2()
    variant_count = sum(
        len(cfg.get("variants", []))
        for cfg in models.values()
        if isinstance(cfg.get("variants"), list)
    )
    print(
        f"OK: {target} is valid JSONC ({doc.encoding}, {len(doc.text)} chars, "
        f"{len(models)} OpenRouter model entry/entries, {variant_count} configured variant(s)); source: {source}"
    )
    legacy = doc.has_legacy_provider_variants()
    if legacy:
        print(
            "Warning: deprecated legacy provider.openrouter.models variants found for: "
            + ", ".join(legacy)
            + " (left untouched by this tool; OpenCode may ignore them when providers.openrouter.models exists)"
        )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, _logger = _load(args, paths)
    settings = _apply_common_overrides(settings, args)
    target, source, _discovery = _select_target(args, settings, paths, allow_prompt=True)
    print(f"Target: {target} ({source})")
    if target.is_file():
        try:
            doc = ConfigDocument.load(target, strict=False)
            problems = check_config_structure(doc.data)
            if problems:
                print(f"Configuration: invalid ({len(problems)} structural problem(s))")
            else:
                v2_models = doc.openrouter_models_v2()
                v2_variants = sum(
                    len(cfg.get("variants", []))
                    for cfg in v2_models.values()
                    if isinstance(cfg.get("variants"), list)
                )
                print(
                    f"Configuration: valid JSONC, {len(v2_models)} OpenRouter model entry/entries, "
                    f"{v2_variants} v2 variant(s)"
                )
            legacy = doc.has_legacy_provider_variants()
            if legacy:
                print(
                    "Legacy variants (untouched): "
                    + ", ".join(safe_display_text(item) for item in legacy)
                )
        except ConfigError as exc:
            print(f"Configuration: invalid ({safe_display_text(str(exc))})")
    else:
        print("Configuration: file does not exist yet")

    store = StateStore(paths, target)
    state, warnings = store.load()
    managed = sum(len(model.variants) for model in state.models.values())
    print(
        f"Ownership state: {len(state.models)} model(s), {managed} managed variant record(s), "
        f"last update: {state.updated_at or 'never'}"
    )
    for warning in warnings:
        print(f"Warning: {safe_display_text(warning)}")

    reasoning = settings.reasoning
    efforts = (
        [reasoning.default_effort]
        if reasoning.mode == "fixed"
        else list(reasoning.efforts)
        if reasoning.mode == "matrix"
        else []
    )
    print(
        f"Reasoning: mode={reasoning.mode}, default_effort={reasoning.default_effort}, "
        f"efforts={','.join(efforts) or '-'}, unsupported_policy={reasoning.unsupported_policy}"
    )
    print(
        f"Limits: min_providers={settings.min_providers}, "
        f"max_providers={settings.max_providers or 'unlimited'}, "
        f"max_variants={settings.max_variants or 'unlimited'}, "
        f"always_include_providers={','.join(settings.always_include_providers) or '-'}"
    )
    if settings.model_overrides:
        print(f"Model overrides: {len(settings.model_overrides)}")
        for key in sorted(settings.model_overrides):
            try:
                effective = settings.for_model(key, key)
            except ToolError as exc:
                print(f"  {key}: invalid override ({safe_display_text(str(exc))})")
                continue
            eff_reasoning = effective.reasoning
            eff_efforts = (
                [eff_reasoning.default_effort]
                if eff_reasoning.mode == "fixed"
                else list(eff_reasoning.efforts)
                if eff_reasoning.mode == "matrix"
                else []
            )
            print(
                f"  {key}: reasoning={eff_reasoning.mode} "
                f"(efforts={','.join(eff_efforts) or '-'}), "
                f"max_providers={effective.max_providers or 'unlimited'}, "
                f"max_variants={effective.max_variants or 'unlimited'}, "
                f"sort={effective.sort}"
            )

    backups = _backup_manager(settings, paths, target).list_backups()
    latest = (
        f", latest: {safe_display_text(backups[0].name)} "
        f"({safe_display_text(backups[0].created_at)})"
        if backups
        else ""
    )
    print(f"Backups: {len(backups)}{latest}")

    cache = ApiCache(
        paths.cache_dir, ttl_seconds=settings.cache.ttl_seconds, enabled=settings.cache.enabled
    )
    stats = cache.stats()
    print(
        f"API cache: {stats['entries']} entry/entries ({stats['fresh']} fresh, {stats['stale']} stale), "
        f"TTL {settings.cache.ttl_seconds / 3600:g}h"
    )
    scheduler = Scheduler(paths=paths)
    try:
        schedule = scheduler.status(task_name=settings.schedule.task_name)
        print(f"Schedule: {schedule.detail}")
    except ToolError as exc:
        print(f"Schedule: status unavailable ({safe_display_text(str(exc))})")
    print(f"Scheduled update log: {scheduled_log_path(paths)}")
    last_scheduled = read_last_scheduled_log_result(paths)
    print(f"Last scheduled update: {last_scheduled or 'none recorded'}")
    print(
        f"Offline mode: {'yes' if args.offline else 'no'}; cache disabled: {'yes' if args.no_cache else 'no'}"
    )
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, _logger = _load(args, paths)
    settings = _apply_common_overrides(settings, args)
    target, _source, _discovery = _select_target(args, settings, paths, allow_prompt=True)
    if getattr(args, "list_backups", False):
        rows = list_copies(target, settings, paths)
        _print_copy_rows(rows)
        return 0
    result = create_copy(
        target,
        settings,
        paths,
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    for issue in result.issues:
        print(f"warning: {safe_display_text(issue.message)}", file=sys.stderr)
    info = result.info
    if getattr(args, "dry_run", False):
        if result.status == "no_change" and info is not None:
            print(
                "Dry run: no new backup copy would be created: latest backup already matches "
                f"current configuration ({safe_display_text(info.name)})"
            )
        else:
            print(
                f"Dry run: would create backup of {safe_display_text(target)} "
                "(no files were written)."
            )
        return 0
    if result.status == "created" and info is not None:
        print(f"Created backup: {safe_display_text(info.path)}")
    elif info is not None:
        print(
            "No new backup created: latest backup already matches current configuration "
            f"({safe_display_text(info.name)})"
        )
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, _logger, _settings_path, _explicit, settings_version = _load_update_settings(
        args, paths
    )
    settings = _apply_common_overrides(settings, args)
    target, source, _discovery = _select_target(args, settings, paths, allow_prompt=True)
    rows = list_copies(target, settings, paths)
    infos = [row.info for row in rows if row.info is not None]
    if getattr(args, "list_backups", False):
        _print_copy_rows(rows)
        return 0
    if not infos:
        raise BackupError(
            "No backups found for this target; without a restorable verified backup recovery "
            "remains blocked and requires manual inspection of the configuration and ownership "
            "state. Run 'opencode-provider-sync restore --list' with the same --config and "
            "--settings arguments to check listed backups."
        )
    selected_name: str
    if getattr(args, "latest", False):
        selected_name = infos[0].name
    elif args.backup:
        selected_name = str(args.backup)
    else:
        if not sys.stdin.isatty() or getattr(args, "yes", False):
            raise BackupError(
                "Specify a backup name or --latest (use 'opencode-provider-sync restore --list' "
                "with the same --config and --settings arguments to view backups and choose a "
                "verified backup name)"
            )
        print("Available backups:")
        row_by_name = {row.info.name: row for row in rows if row.info is not None}
        for index, info in enumerate(infos, start=1):
            suffix = (
                ""
                if row_by_name[info.name].integrity == "ok"
                else "  (not restorable; see --list warnings)"
            )
            print(
                f"  {index}. {safe_display_text(info.name)}  "
                f"{safe_display_text(info.created_at)}  {safe_display_text(info.reason)}"
                f"{suffix}"
            )
        answer = input("Select backup number to restore: ").strip()
        if not answer.isdigit() or not (1 <= int(answer) <= len(infos)):
            raise BackupError("Invalid backup selection; nothing was changed")
        selected_name = infos[int(answer) - 1].name

    try:
        prepared = prepare_restore(
            target,
            selected_name,
            settings,
            paths,
            settings_version=settings_version,
        )
    except BackupError as exc:
        if not getattr(args, "latest", False):
            raise
        has_restorable = any(row.integrity == "ok" for row in rows if row.info is not None)
        detail = safe_display_text(str(exc))
        if has_restorable:
            guidance = (
                "Run 'opencode-provider-sync restore --list' with the same --config and "
                "--settings arguments and select a verified backup name explicitly with "
                "'opencode-provider-sync restore <backup-name> --yes' using the same target and "
                "settings."
            )
        else:
            guidance = (
                "No restorable verified backup is available for this target; manual inspection "
                "of the configuration and ownership state is required. Run "
                "'opencode-provider-sync restore --list' with the same --config and --settings "
                "arguments to check listed backups."
            )
        raise BackupError(
            f"Latest backup {safe_display_text(selected_name)} is not suitable for restore: "
            f"{detail}. {guidance}"
        ) from None
    if prepared.no_change:
        print(
            "Configuration already matches selected backup "
            f"{safe_display_text(prepared.name)}; nothing to restore."
        )
        _print_restore_issues(prepared.issues, skip_codes=("replaces_configuration",))
        return 0
    _print_restore_issues(prepared.issues)
    if getattr(args, "diff", False):
        print(prepared.redacted_diff)
    if getattr(args, "dry_run", False):
        print(
            f"Dry run: would restore backup {safe_display_text(prepared.name)} to "
            f"{safe_display_text(target)} (source: {safe_display_text(source)})."
        )
        return 0
    if not getattr(args, "yes", False):
        if not sys.stdin.isatty():
            raise ToolError("Refusing to restore without --yes in non-interactive mode")
        answer = (
            input(
                f"Restore backup {safe_display_text(prepared.name)} over "
                f"{safe_display_text(target)}? [y/N]: "
            )
            .strip()
            .lower()
        )
        if answer not in ("y", "yes"):
            print("Aborted; nothing was written.")
            return 0

    result = apply_restore(prepared, confirmed_id=prepared.prepared_id)
    if result.exit_code != 0:
        error = result.error
        if isinstance(error, ToolError):
            raise error
        if error is not None:
            raise error
        for issue in result.issues:
            print(f"error: {safe_display_text(issue.message)}", file=sys.stderr)
        return int(result.exit_code)
    if result.status == "no_changes":
        print(
            "Configuration already matches selected backup "
            f"{safe_display_text(prepared.name)}; nothing to restore."
        )
        _print_restore_issues(result.issues, skip_codes=("replaces_configuration",))
        return 0
    print(f"Restored backup {safe_display_text(prepared.name)} to {safe_display_text(target)}")
    if result.backup_name:
        print(f"Safety backup of previous configuration: {safe_display_text(result.backup_name)}")
    _print_restore_issues(result.issues, skip_codes=("replaces_configuration",))
    return 0


def cmd_install_schedule(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, _logger = _load(args, paths)
    settings = _apply_common_overrides(settings, args)
    target, _source, _discovery = _select_target(args, settings, paths, allow_prompt=False)
    schedule_time = args.time or settings.schedule.time
    validate_time(schedule_time)
    task_name = args.task_name or settings.schedule.task_name
    settings_file = Path(args.settings).expanduser().absolute() if args.settings else None
    command = build_scheduled_command(config_path=target, settings_file=settings_file)
    scheduler = Scheduler(paths=paths)
    dry_run = bool(args.dry_run)
    if not dry_run and not args.yes:
        if not sys.stdin.isatty():
            raise ToolError(
                "Refusing to install a scheduled task without --yes in non-interactive mode"
            )
        print(f"Task: {task_name}")
        print(f"Schedule: daily at {schedule_time} (local time)")
        print(f"Command: {' '.join(command)}")
        answer = input("Install this scheduled task? [y/N]: ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted; scheduled task was not installed.")
            return 0
    result = scheduler.install(
        task_name=task_name, time=schedule_time, command=command, dry_run=dry_run
    )
    print(result.detail)
    return 0


def cmd_uninstall_schedule(args: argparse.Namespace) -> int:
    paths = AppPaths.resolve()
    settings, _logger = _load(args, paths)
    task_name = args.task_name or settings.schedule.task_name
    scheduler = Scheduler(paths=paths)
    dry_run = bool(args.dry_run)
    if not dry_run and not args.yes:
        if not sys.stdin.isatty():
            raise ToolError(
                "Refusing to remove a scheduled task without --yes in non-interactive mode"
            )
        answer = input(f"Remove scheduled task {task_name}? [y/N]: ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted; scheduled task was not changed.")
            return 0
    result = scheduler.uninstall(task_name=task_name, dry_run=dry_run)
    print(result.detail)
    return 0


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command not in ("update", "list-providers") and (
        getattr(args, "min_quantization_bits", None) is not None
        or getattr(args, "allow_unknown_quantization", None) is not None
        or getattr(args, "include_endpoint_tag", None) is not None
        or getattr(args, "exclude_endpoint_tag", None) is not None
    ):
        parser.error(
            "--min-quantization-bits, --allow-unknown-quantization, "
            "--include-endpoint-tag and --exclude-endpoint-tag are only "
            "supported by update and list-providers"
        )
    try:
        return int(args.func(args))
    except ToolError as exc:
        print(f"error: {safe_display_text(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except OSError as exc:
        print(f"error: {safe_display_text(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
