"""Read-only service layer shared by the CLI and future GUI.

This module contains value DTOs and functions for inspecting a target,
building a client, reading the model catalog and computing an endpoint
selection plan. It must not import the CLI, update engine or GUI.
"""

from __future__ import annotations

import copy
import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, cast

from .api import FetchResult, OpenRouterClient
from .cache import ApiCache
from .config import ConfigDocument, VariantItemInfo, check_config_structure
from .errors import ConfigError, ToolError
from .jsonc import semantic_equal
from .logging_utils import safe_display_text
from .paths import AppPaths, normalize_target_path
from .providers import (
    ModelInfo,
    ProviderEndpoint,
    clean_endpoint_tags,
    sort_value_unavailable_for_all,
)
from .selection import SelectionPlan, plan_selection
from .settings import Settings
from .state import ModelRecord, StateStore, TargetState, VariantRecord
from .transaction import FileSnapshot


class Client(Protocol):
    """Minimal API client surface used by services and tests."""

    def get_models(self, *, allow_stale: bool = True) -> FetchResult[list[ModelInfo]]: ...

    def get_endpoints(
        self, model_id: str, *, allow_stale: bool = False
    ) -> FetchResult[list[ProviderEndpoint]]: ...


@dataclass(frozen=True)
class Issue:
    """Safe, structured diagnostic for display and programmatic decisions."""

    code: str
    severity: str
    message: str
    model_key: str | None = None
    tag: str | None = None
    field: str | None = None
    line: int | None = None
    column: int | None = None
    params: tuple[tuple[str, str], ...] = ()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class FileVersion:
    """Content identity of one input file; mtime is never part of equality."""

    normalized_path: str
    exists: bool
    sha256: str

    @classmethod
    def from_bytes(cls, path: str | Path, data: bytes, *, exists: bool = True) -> FileVersion:
        return cls(normalize_target_path(path), exists, _sha256_hex(data))

    @classmethod
    def from_snapshot(cls, path: str | Path, snapshot: FileSnapshot) -> FileVersion:
        return cls.from_bytes(path, snapshot.data, exists=snapshot.exists)

    @classmethod
    def from_path(cls, path: str | Path) -> FileVersion:
        p = Path(path)
        if not p.exists():
            return cls.from_bytes(p, b"", exists=False)
        if not p.is_file():
            raise ToolError(f"Path is not a file: {p}")
        return cls.from_bytes(p, p.read_bytes(), exists=True)


@dataclass(frozen=True)
class ModelRef:
    """A model configured in OpenCode or referenced by a model selector."""

    key: str
    api_id: str
    origin: str  # v2 | legacy | reference | catalog


@dataclass(frozen=True)
class TargetInfo:
    """Read-only overview of an OpenCode configuration target."""

    path: Path
    exists: bool
    valid: bool | None
    encoding: str | None
    model_refs: tuple[ModelRef, ...]
    variant_count: int
    state_record_count: int
    state_updated_at: str | None
    cache_stats: dict[str, int]
    issues: tuple[Issue, ...]
    legacy_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunOverrides:
    """Explicit run-level overrides applied after per-model settings inheritance."""

    sort: str | None = None
    exclude_providers: tuple[str, ...] = ()
    min_quantization_bits: int | None = None
    allow_unknown_quantization: bool | None = None
    include_endpoint_tags: tuple[str, ...] | None = None
    exclude_endpoint_tags: tuple[str, ...] | None = None


def configured_models(doc: ConfigDocument) -> tuple[ModelRef, ...]:
    """Return configured models in the same order/dedup as update selection."""
    refs: list[ModelRef] = []
    seen_keys: set[str] = set()
    for key, model_cfg in doc.openrouter_models_v2().items():
        raw_model_id = model_cfg.get("modelID")
        api_id = (
            raw_model_id.strip() if isinstance(raw_model_id, str) and raw_model_id.strip() else key
        )
        refs.append(ModelRef(key=key, api_id=api_id, origin="v2"))
        seen_keys.add(key)
    for key in doc.openrouter_models_legacy():
        if key not in seen_keys:
            refs.append(ModelRef(key=key, api_id=key, origin="legacy"))
            seen_keys.add(key)
    known_api_ids = {ref.api_id for ref in refs}
    for api_id in doc.openrouter_model_references():
        if api_id in known_api_ids or api_id in seen_keys:
            # A configured key must never be replaced by a selector reference.
            continue
        refs.append(ModelRef(key=api_id, api_id=api_id, origin="reference"))
        seen_keys.add(api_id)
        known_api_ids.add(api_id)
    return tuple(refs)


