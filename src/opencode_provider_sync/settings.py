"""Tool configuration (TOML) with validation and defaults."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .errors import SettingsError
from .paths import AppPaths

try:  # Python 3.11+
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib  # type: ignore[import-not-found]

SORT_CHOICES = ("name", "input", "output", "request_cost", "priority")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True)
class Filters:
    min_context: int | None = None
    max_input_price_per_million: Decimal | None = None
    max_output_price_per_million: Decimal | None = None
    require_tools: bool = False
    require_reasoning: bool = False
    require_parameters: list[str] = field(default_factory=list)
    quantizations: list[str] = field(default_factory=list)
    include_unavailable: bool = False
    include_providers: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CostSettings:
    input_tokens: int = 10000
    output_tokens: int = 2000


@dataclass(frozen=True)
class RoutingSettings:
    allow_fallbacks: bool = False
    include_auto_variant: bool = True


@dataclass(frozen=True)
class CacheSettings:
    enabled: bool = True
    ttl_seconds: int = 6 * 3600
    allow_stale_updates: bool = False


@dataclass(frozen=True)
class NetworkSettings:
    timeout_seconds: float = 20.0
    retries: int = 3
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 30.0
    max_concurrency: int = 4


@dataclass(frozen=True)
class BackupSettings:
    keep: int = 10
    dir: str | None = None


@dataclass(frozen=True)
class LoggingSettings:
    level: str = "INFO"
    file: str | None = None


@dataclass(frozen=True)
class ScheduleSettings:
    time: str = "08:00"
    task_name: str = "OpenCodeProviderSync"


@dataclass(frozen=True)
class Settings:
    config_path: str | None = None
    models: list[str] = field(default_factory=list)
    exclude_models: list[str] = field(default_factory=list)
    exclude_providers: list[str] = field(default_factory=list)
    preferred_providers: list[str] = field(default_factory=list)
    sort: str = "request_cost"
    allow_new_models: bool = False
    min_providers: int = 2
    filters: Filters = field(default_factory=Filters)
    cost: CostSettings = field(default_factory=CostSettings)
    routing: RoutingSettings = field(default_factory=RoutingSettings)
    cache: CacheSettings = field(default_factory=CacheSettings)
    network: NetworkSettings = field(default_factory=NetworkSettings)
    backups: BackupSettings = field(default_factory=BackupSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    schedule: ScheduleSettings = field(default_factory=ScheduleSettings)
    lock_timeout_seconds: float = 10.0
    base_dir: Path | None = None  # directory of settings file, for relative paths

    def resolved_config_path(self) -> Path | None:
        if not self.config_path:
            return None
        return _resolve_relative(self.config_path, self.base_dir)

    def resolved_backup_dir(self, default: Path) -> Path:
        if self.backups.dir:
            return _resolve_relative(self.backups.dir, self.base_dir)
        return default

    def resolved_log_file(self) -> Path | None:
        if not self.logging.file:
            return None
        return _resolve_relative(self.logging.file, self.base_dir)


def _resolve_relative(value: str, base: Path | None) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute() and base is not None:
        return base / path
    return path


def _expect_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise SettingsError(f"{name} must be a boolean")
    return value


def _expect_int(
    value: Any, name: str, minimum: int | None = None, maximum: int | None = None
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingsError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise SettingsError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise SettingsError(f"{name} must be <= {maximum}")
    return value


def _expect_number(value: Any, name: str, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError(f"{name} must be a number")
    result = float(value)
    if result != result or result in (float("inf"), float("-inf")):
        raise SettingsError(f"{name} must be finite")
    if minimum is not None and result < minimum:
        raise SettingsError(f"{name} must be >= {minimum}")
    return result


def _expect_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{name} must be a string")
    return value


def _expect_str_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise SettingsError(f"{name} must be a list of strings")
    return [item.strip() for item in value if item.strip()]


def _expect_decimal_price(value: Any, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise SettingsError(f"{name} must be a non-negative number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise SettingsError(f"{name} must be a non-negative number") from None
    if not result.is_finite() or result < 0:
        raise SettingsError(f"{name} must be a non-negative number")
    return result


def _check_unknown(mapping: Mapping[str, Any], allowed: set[str], section: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise SettingsError(f"Unknown setting(s) in [{section}]: {', '.join(unknown)}")


def _expect_table(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise SettingsError(f"{key} must be a TOML table")
    return value


def parse_settings(data: Mapping[str, Any], *, base_dir: Path | None = None) -> Settings:
    top_allowed = {
        "config_path",
        "models",
        "exclude_models",
        "exclude_providers",
        "preferred_providers",
        "sort",
        "allow_new_models",
        "min_providers",
        "lock_timeout_seconds",
        "filters",
        "cost",
        "routing",
        "cache",
        "network",
        "backups",
        "logging",
        "schedule",
    }
    _check_unknown(data, top_allowed, "root")

    config_path_raw = data.get("config_path", "")
    config_path_str = _expect_str(config_path_raw, "config_path").strip()
    config_path = config_path_str or None

    sort = _expect_str(data.get("sort", "request_cost"), "sort")
    if sort not in SORT_CHOICES:
        raise SettingsError(f"sort must be one of: {', '.join(SORT_CHOICES)}")

    min_providers = _expect_int(
        data.get("min_providers", 2), "min_providers", minimum=1, maximum=100
    )
    lock_timeout = _expect_number(
        data.get("lock_timeout_seconds", 10.0), "lock_timeout_seconds", minimum=0.0
    )

    f = _expect_table(data, "filters")
    _check_unknown(
        f,
        {
            "min_context",
            "max_input_price_per_million",
            "max_output_price_per_million",
            "require_tools",
            "require_reasoning",
            "require_parameters",
            "quantizations",
            "include_unavailable",
            "include_providers",
        },
        "filters",
    )
    min_context_raw = f.get("min_context")
    min_context = (
        None
        if min_context_raw is None
        else _expect_int(min_context_raw, "filters.min_context", minimum=0)
    )
    max_input = f.get("max_input_price_per_million")
    max_output = f.get("max_output_price_per_million")
    filters = Filters(
        min_context=min_context,
        max_input_price_per_million=(
            None
            if max_input is None
            else _expect_decimal_price(max_input, "filters.max_input_price_per_million")
        ),
        max_output_price_per_million=(
            None
            if max_output is None
            else _expect_decimal_price(max_output, "filters.max_output_price_per_million")
        ),
        require_tools=_expect_bool(f.get("require_tools", False), "filters.require_tools"),
        require_reasoning=_expect_bool(
            f.get("require_reasoning", False), "filters.require_reasoning"
        ),
        require_parameters=_expect_str_list(
            f.get("require_parameters", []), "filters.require_parameters"
        ),
        quantizations=_expect_str_list(f.get("quantizations", []), "filters.quantizations"),
        include_unavailable=_expect_bool(
            f.get("include_unavailable", False), "filters.include_unavailable"
        ),
        include_providers=_expect_str_list(
            f.get("include_providers", []), "filters.include_providers"
        ),
    )

    c = _expect_table(data, "cost")
    _check_unknown(c, {"input_tokens", "output_tokens"}, "cost")
    cost = CostSettings(
        input_tokens=_expect_int(c.get("input_tokens", 10000), "cost.input_tokens", minimum=0),
        output_tokens=_expect_int(c.get("output_tokens", 2000), "cost.output_tokens", minimum=0),
    )

    r = _expect_table(data, "routing")
    _check_unknown(r, {"allow_fallbacks", "include_auto_variant"}, "routing")
    routing = RoutingSettings(
        allow_fallbacks=_expect_bool(r.get("allow_fallbacks", False), "routing.allow_fallbacks"),
        include_auto_variant=_expect_bool(
            r.get("include_auto_variant", True), "routing.include_auto_variant"
        ),
    )

    ca = _expect_table(data, "cache")
    _check_unknown(ca, {"enabled", "ttl_hours", "allow_stale_updates"}, "cache")
    ttl_hours = _expect_number(ca.get("ttl_hours", 6.0), "cache.ttl_hours", minimum=0.0)
    cache = CacheSettings(
        enabled=_expect_bool(ca.get("enabled", True), "cache.enabled"),
        ttl_seconds=int(round(ttl_hours * 3600)),
        allow_stale_updates=_expect_bool(
            ca.get("allow_stale_updates", False), "cache.allow_stale_updates"
        ),
    )

    n = _expect_table(data, "network")
    _check_unknown(
        n,
        {
            "timeout_seconds",
            "retries",
            "backoff_base_seconds",
            "backoff_max_seconds",
            "max_concurrency",
        },
        "network",
    )
    backoff_base = _expect_number(
        n.get("backoff_base_seconds", 1.0), "network.backoff_base_seconds", minimum=0.0
    )
    backoff_max = _expect_number(
        n.get("backoff_max_seconds", 30.0), "network.backoff_max_seconds", minimum=0.0
    )
    if backoff_max < backoff_base:
        raise SettingsError("network.backoff_max_seconds must be >= network.backoff_base_seconds")
    network = NetworkSettings(
        timeout_seconds=_expect_number(
            n.get("timeout_seconds", 20.0), "network.timeout_seconds", minimum=0.1
        ),
        retries=_expect_int(n.get("retries", 3), "network.retries", minimum=0, maximum=10),
        backoff_base_seconds=backoff_base,
        backoff_max_seconds=backoff_max,
        max_concurrency=_expect_int(
            n.get("max_concurrency", 4), "network.max_concurrency", minimum=1, maximum=32
        ),
    )

    b = _expect_table(data, "backups")
    _check_unknown(b, {"keep", "dir"}, "backups")
    backup_dir_raw = b.get("dir")
    backup_dir = None
    if backup_dir_raw is not None:
        backup_dir = _expect_str(backup_dir_raw, "backups.dir").strip() or None
    backups = BackupSettings(
        keep=_expect_int(b.get("keep", 10), "backups.keep", minimum=1, maximum=1000),
        dir=backup_dir,
    )

    lg = _expect_table(data, "logging")
    _check_unknown(lg, {"level", "file"}, "logging")
    level = _expect_str(lg.get("level", "INFO"), "logging.level").upper()
    if level not in LOG_LEVELS:
        raise SettingsError(f"logging.level must be one of: {', '.join(LOG_LEVELS)}")
    log_file_raw = lg.get("file")
    log_file = None
    if log_file_raw is not None:
        log_file = _expect_str(log_file_raw, "logging.file").strip() or None
    logging_settings = LoggingSettings(level=level, file=log_file)

    sc = _expect_table(data, "schedule")
    _check_unknown(sc, {"time", "task_name"}, "schedule")
    schedule_time = _expect_str(sc.get("time", "08:00"), "schedule.time").strip()
    if not _TIME_RE.match(schedule_time):
        raise SettingsError("schedule.time must be in HH:MM 24-hour format")
    task_name = _expect_str(
        sc.get("task_name", "OpenCodeProviderSync"), "schedule.task_name"
    ).strip()
    if not task_name or any(c in task_name for c in "\r\n\t"):
        raise SettingsError("schedule.task_name must be a non-empty single-line string")
    schedule = ScheduleSettings(time=schedule_time, task_name=task_name)

    return Settings(
        config_path=config_path,
        models=_expect_str_list(data.get("models", []), "models"),
        exclude_models=_expect_str_list(data.get("exclude_models", []), "exclude_models"),
        exclude_providers=_expect_str_list(data.get("exclude_providers", []), "exclude_providers"),
        preferred_providers=_expect_str_list(
            data.get("preferred_providers", []), "preferred_providers"
        ),
        sort=sort,
        allow_new_models=_expect_bool(data.get("allow_new_models", False), "allow_new_models"),
        min_providers=min_providers,
        filters=filters,
        cost=cost,
        routing=routing,
        cache=cache,
        network=network,
        backups=backups,
        logging=logging_settings,
        schedule=schedule,
        lock_timeout_seconds=lock_timeout,
        base_dir=base_dir,
    )


def load_settings(
    path: Path | None = None, *, paths: AppPaths | None = None, explicit: bool | None = None
) -> Settings:
    """Load tool settings from TOML. Missing default file yields defaults."""
    paths = paths or AppPaths.resolve()
    settings_path = path or paths.settings_file
    if explicit is None:
        explicit = path is not None
    if not settings_path.exists():
        if explicit:
            raise SettingsError(f"Settings file not found: {settings_path}")
        return Settings()
    if not settings_path.is_file():
        raise SettingsError(f"Settings path is not a file: {settings_path}")
    try:
        raw = settings_path.read_bytes()
    except OSError as exc:
        raise SettingsError(f"Cannot read settings file {settings_path}: {exc}") from None
    try:
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise SettingsError(f"Settings file is not valid UTF-8: {settings_path}") from None
    except Exception as exc:
        raise SettingsError(f"Invalid TOML in {settings_path}: {exc}") from None
    if not isinstance(data, dict):
        raise SettingsError("Settings root must be a TOML table")
    return parse_settings(data, base_dir=settings_path.parent)


def settings_field_names() -> set[str]:
    return {f.name for f in fields(Settings)}
