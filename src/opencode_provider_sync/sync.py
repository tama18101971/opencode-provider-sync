"""Update orchestration: selection, fetching, ownership, dry-run, backup, atomic write."""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, fields, is_dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from . import services
from .api import (
    FetchResult,
    MetadataIssue,
    ModelInfo,
    OpenRouterClient,
    failure_reason_code,
    validate_model_id,
)
from .backup import BackupManager
from .config import SCHEMA_URL, ConfigDocument, VariantItemInfo
from .errors import (
    ConfigError,
    EmptyEndpointsError,
    LockError,
    ModelNotFoundError,
    OperationCancelled,
    PlanChanged,
    SettingsError,
    StateError,
    ToolError,
    TransactionError,
)
from .logging_utils import make_redacted_diff as _safe_redacted_diff
from .logging_utils import make_redacted_diff_with_ownership as _safe_redacted_diff_with_ownership
from .logging_utils import safe_display_text, validate_target_path
from .paths import AppPaths, normalize_target_path
from .providers import (
    ModelReasoning,
    ProviderEndpoint,
    missing_endpoint_tag_warnings,
    sort_value_unavailable_for_all,
)
from .recovery import (
    CommitResult,
    RecoveryRequiredError,
    _effective_settings_path,
    check_recovery,
    commit_pair,
)
from .selection import (
    LONG_VARIANT_LIST_WARNING,
    MinProvidersShortfall,
    SelectionPlan,
    plan_selection,
)
from .services import FileVersion, Issue
from .settings import Settings, parse_settings_bytes
from .state import FileLock, ModelRecord, StateStore, TargetState, VariantRecord
from .transaction import (
    FileSnapshot,
    sha256_bytes,
    take_snapshot,
)
from .transaction import atomic_write_bytes as atomic_write_bytes
from .variants import AUTO_VARIANT_ID, VariantSpec

_LOGGER = logging.getLogger(__name__)


@dataclass
class UpdateOptions:
    dry_run: bool = False
    show_diff: bool = False
    assume_yes: bool = False
    offline: bool = False
    no_cache: bool = False
    allow_stale_cache: bool = False
    free_only: bool = False
    cli_models: list[str] = field(default_factory=list)
    exclude_models: list[str] = field(default_factory=list)
    exclude_providers: list[str] = field(default_factory=list)
    add_missing: bool = False
    sort: str | None = None
    min_quantization_bits: int | None = None
    allow_unknown_quantization: bool | None = None
    include_endpoint_tags: list[str] | None = None
    exclude_endpoint_tags: list[str] | None = None
    explain: bool = False
    refresh: bool = False


@dataclass
class UpdateResult:
    exit_code: int = 0
    status: str = ""
    lines: list[str] = field(default_factory=list)
    diff: str = ""
    config_changed: bool = False
    state_changed: bool = False
    applied: bool = False
    target: str = ""
    target_source: str = ""
    models_processed: int = 0
    variants_added: int = 0
    variants_updated: int = 0
    variants_removed: int = 0
    conflicts: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    selected_endpoints: int = 0
    reasoning_variants: int = 0
    auto_variants: int = 0
    backup_name: str | None = None
    new_text: str | None = None
    old_text: str | None = None
    cache_sources: dict[str, int] = field(default_factory=dict)


ProgressFn = Callable[["Progress"], None]
CancelFn = Callable[[], bool]


@dataclass(frozen=True)
class Progress:
    """Cancellation/progress notification emitted by the coordinator (no Qt)."""

    phase: str  # read | catalog | endpoints | plan | check | commit | done
    completed: int = 0
    total: int | None = None
    model_key: str | None = None


@dataclass(frozen=True)
class VariantDecision:
    """Per-variant outcome and safe reason code (V2 explanation)."""

    variant_id: str | None
    old_tag: str | None
    new_tag: str | None
    action: str  # add | update | remove | keep | skip
    reason_code: str
    source: str | None = None
    params: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ModelDelta:
    key: str
    api_id: str
    status: str  # ok | empty | failed | conflict | not_found | skipped
    sources: tuple[str, ...] = ()
    selected_tags: tuple[str, ...] = ()
    spec_ids: tuple[str, ...] = ()
    accepted_ids: tuple[str, ...] = ()
    added: int = 0
    updated: int = 0
    removed: int = 0
    reordered: bool = False
    auto_count: int = 0
    reasoning_count: int = 0
    decisions: tuple[VariantDecision, ...] = ()
    issues: tuple[Issue, ...] = ()
    skip_reasons: tuple[str, ...] = ()
    dropped_reasons: tuple[str, ...] = ()
    dropped_ids: tuple[str, ...] = ()

    @property
    def source(self) -> str | None:
        return self.sources[0] if self.sources else None

    @property
    def auto_variants(self) -> int:
        return self.auto_count

    @property
    def reasoning_variants(self) -> int:
        return self.reasoning_count


@dataclass(frozen=True)
class PreviewCounts(Mapping[str, int]):
    """Aggregated update counts derived from ModelDelta entries."""

    models_processed: int = 0
    variants_added: int = 0
    variants_updated: int = 0
    variants_removed: int = 0
    reordered: int = 0
    auto_variants: int = 0
    reasoning_variants: int = 0
    failures: int = 0
    conflicts: int = 0

    _ALIASES = {
        "models": "models_processed",
        "added": "variants_added",
        "updated": "variants_updated",
        "removed": "variants_removed",
        "auto": "auto_variants",
        "reasoning": "reasoning_variants",
    }

    def __getitem__(self, key: str) -> int:
        name = self._ALIASES.get(key, key)
        if name not in {f.name for f in fields(self)}:
            raise KeyError(key)
        return int(getattr(self, name))

    def __iter__(self) -> Iterator[str]:
        for item in fields(self):
            yield item.name

    def __len__(self) -> int:
        return len(fields(self))

    @property
    def models(self) -> int:
        return self.models_processed

    @property
    def added(self) -> int:
        return self.variants_added

    @property
    def updated(self) -> int:
        return self.variants_updated

    @property
    def removed(self) -> int:
        return self.variants_removed

    @property
    def auto(self) -> int:
        return self.auto_variants

    @property
    def reasoning(self) -> int:
        return self.reasoning_variants


@dataclass(frozen=True)
class PlanVersions(Mapping[str, FileVersion]):
    """FileVersion snapshots for the three inputs of an update plan."""

    target: FileVersion
    settings: FileVersion
    state: FileVersion

    def __getitem__(self, key: str | int) -> FileVersion:
        if key == "target" or key == 0:
            return self.target
        if key == "settings" or key == 1:
            return self.settings
        if key == "state" or key == 2:
            return self.state
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        yield "target"
        yield "settings"
        yield "state"

    def __len__(self) -> int:
        return 3


@dataclass(frozen=True)
class Preview:
    """Public, safe preview of a prepared update plan."""

    plan_id: str
    target: Path
    source: str
    versions: PlanVersions
    models: tuple[ModelDelta, ...]
    counts: PreviewCounts
    config_changed: bool
    state_changed: bool
    redacted_diff: str
    issues: tuple[Issue, ...]
    can_apply: bool
    state_only: bool = False


@dataclass(frozen=True)
class UpdateRequest:
    target: Path
    target_source: str
    paths: AppPaths
    settings_path: Path | None = None
    explicit_settings: bool = False
    settings: Settings | None = None
    options: UpdateOptions = field(default_factory=UpdateOptions)
    settings_version: FileVersion | None = None
    settings_overrides: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, repr=False)
class PreparedUpdate:
    """Prepared update with public preview and private commit inputs."""

    preview: Preview
    _request: UpdateRequest = field(repr=False, compare=False)
    _target_snapshot: FileSnapshot = field(repr=False, compare=False)
    _state_snapshot: FileSnapshot = field(repr=False, compare=False)
    _settings: Settings = field(repr=False, compare=False)
    _settings_version: FileVersion = field(repr=False, compare=False)
    _state_version: FileVersion = field(repr=False, compare=False)
    _new_bytes: bytes | None = field(repr=False, compare=False)
    _new_state: TargetState = field(repr=False, compare=False)
    _new_text: str = field(repr=False, compare=False)
    _original_text: str = field(repr=False, compare=False)
    _plans: tuple[_ModelPlan, ...] = field(repr=False, compare=False)
    _work_doc: ConfigDocument = field(repr=False, compare=False)
    _cache_sources: dict[str, int] = field(repr=False, compare=False)
    _initial_warnings: tuple[str, ...] = field(repr=False, compare=False)
    _state_warnings: tuple[str, ...] = field(repr=False, compare=False)
    _selection_warnings: tuple[str, ...] = field(repr=False, compare=False)
    _no_models_selected: bool = field(repr=False, compare=False)

    def __repr__(self) -> str:
        return (
            f"PreparedUpdate(plan_id={self.preview.plan_id!r}, "
            f"target={str(self.preview.target)!r}, "
            f"config_changed={self.preview.config_changed!r}, "
            f"state_changed={self.preview.state_changed!r})"
        )


@dataclass
class _ModelPlan:
    model_key: str
    api_model_id: str
    status: str  # ok | not_found | failed | conflict
    accepted: list[VariantSpec] = field(default_factory=list)
    owned_ids: set[str] = field(default_factory=set)
    config_changed: bool = False
    final_variants_expected: list[Any] = field(default_factory=list)
    old_variants_in_config: list[Any] = field(default_factory=list)
    existing_items: list[VariantItemInfo] = field(default_factory=list)
    user_items: list[VariantItemInfo] = field(default_factory=list)
    added: int = 0
    updated: int = 0
    removed: int = 0
    conflict_lines: list[str] = field(default_factory=list)
    error: str | None = None
    warning_source: str | None = None
    cache_source: str | None = None
    warnings: list[str] = field(default_factory=list)
    selected_endpoints: int = 0
    reasoning_variants: int = 0
    auto_variants: int = 0
    explain_lines: list[str] = field(default_factory=list)
    reason_code: str | None = None
    min_providers_shortfall: MinProvidersShortfall | None = None
    decision_reasons: dict[str, str] = field(default_factory=dict)
    spec_ids: list[str] = field(default_factory=list)
    selected_tags: tuple[str, ...] = ()
    dropped_variant_ids: tuple[str, ...] = ()
    endpoint_reason_codes: dict[str, str] = field(default_factory=dict)
    response_tags: set[str] = field(default_factory=set)
    old_tags: dict[str, str | None] = field(default_factory=dict)
    added_ids: list[str] = field(default_factory=list)
    updated_ids: list[str] = field(default_factory=list)
    removed_ids: list[str] = field(default_factory=list)
    skipped_specs: list[VariantSpec] = field(default_factory=list)
    outcome_status: str = ""
    metadata_issues: tuple[MetadataIssue, ...] = ()


@dataclass(frozen=True)
class _FetchOutcome:
    status: str
    payload: Any
    reason_code: str | None = None


def _model_matches(pattern: str, model_key: str, api_model_id: str) -> bool:
    needle = pattern.strip().casefold()
    if not needle:
        return False
    key = model_key.casefold()
    api = api_model_id.casefold()
    if needle in (key, api):
        return True
    if any(ch in needle for ch in "*?["):
        return fnmatch.fnmatchcase(key, needle) or fnmatch.fnmatchcase(api, needle)
    return False


def _load_doc_from_snapshot(path: Path, snapshot: FileSnapshot) -> ConfigDocument:
    if not snapshot.exists:
        return ConfigDocument(
            path,
            exists=False,
            encoding="utf-8",
            text="",
            data={},
            ast=None,
            newline="\r\n" if os.name == "nt" else "\n",
            indent_unit="  ",
        )
    from .config import detect_codec

    encoding = detect_codec(snapshot.data)
    try:
        text = snapshot.data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ConfigError(f"Cannot decode configuration {path}: {exc}") from None
    return ConfigDocument.from_text(path, text, exists=True, encoding=encoding)


def make_redacted_diff(old_text: str, new_text: str, path: Path) -> str:
    return _safe_redacted_diff(old_text, new_text, path)


def _expected_set_variants(expected: dict[str, Any], model_key: str, variants: list[Any]) -> None:
    providers = expected.setdefault("providers", {})
    if not isinstance(providers, dict):  # pragma: no cover - structure already validated
        raise ConfigError("providers is not an object")
    openrouter = providers.setdefault("openrouter", {})
    if not isinstance(openrouter, dict):  # pragma: no cover
        raise ConfigError("providers.openrouter is not an object")
    models = openrouter.setdefault("models", {})
    if not isinstance(models, dict):  # pragma: no cover
        raise ConfigError("providers.openrouter.models is not an object")
    entry = models.setdefault(model_key, {})
    if not isinstance(entry, dict):  # pragma: no cover
        raise ConfigError(f"providers.openrouter.models.{model_key} is not an object")
    entry["variants"] = variants