def confirmed_variant_record(record: VariantRecord | None, item: VariantItemInfo) -> bool:
    """R1 ownership confirmation for one configured variant."""
    return (
        record is not None
        and item.id is not None
        and record.spec.get("id") == item.id
        and semantic_equal(record.spec, item.data)
    )


def confirmed_managed_ids(
    api_id: str,
    state_model: ModelRecord | None,
    items: Sequence[VariantItemInfo],
) -> set[str]:
    """Return variant ids confirmed by R1 ownership for one model side."""
    if state_model is None or state_model.api_model_id != api_id:
        return set()
    id_counts: dict[str, int] = {}
    for item in items:
        if item.id is not None:
            id_counts[item.id] = id_counts.get(item.id, 0) + 1
    owned: set[str] = set()
    for item in items:
        if item.id is None or id_counts.get(item.id, 0) > 1:
            continue
        if confirmed_variant_record(state_model.variants.get(item.id), item):
            owned.add(item.id)
    return owned


def confirmed_managed_variants(
    doc: ConfigDocument, state: TargetState
) -> dict[str, frozenset[str]]:
    """Build per-model ownership evidence for diff projection from config and state."""
    evidence: dict[str, frozenset[str]] = {}
    for model_key, model_cfg in doc.openrouter_models_v2().items():
        raw_model_id = model_cfg.get("modelID")
        api_id = (
            raw_model_id.strip()
            if isinstance(raw_model_id, str) and raw_model_id.strip()
            else model_key
        )
        info = doc.get_variant_info(model_key)
        if info.model_exists and info.variants_present and not info.variants_is_array:
            continue
        owned = confirmed_managed_ids(api_id, state.models.get(model_key), info.items)
        if owned:
            evidence[model_key] = frozenset(owned)
    return evidence


def effective_settings(
    settings: Settings,
    key: str,
    api_id: str,
    overrides: RunOverrides,
) -> Settings:
    """Resolve inherited settings, then apply explicit run overrides once."""
    base = copy.deepcopy(settings.for_model(key, api_id))
    updates: dict[str, Any] = {}
    if overrides.sort is not None:
        updates["sort"] = overrides.sort
    if overrides.exclude_providers:
        updates["exclude_providers"] = list(base.exclude_providers) + list(
            overrides.exclude_providers
        )
    filters = base.filters
    filters_changed = False
    if overrides.min_quantization_bits is not None:
        filters = replace(filters, min_quantization_bits=overrides.min_quantization_bits)
        filters_changed = True
    if overrides.allow_unknown_quantization is not None:
        filters = replace(
            filters,
            allow_unknown_quantization=overrides.allow_unknown_quantization,
        )
        filters_changed = True
    if overrides.include_endpoint_tags is not None:
        filters = replace(
            filters,
            include_endpoint_tags=clean_endpoint_tags(overrides.include_endpoint_tags),
        )
        filters_changed = True
    if overrides.exclude_endpoint_tags is not None:
        filters = replace(
            filters,
            exclude_endpoint_tags=clean_endpoint_tags(overrides.exclude_endpoint_tags),
        )
        filters_changed = True
    if filters_changed:
        updates["filters"] = filters
    if not updates:
        return base
    return replace(base, **updates)


