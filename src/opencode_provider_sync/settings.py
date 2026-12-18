"""Tool configuration (TOML) with validation and defaults."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .errors import SettingsError
from .paths import AppPaths

try:  # Python 3.11+
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib

SORT_CHOICES = ("name", "input", "output", "request_cost", "priority", "cache_read", "cache_write")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
REASONING_MODES = ("disabled", "fixed", "matrix")
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
UNSUPPORTED_POLICIES = ("skip", "error", "include_unknown")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class UnknownSettingError(SettingsError):
    """One or more unsupported TOML keys together with exact path segments."""

    code = "unknown_setting"

    def __init__(self, message: str, *, paths: tuple[tuple[str, ...], ...]) -> None:
        super().__init__(message)
        self.paths: tuple[tuple[str, ...], ...] = paths
        self.path: tuple[str, ...] = paths[0] if paths else ()

    @property
    def unknown_paths(self) -> tuple[tuple[str, ...], ...]:
        return self.paths


def _escape_basic_key(value: str) -> str:
    escaped: list[str] = []
    for char in value:
        code = ord(char)
        if char == "\\":
            escaped.append("\\\\")
        elif char == '"':
            escaped.append('\\"')
        elif char == "\b":
            escaped.append("\\b")
        elif char == "\t":
            escaped.append("\\t")
        elif char == "\n":
            escaped.append("\\n")
        elif char == "\f":
            escaped.append("\\f")
        elif char == "\r":
            escaped.append("\\r")
        elif code < 0x20 or code == 0x7F:
            escaped.append(f"\\u{code:04X}")
        else:
            escaped.append(char)
    return "".join(escaped)


def format_toml_path(path: tuple[str, ...]) -> str:
    """Render a key path using bare keys where possible and quoted TOML keys otherwise."""

    parts: list[str] = []
    for segment in path:
        if _BARE_KEY_RE.fullmatch(segment):
            parts.append(segment)
        else:
            parts.append(f'"{_escape_basic_key(segment)}"')
    return ".".join(parts)


def _section_label(path: tuple[str, ...]) -> str:
    return "root" if not path else ".".join(path)


@dataclass(frozen=True)
class Filters:
    min_context: int | None = None
    max_input_price_per_million: Decimal | None = None
    max_output_price_per_million: Decimal | None = None
    require_tools: bool = False
    require_reasoning: bool = False
    require_parameters: list[str] = field(default_factory=list)
    quantizations: list[str] = field(default_factory=list)
    min_quantization_bits: int = 0
    allow_unknown_quantization: bool = False
    include_unavailable: bool = False
    include_providers: list[str] = field(default_factory=list)
    include_endpoint_tags: list[str] = field(default_factory=list)
    exclude_endpoint_tags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CostSettings:
    input_tokens: int = 10000
    output_tokens: int = 2000
    cache_read_percent: Decimal = Decimal(0)
    cache_write_percent: Decimal = Decimal(0)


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
    scheduled_max_bytes: int = 1024 * 1024
    scheduled_backup_count: int = 3


@dataclass(frozen=True)
class ScheduleSettings:
    time: str = "08:00"
    task_name: str = "OpenCodeProviderSync"


@dataclass(frozen=True)
class ReasoningSettings:
    mode: str = "disabled"
    default_effort: str = "high"
    efforts: list[str] = field(default_factory=lambda: ["low", "high", "max"])
    unsupported_policy: str = "skip"


@dataclass(frozen=True)
class FiltersOverride:
    min_context: int | None = None
    max_input_price_per_million: Decimal | None = None
    max_output_price_per_million: Decimal | None = None
    require_tools: bool | None = None
    require_reasoning: bool | None = None
    require_parameters: list[str] | None = None
    quantizations: list[str] | None = None
    min_quantization_bits: int | None = None
    allow_unknown_quantization: bool | None = None
    include_unavailable: bool | None = None
    include_providers: list[str] | None = None
    include_endpoint_tags: list[str] | None = None
    exclude_endpoint_tags: list[str] | None = None


@dataclass(frozen=True)
class CostOverride:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_percent: Decimal | None = None
    cache_write_percent: Decimal | None = None


@dataclass(frozen=True)
class RoutingOverride:
    allow_fallbacks: bool | None = None
    include_auto_variant: bool | None = None


@dataclass(frozen=True)
class ReasoningOverride:
    mode: str | None = None
    default_effort: str | None = None
    efforts: list[str] | None = None
    unsupported_policy: str | None = None


@dataclass(frozen=True)
class ModelOverride:
    max_providers: int | None = None
    max_variants: int | None = None
    sort: str | None = None
    exclude_providers: list[str] | None = None
    preferred_providers: list[str] | None = None
    always_include_providers: list[str] | None = None
    filters: FiltersOverride = field(default_factory=FiltersOverride)
    cost: CostOverride = field(default_factory=CostOverride)
    routing: RoutingOverride = field(default_factory=RoutingOverride)
    reasoning: ReasoningOverride = field(default_factory=ReasoningOverride)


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
    max_providers: int = 0
    max_variants: int = 0
    always_include_providers: list[str] = field(default_factory=list)
    filters: Filters = field(default_factory=Filters)
    cost: CostSettings = field(default_factory=CostSettings)
    routing: RoutingSettings = field(default_factory=RoutingSettings)
    reasoning: ReasoningSettings = field(default_factory=ReasoningSettings)
    model_overrides: dict[str, ModelOverride] = field(default_factory=dict)
    cache: CacheSettings = field(default_factory=CacheSettings)
    network: NetworkSettings = field(default_factory=NetworkSettings)
    backups: BackupSettings = field(default_factory=BackupSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    schedule: ScheduleSettings = field(default_factory=ScheduleSettings)
    lock_timeout_seconds: float = 10.0
    base_dir: Path | None = None  # directory of settings file, for relative paths

    def for_model(self, model_key: str, api_model_id: str | None = None) -> Settings:
        """Return effective settings with a matching model override applied.

        List overrides replace the global list (an explicit empty list clears it);
        scalar overrides replace only the fields that are present. Unspecified
        fields inherit the global settings.
        """
        validate_cost_settings(self.cost, "cost")
        override = self.model_override_for(model_key, api_model_id)
        if override is None:
            return self
        filters = self.filters
        if override.filters != FiltersOverride():
            f = override.filters
            filters = Filters(
                min_context=self.filters.min_context if f.min_context is None else f.min_context,
                max_input_price_per_million=(
                    self.filters.max_input_price_per_million
                    if f.max_input_price_per_million is None
                    else f.max_input_price_per_million
                ),
                max_output_price_per_million=(
                    self.filters.max_output_price_per_million
                    if f.max_output_price_per_million is None
                    else f.max_output_price_per_million
                ),
                require_tools=self.filters.require_tools
                if f.require_tools is None
                else f.require_tools,
                require_reasoning=self.filters.require_reasoning
                if f.require_reasoning is None
                else f.require_reasoning,
                require_parameters=list(self.filters.require_parameters)
                if f.require_parameters is None
                else list(f.require_parameters),
                quantizations=list(self.filters.quantizations)
                if f.quantizations is None
                else list(f.quantizations),
                min_quantization_bits=self.filters.min_quantization_bits
                if f.min_quantization_bits is None
                else f.min_quantization_bits,
                allow_unknown_quantization=self.filters.allow_unknown_quantization
                if f.allow_unknown_quantization is None
                else f.allow_unknown_quantization,
                include_unavailable=self.filters.include_unavailable
                if f.include_unavailable is None
                else f.include_unavailable,
                include_providers=list(self.filters.include_providers)
                if f.include_providers is None
                else list(f.include_providers),
                include_endpoint_tags=list(self.filters.include_endpoint_tags)
                if f.include_endpoint_tags is None
                else list(f.include_endpoint_tags),
                exclude_endpoint_tags=list(self.filters.exclude_endpoint_tags)
                if f.exclude_endpoint_tags is None
                else list(f.exclude_endpoint_tags),
            )
        cost = CostSettings(
            input_tokens=self.cost.input_tokens
            if override.cost.input_tokens is None
            else override.cost.input_tokens,
            output_tokens=self.cost.output_tokens
            if override.cost.output_tokens is None
            else override.cost.output_tokens,
            cache_read_percent=self.cost.cache_read_percent
            if override.cost.cache_read_percent is None
            else override.cost.cache_read_percent,
            cache_write_percent=self.cost.cache_write_percent
            if override.cost.cache_write_percent is None
            else override.cost.cache_write_percent,
        )
        validate_cost_settings(cost, "cost")
        routing = RoutingSettings(
            allow_fallbacks=self.routing.allow_fallbacks
            if override.routing.allow_fallbacks is None
            else override.routing.allow_fallbacks,
            include_auto_variant=self.routing.include_auto_variant
            if override.routing.include_auto_variant is None
            else override.routing.include_auto_variant,
        )
        reasoning = ReasoningSettings(
            mode=self.reasoning.mode
            if override.reasoning.mode is None
            else override.reasoning.mode,
            default_effort=self.reasoning.default_effort
            if override.reasoning.default_effort is None
            else override.reasoning.default_effort,
            efforts=list(self.reasoning.efforts)
            if override.reasoning.efforts is None
            else list(override.reasoning.efforts),
            unsupported_policy=self.reasoning.unsupported_policy
            if override.reasoning.unsupported_policy is None
            else override.reasoning.unsupported_policy,
        )
        validate_reasoning_settings(reasoning)
        effective = Settings(
            config_path=self.config_path,
            models=list(self.models),
            exclude_models=list(self.exclude_models),
            exclude_providers=list(self.exclude_providers)
            if override.exclude_providers is None
            else list(override.exclude_providers),
            preferred_providers=list(self.preferred_providers)
            if override.preferred_providers is None
            else list(override.preferred_providers),
            sort=self.sort if override.sort is None else override.sort,
            allow_new_models=self.allow_new_models,
            min_providers=self.min_providers,
            max_providers=self.max_providers
            if override.max_providers is None
            else override.max_providers,
            max_variants=self.max_variants
            if override.max_variants is None
            else override.max_variants,
            always_include_providers=list(self.always_include_providers)
            if override.always_include_providers is None
            else list(override.always_include_providers),
            filters=filters,
            cost=cost,
            routing=routing,
            reasoning=reasoning,
            model_overrides={},
            cache=self.cache,
            network=self.network,
            backups=self.backups,
            logging=self.logging,
            schedule=self.schedule,
            lock_timeout_seconds=self.lock_timeout_seconds,
            base_dir=self.base_dir,
        )
        return effective

    def model_override_for(
        self, model_key: str, api_model_id: str | None = None
    ) -> ModelOverride | None:
        keys: list[str] = []
        for key in (model_key, api_model_id):
            if key and key in self.model_overrides and key not in keys:
                keys.append(key)
        if len(keys) > 1:
            raise SettingsError(
                f"model_overrides has conflicting entries for {keys[0]!r} and {keys[1]!r}"
            )
        if not keys:
            return None
        return self.model_overrides[keys[0]]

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


def _expect_percent(value: Any, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError(f"{name} must be a finite number between 0 and 100")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise SettingsError(f"{name} must be a finite number between 0 and 100") from None
    if not result.is_finite() or result < 0 or result > 100:
        raise SettingsError(f"{name} must be between 0 and 100")
    return result


def validate_cost_settings(cost: CostSettings, name: str = "cost") -> None:
    for field_name, value in (
        ("cache_read_percent", cost.cache_read_percent),
        ("cache_write_percent", cost.cache_write_percent),
    ):
        if not isinstance(value, Decimal) or not value.is_finite() or value < 0 or value > 100:
            raise SettingsError(f"{name}.{field_name} must be between 0 and 100")
    if cost.cache_read_percent + cost.cache_write_percent > 100:
        raise SettingsError(
            f"{name}.cache_read_percent + {name}.cache_write_percent must be <= 100"
        )


def _parse_effort(value: Any, name: str) -> str:
    text = _expect_str(value, name).strip().casefold()
    if text not in REASONING_EFFORTS:
        raise SettingsError(f"{name} must be one of: {', '.join(REASONING_EFFORTS)}")
    return text


def _parse_efforts(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise SettingsError(f"{name} must be a list of strings")
    result: list[str] = []
    for item in value:
        effort = _parse_effort(item, name)
        if effort not in result:
            result.append(effort)
    if not result:
        raise SettingsError(f"{name} must contain at least one effort")
    return result


def validate_reasoning_settings(reasoning: ReasoningSettings) -> None:
    if reasoning.mode not in REASONING_MODES:
        raise SettingsError(f"reasoning.mode must be one of: {', '.join(REASONING_MODES)}")
    if reasoning.default_effort not in REASONING_EFFORTS:
        raise SettingsError(
            f"reasoning.default_effort must be one of: {', '.join(REASONING_EFFORTS)}"
        )
    if reasoning.unsupported_policy not in UNSUPPORTED_POLICIES:
        raise SettingsError(
            "reasoning.unsupported_policy must be one of: " + ", ".join(UNSUPPORTED_POLICIES)
        )
    if not reasoning.efforts:
        raise SettingsError("reasoning.efforts must contain at least one effort")
    for effort in reasoning.efforts:
        if effort not in REASONING_EFFORTS:
            raise SettingsError(
                f"reasoning.efforts values must be one of: {', '.join(REASONING_EFFORTS)}"
            )


def _parse_reasoning_section(
    data: Mapping[str, Any], path: tuple[str, ...] = ("reasoning",)
) -> ReasoningSettings:
    section = _section_label(path)
    _check_unknown(data, {"mode", "default_effort", "efforts", "unsupported_policy"}, path)
    mode = _expect_str(data.get("mode", "disabled"), f"{section}.mode").strip().casefold()
    if mode not in REASONING_MODES:
        raise SettingsError(f"{section}.mode must be one of: {', '.join(REASONING_MODES)}")
    default_effort = _parse_effort(data.get("default_effort", "high"), f"{section}.default_effort")
    efforts = (
        _parse_efforts(data["efforts"], f"{section}.efforts")
        if "efforts" in data
        else ["low", "high", "max"]
    )
    policy = (
        _expect_str(data.get("unsupported_policy", "skip"), f"{section}.unsupported_policy")
        .strip()
        .casefold()
    )
    if policy not in UNSUPPORTED_POLICIES:
        raise SettingsError(
            f"{section}.unsupported_policy must be one of: {', '.join(UNSUPPORTED_POLICIES)}"
        )
    result = ReasoningSettings(
        mode=mode,
        default_effort=default_effort,
        efforts=efforts,
        unsupported_policy=policy,
    )
    validate_reasoning_settings(result)
    return result


def _parse_reasoning_override(data: Mapping[str, Any], path: tuple[str, ...]) -> ReasoningOverride:
    prefix = _section_label(path)
    _check_unknown(data, {"mode", "default_effort", "efforts", "unsupported_policy"}, path)
    mode: str | None = None
    if "mode" in data:
        mode = _expect_str(data["mode"], f"{prefix}.mode").strip().casefold()
        if mode not in REASONING_MODES:
            raise SettingsError(f"{prefix}.mode must be one of: {', '.join(REASONING_MODES)}")
    default_effort: str | None = None
    if "default_effort" in data:
        default_effort = _parse_effort(data["default_effort"], f"{prefix}.default_effort")
    efforts: list[str] | None = None
    if "efforts" in data:
        efforts = _parse_efforts(data["efforts"], f"{prefix}.efforts")
    policy: str | None = None
    if "unsupported_policy" in data:
        policy = (
            _expect_str(data["unsupported_policy"], f"{prefix}.unsupported_policy")
            .strip()
            .casefold()
        )
        if policy not in UNSUPPORTED_POLICIES:
            raise SettingsError(
                f"{prefix}.unsupported_policy must be one of: " + ", ".join(UNSUPPORTED_POLICIES)
            )
    return ReasoningOverride(
        mode=mode,
        default_effort=default_effort,
        efforts=efforts,
        unsupported_policy=policy,
    )


def _parse_filters_override(data: Mapping[str, Any], path: tuple[str, ...]) -> FiltersOverride:
    prefix = _section_label(path)
    _check_unknown(
        data,
        {
            "min_context",
            "max_input_price_per_million",
            "max_output_price_per_million",
            "require_tools",
            "require_reasoning",
            "require_parameters",
            "quantizations",
            "min_quantization_bits",
            "allow_unknown_quantization",
            "include_unavailable",
            "include_providers",
            "include_endpoint_tags",
            "exclude_endpoint_tags",
        },
        path,
    )
    min_context = (
        _expect_int(data["min_context"], f"{prefix}.min_context", minimum=0)
        if "min_context" in data
        else None
    )
    max_input = (
        _expect_decimal_price(
            data["max_input_price_per_million"], f"{prefix}.max_input_price_per_million"
        )
        if "max_input_price_per_million" in data
        else None
    )
    max_output = (
        _expect_decimal_price(
            data["max_output_price_per_million"],
            f"{prefix}.max_output_price_per_million",
        )
        if "max_output_price_per_million" in data
        else None
    )
    return FiltersOverride(
        min_context=min_context,
        max_input_price_per_million=max_input,
        max_output_price_per_million=max_output,
        require_tools=(
            _expect_bool(data["require_tools"], f"{prefix}.require_tools")
            if "require_tools" in data
            else None
        ),
        require_reasoning=(
            _expect_bool(data["require_reasoning"], f"{prefix}.require_reasoning")
            if "require_reasoning" in data
            else None
        ),
        require_parameters=(
            _expect_str_list(data["require_parameters"], f"{prefix}.require_parameters")
            if "require_parameters" in data
            else None
        ),
        quantizations=(
            _expect_str_list(data["quantizations"], f"{prefix}.quantizations")
            if "quantizations" in data
            else None
        ),
        min_quantization_bits=(
            _expect_int(
                data["min_quantization_bits"],
                f"{prefix}.min_quantization_bits",
                minimum=0,
            )
            if "min_quantization_bits" in data
            else None
        ),
        allow_unknown_quantization=(
            _expect_bool(
                data["allow_unknown_quantization"],
                f"{prefix}.allow_unknown_quantization",
            )
            if "allow_unknown_quantization" in data
            else None
        ),
        include_unavailable=(
            _expect_bool(data["include_unavailable"], f"{prefix}.include_unavailable")
            if "include_unavailable" in data
            else None
        ),
        include_providers=(
            _expect_str_list(data["include_providers"], f"{prefix}.include_providers")
            if "include_providers" in data
            else None
        ),
        include_endpoint_tags=(
            _expect_str_list(data["include_endpoint_tags"], f"{prefix}.include_endpoint_tags")
            if "include_endpoint_tags" in data
            else None
        ),
        exclude_endpoint_tags=(
            _expect_str_list(data["exclude_endpoint_tags"], f"{prefix}.exclude_endpoint_tags")
            if "exclude_endpoint_tags" in data
            else None
        ),
    )


def _parse_model_overrides(raw: Any) -> dict[str, ModelOverride]:
    if not isinstance(raw, dict):
        raise SettingsError("model_overrides must be a TOML table")
    result: dict[str, ModelOverride] = {}
    allowed = {
        "max_providers",
        "max_variants",
        "sort",
        "include_providers",
        "exclude_providers",
        "preferred_providers",
        "always_include_providers",
        "filters",
        "cost",
        "routing",
        "reasoning",
    }
    for raw_key, raw_value in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise SettingsError("model_overrides keys must be non-empty strings")
        key = raw_key.strip()
        if any(ch in key for ch in "\r\n\t"):
            raise SettingsError("model_overrides keys must be single-line model ids")
        prefix = f"model_overrides.{key}"
        override_path = ("model_overrides", raw_key)
        if not isinstance(raw_value, dict):
            raise SettingsError(f"{prefix} must be a TOML table")
        _check_unknown(raw_value, allowed, override_path)

        sort: str | None = None
        if "sort" in raw_value:
            sort = _expect_str(raw_value["sort"], f"{prefix}.sort")
            if sort not in SORT_CHOICES:
                raise SettingsError(f"{prefix}.sort must be one of: {', '.join(SORT_CHOICES)}")
        max_providers = (
            _expect_int(
                raw_value["max_providers"], f"{prefix}.max_providers", minimum=0, maximum=1000
            )
            if "max_providers" in raw_value
            else None
        )
        max_variants = (
            _expect_int(
                raw_value["max_variants"], f"{prefix}.max_variants", minimum=0, maximum=10000
            )
            if "max_variants" in raw_value
            else None
        )
        include_root: list[str] | None = None
        if "include_providers" in raw_value:
            include_root = _expect_str_list(
                raw_value["include_providers"], f"{prefix}.include_providers"
            )
        filters_data = raw_value.get("filters", {})
        if not isinstance(filters_data, dict):
            raise SettingsError(f"{prefix}.filters must be a TOML table")
        filters_override = _parse_filters_override(filters_data, override_path + ("filters",))
        if include_root is not None:
            if filters_override.include_providers is not None:
                raise SettingsError(
                    f"{prefix}: include_providers cannot be set both at the top level and under filters"
                )
            filters_override = replace(filters_override, include_providers=include_root)

        cost_data = raw_value.get("cost", {})
        if not isinstance(cost_data, dict):
            raise SettingsError(f"{prefix}.cost must be a TOML table")
        _check_unknown(
            cost_data,
            {"input_tokens", "output_tokens", "cache_read_percent", "cache_write_percent"},
            override_path + ("cost",),
        )
        cost_override = CostOverride(
            input_tokens=(
                _expect_int(cost_data["input_tokens"], f"{prefix}.cost.input_tokens", minimum=0)
                if "input_tokens" in cost_data
                else None
            ),
            output_tokens=(
                _expect_int(cost_data["output_tokens"], f"{prefix}.cost.output_tokens", minimum=0)
                if "output_tokens" in cost_data
                else None
            ),
            cache_read_percent=(
                _expect_percent(
                    cost_data["cache_read_percent"], f"{prefix}.cost.cache_read_percent"
                )
                if "cache_read_percent" in cost_data
                else None
            ),
            cache_write_percent=(
                _expect_percent(
                    cost_data["cache_write_percent"], f"{prefix}.cost.cache_write_percent"
                )
                if "cache_write_percent" in cost_data
                else None
            ),
        )

        routing_data = raw_value.get("routing", {})
        if not isinstance(routing_data, dict):
            raise SettingsError(f"{prefix}.routing must be a TOML table")
        _check_unknown(
            routing_data,
            {"allow_fallbacks", "include_auto_variant"},
            override_path + ("routing",),
        )
        routing_override = RoutingOverride(
            allow_fallbacks=(
                _expect_bool(routing_data["allow_fallbacks"], f"{prefix}.routing.allow_fallbacks")
                if "allow_fallbacks" in routing_data
                else None
            ),
            include_auto_variant=(
                _expect_bool(
                    routing_data["include_auto_variant"],
                    f"{prefix}.routing.include_auto_variant",
                )
                if "include_auto_variant" in routing_data
                else None
            ),
        )

        reasoning_data = raw_value.get("reasoning", {})
        if not isinstance(reasoning_data, dict):
            raise SettingsError(f"{prefix}.reasoning must be a TOML table")
        reasoning_override = _parse_reasoning_override(
            reasoning_data, override_path + ("reasoning",)
        )

        result[key] = ModelOverride(
            max_providers=max_providers,
            max_variants=max_variants,
            sort=sort,
            exclude_providers=(
                _expect_str_list(raw_value["exclude_providers"], f"{prefix}.exclude_providers")
                if "exclude_providers" in raw_value
                else None
            ),
            preferred_providers=(
                _expect_str_list(raw_value["preferred_providers"], f"{prefix}.preferred_providers")
                if "preferred_providers" in raw_value
                else None
            ),
            always_include_providers=(
                _expect_str_list(
                    raw_value["always_include_providers"],
                    f"{prefix}.always_include_providers",
                )
                if "always_include_providers" in raw_value
                else None
            ),
            filters=filters_override,
            cost=cost_override,
            routing=routing_override,
            reasoning=reasoning_override,
        )
    return result


def _check_unknown(mapping: Mapping[str, Any], allowed: set[str], path: tuple[str, ...]) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        section = _section_label(path)
        message = f"Unknown setting(s) in [{section}]: {', '.join(unknown)}"
        raise UnknownSettingError(message, paths=tuple(path + (key,) for key in unknown))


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
        "max_providers",
        "max_variants",
        "always_include_providers",
        "lock_timeout_seconds",
        "filters",
        "cost",
        "routing",
        "reasoning",
        "model_overrides",
        "cache",
        "network",
        "backups",
        "logging",
        "schedule",
    }
    _check_unknown(data, top_allowed, ())

    config_path_raw = data.get("config_path", "")
    config_path_str = _expect_str(config_path_raw, "config_path").strip()
    config_path = config_path_str or None

    sort = _expect_str(data.get("sort", "request_cost"), "sort")
    if sort not in SORT_CHOICES:
        raise SettingsError(f"sort must be one of: {', '.join(SORT_CHOICES)}")

    min_providers = _expect_int(
        data.get("min_providers", 2), "min_providers", minimum=1, maximum=100
    )
    max_providers = _expect_int(
        data.get("max_providers", 0), "max_providers", minimum=0, maximum=1000
    )
    max_variants = _expect_int(
        data.get("max_variants", 0), "max_variants", minimum=0, maximum=10000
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
            "min_quantization_bits",
            "allow_unknown_quantization",
            "include_unavailable",
            "include_providers",
            "include_endpoint_tags",
            "exclude_endpoint_tags",
        },
        ("filters",),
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
        min_quantization_bits=_expect_int(
            f.get("min_quantization_bits", 0),
            "filters.min_quantization_bits",
            minimum=0,
        ),
        allow_unknown_quantization=_expect_bool(
            f.get("allow_unknown_quantization", False),
            "filters.allow_unknown_quantization",
        ),
        include_unavailable=_expect_bool(
            f.get("include_unavailable", False), "filters.include_unavailable"
        ),
        include_providers=_expect_str_list(
            f.get("include_providers", []), "filters.include_providers"
        ),
        include_endpoint_tags=_expect_str_list(
            f.get("include_endpoint_tags", []), "filters.include_endpoint_tags"
        ),
        exclude_endpoint_tags=_expect_str_list(
            f.get("exclude_endpoint_tags", []), "filters.exclude_endpoint_tags"
        ),
    )

    c = _expect_table(data, "cost")
    _check_unknown(
        c,
        {"input_tokens", "output_tokens", "cache_read_percent", "cache_write_percent"},
        ("cost",),
    )
    cost = CostSettings(
        input_tokens=_expect_int(c.get("input_tokens", 10000), "cost.input_tokens", minimum=0),
        output_tokens=_expect_int(c.get("output_tokens", 2000), "cost.output_tokens", minimum=0),
        cache_read_percent=_expect_percent(
            c.get("cache_read_percent", 0), "cost.cache_read_percent"
        ),
        cache_write_percent=_expect_percent(
            c.get("cache_write_percent", 0), "cost.cache_write_percent"
        ),
    )
    validate_cost_settings(cost, "cost")

    r = _expect_table(data, "routing")
    _check_unknown(r, {"allow_fallbacks", "include_auto_variant"}, ("routing",))
    routing = RoutingSettings(
        allow_fallbacks=_expect_bool(r.get("allow_fallbacks", False), "routing.allow_fallbacks"),
        include_auto_variant=_expect_bool(
            r.get("include_auto_variant", True), "routing.include_auto_variant"
        ),
    )

    reasoning = _parse_reasoning_section(_expect_table(data, "reasoning"), ("reasoning",))
    model_overrides = _parse_model_overrides(data.get("model_overrides", {}))
    for override_key, override in model_overrides.items():
        merged_cost = CostSettings(
            input_tokens=cost.input_tokens
            if override.cost.input_tokens is None
            else override.cost.input_tokens,
            output_tokens=cost.output_tokens
            if override.cost.output_tokens is None
            else override.cost.output_tokens,
            cache_read_percent=cost.cache_read_percent
            if override.cost.cache_read_percent is None
            else override.cost.cache_read_percent,
            cache_write_percent=cost.cache_write_percent
            if override.cost.cache_write_percent is None
            else override.cost.cache_write_percent,
        )
        validate_cost_settings(merged_cost, f"model_overrides.{override_key}.cost")

    ca = _expect_table(data, "cache")
    _check_unknown(ca, {"enabled", "ttl_hours", "allow_stale_updates"}, ("cache",))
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
        ("network",),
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
    _check_unknown(b, {"keep", "dir"}, ("backups",))
    backup_dir_raw = b.get("dir")
    backup_dir = None
    if backup_dir_raw is not None:
        backup_dir = _expect_str(backup_dir_raw, "backups.dir").strip() or None
    backups = BackupSettings(
        keep=_expect_int(b.get("keep", 10), "backups.keep", minimum=1, maximum=1000),
        dir=backup_dir,
    )

    lg = _expect_table(data, "logging")
    _check_unknown(
        lg,
        {"level", "file", "scheduled_max_bytes", "scheduled_backup_count"},
        ("logging",),
    )
    level = _expect_str(lg.get("level", "INFO"), "logging.level").upper()
    if level not in LOG_LEVELS:
        raise SettingsError(f"logging.level must be one of: {', '.join(LOG_LEVELS)}")
    log_file_raw = lg.get("file")
    log_file = None
    if log_file_raw is not None:
        log_file = _expect_str(log_file_raw, "logging.file").strip() or None
    logging_settings = LoggingSettings(
        level=level,
        file=log_file,
        scheduled_max_bytes=_expect_int(
            lg.get("scheduled_max_bytes", 1024 * 1024),
            "logging.scheduled_max_bytes",
            minimum=1,
            maximum=1024 * 1024 * 1024,
        ),
        scheduled_backup_count=_expect_int(
            lg.get("scheduled_backup_count", 3),
            "logging.scheduled_backup_count",
            minimum=0,
            maximum=100,
        ),
    )

    sc = _expect_table(data, "schedule")
    _check_unknown(sc, {"time", "task_name"}, ("schedule",))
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
        max_providers=max_providers,
        max_variants=max_variants,
        always_include_providers=_expect_str_list(
            data.get("always_include_providers", []), "always_include_providers"
        ),
        filters=filters,
        cost=cost,
        routing=routing,
        reasoning=reasoning,
        model_overrides=model_overrides,
        cache=cache,
        network=network,
        backups=backups,
        logging=logging_settings,
        schedule=schedule,
        lock_timeout_seconds=lock_timeout,
        base_dir=base_dir,
    )


def parse_settings_bytes(raw: bytes, *, base_dir: Path, source: Path | None = None) -> Settings:
    """Parse and validate TOML settings bytes using the single shared validator."""
    label = str(source) if source is not None else "settings file"
    try:
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise SettingsError(f"Settings file is not valid UTF-8: {label}") from None
    except Exception as exc:
        raise SettingsError(f"Invalid TOML in {label}: {exc}") from None
    if not isinstance(data, dict):
        raise SettingsError("Settings root must be a TOML table")
    return parse_settings(data, base_dir=base_dir)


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
    return parse_settings_bytes(raw, base_dir=settings_path.parent, source=settings_path)


def settings_field_names() -> set[str]:
    return {f.name for f in fields(Settings)}