def _build_client(
    settings: Settings,
    paths: AppPaths,
    options: UpdateOptions,
    logger: logging.Logger,
) -> OpenRouterClient:
    return services.make_client(
        settings,
        paths,
        offline=options.offline,
        no_cache=options.no_cache,
        dry_run=options.dry_run,
        refresh=options.refresh,
        logger=logger,
        client_factory=OpenRouterClient,
    )


def _fetch_all_endpoints(
    client: Any,
    selected: dict[str, str],
    *,
    allow_stale: bool,
    max_concurrency: int = 4,
    cancelled: CancelFn | None = None,
    on_done: Callable[[str, int, int], None] | None = None,
) -> dict[str, _FetchOutcome]:
    """Fetch endpoints once per API model id; returns config key -> outcome."""

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise OperationCancelled("Update cancelled")

    def fetch_one(api_id: str) -> tuple[str, _FetchOutcome]:
        check_cancel()
        try:
            result: FetchResult[list[ProviderEndpoint]] = client.get_endpoints(
                api_id, allow_stale=allow_stale
            )
            check_cancel()
            return api_id, _FetchOutcome("ok", result)
        except OperationCancelled:
            raise
        except ModelNotFoundError as exc:
            return api_id, _FetchOutcome("not_found", str(exc), "model_not_found")
        except EmptyEndpointsError as exc:
            return api_id, _FetchOutcome("empty", str(exc), "empty")
        except ToolError as exc:
            return api_id, _FetchOutcome("failed", str(exc), failure_reason_code(exc))

    if not selected:
        return {}
    unique_api_ids = list(dict.fromkeys(selected.values()))
    workers = max(1, min(len(unique_api_ids), max(1, max_concurrency)))
    by_api_id: dict[str, _FetchOutcome] = {}
    total = len(unique_api_ids)
    completed = 0
    next_index = 0
    pending: dict[Future[tuple[str, _FetchOutcome]], str] = {}
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="openrouter")

    def submit_next() -> bool:
        nonlocal next_index
        if next_index >= total:
            return False
        if cancelled is not None and cancelled():
            raise OperationCancelled("Update cancelled")
        api_id = unique_api_ids[next_index]
        next_index += 1
        pending[executor.submit(fetch_one, api_id)] = api_id
        return True

    try:
        for _ in range(workers):
            submit_next()
        while pending:
            check_cancel()
            done, _not_done = wait(list(pending), timeout=0.05, return_when=FIRST_COMPLETED)
            if not done:
                continue
            for future in done:
                pending.pop(future, None)
                api_id, outcome = future.result()
                by_api_id[api_id] = outcome
                completed += 1
                if on_done is not None:
                    on_done(api_id, completed, total)
            check_cancel()
            while len(pending) < workers and next_index < total:
                submit_next()
    except BaseException:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
    return {key: by_api_id[api_id] for key, api_id in selected.items()}


def _select_models(
    doc: ConfigDocument,
    settings: Settings,
    options: UpdateOptions,
    client: Any,
    *,
    allow_stale: bool,
    warnings: list[str],
    get_catalog: Callable[[], FetchResult[Any]] | None = None,
) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    protected: dict[str, tuple[str, str]] = {}
    refs = services.configured_models(doc)
    for ref in refs:
        if ref.origin == "legacy":
            warnings.append(
                f"Legacy provider.openrouter.models.{ref.key} found (deprecated OpenCode v1 layout); "
                "its variants are left untouched"
            )
    all_map = {ref.key: ref.api_id for ref in refs}
    for api_id in doc.openrouter_model_references():
        existing_api = all_map.get(api_id)
        if existing_api is not None and existing_api != api_id:
            raise ToolError(
                f"Model reference {api_id!r} conflicts with configured model key "
                f"{api_id!r} for {existing_api!r}; refusing to overwrite existing model mapping"
            )

    def find_key(api_id: str) -> str | None:
        if api_id in all_map and all_map[api_id] == api_id:
            return api_id
        for key, value in all_map.items():
            if value == api_id:
                return key
        return None

    def ensure_key_available(api_id: str) -> None:
        occupied = all_map.get(api_id)
        if occupied is not None and occupied != api_id:
            raise ToolError(
                f"Model alias conflict: requested id {api_id!r} matches configured model key "
                f"for {occupied!r}; refusing to overwrite existing model mapping"
            )

    selected: dict[str, str] = {}
    if options.cli_models:
        for raw in options.cli_models:
            api_id = validate_model_id(raw.strip())
            ensure_key_available(api_id)
            key = find_key(api_id)
            if key is None:
                if options.add_missing or settings.allow_new_models:
                    key = api_id
                    all_map[key] = api_id
                else:
                    raise ToolError(
                        f"Model {api_id!r} is not configured in OpenCode. "
                        "Add it to providers.openrouter.models, or pass --add-missing "
                        "(or set allow_new_models = true in tool settings)."
                    )
            selected[key] = all_map[key]
    elif settings.models:
        for raw in settings.models:
            api_id = validate_model_id(raw.strip())
            ensure_key_available(api_id)
            key = find_key(api_id)
            if key is None:
                if settings.allow_new_models:
                    key = api_id
                    all_map[key] = api_id
                else:
                    warnings.append(
                        f"Model {api_id!r} from tool settings 'models' is not configured in OpenCode; "
                        "skipped (set allow_new_models = true to add it)"
                    )
                    continue
            selected[key] = all_map[key]
    else:
        selected = dict(all_map)

    exclude_patterns = list(settings.exclude_models) + list(options.exclude_models)
    for key, api_id in list(selected.items()):
        if any(_model_matches(pattern, key, api_id) for pattern in exclude_patterns):
            del selected[key]

    if options.free_only and selected:
        if get_catalog is not None:
            models_result: FetchResult[Any] = get_catalog()
        else:
            models_result = client.get_models(allow_stale=allow_stale)
        free_ids = {model.id for model in models_result.data if model.is_free}
        if models_result.fallback_reason is not None:
            code = models_result.fallback_reason
            for key, api_id in selected.items():
                if api_id in free_ids:
                    protected[key] = (
                        f"OpenRouter model metadata request failed ({code}); using stale "
                        "catalog is not safe for --free-only; existing variants kept",
                        code,
                    )
        dropped = [api for key, api in selected.items() if api not in free_ids]
        for key, api_id in list(selected.items()):
            if api_id not in free_ids:
                del selected[key]
        if dropped:
            warnings.append(
                f"--free-only skipped {len(dropped)} non-free or unknown model(s): {', '.join(sorted(dropped)[:8])}"
                + (" ..." if len(dropped) > 8 else "")
            )
    return selected, protected


def _is_auto_variant_id(variant_id: str) -> bool:
    return variant_id == AUTO_VARIANT_ID or variant_id.startswith(AUTO_VARIANT_ID + " | ")


def _relevant_metadata_issues(
    issues: tuple[MetadataIssue, ...],
    settings: Settings,
) -> tuple[MetadataIssue, ...]:
    sort_mode = settings.sort
    cost_sort = sort_mode in ("request_cost", "priority")
    relevant: list[MetadataIssue] = []
    for issue in issues:
        field = issue.field
        if field == "reasoning":
            is_relevant = settings.reasoning.mode != "disabled"
        elif field == "supported_parameters":
            is_relevant = (
                settings.filters.require_tools
                or settings.filters.require_reasoning
                or bool(settings.filters.require_parameters)
                or settings.reasoning.mode != "disabled"
            )
        elif field == "context_length":
            is_relevant = settings.filters.min_context is not None
        elif field == "quantization":
            is_relevant = (
                bool(settings.filters.quantizations) or settings.filters.min_quantization_bits > 0
            )
        elif field == "status":
            is_relevant = not settings.filters.include_unavailable
        elif field == "discount":
            is_relevant = (
                settings.filters.max_input_price_per_million is not None
                or settings.filters.max_output_price_per_million is not None
                or sort_mode
                in ("input", "output", "cache_read", "cache_write", "request_cost", "priority")
            )
        elif field == "request_price":
            is_relevant = cost_sort
        elif field == "cache_read_price":
            is_relevant = sort_mode == "cache_read" or (
                cost_sort and settings.cost.cache_read_percent > 0
            )
        elif field == "cache_write_price":
            is_relevant = sort_mode == "cache_write" or (
                cost_sort and settings.cost.cache_write_percent > 0
            )
        elif field == "cache_write_1h_price":
            is_relevant = False
        else:
            is_relevant = False
        if is_relevant:
            relevant.append(issue)
    return tuple(relevant)


def _issue_summary(issues: tuple[MetadataIssue, ...], model_key: str) -> str:
    parts: list[str] = []
    for issue in issues:
        where = issue.tag or issue.model_id or model_key
        detail = f"{issue.field}@{where}"
        if issue.reason:
            detail += f" ({issue.reason})"
        parts.append(detail)
    return ", ".join(sorted(set(parts)))


def _preserved_decision_reasons(
    existing_items: list[VariantItemInfo], reason: str
) -> dict[str, str]:
    return {item.id: reason for item in existing_items if item.id is not None}


def _missing_required_tariff(endpoint: ProviderEndpoint, settings: Settings) -> str | None:
    sort_mode = settings.sort
    if sort_mode == "cache_read" and endpoint.cache_read_price is None:
        return "cache_read_price"
    if sort_mode == "cache_write" and endpoint.cache_write_price is None:
        return "cache_write_price"
    if sort_mode in ("request_cost", "priority") and settings.cost.input_tokens > 0:
        if settings.cost.cache_read_percent > 0 and endpoint.cache_read_price is None:
            return "cache_read_price"
        if settings.cost.cache_write_percent > 0 and endpoint.cache_write_price is None:
            return "cache_write_price"
    return None


def _owned_missing_required_price(
    endpoints: list[ProviderEndpoint],
    owned_records: dict[str, VariantRecord],
    old_owned_data: dict[str, Any],
    settings: Settings,
) -> tuple[str, str] | None:
    by_tag = {endpoint.tag: endpoint for endpoint in endpoints}
    for vid in old_owned_data:
        record = owned_records.get(vid)
        if record is None or record.tag is None:
            continue
        endpoint = by_tag.get(record.tag)
        if endpoint is None:
            continue
        missing = _missing_required_tariff(endpoint, settings)
        if missing is not None:
            return record.tag, missing
    return None