def make_client(
    settings: Settings,
    paths: AppPaths,
    *,
    offline: bool,
    no_cache: bool,
    dry_run: bool,
    refresh: bool = False,
    logger: logging.Logger | None = None,
    client_factory: Callable[..., Any] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> OpenRouterClient:
    """Build the shared OpenRouter client with cache/offline/refresh policy."""
    if offline and refresh:
        raise ToolError("--offline cannot be combined with --refresh")
    cache = ApiCache(
        paths.cache_dir,
        ttl_seconds=settings.cache.ttl_seconds,
        enabled=settings.cache.enabled and not no_cache,
        logger=logger,
    )
    factory: Callable[..., Any] = client_factory or OpenRouterClient
    kwargs: dict[str, Any] = {
        "offline": offline,
        "no_cache": no_cache or not settings.cache.enabled,
        "dry_run": dry_run,
        "refresh": refresh,
        "logger": logger,
    }
    if cancelled is not None:
        kwargs["cancelled"] = cancelled
    return cast(OpenRouterClient, factory(settings, cache, **kwargs))


def catalog(client: Client, *, allow_stale: bool) -> FetchResult[list[ModelInfo]]:
    """Fetch the OpenRouter model catalog preserving source/freshness metadata."""
    return client.get_models(allow_stale=allow_stale)


def inspect_providers(
    ref: ModelRef,
    effective: Settings,
    endpoints: FetchResult[list[ProviderEndpoint]],
    model: ModelInfo | None,
    *,
    listing: bool = False,
) -> SelectionPlan:
    """Build a selection plan; only list views relax min_providers to 1."""
    plan_settings = replace(effective, min_providers=1) if listing else effective
    plan = plan_selection(
        endpoints.data,
        plan_settings,
        model_key=ref.key,
        model_reasoning=model.reasoning if model is not None else None,
    )
    unavailable = sort_value_unavailable_for_all(
        plan.sorted_eligible, plan_settings.sort, plan_settings.cost
    )
    if unavailable is not None:
        plan.warnings.append(
            f"Model {ref.key}: {unavailable} is unavailable for all endpoints; "
            "using deterministic name order"
        )
    return plan


def inspect_target(target: Path, settings: Settings, paths: AppPaths) -> TargetInfo:
    """Inspect a configuration target without writing any file."""
    target_path = Path(target).expanduser().absolute()
    issues: list[Issue] = []
    doc: ConfigDocument | None = None
    encoding: str | None = None
    valid: bool | None = None
    try:
        doc = ConfigDocument.load(target_path, strict=False)
    except ConfigError as exc:
        valid = False
        issues.append(
            Issue(
                code="config_invalid",
                severity="error",
                message=safe_display_text(str(exc)),
                field="configuration",
            )
        )
    if doc is not None and doc.exists:
        encoding = doc.encoding
        problems = check_config_structure(doc.data)
        if problems:
            valid = False
            for problem in problems:
                issues.append(
                    Issue(
                        code="config_structure",
                        severity="error",
                        message=safe_display_text(problem),
                        field="configuration",
                    )
                )
        else:
            valid = True

    model_refs: tuple[ModelRef, ...] = ()
    variant_count = 0
    legacy_models: tuple[str, ...] = ()
    if doc is not None and doc.exists:
        model_refs = configured_models(doc)
        variant_count = sum(
            len(cfg.get("variants", []))
            for cfg in doc.openrouter_models_v2().values()
            if isinstance(cfg.get("variants"), list)
        )
        legacy_models = tuple(doc.has_legacy_provider_variants())

    store = StateStore(paths, target_path)
    state, state_warnings = store.load()
    for warning in state_warnings:
        issues.append(
            Issue(
                code="state_warning",
                severity="warning",
                message=safe_display_text(warning),
                field="state",
            )
        )
    state_record_count = sum(len(model.variants) for model in state.models.values())

    cache_stats: dict[str, int] = {"entries": 0, "fresh": 0, "stale": 0}
    try:
        raw_stats = ApiCache(
            paths.cache_dir,
            ttl_seconds=settings.cache.ttl_seconds,
            enabled=settings.cache.enabled,
        ).stats()
        cache_stats = {str(key): int(value) for key, value in raw_stats.items()}
    except OSError as exc:
        issues.append(
            Issue(
                code="cache_stats_error",
                severity="warning",
                message=safe_display_text(f"Cannot read API cache statistics: {exc}"),
                field="cache",
            )
        )

    return TargetInfo(
        path=target_path,
        exists=target_path.exists(),
        valid=valid,
        encoding=encoding,
        model_refs=model_refs,
        variant_count=variant_count,
        state_record_count=state_record_count,
        state_updated_at=state.updated_at,
        cache_stats=cache_stats,
        issues=tuple(issues),
        legacy_models=legacy_models,
    )