def _plan_model(
    model_key: str,
    api_id: str,
    outcome_status: str,
    outcome_payload: Any,
    *,
    doc: ConfigDocument,
    state: TargetState,
    settings: Settings,
    options: UpdateOptions,
    logger: logging.Logger,
    model_reasoning: ModelReasoning | None = None,
    metadata_error: str | None = None,
    reason_code: str | None = None,
    metadata_reason_code: str | None = None,
    model_metadata_issues: tuple[MetadataIssue, ...] = (),
) -> _ModelPlan:
    if outcome_status == "empty":
        # Preserve everything, including ownership, when OpenRouter advertises no endpoints.
        return _ModelPlan(
            model_key=model_key,
            api_model_id=api_id,
            status="empty",
            error=str(outcome_payload),
            warnings=missing_endpoint_tag_warnings(settings.filters, (), model_key=model_key),
            reason_code=reason_code or "empty",
        )
    st_model = state.models.get(model_key)
    conflict_lines: list[str] = []
    owned_records: dict[str, VariantRecord] = {}
    if st_model is not None:
        if st_model.api_model_id != api_id:
            conflict_lines.append(
                f"Model {model_key}: ownership state belongs to a different API model "
                f"{st_model.api_model_id!r} (expected {api_id!r}); existing variants are "
                "treated as user-owned"
            )
        else:
            owned_records = st_model.variants
    info = doc.get_variant_info(model_key) if doc.exists else doc.get_variant_info(model_key)
    if info.model_exists and info.variants_present and not info.variants_is_array:
        return _ModelPlan(
            model_key=model_key,
            api_model_id=api_id,
            status="conflict",
            error=f"Model {model_key}: existing variants value is not an array (user-owned); skipped",
            conflict_lines=conflict_lines,
            reason_code="conflict",
        )

    existing_items = info.items
    id_counts: dict[str, int] = {}
    for item in existing_items:
        if item.id is not None:
            id_counts[item.id] = id_counts.get(item.id, 0) + 1

    owned_ids: set[str] = set()
    user_items: list[VariantItemInfo] = []
    for item in existing_items:
        if item.id is None:
            user_items.append(item)
            continue
        if id_counts.get(item.id, 0) > 1:
            user_items.append(item)
            if item.id in owned_records:
                conflict_lines.append(
                    f"Model {model_key}: duplicate variant id found; leaving all copies untouched"
                )
            continue
        record = owned_records.get(item.id)
        if services.confirmed_variant_record(record, item):
            owned_ids.add(item.id)
        else:
            if record is not None:
                conflict_lines.append(
                    f"Model {model_key}: a variant was modified by the user; leaving it untouched"
                )
            user_items.append(item)

    old_tags = {vid: owned_records[vid].tag for vid in owned_ids if vid in owned_records}
    if outcome_status in ("failed", "empty"):
        plan = _ModelPlan(
            model_key=model_key,
            api_model_id=api_id,
            status=outcome_status,
            error=str(outcome_payload),
            owned_ids=owned_ids,
            existing_items=existing_items,
            user_items=user_items,
            conflict_lines=conflict_lines,
            reason_code=reason_code,
            decision_reasons=_preserved_decision_reasons(
                existing_items, reason_code or outcome_status
            ),
            old_tags=old_tags,
            outcome_status=outcome_status,
        )
        return plan

    specs: list[VariantSpec] = []
    selection: SelectionPlan | None = None
    fetch_result: FetchResult[list[ProviderEndpoint]] | None = None
    endpoints: list[ProviderEndpoint] = []
    response_tags: set[str] = set()
    spec_ids: list[str] = []
    selected_tags: tuple[str, ...] = ()
    endpoint_reason_codes: dict[str, str] = {}
    min_providers_shortfall: MinProvidersShortfall | None = None
    if outcome_status == "ok":
        fetch_result = outcome_payload
        endpoints = fetch_result.data
        if not endpoints:
            return _ModelPlan(
                model_key=model_key,
                api_model_id=api_id,
                status="empty",
                error="OpenRouter returned an empty provider list; existing variants kept",
                owned_ids=owned_ids,
                existing_items=existing_items,
                user_items=user_items,
                conflict_lines=conflict_lines,
                warnings=missing_endpoint_tag_warnings(settings.filters, (), model_key=model_key),
                reason_code="empty",
                decision_reasons=_preserved_decision_reasons(existing_items, "empty"),
                old_tags=old_tags,
                outcome_status=outcome_status,
                cache_source=fetch_result.source,
            )
        response_tags = {endpoint.tag for endpoint in endpoints}
        if fetch_result.fallback_reason is not None:
            code = fetch_result.fallback_reason
            return _ModelPlan(
                model_key=model_key,
                api_model_id=api_id,
                status="failed",
                error=(
                    f"OpenRouter request failed ({code}); using stale cache is not safe for "
                    "updates; existing variants kept"
                ),
                owned_ids=owned_ids,
                existing_items=existing_items,
                user_items=user_items,
                conflict_lines=conflict_lines,
                reason_code=code,
                decision_reasons=_preserved_decision_reasons(existing_items, code),
                old_tags=old_tags,
                outcome_status=outcome_status,
                cache_source=fetch_result.source,
                response_tags=response_tags,
            )
        if settings.reasoning.mode != "disabled" and metadata_error is not None:
            code = metadata_reason_code or "incomplete_response"
            return _ModelPlan(
                model_key=model_key,
                api_model_id=api_id,
                status="failed",
                error=(
                    f"OpenRouter model metadata unavailable for reasoning capabilities: "
                    f"{metadata_error}; existing variants kept"
                ),
                owned_ids=owned_ids,
                existing_items=existing_items,
                user_items=user_items,
                conflict_lines=conflict_lines,
                reason_code=code,
                decision_reasons=_preserved_decision_reasons(existing_items, code),
                old_tags=old_tags,
                outcome_status=outcome_status,
                cache_source=fetch_result.source,
                response_tags=response_tags,
            )
        selection = plan_selection(
            endpoints,
            settings,
            model_key=model_key,
            model_reasoning=model_reasoning,
        )
        unavailable = sort_value_unavailable_for_all(
            selection.sorted_eligible, settings.sort, settings.cost
        )
        if unavailable is not None:
            selection.warnings.append(
                f"Model {model_key}: {unavailable} is unavailable for all endpoints; "
                "using deterministic name order"
            )
        spec_ids = [spec.id for spec in selection.specs]
        selected_tags = tuple(ep.tag for ep in selection.selected)
        endpoint_reason_codes = {}
        for diag in selection.diagnostics:
            tag = diag.endpoint.tag
            if not diag.filter_ok:
                code = "excluded_by_filter"
            elif settings.reasoning.mode != "disabled" and not diag.kept_efforts:
                code = "excluded_by_reasoning"
            elif diag.selected:
                code = "selected"
            elif settings.max_providers > 0:
                code = "not_selected_max_providers"
            else:
                code = "not_selected"
            endpoint_reason_codes[tag] = code
        if selection.conflicts:
            return _ModelPlan(
                model_key=model_key,
                api_model_id=api_id,
                status="failed",
                error="; ".join(selection.conflicts),
                owned_ids=owned_ids,
                existing_items=existing_items,
                user_items=user_items,
                conflict_lines=conflict_lines,
                warnings=list(selection.favorite_warnings) + list(selection.warnings),
                selected_endpoints=selection.selected_endpoint_count,
                reason_code="conflict",
                decision_reasons=_preserved_decision_reasons(existing_items, "conflict"),
                spec_ids=spec_ids,
                selected_tags=selected_tags,
                dropped_variant_ids=tuple(selection.dropped_variants),
                endpoint_reason_codes=endpoint_reason_codes,
                response_tags=response_tags,
                old_tags=old_tags,
                outcome_status=outcome_status,
                cache_source=fetch_result.source,
            )
        specs = selection.specs
        min_providers_shortfall = selection.min_providers_shortfall

    user_ids = {item.id for item in user_items if item.id is not None}
    decision_reasons: dict[str, str] = {}
    for item in user_items:
        if item.id is not None:
            decision_reasons.setdefault(item.id, "user_owned")
    accepted: list[VariantSpec] = []
    skipped_specs: list[VariantSpec] = []
    for spec in specs:
        if spec.id in user_ids:
            conflict_lines.append(
                f"Model {model_key}: variant name conflict {spec.id!r} already exists as a user variant; skipped"
            )
            decision_reasons.setdefault(spec.id, "skip_user_owned_conflict")
            skipped_specs.append(spec)
            continue
        accepted.append(spec)

    warnings: list[str] = []
    explain_lines: list[str] = []
    selected_endpoints = 0
    reasoning_variants = 0
    auto_variants = 0
    if selection is not None and not selection.conflicts:
        warnings.extend(selection.favorite_warnings)
        warnings.extend(selection.warnings)
        selected_endpoints = selection.selected_endpoint_count
        reasoning_variants = sum(
            1 for spec in accepted if spec.effort is not None and not spec.is_auto
        )
        auto_variants = sum(1 for spec in accepted if spec.is_auto)
        total_final = len(user_items) + len(accepted)
        if settings.max_variants > 0 and total_final > settings.max_variants:
            warnings.append(
                f"Model {model_key}: final variant list has {total_final} variant(s) "
                f"including {len(user_items)} user variant(s), exceeding "
                f"max_variants={settings.max_variants}; user variants are preserved"
            )
        if total_final > LONG_VARIANT_LIST_WARNING:
            warnings.append(
                f"Model {model_key}: {total_final} variant(s) "
                f"({len(accepted)} managed + {len(user_items)} user) may not fit "
                f"OpenCode Desktop's variant selector; consider max_providers/max_variants"
            )
        explain_lines.append(
            f"Model {model_key}: {len(selection.diagnostics)} endpoint(s) fetched, "
            f"{len(selection.filtered)} passed filters, {selected_endpoints} selected; "
            f"{reasoning_variants} provider reasoning variant(s), {auto_variants} auto variant(s)"
        )
        if min_providers_shortfall is not None:
            explain_lines.append("  " + _min_providers_shortfall_detail(min_providers_shortfall))
        for diag in selection.diagnostics:
            if diag.decision != "selected":
                explain_lines.append(
                    f"  {diag.endpoint.tag} ({diag.endpoint.provider_name}): {diag.decision}"
                )
        for effort, status in selection.auto_support.items():
            explain_lines.append(f"  Auto reasoning effort {effort}: {status}")
        for reason in selection.auto_reasons:
            explain_lines.append(f"  {reason}")

    desired_configs = [spec.to_config() for spec in accepted]
    existing_data = [item.data for item in existing_items]
    final_expected = [item.data for item in user_items] + desired_configs
    config_changed = not _semantic_equal(existing_data, final_expected)

    old_owned_data = {
        item.id: item.data
        for item in existing_items
        if item.id is not None and item.id in owned_ids and id_counts.get(item.id, 0) == 1
    }
    desired_ids = {spec.id for spec in accepted}
    updated_ids = {
        spec.id
        for spec in accepted
        if spec.id in old_owned_data
        and not _semantic_equal(old_owned_data[spec.id], spec.to_config())
    }
    added_ids = [spec.id for spec in accepted if spec.id not in old_owned_data]
    removed_ids = [vid for vid in old_owned_data if vid not in desired_ids]
    added = len(added_ids)
    updated = len(updated_ids)
    removed = len(removed_ids)

    for spec in accepted:
        if spec.id not in old_owned_data:
            decision_reasons[spec.id] = "add"
            continue
        if spec.id not in updated_ids:
            decision_reasons[spec.id] = "keep"
            continue
        old_record = owned_records.get(spec.id)
        if (
            old_record is not None
            and old_record.tag is not None
            and spec.tag is not None
            and old_record.tag != spec.tag
        ):
            decision_reasons[spec.id] = "endpoint_tag_changed"
            explain_lines.append(
                f"  {spec.id}: endpoint tag changed {old_record.tag!r} -> {spec.tag!r}"
            )
        else:
            decision_reasons[spec.id] = "update"
    for vid in old_owned_data:
        if vid in desired_ids:
            continue
        record = owned_records.get(vid)
        if outcome_status == "not_found":
            decision_reasons[vid] = "model_not_found"
        elif (
            outcome_status == "ok"
            and record is not None
            and record.tag is not None
            and record.tag not in response_tags
        ):
            decision_reasons[vid] = "endpoint_absent"
            explain_lines.append(
                f"  {vid}: endpoint tag {record.tag!r} is absent from OpenRouter response"
            )
        else:
            decision_reasons[vid] = "remove"

    if outcome_status == "ok":
        assert fetch_result is not None
        relevant_issues = _relevant_metadata_issues(
            tuple(fetch_result.metadata_issues) + tuple(model_metadata_issues),
            settings,
        )
        if relevant_issues and (config_changed or added or updated or removed):
            summary = _issue_summary(relevant_issues, model_key)
            return _ModelPlan(
                model_key=model_key,
                api_model_id=api_id,
                status="failed",
                error=(
                    f"OpenRouter metadata is incomplete ({summary}); destructive changes "
                    "skipped (incomplete_response); existing variants kept"
                ),
                owned_ids=owned_ids,
                existing_items=existing_items,
                user_items=user_items,
                conflict_lines=conflict_lines,
                warnings=warnings,
                selected_endpoints=selected_endpoints,
                reason_code="incomplete_response",
                decision_reasons=_preserved_decision_reasons(
                    existing_items, "skipped_incomplete_metadata"
                ),
                spec_ids=spec_ids,
                selected_tags=selected_tags,
                dropped_variant_ids=tuple(selection.dropped_variants) if selection else (),
                endpoint_reason_codes=endpoint_reason_codes,
                response_tags=response_tags,
                old_tags=old_tags,
                outcome_status=outcome_status,
                cache_source=fetch_result.source,
                metadata_issues=tuple(fetch_result.metadata_issues) + tuple(model_metadata_issues),
            )
        # V2 / §2.4: a previously owned endpoint that now lacks a tariff required
        # by the configured shares/sort could be evicted only because price data
        # disappeared. Keep the model unchanged instead of trusting that gap.
        missing_price = _owned_missing_required_price(
            endpoints, owned_records, old_owned_data, settings
        )
        if missing_price and (config_changed or added or updated or removed):
            tag, field_name = missing_price
            summary = f"{field_name}@{tag}"
            return _ModelPlan(
                model_key=model_key,
                api_model_id=api_id,
                status="failed",
                error=(
                    f"OpenRouter metadata is incomplete ({summary}); destructive changes "
                    "skipped (incomplete_response); existing variants kept"
                ),
                owned_ids=owned_ids,
                existing_items=existing_items,
                user_items=user_items,
                conflict_lines=conflict_lines,
                warnings=warnings,
                selected_endpoints=selected_endpoints,
                reason_code="incomplete_response",
                decision_reasons=_preserved_decision_reasons(
                    existing_items, "skipped_incomplete_metadata"
                ),
                spec_ids=spec_ids,
                selected_tags=selected_tags,
                dropped_variant_ids=tuple(selection.dropped_variants) if selection else (),
                endpoint_reason_codes=endpoint_reason_codes,
                response_tags=response_tags,
                old_tags=old_tags,
                outcome_status=outcome_status,
                cache_source=fetch_result.source,
                metadata_issues=tuple(fetch_result.metadata_issues) + tuple(model_metadata_issues),
            )
        for vid, old_record in owned_records.items():
            if vid not in old_owned_data or _is_auto_variant_id(vid):
                continue
            if old_record.tag is not None:
                continue
            if vid not in desired_ids or vid in updated_ids:
                return _ModelPlan(
                    model_key=model_key,
                    api_model_id=api_id,
                    status="failed",
                    error=(
                        f"Saved endpoint tag for variant {vid!r} is missing; cannot confirm "
                        "disappearance or replacement; existing variants kept"
                    ),
                    owned_ids=owned_ids,
                    existing_items=existing_items,
                    user_items=user_items,
                    conflict_lines=conflict_lines,
                    warnings=warnings,
                    selected_endpoints=selected_endpoints,
                    reason_code="incomplete_response",
                    decision_reasons=_preserved_decision_reasons(
                        existing_items, "skipped_unconfirmed_endpoint"
                    ),
                    spec_ids=spec_ids,
                    selected_tags=selected_tags,
                    dropped_variant_ids=tuple(selection.dropped_variants) if selection else (),
                    endpoint_reason_codes=endpoint_reason_codes,
                    response_tags=response_tags,
                    old_tags=old_tags,
                    outcome_status=outcome_status,
                    cache_source=fetch_result.source,
                )

    source = None
    cache_source = None
    if outcome_status == "ok":
        assert fetch_result is not None
        cache_source = fetch_result.source
        if fetch_result.source == "cache-stale":
            conflict_lines.append(
                f"Model {model_key}: {fetch_result.warning or 'using stale cache (explicitly allowed)'}"
            )
    plan = _ModelPlan(
        model_key=model_key,
        api_model_id=api_id,
        status="ok" if outcome_status == "ok" else "not_found",
        accepted=accepted,
        owned_ids=owned_ids,
        config_changed=config_changed,
        final_variants_expected=final_expected,
        old_variants_in_config=existing_data,
        existing_items=existing_items,
        user_items=user_items,
        added=added,
        updated=updated,
        removed=removed,
        conflict_lines=conflict_lines,
        warning_source=str(source) if source else None,
        cache_source=cache_source,
        warnings=warnings,
        selected_endpoints=selected_endpoints,
        reasoning_variants=reasoning_variants,
        auto_variants=auto_variants,
        explain_lines=explain_lines,
        reason_code=reason_code or ("model_not_found" if outcome_status == "not_found" else None),
        min_providers_shortfall=min_providers_shortfall,
        decision_reasons=decision_reasons,
        spec_ids=spec_ids,
        selected_tags=selected_tags,
        dropped_variant_ids=tuple(selection.dropped_variants) if selection else (),
        endpoint_reason_codes=endpoint_reason_codes,
        response_tags=response_tags,
        old_tags=old_tags,
        added_ids=added_ids,
        updated_ids=sorted(updated_ids),
        removed_ids=removed_ids,
        skipped_specs=skipped_specs,
        outcome_status=outcome_status,
        metadata_issues=tuple(fetch_result.metadata_issues) + tuple(model_metadata_issues)
        if outcome_status == "ok" and fetch_result is not None
        else (),
    )
    return plan


def _semantic_equal(left: Any, right: Any) -> bool:
    from .jsonc import semantic_equal

    return semantic_equal(left, right)


def _canonical_decimal(value: Decimal) -> str:
    if value == 0:
        return "0"
    try:
        normalized = value.normalize()
        return format(normalized, "f")
    except Exception:  # pragma: no cover - defensive for unusual Decimal values
        return str(value)


def _canonical_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        return _canonical_decimal(value)
    if isinstance(value, Path):
        return normalize_target_path(value)
    if isinstance(value, float):
        return repr(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            item.name: _canonical_value(getattr(value, item.name))
            for item in fields(value)
            if not item.name.startswith("_")
        }
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_canonical_value(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))
    return str(value)


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        _canonical_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _canonical_sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _effective_settings_payload(settings: Settings) -> dict[str, Any]:
    data = _canonical_value(settings)
    if isinstance(data, dict):
        data.pop("model_overrides", None)
        data.pop("base_dir", None)
        return cast(dict[str, Any], data)
    return {}


def _options_payload(options: UpdateOptions) -> dict[str, Any]:
    return {
        "offline": bool(options.offline),
        "no_cache": bool(options.no_cache),
        "allow_stale_cache": bool(options.allow_stale_cache),
        "free_only": bool(options.free_only),
        "cli_models": list(options.cli_models),
        "exclude_models": list(options.exclude_models),
        "exclude_providers": list(options.exclude_providers),
        "add_missing": bool(options.add_missing),
        "sort": options.sort,
        "min_quantization_bits": options.min_quantization_bits,
        "allow_unknown_quantization": options.allow_unknown_quantization,
        "include_endpoint_tags": None
        if options.include_endpoint_tags is None
        else list(options.include_endpoint_tags),
        "exclude_endpoint_tags": None
        if options.exclude_endpoint_tags is None
        else list(options.exclude_endpoint_tags),
        "refresh": bool(options.refresh),
    }


def _endpoint_payload(endpoint: ProviderEndpoint) -> dict[str, Any]:
    return {
        "tag": endpoint.tag,
        "provider_name": endpoint.provider_name,
        "input_price": _canonical_decimal(endpoint.input_price),
        "output_price": _canonical_decimal(endpoint.output_price),
        "request_price": None
        if endpoint.request_price is None
        else _canonical_decimal(endpoint.request_price),
        "cache_read_price": None
        if endpoint.cache_read_price is None
        else _canonical_decimal(endpoint.cache_read_price),
        "cache_write_price": None
        if endpoint.cache_write_price is None
        else _canonical_decimal(endpoint.cache_write_price),
        "cache_write_1h_price": None
        if endpoint.cache_write_1h_price is None
        else _canonical_decimal(endpoint.cache_write_1h_price),
        "discount": _canonical_decimal(endpoint.discount),
        "context_length": endpoint.context_length,
        "max_completion_tokens": endpoint.max_completion_tokens,
        "quantization": endpoint.quantization,
        "supported_parameters": list(endpoint.supported_parameters),
        "status": endpoint.status,
        "service_tier": endpoint.service_tier,
    }


def _model_info_payload(model: ModelInfo | None) -> dict[str, Any] | None:
    if model is None:
        return None
    return {
        "id": model.id,
        "name": model.name,
        "context_length": model.context_length,
        "prompt_price": None
        if model.prompt_price is None
        else _canonical_decimal(model.prompt_price),
        "completion_price": None
        if model.completion_price is None
        else _canonical_decimal(model.completion_price),
        "supported_parameters": list(model.supported_parameters),
        "reasoning": _canonical_value(model.reasoning),
    }


def _metadata_issues_payload(issues: tuple[MetadataIssue, ...]) -> list[dict[str, Any]]:
    return [
        {
            "field": issue.field,
            "tag": issue.tag,
            "model_id": issue.model_id,
            "reason": issue.reason,
        }
        for issue in issues
    ]


def _outcome_payload(outcome: _FetchOutcome) -> dict[str, Any]:
    if outcome.status == "ok" and isinstance(outcome.payload, FetchResult):
        result: FetchResult[Any] = outcome.payload
        return {
            "status": "ok",
            "source": result.source,
            "fallback_reason": result.fallback_reason,
            "metadata_issues": _metadata_issues_payload(result.metadata_issues),
            "endpoints": [
                _endpoint_payload(endpoint)
                for endpoint in result.data
                if isinstance(endpoint, ProviderEndpoint)
            ],
        }
    return {
        "status": outcome.status,
        "reason_code": outcome.reason_code,
        "error": safe_display_text(str(outcome.payload)),
    }


def _issue(
    code: str,
    severity: str,
    message: str,
    *,
    model_key: str | None = None,
    tag: str | None = None,
    field: str | None = None,
    params: tuple[tuple[str, str], ...] = (),
) -> Issue:
    safe_params = tuple(
        (safe_display_text(str(key)), safe_display_text(str(value))) for key, value in params
    )
    return Issue(
        code=safe_display_text(code),
        severity=safe_display_text(severity),
        message=safe_display_text(message),
        model_key=safe_display_text(model_key) if model_key is not None else None,
        tag=safe_display_text(tag) if tag is not None else None,
        field=safe_display_text(field) if field is not None else None,
        params=safe_params,
    )


def _failure_message(plan: _ModelPlan) -> str:
    message = plan.error or "unknown error"
    model_key = safe_display_text(plan.model_key)
    if not message.startswith(f"Model {plan.model_key}:"):
        message = f"Model {model_key}: {message}"
    return safe_display_text(message)


def _min_providers_shortfall_detail(shortfall: MinProvidersShortfall) -> str:
    return (
        f"min_providers={shortfall.minimum} is not met: only {shortfall.actual} provider "
        f"endpoint(s) selected (minimum {shortfall.minimum}); managed variants for endpoints "
        "that passed filters and the managed Auto variant will be removed"
    )


def _min_providers_shortfall_message(model_key: str, shortfall: MinProvidersShortfall) -> str:
    return f"Model {model_key}: {_min_providers_shortfall_detail(shortfall)}"


def _min_providers_shortfall_params(
    shortfall: MinProvidersShortfall,
) -> tuple[tuple[str, str], ...]:
    return (("actual", str(shortfall.actual)), ("minimum", str(shortfall.minimum)))


def _model_issues(plan: _ModelPlan) -> tuple[Issue, ...]:
    issues: list[Issue] = []
    if plan.status == "failed":
        code = plan.reason_code or "model_failed"
        issues.append(
            _issue(
                code,
                "error",
                _failure_message(plan),
                model_key=plan.model_key,
                params=(("reason", code),),
            )
        )
    elif plan.status == "empty":
        issues.append(
            _issue(
                "empty",
                "warning",
                plan.error or f"Model {plan.model_key}: no endpoints",
                model_key=plan.model_key,
                params=(("reason", "empty"),),
            )
        )
    elif plan.status == "conflict":
        issues.append(
            _issue(
                "conflict",
                "warning",
                plan.error or f"Model {plan.model_key}: conflict",
                model_key=plan.model_key,
                params=(("reason", "conflict"),),
            )
        )
    elif plan.status == "not_found":
        issues.append(
            _issue(
                "model_not_found",
                "warning",
                f"Model {plan.model_key}: not found in OpenRouter (HTTP 404); "
                "tool-owned variants removed",
                model_key=plan.model_key,
                params=(("reason", "model_not_found"),),
            )
        )
    if plan.min_providers_shortfall is not None:
        shortfall = plan.min_providers_shortfall
        issues.append(
            _issue(
                "min_providers_not_met",
                "warning",
                _min_providers_shortfall_message(plan.model_key, shortfall),
                model_key=plan.model_key,
                params=_min_providers_shortfall_params(shortfall),
            )
        )
    for warning in plan.warnings:
        issues.append(_issue("model_warning", "warning", warning, model_key=plan.model_key))
    for conflict in plan.conflict_lines:
        issues.append(_issue("conflict", "warning", conflict, model_key=plan.model_key))
    for meta_issue in plan.metadata_issues:
        detail = f"{meta_issue.field}@{meta_issue.tag or meta_issue.model_id or plan.model_key}"
        if meta_issue.reason:
            detail += f" ({meta_issue.reason})"
        issues.append(
            _issue(
                "metadata_incomplete",
                "warning",
                f"Model {plan.model_key}: incomplete metadata {detail}",
                model_key=plan.model_key,
                tag=meta_issue.tag,
                field=meta_issue.field,
                params=(
                    ("field", meta_issue.field),
                    ("reason", meta_issue.reason or ""),
                ),
            )
        )
    return tuple(issues)


def _decision_source(plan: _ModelPlan, action: str) -> str:
    if plan.cache_source:
        return plan.cache_source
    if action == "keep":
        return "config"
    return "api"


def _build_decisions(plan: _ModelPlan) -> tuple[VariantDecision, ...]:
    accepted_by_id = {spec.id: spec for spec in plan.accepted}
    existing_ids = {item.id for item in plan.existing_items if item.id is not None}
    decisions: list[VariantDecision] = []

    def existing_decision(item: VariantItemInfo) -> VariantDecision:
        variant_id = item.id
        if variant_id is None:
            return VariantDecision(
                None,
                None,
                None,
                "keep",
                "user_owned",
                "config",
            )
        owned = variant_id in plan.owned_ids
        old_tag = plan.old_tags.get(variant_id) if owned else None
        if plan.status in ("failed", "conflict", "empty"):
            if owned:
                code = plan.reason_code or plan.status
                return VariantDecision(
                    variant_id,
                    old_tag,
                    None,
                    "skip",
                    code,
                    _decision_source(plan, "skip"),
                )
            return VariantDecision(None, None, None, "keep", "user_owned", "config")
        spec = accepted_by_id.get(variant_id)
        if spec is not None:
            new_tag = spec.tag
            if variant_id in plan.added_ids:
                return VariantDecision(
                    variant_id,
                    old_tag,
                    new_tag,
                    "add",
                    "add",
                    _decision_source(plan, "add"),
                )
            if variant_id in plan.updated_ids:
                if old_tag is not None and new_tag is not None and old_tag != new_tag:
                    code = "endpoint_tag_changed"
                else:
                    code = "update"
                return VariantDecision(
                    variant_id,
                    old_tag,
                    new_tag,
                    "update",
                    code,
                    _decision_source(plan, "update"),
                )
            return VariantDecision(
                variant_id,
                old_tag,
                new_tag,
                "keep",
                "keep",
                _decision_source(plan, "keep"),
            )
        if owned:
            if plan.status == "not_found":
                code = "model_not_found"
            elif old_tag is not None and old_tag not in plan.response_tags:
                code = "endpoint_absent"
            elif variant_id in plan.dropped_variant_ids:
                code = "dropped_max_variants"
            else:
                code = plan.endpoint_reason_codes.get(old_tag or "", "remove")
                if code == "selected":
                    code = "remove"
                if code == "remove" and plan.min_providers_shortfall is not None:
                    code = "min_providers_not_met"
            params: tuple[tuple[str, str], ...] = ()
            if code == "min_providers_not_met" and plan.min_providers_shortfall is not None:
                params = _min_providers_shortfall_params(plan.min_providers_shortfall)
            return VariantDecision(
                variant_id,
                old_tag,
                None,
                "remove",
                code,
                _decision_source(plan, "remove"),
                params=params,
            )
        return VariantDecision(None, None, None, "keep", "user_owned", "config")

    for item in plan.existing_items:
        decisions.append(existing_decision(item))
    for spec in plan.accepted:
        if spec.id in existing_ids:
            continue
        decisions.append(
            VariantDecision(
                spec.id,
                None,
                spec.tag,
                "add",
                "add",
                _decision_source(plan, "add"),
            )
        )
    for spec in plan.skipped_specs:
        decisions.append(
            VariantDecision(
                spec.id,
                None,
                spec.tag,
                "skip",
                "skip_user_owned_conflict",
                _decision_source(plan, "skip"),
            )
        )
    return tuple(
        replace(
            decision,
            variant_id=(
                safe_display_text(decision.variant_id) if decision.variant_id is not None else None
            ),
            old_tag=safe_display_text(decision.old_tag) if decision.old_tag is not None else None,
            new_tag=safe_display_text(decision.new_tag) if decision.new_tag is not None else None,
        )
        for decision in decisions
    )


def _build_model_delta(plan: _ModelPlan, catalog_source: str | None) -> ModelDelta:
    sources: list[str] = []
    if catalog_source:
        sources.append(catalog_source)
    if plan.cache_source and plan.cache_source not in sources:
        sources.append(plan.cache_source)
    if not sources and plan.status in ("not_found", "failed"):
        sources.append("api")
    reordered = bool(
        plan.config_changed and plan.added == 0 and plan.updated == 0 and plan.removed == 0
    )
    skip_reasons: tuple[str, ...] = ()
    if plan.status in ("failed", "conflict", "empty"):
        skip_reasons = (plan.reason_code or plan.status,)
    dropped_reasons = ("max_variants",) if plan.dropped_variant_ids else ()
    return ModelDelta(
        key=safe_display_text(plan.model_key),
        api_id=safe_display_text(plan.api_model_id),
        status=plan.status,
        sources=tuple(sources),
        selected_tags=tuple(safe_display_text(tag) for tag in plan.selected_tags),
        spec_ids=tuple(safe_display_text(item) for item in plan.spec_ids),
        accepted_ids=tuple(safe_display_text(spec.id) for spec in plan.accepted),
        added=plan.added,
        updated=plan.updated,
        removed=plan.removed,
        reordered=reordered,
        auto_count=plan.auto_variants,
        reasoning_count=plan.reasoning_variants,
        decisions=_build_decisions(plan),
        issues=_model_issues(plan),
        skip_reasons=skip_reasons,
        dropped_reasons=dropped_reasons,
        dropped_ids=tuple(safe_display_text(item) for item in plan.dropped_variant_ids),
    )


def _check_cancelled(cancelled: CancelFn | None) -> None:
    if cancelled is not None and cancelled():
        raise OperationCancelled("Update cancelled")


def _emit_progress(
    progress: ProgressFn | None,
    phase: str,
    completed: int = 0,
    total: int | None = None,
    model_key: str | None = None,
) -> None:
    if progress is not None:
        progress(Progress(phase=phase, completed=completed, total=total, model_key=model_key))


class _PreviewLogCollector(logging.Handler):
    """Capture read-only preview messages locally instead of external handlers."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._lock = threading.Lock()
        self._records: list[tuple[int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = safe_display_text(record.getMessage())
        except Exception:  # pragma: no cover - defensive for malformed log records
            return
        with self._lock:
            self._records.append((int(record.levelno), message))

    def records(self) -> tuple[tuple[int, str], ...]:
        with self._lock:
            return tuple(self._records)


def _preview_logger(collector: _PreviewLogCollector) -> logging.Logger:
    logger = logging.Logger("opencode_provider_sync.preview", level=logging.DEBUG)
    logger.propagate = False
    logger.addHandler(collector)
    return logger


def _preview_log_issues(collector: _PreviewLogCollector) -> list[Issue]:
    issues: list[Issue] = []
    for level, message in collector.records():
        if level >= logging.ERROR:
            severity = "error"
        elif level >= logging.WARNING:
            severity = "warning"
        elif level >= logging.INFO:
            severity = "info"
        else:
            severity = "debug"
        issues.append(_issue("preview_log", severity, message, field="logging"))
    return issues


def _settings_consistency_payload(settings: Settings) -> dict[str, Any]:
    data = _canonical_value(settings)
    if not isinstance(data, dict):
        return {}
    payload = cast(dict[str, Any], data)
    payload.pop("base_dir", None)
    if settings.config_path:
        resolved_config = settings.resolved_config_path()
        if resolved_config is not None:
            payload["config_path"] = normalize_target_path(resolved_config)
    if settings.backups.dir:
        payload["backups"]["dir"] = normalize_target_path(settings.resolved_backup_dir(Path(".")))
    resolved_log = settings.resolved_log_file()
    if resolved_log is not None:
        payload["logging"]["file"] = normalize_target_path(resolved_log)
    return payload


def _validate_settings_overrides(overrides: Mapping[str, Any]) -> dict[str, Any]:
    allowed = {item.name for item in fields(Settings)}
    validated: dict[str, Any] = {}
    for key, value in overrides.items():
        if not isinstance(key, str) or key not in allowed:
            raise SettingsError(f"Unknown settings override: {key!r}")
        validated[key] = value
    return validated


def _resolve_update_settings(request: UpdateRequest) -> tuple[Settings, FileVersion]:
    supplied = request.settings
    overrides = _validate_settings_overrides(request.settings_overrides)

    def apply_overrides(base: Settings) -> Settings:
        return replace(base, **overrides) if overrides else base

    if request.settings_path is not None:
        settings_path = Path(request.settings_path)
        if settings_path.exists():
            if not settings_path.is_file():
                raise SettingsError(f"Settings path is not a file: {settings_path}")
            try:
                settings_snapshot = take_snapshot(settings_path)
            except Exception as exc:
                raise SettingsError(f"Cannot read settings file {settings_path}: {exc}") from None
            # Re-validate the exact bytes to reject invalid TOML before planning.
            parsed_settings = parse_settings_bytes(
                settings_snapshot.data,
                base_dir=settings_path.parent,
                source=settings_path,
            )
            current_version = FileVersion.from_snapshot(settings_path, settings_snapshot)
            if request.settings_version is not None and current_version != request.settings_version:
                raise PlanChanged(
                    f"Settings file {settings_path} changed before update preparation"
                )
            expected = apply_overrides(parsed_settings)
            if supplied is not None and _canonical_json_bytes(
                _settings_consistency_payload(supplied)
            ) != _canonical_json_bytes(_settings_consistency_payload(expected)):
                raise SettingsError(f"Settings object conflicts with settings file {settings_path}")
            return copy.deepcopy(expected), current_version
        if request.explicit_settings:
            raise SettingsError(f"Settings file not found: {settings_path}")
        current_version = FileVersion.from_bytes(settings_path, b"", exists=False)
        if request.settings_version is not None and current_version != request.settings_version:
            raise PlanChanged(f"Settings file {settings_path} changed before update preparation")
        base = supplied if supplied is not None else Settings()
        return copy.deepcopy(apply_overrides(base)), current_version
    base = supplied if supplied is not None else Settings()
    settings = copy.deepcopy(apply_overrides(base))
    if request.settings_version is not None:
        return settings, request.settings_version
    synthetic_payload = {
        "settings": _effective_settings_payload(settings),
        "options": _options_payload(request.options),
    }
    settings_version = FileVersion(
        normalized_path="<arguments>",
        exists=False,
        sha256=_canonical_sha256(synthetic_payload),
    )
    return settings, settings_version


def _validate_client_policy(client: Any, settings: Settings, options: UpdateOptions) -> None:
    # An injected client may be stricter (for example offline=True), but it must
    # never bypass offline/refresh/no-cache policy promised by the request.
    if hasattr(client, "offline"):
        if bool(options.offline) and not bool(client.offline):
            raise ToolError(
                "Injected OpenRouter client policy mismatch for offline: expected True, got False"
            )
    if hasattr(client, "refresh"):
        actual_refresh = bool(client.refresh)
        if actual_refresh != bool(options.refresh):
            raise ToolError(
                "Injected OpenRouter client policy mismatch for refresh: "
                f"expected {bool(options.refresh)}, got {actual_refresh}"
            )
    if hasattr(client, "no_cache"):
        expected_no_cache = bool(options.no_cache or not settings.cache.enabled)
        actual_no_cache = bool(client.no_cache)
        if expected_no_cache and not actual_no_cache:
            raise ToolError(
                "Injected OpenRouter client policy mismatch for no_cache: expected True, got False"
            )


def _prepare_read_only_client(client: Any, logger: logging.Logger) -> Any:
    api_client = copy.copy(client)
    if hasattr(api_client, "dry_run"):
        api_client.dry_run = True
    for log_attribute in ("_log", "logger"):
        if hasattr(api_client, log_attribute):
            try:
                api_client.__setattr__(log_attribute, logger)
            except Exception:  # pragma: no cover - defensive for custom clients
                pass
    for cache_attribute in ("_cache", "cache"):
        cache = getattr(api_client, cache_attribute, None)
        if cache is None or not hasattr(cache, "_log"):
            continue
        cache_copy = copy.copy(cache)
        cache_copy._log = logger
        try:
            api_client.__setattr__(cache_attribute, cache_copy)
        except Exception:  # pragma: no cover - defensive for custom clients
            pass
    return api_client


def _version_for_path(path: Path) -> FileVersion:
    try:
        return FileVersion.from_path(path)
    except Exception as exc:
        raise PlanChanged(f"Input {path} changed or became unreadable: {exc}") from None


def _verify_prepared_unchanged(prepared: PreparedUpdate) -> None:
    request = prepared._request
    snapshot = prepared._target_snapshot
    try:
        current_target = take_snapshot(request.target)
    except Exception as exc:
        raise PlanChanged(
            f"Configuration {request.target} changed or became unreadable: {exc}"
        ) from None
    if current_target.exists != snapshot.exists or (
        current_target.exists and current_target.sha256 != snapshot.sha256
    ):
        raise PlanChanged(
            f"Configuration {request.target} was modified during the update; aborting without writing"
        )
    settings_path = _effective_settings_path(request.settings_path, prepared._settings_version)
    if settings_path is not None:
        if _version_for_path(settings_path) != prepared._settings_version:
            raise PlanChanged("Settings file changed after the update plan was prepared")
    state_path = StateStore(request.paths, request.target).path
    if _version_for_path(state_path) != prepared._state_version:
        raise PlanChanged("Ownership state changed after the update plan was prepared")


def prepare_update(
    request: UpdateRequest,
    *,
    client: Any | None = None,
    progress: ProgressFn | None = None,
    cancelled: CancelFn | None = None,
) -> PreparedUpdate:
    """Build a complete update plan without writing, prompting or printing."""
    return _prepare_update_impl(
        request,
        client=client,
        progress=progress,
        cancelled=cancelled,
        allow_cache_write=False,
    )


def _prepare_update_impl(
    request: UpdateRequest,
    *,
    client: Any | None,
    progress: ProgressFn | None,
    cancelled: CancelFn | None,
    allow_cache_write: bool,
) -> PreparedUpdate:
    options = copy.deepcopy(request.options)
    target = Path(request.target).expanduser().absolute()
    paths = request.paths

    if options.offline and options.refresh:
        raise ToolError("--offline cannot be combined with --refresh")
    _check_cancelled(cancelled)
    _emit_progress(progress, "read", 0, 1)

    settings, settings_version = _resolve_update_settings(request)
    _check_cancelled(cancelled)
    settings_path = _effective_settings_path(request.settings_path, settings_version)
    validate_target_path(
        target,
        paths,
        settings=settings,
        settings_path=settings_path,
    )
    target_snapshot = take_snapshot(target)
    target_version = FileVersion.from_snapshot(target, target_snapshot)

    doc = _load_doc_from_snapshot(target, target_snapshot)
    original_text = doc.text
    _check_cancelled(cancelled)
    store = StateStore(paths, target)
    try:
        state_snapshot = take_snapshot(store.path)
    except Exception as exc:
        raise StateError(f"Cannot read ownership state {store.path}: {exc}") from None
    state_version = FileVersion.from_snapshot(store.path, state_snapshot)
    state, state_warnings = store.load_bytes(
        state_snapshot.data if state_snapshot.exists else None,
        exists=state_snapshot.exists,
    )
    _check_cancelled(cancelled)
    _emit_progress(progress, "read", 1, 1)

    preview_log = _PreviewLogCollector()
    preview_logger = _preview_logger(preview_log)
    if client is None:
        api_client: Any = services.make_client(
            settings,
            paths,
            offline=options.offline,
            no_cache=options.no_cache,
            dry_run=not allow_cache_write,
            refresh=options.refresh,
            logger=preview_logger if not allow_cache_write else None,
            client_factory=OpenRouterClient,
            cancelled=cancelled,
        )
    else:
        _validate_client_policy(client, settings, options)
        if allow_cache_write:
            api_client = client
        else:
            # Never write cache entries or external logs while preparing a read-only
            # plan, even if the caller passed an applying client with a connected logger.
            api_client = _prepare_read_only_client(client, preview_logger)
        if cancelled is not None:
            attach_cancellation = getattr(api_client, "_set_cancellation", None)
            if callable(attach_cancellation):
                attach_cancellation(cancelled)

    _check_cancelled(cancelled)
    allow_stale = options.allow_stale_cache or settings.cache.allow_stale_updates
    selection_warnings: list[str] = []
    catalog_state: dict[str, Any] = {"attempted": False, "result": None, "error": None}

    def get_catalog() -> FetchResult[Any]:
        if not catalog_state["attempted"]:
            catalog_state["attempted"] = True
            _check_cancelled(cancelled)
            _emit_progress(progress, "catalog", 0, 1)
            try:
                catalog_result = api_client.get_models(allow_stale=allow_stale)
            except ToolError as exc:
                catalog_state["error"] = exc
                raise
            _check_cancelled(cancelled)
            catalog_state["result"] = catalog_result
            _emit_progress(progress, "catalog", 1, 1)
            return cast(FetchResult[Any], catalog_result)
        if catalog_state["error"] is not None:
            raise catalog_state["error"]
        return cast(FetchResult[Any], catalog_state["result"])

    selected, selection_protected = _select_models(
        doc,
        settings,
        options,
        api_client,
        allow_stale=allow_stale,
        warnings=selection_warnings,
        get_catalog=get_catalog,
    )
    _check_cancelled(cancelled)

    effective_settings: dict[str, Settings] = {}
    needs_model_metadata = False
    run_overrides = services.RunOverrides(
        sort=options.sort,
        exclude_providers=tuple(options.exclude_providers),
        min_quantization_bits=options.min_quantization_bits,
        allow_unknown_quantization=options.allow_unknown_quantization,
        include_endpoint_tags=(
            None if options.include_endpoint_tags is None else tuple(options.include_endpoint_tags)
        ),
        exclude_endpoint_tags=(
            None if options.exclude_endpoint_tags is None else tuple(options.exclude_endpoint_tags)
        ),
    )
    for model_key, api_id in selected.items():
        effective = services.effective_settings(settings, model_key, api_id, run_overrides)
        effective_settings[model_key] = effective
        if effective.reasoning.mode != "disabled":
            needs_model_metadata = True

    models_by_id: dict[str, Any] = {}
    metadata_error: str | None = None
    metadata_reason_code: str | None = None
    model_issues_by_id: dict[str, tuple[MetadataIssue, ...]] = {}
    catalog_entries = 0
    cache_sources: dict[str, int] = {}
    initial_warnings: list[str] = []
    if needs_model_metadata:
        try:
            models_result = get_catalog()
        except ToolError as exc:
            metadata_error = safe_display_text(str(exc))
            metadata_reason_code = (
                "incomplete_response"
                if isinstance(exc, ModelNotFoundError)
                else failure_reason_code(exc)
            )
        else:
            raw_models = list(models_result.data)
            catalog_entries = len(raw_models)
            models_by_id = {
                model.id: model
                for model in raw_models
                if isinstance(getattr(model, "id", None), str)
            }
            if models_result.fallback_reason is not None:
                metadata_error = (
                    f"OpenRouter model metadata request failed "
                    f"({models_result.fallback_reason}); stale fallback is not safe"
                )
                metadata_reason_code = models_result.fallback_reason
            grouped: dict[str, list[MetadataIssue]] = {}
            for issue in models_result.metadata_issues:
                if issue.model_id:
                    grouped.setdefault(issue.model_id, []).append(issue)
            model_issues_by_id = {key: tuple(value) for key, value in grouped.items()}
            metadata_key = f"models:{models_result.source}"
            cache_sources[metadata_key] = cache_sources.get(metadata_key, 0) + 1
            if models_result.source == "cache-stale":
                initial_warnings.append(
                    "Using stale cached OpenRouter model metadata for reasoning capabilities"
                )

    if not selected:
        _check_cancelled(cancelled)
        _emit_progress(progress, "plan", 0, 0)
        empty_issues: list[Issue] = []
        for warning in state_warnings:
            empty_issues.append(_issue("state_warning", "warning", warning, field="state"))
        for warning in selection_warnings:
            code = "legacy_model" if warning.startswith("Legacy ") else "selection_warning"
            empty_issues.append(_issue(code, "warning", warning))
        for warning in initial_warnings:
            empty_issues.append(_issue("stale_cache", "warning", warning))
        empty_issues.extend(_preview_log_issues(preview_log))
        versions = PlanVersions(
            target=target_version,
            settings=settings_version,
            state=state_version,
        )
        fingerprint_payload = {
            "paths": _fingerprint_paths(paths, target, settings_path, settings),
            "versions": _versions_payload(versions),
            "options": _options_payload(options),
            "allow_stale": allow_stale,
            "models": [],
            "resources": [],
            "final_config_sha256": sha256_bytes(
                target_snapshot.data if target_snapshot.exists else b""
            ),
            "state_sha256": _canonical_sha256(
                {
                    "target": normalize_target_path(target),
                    "models": {k: v.to_json() for k, v in state.models.items()},
                }
            ),
        }
        plan_id = _canonical_sha256(fingerprint_payload)
        preview = Preview(
            plan_id=plan_id,
            target=target,
            source=request.target_source,
            versions=versions,
            models=(),
            counts=PreviewCounts(),
            config_changed=False,
            state_changed=False,
            redacted_diff="",
            issues=tuple(empty_issues),
            can_apply=False,
            state_only=False,
        )
        _emit_progress(progress, "check", 0, 1)
        if _version_for_path(target) != target_version:
            raise PlanChanged("Configuration changed while the update plan was being prepared")
        if settings_path is not None and _version_for_path(settings_path) != settings_version:
            raise PlanChanged("Settings file changed while the update plan was being prepared")
        if _version_for_path(store.path) != state_version:
            raise PlanChanged("Ownership state changed while the update plan was being prepared")
        _check_cancelled(cancelled)
        _emit_progress(progress, "check", 1, 1)
        _emit_progress(progress, "done", 1, 1)
        return PreparedUpdate(
            preview=preview,
            _request=request,
            _target_snapshot=target_snapshot,
            _state_snapshot=state_snapshot,
            _settings=settings,
            _settings_version=settings_version,
            _state_version=state_version,
            _new_bytes=None,
            _new_state=state.copy(),
            _new_text=original_text,
            _original_text=original_text,
            _plans=(),
            _work_doc=doc,
            _cache_sources=cache_sources,
            _initial_warnings=tuple(initial_warnings),
            _state_warnings=tuple(state_warnings),
            _selection_warnings=tuple(selection_warnings),
            _no_models_selected=True,
        )

    _check_cancelled(cancelled)
    unique_api_ids = list(dict.fromkeys(selected.values()))
    endpoints_total = len(unique_api_ids)
    first_key_by_api = {api_id: key for key, api_id in selected.items()}
    _emit_progress(progress, "endpoints", 0, endpoints_total)

    def on_endpoint_done(api_id: str, completed: int, total: int) -> None:
        _emit_progress(
            progress,
            "endpoints",
            completed,
            total,
            model_key=first_key_by_api.get(api_id),
        )

    outcomes = _fetch_all_endpoints(
        api_client,
        selected,
        allow_stale=allow_stale,
        max_concurrency=settings.network.max_concurrency,
        cancelled=cancelled,
        on_done=on_endpoint_done,
    )
    _check_cancelled(cancelled)

    plans: list[_ModelPlan] = []
    total_models = len(selected)
    _emit_progress(progress, "plan", 0, total_models)
    for index, (model_key, api_id) in enumerate(selected.items(), start=1):
        _check_cancelled(cancelled)
        outcome = outcomes[model_key]
        effective = effective_settings[model_key]
        model_info = models_by_id.get(api_id)
        model_reasoning = model_info.reasoning if model_info is not None else None
        model_metadata_error = metadata_error
        model_metadata_reason = metadata_reason_code
        catalog_usable = catalog_entries == 0 or bool(models_by_id)
        if (
            effective.reasoning.mode != "disabled"
            and model_metadata_error is None
            and needs_model_metadata
            and catalog_usable
            and api_id not in models_by_id
        ):
            model_metadata_error = f"model {api_id!r} is not present in OpenRouter model metadata"
            model_metadata_reason = "incomplete_response"
        if model_key in selection_protected:
            protected_error, protected_code = selection_protected[model_key]
            plan = _plan_model(
                model_key,
                api_id,
                "failed",
                protected_error,
                doc=doc,
                state=state,
                settings=effective,
                options=options,
                logger=_LOGGER,
                model_reasoning=model_reasoning,
                metadata_error=model_metadata_error,
                reason_code=protected_code,
                metadata_reason_code=model_metadata_reason,
                model_metadata_issues=model_issues_by_id.get(api_id, ()),
            )
        else:
            plan = _plan_model(
                model_key,
                api_id,
                outcome.status,
                outcome.payload,
                doc=doc,
                state=state,
                settings=effective,
                options=options,
                logger=_LOGGER,
                model_reasoning=model_reasoning,
                metadata_error=model_metadata_error,
                reason_code=outcome.reason_code,
                metadata_reason_code=model_metadata_reason,
                model_metadata_issues=model_issues_by_id.get(api_id, ()),
            )
        _check_cancelled(cancelled)
        plans.append(plan)
        _emit_progress(progress, "plan", index, total_models, model_key=model_key)

    for plan in plans:
        if plan.cache_source:
            cache_key = f"endpoints:{plan.cache_source}"
            cache_sources[cache_key] = cache_sources.get(cache_key, 0) + 1

    _check_cancelled(cancelled)
    # Compute the new document in memory, one model at a time so offsets stay valid.
    work_doc = doc if doc.exists else ConfigDocument.for_new_file(target)
    expected_data = copy.deepcopy(doc.data) if doc.exists else {"$schema": SCHEMA_URL}
    new_state = state.copy()
    new_models: dict[str, ModelRecord] = {}
    config_changed = False

    for plan in plans:
        _check_cancelled(cancelled)
        if plan.status in ("failed", "empty", "conflict"):
            if plan.model_key in state.models:
                new_models[plan.model_key] = state.models[plan.model_key]
            continue
        desired_configs = [spec.to_config() for spec in plan.accepted]
        if plan.status == "not_found":
            desired_configs = []
        if plan.config_changed:
            info_now = work_doc.get_variant_info(plan.model_key)
            keep_items = [
                item for item in info_now.items if item.id is None or item.id not in plan.owned_ids
            ]
            new_text = work_doc.build_model_variants_update(
                plan.model_key,
                plan.owned_ids,
                desired_configs,
                keep_items=keep_items,
            )
            work_doc = work_doc.with_text(new_text)
            expected_variants = [item.data for item in keep_items] + desired_configs
            _expected_set_variants(expected_data, plan.model_key, expected_variants)
            config_changed = True
        if plan.accepted:
            old_record = state.models.get(plan.model_key)
            created_entry = not plan.existing_items and not (
                state.models.get(plan.model_key) is not None
            )
            new_models[plan.model_key] = ModelRecord(
                api_model_id=plan.api_model_id,
                variants={
                    spec.id: VariantRecord(
                        tag=spec.tag,
                        provider_name=spec.provider_name,
                        spec=spec.to_config(),
                    )
                    for spec in plan.accepted
                },
                created_model_entry=bool(
                    old_record.created_model_entry if old_record else created_entry
                ),
            )

    _check_cancelled(cancelled)
    processed_keys = {plan.model_key for plan in plans}
    for key, record in state.models.items():
        if key not in processed_keys:
            new_models[key] = record
    new_state.models = new_models
    state_changed = not _semantic_equal(
        {k: v.to_json() for k, v in state.models.items()},
        {k: v.to_json() for k, v in new_state.models.items()},
    )
    if config_changed and not _semantic_equal(work_doc.data, expected_data):
        raise ConfigError("Internal error: planned configuration does not match expected result")
    new_text = work_doc.text
    new_bytes = (
        work_doc.encode_text(new_text)
        if config_changed
        else (target_snapshot.data if target_snapshot.exists else b"")
    )
    old_managed = services.confirmed_managed_variants(doc, state)
    new_managed = services.confirmed_managed_variants(work_doc, new_state)
    redacted_diff = (
        _safe_redacted_diff_with_ownership(
            original_text,
            new_text,
            target,
            old_managed=old_managed,
            new_managed=new_managed,
        )
        if config_changed
        else ""
    )

    catalog_result = catalog_state["result"]
    catalog_source = catalog_result.source if catalog_result is not None else None
    deltas = tuple(_build_model_delta(plan, catalog_source) for plan in plans)
    preview_issues: list[Issue] = []
    for warning in state_warnings:
        preview_issues.append(_issue("state_warning", "warning", warning, field="state"))
    for warning in selection_warnings:
        code = "legacy_model" if warning.startswith("Legacy ") else "selection_warning"
        preview_issues.append(_issue(code, "warning", warning))
    for warning in initial_warnings:
        preview_issues.append(_issue("stale_cache", "warning", warning))
    preview_issues.extend(_preview_log_issues(preview_log))
    for delta in deltas:
        preview_issues.extend(delta.issues)

    versions = PlanVersions(
        target=target_version,
        settings=settings_version,
        state=state_version,
    )
    selected_api_ids = set(selected.values())
    resource_entries: list[dict[str, Any]] = []
    if catalog_state["attempted"]:
        catalog_res = catalog_state["result"]
        catalog_err = catalog_state["error"]
        resource_entries.append(
            {
                "key": "models",
                "source": catalog_res.source if catalog_res is not None else None,
                "fallback_reason": catalog_res.fallback_reason if catalog_res is not None else None,
                "error_code": failure_reason_code(catalog_err)
                if isinstance(catalog_err, BaseException)
                else None,
                "stale_allowed": allow_stale,
                "metadata_issues": _metadata_issues_payload(
                    tuple(
                        issue
                        for issue in (catalog_res.metadata_issues if catalog_res else ())
                        if issue.model_id in selected_api_ids
                    )
                ),
            }
        )
    for api_id in sorted(unique_api_ids):
        model_key = first_key_by_api[api_id]
        outcome = outcomes[model_key]
        entry: dict[str, Any] = {
            "key": f"endpoints:{api_id}",
            "status": outcome.status,
            "reason_code": outcome.reason_code,
            "stale_allowed": allow_stale,
        }
        if outcome.status == "ok" and isinstance(outcome.payload, FetchResult):
            entry.update(
                {
                    "source": outcome.payload.source,
                    "fallback_reason": outcome.payload.fallback_reason,
                    "metadata_issues": _metadata_issues_payload(outcome.payload.metadata_issues),
                }
            )
        else:
            entry.update(
                {
                    "source": None,
                    "fallback_reason": None,
                    "metadata_issues": [],
                    "error": safe_display_text(str(outcome.payload)),
                }
            )
        resource_entries.append(entry)
    resource_entries.sort(key=lambda item: str(item.get("key")))

    model_entries: list[dict[str, Any]] = []
    for plan, delta in zip(plans, deltas, strict=True):
        api_id = plan.api_model_id
        effective = effective_settings[plan.model_key]
        model_entries.append(
            {
                "key": plan.model_key,
                "api_id": api_id,
                "effective": _effective_settings_payload(effective),
                "outcome": _outcome_payload(outcomes[plan.model_key]),
                "catalog": _model_info_payload(models_by_id.get(api_id)),
                "catalog_metadata_issues": _metadata_issues_payload(
                    model_issues_by_id.get(api_id, ())
                ),
                "plan": {
                    "status": plan.status,
                    "reason_code": plan.reason_code,
                    "accepted": [_canonical_value(spec.to_config()) for spec in plan.accepted],
                    "added": plan.added,
                    "updated": plan.updated,
                    "removed": plan.removed,
                    "reordered": delta.reordered,
                    "selected_tags": list(plan.selected_tags),
                    "decisions": [_canonical_value(decision) for decision in delta.decisions],
                },
            }
        )
    model_entries.sort(key=lambda item: str(item["key"]))

    fingerprint_payload = {
        "paths": _fingerprint_paths(paths, target, settings_path, settings),
        "versions": _versions_payload(versions),
        "options": _options_payload(options),
        "allow_stale": allow_stale,
        "models": model_entries,
        "resources": resource_entries,
        "final_config_sha256": sha256_bytes(new_bytes),
        "state_sha256": _canonical_sha256(
            {
                "target": normalize_target_path(target),
                "models": {k: v.to_json() for k, v in new_state.models.items()},
            }
        ),
    }
    plan_id = _canonical_sha256(fingerprint_payload)

    counts = PreviewCounts(
        models_processed=len(deltas),
        variants_added=sum(delta.added for delta in deltas),
        variants_updated=sum(delta.updated for delta in deltas),
        variants_removed=sum(delta.removed for delta in deltas),
        reordered=sum(1 for delta in deltas if delta.reordered),
        auto_variants=sum(delta.auto_count for delta in deltas),
        reasoning_variants=sum(delta.reasoning_count for delta in deltas),
        failures=sum(1 for delta in deltas if delta.status == "failed"),
        conflicts=sum(len(plan.conflict_lines) for plan in plans),
    )
    can_apply = bool(config_changed or state_changed)
    preview = Preview(
        plan_id=plan_id,
        target=target,
        source=request.target_source,
        versions=versions,
        models=deltas,
        counts=counts,
        config_changed=config_changed,
        state_changed=state_changed,
        redacted_diff=redacted_diff,
        issues=tuple(preview_issues),
        can_apply=can_apply,
        state_only=bool(state_changed and not config_changed),
    )

    _check_cancelled(cancelled)
    _emit_progress(progress, "check", 0, 1)
    if _version_for_path(target) != target_version:
        raise PlanChanged("Configuration changed while the update plan was being prepared")
    if settings_path is not None and _version_for_path(settings_path) != settings_version:
        raise PlanChanged("Settings file changed while the update plan was being prepared")
    if _version_for_path(store.path) != state_version:
        raise PlanChanged("Ownership state changed while the update plan was being prepared")
    _check_cancelled(cancelled)
    _emit_progress(progress, "check", 1, 1)
    _emit_progress(progress, "done", 1, 1)

    return PreparedUpdate(
        preview=preview,
        _request=request,
        _target_snapshot=target_snapshot,
        _state_snapshot=state_snapshot,
        _settings=settings,
        _settings_version=settings_version,
        _state_version=state_version,
        _new_bytes=new_bytes if config_changed else None,
        _new_state=new_state,
        _new_text=new_text,
        _original_text=original_text,
        _plans=tuple(plans),
        _work_doc=work_doc,
        _cache_sources=cache_sources,
        _initial_warnings=tuple(initial_warnings),
        _state_warnings=tuple(state_warnings),
        _selection_warnings=tuple(selection_warnings),
        _no_models_selected=False,
    )


def _fingerprint_paths(
    paths: AppPaths,
    target: Path,
    settings_path: Path | None,
    settings: Settings,
) -> dict[str, Any]:
    return {
        "target": normalize_target_path(target),
        "settings": normalize_target_path(settings_path) if settings_path is not None else None,
        "settings_file": normalize_target_path(paths.settings_file),
        "state_dir": normalize_target_path(paths.state_dir),
        "cache_dir": normalize_target_path(paths.cache_dir),
        "backup_dir": normalize_target_path(paths.backup_dir),
        "log_dir": normalize_target_path(paths.log_dir),
        "state_file": normalize_target_path(paths.state_file_for_target(target)),
        "lock_file": normalize_target_path(paths.lock_file_for_target(target)),
        "target_backup_dir": normalize_target_path(paths.backups_dir_for_target(target)),
        "resolved_backup_dir": normalize_target_path(
            settings.resolved_backup_dir(paths.backups_dir_for_target(target))
        ),
        "home": normalize_target_path(Path.home()),
    }


def _versions_payload(versions: PlanVersions) -> dict[str, Any]:
    return {
        "target": _canonical_value(versions.target),
        "settings": _canonical_value(versions.settings),
        "state": _canonical_value(versions.state),
    }


def run_update(
    target: Path,
    target_source: str,
    settings: Settings,
    options: UpdateOptions,
    paths: AppPaths,
    *,
    interactive: bool = False,
    assume_yes: bool = False,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    logger: logging.Logger | None = None,
    client: Any | None = None,
    settings_path: Path | None = None,
    explicit_settings: bool = False,
    settings_version: FileVersion | None = None,
    settings_overrides: Mapping[str, Any] | None = None,
) -> UpdateResult:
    log = logger or _LOGGER
    result = UpdateResult(target=str(target), target_source=target_source)

    if options.offline and options.refresh:
        raise ToolError("--offline cannot be combined with --refresh")
    if not options.dry_run and not (assume_yes or options.assume_yes) and not interactive:
        raise ToolError("Refusing to modify configuration without --yes in non-interactive mode")

    override_map = dict(settings_overrides or {})
    initial_request = UpdateRequest(
        target=target,
        target_source=target_source,
        paths=paths,
        settings=settings,
        options=options,
        settings_path=settings_path,
        explicit_settings=explicit_settings,
        settings_version=settings_version,
        settings_overrides=override_map,
    )
    resolved_settings, resolved_version = _resolve_update_settings(initial_request)
    validate_target_path(
        Path(target).expanduser().absolute(),
        paths,
        settings=resolved_settings,
        settings_path=_effective_settings_path(settings_path, resolved_version),
    )

    def acquire_and_run() -> UpdateResult:
        return _run_update_locked(
            target,
            target_source,
            resolved_settings,
            options,
            paths,
            result=result,
            interactive=interactive,
            assume_yes=assume_yes or options.assume_yes,
            input_fn=input_fn,
            print_fn=print_fn,
            log=log,
            client=client,
            settings_path=settings_path,
            explicit_settings=explicit_settings,
            settings_version=resolved_version,
            settings_overrides=override_map,
        )

    if options.dry_run:
        return acquire_and_run()
    lock = FileLock(
        paths.lock_file_for_target(target),
        timeout=resolved_settings.lock_timeout_seconds,
    )
    with lock:
        return acquire_and_run()


def _run_update_locked(
    target: Path,
    target_source: str,
    settings: Settings,
    options: UpdateOptions,
    paths: AppPaths,
    *,
    result: UpdateResult,
    interactive: bool,
    assume_yes: bool,
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
    log: logging.Logger,
    client: Any | None,
    settings_path: Path | None = None,
    explicit_settings: bool = False,
    settings_version: FileVersion | None = None,
    settings_overrides: Mapping[str, Any] | None = None,
) -> UpdateResult:
    if not options.dry_run:
        recovery_check = check_recovery(paths, target, cleanup=True, settings=settings)
        if recovery_check.status == "recovery_required":
            raise RecoveryRequiredError(
                recovery_check.message
                or "Recovery is required before updating this configuration target"
            )
    api_client = client if client is not None else _build_client(settings, paths, options, log)
    request = UpdateRequest(
        target=target,
        target_source=target_source,
        paths=paths,
        settings=settings,
        options=options,
        settings_path=settings_path,
        explicit_settings=explicit_settings,
        settings_version=settings_version,
        settings_overrides=dict(settings_overrides or {}),
    )
    prepared = _prepare_update_impl(
        request,
        client=api_client,
        progress=None,
        cancelled=None,
        allow_cache_write=not options.dry_run,
    )
    for warning in prepared._state_warnings:
        log.warning(safe_display_text(warning))
    for warning in prepared._selection_warnings:
        log.warning(safe_display_text(warning))

    if prepared._no_models_selected:
        result.status = "no_changes"
        result.lines.append("No OpenRouter models selected for update; nothing to do.")
        print_fn(safe_display_text(result.lines[-1]))
        return result

    plans = prepared._plans
    config_changed = prepared.preview.config_changed
    state_changed = prepared.preview.state_changed

    result.warnings.extend(safe_display_text(warning) for warning in prepared._initial_warnings)
    for plan in plans:
        result.models_processed += 1
        result.conflicts.extend(safe_display_text(conflict) for conflict in plan.conflict_lines)
        result.warnings.extend(safe_display_text(warning) for warning in plan.warnings)
        if plan.min_providers_shortfall is not None:
            result.warnings.append(
                safe_display_text(
                    _min_providers_shortfall_message(plan.model_key, plan.min_providers_shortfall)
                )
            )
        result.selected_endpoints += plan.selected_endpoints
        result.reasoning_variants += plan.reasoning_variants
        result.auto_variants += plan.auto_variants
        if options.explain and plan.explain_lines:
            result.lines.extend(safe_display_text(line) for line in plan.explain_lines)
        if plan.status == "failed":
            result.failures.append(_failure_message(plan))
            continue
        if plan.status == "empty":
            result.lines.append(
                safe_display_text(
                    f"Model {plan.model_key}: OpenRouter reports no endpoints; existing variants kept"
                )
            )
            continue
        if plan.status == "conflict":
            result.conflicts.append(
                safe_display_text(plan.error or f"Model {plan.model_key}: conflict")
            )
            continue
        result.variants_added += plan.added
        result.variants_updated += plan.updated
        result.variants_removed += plan.removed
        if plan.config_changed or plan.added or plan.updated or plan.removed or plan.conflict_lines:
            parts = []
            if plan.added:
                parts.append(f"+{plan.added}")
            if plan.updated:
                parts.append(f"~{plan.updated}")
            if plan.removed:
                parts.append(f"-{plan.removed}")
            if not parts and plan.config_changed:
                parts.append("reordered")
            if parts:
                result.lines.append(
                    safe_display_text(f"Model {plan.model_key}: {' '.join(parts)} variant(s)")
                )
        if plan.status == "ok":
            result.lines.append(
                safe_display_text(
                    f"Model {plan.model_key}: {plan.selected_endpoints} endpoint(s) selected, "
                    f"{plan.reasoning_variants} reasoning variant(s), "
                    f"{plan.auto_variants} auto variant(s)"
                )
            )

    # Raw document text may contain secrets; never expose it through the result DTO.
    result.old_text = None
    result.new_text = None
    result.config_changed = config_changed
    result.state_changed = state_changed
    result.cache_sources = dict(prepared._cache_sources)
    result.diff = prepared.preview.redacted_diff

    for plan in plans:
        if plan.status == "not_found":
            result.lines.append(
                safe_display_text(
                    f"Model {plan.model_key}: not found in OpenRouter (HTTP 404); "
                    "tool-owned variants removed"
                )
            )
    for warning in result.warnings:
        log.warning(warning)
        result.lines.append(f"Warning: {warning}")
    for conflict in result.conflicts:
        log.warning(conflict)
    if result.failures and (options.dry_run or options.explain):
        for failure in result.failures:
            result.lines.append(f"Failure: {failure}")

    if not config_changed and not state_changed:
        result.status = "no_changes"
        result.lines.append("No changes: configuration is already up to date.")
        for line in result.lines:
            print_fn(safe_display_text(line))
        if result.failures:
            result.exit_code = 1
            for failure in result.failures:
                log.error(failure)
        return result

    if config_changed:
        result.lines.append(safe_display_text(f"Configuration: {target} ({target_source})"))
    if result.diff and options.show_diff:
        print_fn(result.diff)

    for line in result.lines:
        print_fn(safe_display_text(line))

    if options.dry_run:
        result.status = "dry_run"
        result.lines.append("Dry run: no files were modified.")
        print_fn(safe_display_text(result.lines[-1]))
        if result.failures:
            result.exit_code = 1
        return result

    if not assume_yes:
        answer = input_fn("Apply these changes? [y/N]: ").strip().lower()
        if answer not in ("y", "yes"):
            result.status = "aborted"
            result.lines.append("Aborted; nothing was written.")
            print_fn(safe_display_text(result.lines[-1]))
            return result

    _verify_prepared_unchanged(prepared)
    commit = _commit_prepared_update(prepared, paths=paths)
    if commit.status == "no_changes":
        result.status = "no_changes"
        result.config_changed = False
        result.state_changed = False
        result.lines.append("No changes: configuration is already up to date.")
        print_fn(safe_display_text(result.lines[-1]))
        if result.failures:
            result.exit_code = 1
            for failure in result.failures:
                log.error(failure)
        return result
    if not commit.applied:
        error = commit._error
        if error is not None:
            raise error
        raise TransactionError(f"Update failed with status {commit.status}")

    result.applied = True
    result.backup_name = commit.backup_name
    if result.backup_name:
        log.debug("Backup verified: %s", result.backup_name)
        result.lines.append(f"Backup: {safe_display_text(result.backup_name)}")
        print_fn(safe_display_text(result.lines[-1]))
    result.status = "partial" if result.failures else "applied"
    result.lines.append(safe_display_text(f"Updated {target}"))
    print_fn(safe_display_text(result.lines[-1]))
    commit_pair_issues = commit.issues[len(prepared.preview.issues) :]
    for issue in commit_pair_issues:
        if issue.severity != "warning":
            continue
        warning = safe_display_text(issue.message)
        if not warning or warning in result.warnings:
            continue
        result.warnings.append(warning)
        log.warning(warning)
        result.lines.append(f"Warning: {warning}")
        print_fn(safe_display_text(result.lines[-1]))
    if result.failures:
        result.exit_code = 1
        for failure in result.failures:
            log.error(failure)
    return result


def _commit_prepared_update(
    prepared: PreparedUpdate,
    *,
    paths: AppPaths,
    reason: str = "pre-update",
) -> CommitResult:
    settings = prepared._settings
    target = Path(prepared.preview.target)
    store = StateStore(paths, target)
    state_before = prepared._state_snapshot
    if prepared.preview.state_changed:
        state_after: bytes | None = store.prepare_state_bytes(prepared._new_state)
    else:
        state_after = state_before.data if state_before.exists else None
    if prepared._new_bytes is not None:
        after = prepared._new_bytes
    else:
        after = prepared._target_snapshot.data if prepared._target_snapshot.exists else b""
    backup_dir = settings.resolved_backup_dir(paths.backups_dir_for_target(target))
    manager = BackupManager(backup_dir, keep=settings.backups.keep, target_path=str(target))
    result = commit_pair(
        target,
        prepared._target_snapshot,
        after,
        state_before,
        state_after,
        paths=paths,
        manager=manager,
        reason=reason,
        lock_timeout=settings.lock_timeout_seconds,
        settings_path=_effective_settings_path(
            prepared._request.settings_path, prepared._settings_version
        ),
        settings_version=prepared._settings_version,
        settings=settings,
    )
    combined_issues = tuple(prepared.preview.issues) + tuple(result.issues)
    return replace(
        result,
        issues=combined_issues,
        counts=prepared.preview.counts,
    )


def apply_update(
    prepared: PreparedUpdate,
    *,
    confirmed_id: str,
    client: Any | None = None,
    progress: ProgressFn | None = None,
    cancelled: CancelFn | None = None,
) -> CommitResult:
    """Apply a confirmed GUI update plan after re-verifying all inputs."""
    preview = prepared.preview
    if confirmed_id != preview.plan_id:
        error = PlanChanged("Update plan confirmation does not match the prepared plan")
        return CommitResult(
            status="stale",
            exit_code=1,
            issues=(_issue("plan_changed", "error", str(error)),),
            counts=preview.counts,
            _error=error,
        )
    if cancelled is not None and cancelled():
        return CommitResult(
            status="cancelled",
            exit_code=130,
            counts=preview.counts,
        )
    if not preview.can_apply:
        failures = int(getattr(preview.counts, "failures", 0))
        return CommitResult(
            status="no_changes",
            applied=False,
            exit_code=1 if failures > 0 else 0,
            issues=preview.issues,
            counts=preview.counts,
        )
    request = prepared._request
    try:
        candidate = prepare_update(
            request,
            client=client,
            progress=progress,
            cancelled=cancelled,
        )
    except OperationCancelled:
        return CommitResult(
            status="cancelled",
            exit_code=130,
            counts=preview.counts,
        )
    except (PlanChanged, SettingsError, ConfigError) as exc:
        return CommitResult(
            status="stale",
            exit_code=1,
            issues=(_issue("plan_changed", "error", str(exc)),),
            counts=preview.counts,
            _error=exc,
        )
    except ToolError as exc:
        return CommitResult(
            status="failed",
            exit_code=1,
            issues=(_issue("recheck_failed", "error", str(exc)),),
            counts=preview.counts,
            _error=exc,
        )
    if candidate.preview.plan_id != preview.plan_id:
        plan_error = PlanChanged("Update plan changed during re-verification; confirm the new plan")
        return CommitResult(
            status="stale",
            exit_code=1,
            issues=(_issue("plan_changed", "error", str(plan_error)),),
            counts=preview.counts,
            _error=plan_error,
        )
    if not candidate.preview.can_apply:
        failures = int(getattr(candidate.preview.counts, "failures", 0))
        return CommitResult(
            status="no_changes",
            applied=False,
            exit_code=1 if failures > 0 else 0,
            issues=candidate.preview.issues,
            counts=candidate.preview.counts,
        )
    if cancelled is not None and cancelled():
        return CommitResult(
            status="cancelled",
            exit_code=130,
            counts=candidate.preview.counts,
        )
    settings = candidate._settings
    target = Path(candidate.preview.target)
    validate_target_path(
        target,
        request.paths,
        settings=settings,
        settings_path=_effective_settings_path(request.settings_path, candidate._settings_version),
    )
    commit: CommitResult | None = None
    notification_issues: list[Issue] = []

    def notify_commit(completed: int, stage: str) -> None:
        if progress is None:
            return
        try:
            progress(Progress(phase="commit", completed=completed, total=1))
        except Exception as exc:
            notification_issues.append(
                _issue(
                    "notification_error",
                    "warning",
                    f"Progress notification failed {stage}: {safe_display_text(str(exc))}",
                )
            )

    try:
        lock = FileLock(
            request.paths.lock_file_for_target(target),
            timeout=settings.lock_timeout_seconds,
        )
        with lock:
            recovery_check = check_recovery(request.paths, target, cleanup=True, settings=settings)
            if recovery_check.status == "recovery_required":
                recovery_error = RecoveryRequiredError(
                    recovery_check.message
                    or "Recovery is required before updating this configuration target"
                )
                return CommitResult(
                    status="recovery_required",
                    exit_code=1,
                    backup_name=recovery_check.backup_name,
                    issues=tuple(candidate.preview.issues) + recovery_check.issues,
                    counts=candidate.preview.counts,
                    _error=recovery_error,
                )
            try:
                _verify_prepared_unchanged(candidate)
            except PlanChanged as exc:
                return CommitResult(
                    status="stale",
                    exit_code=1,
                    issues=tuple(candidate.preview.issues)
                    + (_issue("plan_changed", "error", str(exc)),),
                    counts=candidate.preview.counts,
                    _error=exc,
                )
            if cancelled is not None and cancelled():
                return CommitResult(
                    status="cancelled",
                    exit_code=130,
                    counts=candidate.preview.counts,
                )
            # Irreversible commit phase: cancellation is forbidden from this point on.
            notify_commit(0, "before commit")
            commit = _commit_prepared_update(
                candidate,
                paths=request.paths,
            )
    except LockError as exc:
        return CommitResult(
            status="failed",
            exit_code=1,
            issues=(_issue("lock_error", "error", str(exc)),),
            counts=preview.counts,
            _error=exc,
        )
    if commit is None:
        return CommitResult(
            status="failed",
            exit_code=1,
            issues=(_issue("commit_failed", "error", "Update commit did not produce a result"),),
            counts=preview.counts,
        )
    notify_commit(1, "after commit")
    if notification_issues:
        commit = replace(
            commit,
            issues=tuple(commit.issues) + tuple(notification_issues),
        )
    if commit.status == "applied" and commit.counts is not None:
        failures = int(getattr(commit.counts, "failures", 0))
        if failures > 0:
            return replace(commit, status="partial", exit_code=1)
    return commit
