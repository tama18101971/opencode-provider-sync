"""Update orchestration: selection, fetching, ownership, dry-run, backup, atomic write."""

from __future__ import annotations

import copy
import fnmatch
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import services
from .api import (
    FetchResult,
    MetadataIssue,
    OpenRouterClient,
    failure_reason_code,
    validate_model_id,
)
from .backup import BackupManager
from .config import SCHEMA_URL, ConfigDocument, VariantItemInfo
from .errors import (
    ApiError,
    ConfigError,
    EmptyEndpointsError,
    ModelNotFoundError,
    StateError,
    ToolError,
)
from .logging_utils import make_redacted_diff as _safe_redacted_diff
from .logging_utils import redact_secrets_text
from .paths import AppPaths
from .providers import ModelReasoning, ProviderEndpoint, sort_value_unavailable_for_all
from .selection import LONG_VARIANT_LIST_WARNING, SelectionPlan, plan_selection
from .settings import Settings
from .state import FileLock, ModelRecord, StateStore, TargetState, VariantRecord
from .transaction import (
    FileSnapshot,
    atomic_write_bytes,
    ensure_unchanged,
    take_snapshot,
)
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
    explain: bool = False
    refresh: bool = False


@dataclass
class UpdateResult:
    exit_code: int = 0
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
    decision_reasons: dict[str, str] = field(default_factory=dict)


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
        return ConfigDocument.load(path)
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
) -> dict[str, _FetchOutcome]:
    """Fetch endpoints once per API model id; returns config key -> outcome."""

    def fetch_one(api_id: str) -> tuple[str, _FetchOutcome]:
        try:
            result: FetchResult[list[ProviderEndpoint]] = client.get_endpoints(
                api_id, allow_stale=allow_stale
            )
            return api_id, _FetchOutcome("ok", result)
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
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="openrouter") as executor:
        futures = [executor.submit(fetch_one, api_id) for api_id in unique_api_ids]
        for future in futures:
            api_id, outcome = future.result()
            by_api_id[api_id] = outcome
    return {key: by_api_id[api_id] for key, api_id in selected.items()}


def _select_models(
    doc: ConfigDocument,
    settings: Settings,
    options: UpdateOptions,
    client: Any,
    *,
    allow_stale: bool,
    warnings: list[str],
) -> dict[str, str]:
    refs = services.configured_models(doc)
    for ref in refs:
        if ref.origin == "legacy":
            warnings.append(
                f"Legacy provider.openrouter.models.{ref.key} found (deprecated OpenCode v1 layout); "
                "its variants are left untouched"
            )
    all_map = {ref.key: ref.api_id for ref in refs}

    def find_key(api_id: str) -> str | None:
        if api_id in all_map and all_map[api_id] == api_id:
            return api_id
        for key, value in all_map.items():
            if value == api_id:
                return key
        return None

    selected: dict[str, str] = {}
    if options.cli_models:
        for raw in options.cli_models:
            api_id = validate_model_id(raw.strip())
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
        models_result: FetchResult[Any] = client.get_models(allow_stale=allow_stale)
        if options.refresh and models_result.fallback_reason is not None:
            raise ApiError(
                f"OpenRouter model metadata request failed ({models_result.fallback_reason}); "
                "refresh is not safe"
            )
        free_ids = {model.id for model in models_result.data if model.is_free}
        dropped = [api for key, api in selected.items() if api not in free_ids]
        for key, api_id in list(selected.items()):
            if api_id not in free_ids:
                del selected[key]
        if dropped:
            warnings.append(
                f"--free-only skipped {len(dropped)} non-free or unknown model(s): {', '.join(sorted(dropped)[:8])}"
                + (" ..." if len(dropped) > 8 else "")
            )
    return selected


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
            is_relevant = bool(settings.filters.quantizations)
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
                    f"Model {model_key}: duplicate variant id {item.id!r} found; leaving all copies untouched"
                )
            continue
        record = owned_records.get(item.id)
        if (
            record is not None
            and record.spec.get("id") == item.id
            and _semantic_equal(record.spec, item.data)
        ):
            owned_ids.add(item.id)
        else:
            if record is not None:
                conflict_lines.append(
                    f"Model {model_key}: variant {item.id!r} was modified by the user; leaving it untouched"
                )
            user_items.append(item)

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
        )
        return plan

    specs: list[VariantSpec] = []
    selection: SelectionPlan | None = None
    fetch_result: FetchResult[list[ProviderEndpoint]] | None = None
    endpoints: list[ProviderEndpoint] = []
    response_tags: set[str] = set()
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
                reason_code="empty",
                decision_reasons=_preserved_decision_reasons(existing_items, "empty"),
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
            )
        specs = selection.specs

    user_ids = {item.id for item in user_items if item.id is not None}
    decision_reasons: dict[str, str] = {}
    for item in user_items:
        if item.id is not None:
            decision_reasons.setdefault(item.id, "user_owned")
    accepted: list[VariantSpec] = []
    for spec in specs:
        if spec.id in user_ids:
            conflict_lines.append(
                f"Model {model_key}: variant name conflict {spec.id!r} already exists as a user variant; skipped"
            )
            decision_reasons.setdefault(spec.id, "skip_user_owned_conflict")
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
    added = sum(1 for spec in accepted if spec.id not in old_owned_data)
    updated = len(updated_ids)
    removed = sum(1 for vid in old_owned_data if vid not in desired_ids)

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
        decision_reasons=decision_reasons,
    )
    return plan


def _semantic_equal(left: Any, right: Any) -> bool:
    from .jsonc import semantic_equal

    return semantic_equal(left, right)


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
) -> UpdateResult:
    log = logger or _LOGGER
    result = UpdateResult(target=str(target), target_source=target_source)

    if options.offline and options.refresh:
        raise ToolError("--offline cannot be combined with --refresh")
    if not options.dry_run and not (assume_yes or options.assume_yes) and not interactive:
        raise ToolError("Refusing to modify configuration without --yes in non-interactive mode")

    def acquire_and_run() -> UpdateResult:
        return _run_update_locked(
            target,
            target_source,
            settings,
            options,
            paths,
            result=result,
            interactive=interactive,
            assume_yes=assume_yes or options.assume_yes,
            input_fn=input_fn,
            print_fn=print_fn,
            log=log,
            client=client,
        )

    if options.dry_run:
        return acquire_and_run()
    lock = FileLock(paths.lock_file_for_target(target), timeout=settings.lock_timeout_seconds)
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
) -> UpdateResult:
    snapshot = take_snapshot(target)
    doc = _load_doc_from_snapshot(target, snapshot)
    original_text = doc.text

    store = StateStore(paths, target)
    state, state_warnings = store.load()
    for warning in state_warnings:
        log.warning(warning)

    allow_stale = options.allow_stale_cache or settings.cache.allow_stale_updates
    api_client = client if client is not None else _build_client(settings, paths, options, log)

    selection_warnings: list[str] = []
    selected = _select_models(
        doc,
        settings,
        options,
        api_client,
        allow_stale=allow_stale,
        warnings=selection_warnings,
    )
    for warning in selection_warnings:
        log.warning(warning)

    if not selected:
        result.lines.append("No OpenRouter models selected for update; nothing to do.")
        print_fn(result.lines[-1])
        return result

    effective_settings: dict[str, Settings] = {}
    needs_model_metadata = False
    run_overrides = services.RunOverrides(
        sort=options.sort,
        exclude_providers=tuple(options.exclude_providers),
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
    if needs_model_metadata:
        try:
            models_result = api_client.get_models(allow_stale=allow_stale)
        except ToolError as exc:
            metadata_error = redact_secrets_text(str(exc))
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
                result.warnings.append(
                    "Using stale cached OpenRouter model metadata for reasoning capabilities"
                )

    outcomes = _fetch_all_endpoints(
        api_client,
        selected,
        allow_stale=allow_stale,
        max_concurrency=settings.network.max_concurrency,
    )

    plans: list[_ModelPlan] = []
    for model_key, api_id in selected.items():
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
        plan = _plan_model(
            model_key,
            api_id,
            outcome.status,
            outcome.payload,
            doc=doc,
            state=state,
            settings=effective,
            options=options,
            logger=log,
            model_reasoning=model_reasoning,
            metadata_error=model_metadata_error,
            reason_code=outcome.reason_code,
            metadata_reason_code=model_metadata_reason,
            model_metadata_issues=model_issues_by_id.get(api_id, ()),
        )
        plans.append(plan)

    # Compute the new document in memory, one model at a time so offsets stay valid.
    work_doc = doc if doc.exists else ConfigDocument.for_new_file(target)
    expected_data = copy.deepcopy(doc.data) if doc.exists else {"$schema": SCHEMA_URL}
    new_state = state.copy()
    new_models: dict[str, ModelRecord] = {}
    config_changed = False

    for plan in plans:
        result.models_processed += 1
        if plan.cache_source:
            cache_key = f"endpoints:{plan.cache_source}"
            cache_sources[cache_key] = cache_sources.get(cache_key, 0) + 1
        result.conflicts.extend(plan.conflict_lines)
        result.warnings.extend(plan.warnings)
        result.selected_endpoints += plan.selected_endpoints
        result.reasoning_variants += plan.reasoning_variants
        result.auto_variants += plan.auto_variants
        if options.explain and plan.explain_lines:
            result.lines.extend(plan.explain_lines)
        if plan.status == "failed":
            message = plan.error or "unknown error"
            if not message.startswith(f"Model {plan.model_key}:"):
                message = f"Model {plan.model_key}: {message}"
            result.failures.append(message)
            if plan.model_key in state.models:
                new_models[plan.model_key] = state.models[plan.model_key]
            continue
        if plan.status == "empty":
            result.lines.append(
                f"Model {plan.model_key}: OpenRouter reports no endpoints; existing variants kept"
            )
            if plan.model_key in state.models:
                new_models[plan.model_key] = state.models[plan.model_key]
            continue
        if plan.status == "conflict":
            result.conflicts.append(plan.error or f"Model {plan.model_key}: conflict")
            if plan.model_key in state.models:
                new_models[plan.model_key] = state.models[plan.model_key]
            continue

        desired_configs = [spec.to_config() for spec in plan.accepted]
        if plan.status == "not_found":
            desired_configs = []
        result.variants_added += plan.added
        result.variants_updated += plan.updated
        result.variants_removed += plan.removed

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
        # If no accepted variants remain, the state record is intentionally dropped.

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
                result.lines.append(f"Model {plan.model_key}: {' '.join(parts)} variant(s)")
        if plan.status == "ok":
            result.lines.append(
                f"Model {plan.model_key}: {plan.selected_endpoints} endpoint(s) selected, "
                f"{plan.reasoning_variants} reasoning variant(s), "
                f"{plan.auto_variants} auto variant(s)"
            )

    # Preserve state records for models that were not part of this selection.
    processed_keys = {plan.model_key for plan in plans}
    for key, record in state.models.items():
        if key not in processed_keys:
            new_models[key] = record
    new_state.models = new_models

    state_changed = not _semantic_equal(
        {k: v.to_json() for k, v in state.models.items()},
        {k: v.to_json() for k, v in new_state.models.items()},
    )

    if config_changed:
        if not _semantic_equal(work_doc.data, expected_data):
            raise ConfigError(
                "Internal error: planned configuration does not match expected result"
            )
    new_text = work_doc.text
    # Raw document text may contain secrets; never expose it through the result DTO.
    result.old_text = None
    result.new_text = None
    result.config_changed = config_changed
    result.state_changed = state_changed
    result.cache_sources = cache_sources
    result.diff = make_redacted_diff(original_text, new_text, target) if config_changed else ""

    for plan in plans:
        if plan.status == "not_found":
            result.lines.append(
                f"Model {plan.model_key}: not found in OpenRouter (HTTP 404); tool-owned variants removed"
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
        result.lines.append("No changes: configuration is already up to date.")
        for line in result.lines:
            print_fn(line)
        if result.failures:
            result.exit_code = 1
            for failure in result.failures:
                log.error(failure)
        return result

    if config_changed:
        result.lines.append(f"Configuration: {target} ({target_source})")
    if result.diff and options.show_diff:
        print_fn(result.diff)

    for line in result.lines:
        print_fn(line)

    if options.dry_run:
        result.lines.append("Dry run: no files were modified.")
        print_fn(result.lines[-1])
        if result.failures:
            result.exit_code = 1
        return result

    if not assume_yes:
        answer = input_fn("Apply these changes? [y/N]: ").strip().lower()
        if answer not in ("y", "yes"):
            result.lines.append("Aborted; nothing was written.")
            print_fn(result.lines[-1])
            return result

    if config_changed:
        ensure_unchanged(target, snapshot)
        new_bytes = work_doc.encode_text(new_text)
        backup_dir = settings.resolved_backup_dir(paths.backups_dir_for_target(target))
        backup_mgr = BackupManager(backup_dir, keep=settings.backups.keep, target_path=str(target))
        backup_info = None
        if snapshot.exists:
            try:
                state_bytes = store.path.read_bytes() if store.path.is_file() else None
            except OSError:
                state_bytes = None
            backup_info, created = backup_mgr.create(
                snapshot.data,
                target_path=str(target),
                reason="pre-update",
                state_data=state_bytes,
            )
            if created:
                log.info("Backup created: %s", backup_info.path)
            else:
                log.info("Latest backup already contains identical content: %s", backup_info.path)
        atomic_write_bytes(target, new_bytes, expected=snapshot)
        result.backup_name = backup_info.name if backup_info else None
        result.applied = True
        try:
            store.save(new_state)
        except StateError:
            _rollback_after_state_failure(target, snapshot, new_bytes)
            raise
        if result.backup_name:
            result.lines.append(f"Backup: {result.backup_name}")
            print_fn(result.lines[-1])
    else:
        store.save(new_state)
        result.applied = True

    try:
        from .state import LastTargetStore

        last_store = LastTargetStore(paths)
        if last_store.load() != str(target):
            last_store.save(target)
    except Exception:  # pragma: no cover - convenience only
        pass

    result.lines.append(f"Updated {target}")
    print_fn(result.lines[-1])
    if result.failures:
        result.exit_code = 1
        for failure in result.failures:
            log.error(failure)
    return result


def _rollback_after_state_failure(
    target: Path, snapshot: FileSnapshot, written_bytes: bytes
) -> None:
    try:
        current = take_snapshot(target)
        if current.exists and current.data != written_bytes:
            raise TransactionErrorRollback(
                "configuration was modified externally after writing; rollback skipped"
            )
        if snapshot.exists:
            if not current.exists:
                raise TransactionErrorRollback(
                    "configuration was removed externally after writing; rollback skipped"
                )
            atomic_write_bytes(target, snapshot.data, expected=current)
        else:
            if current.exists:
                target.unlink()
    except Exception as exc:
        backup_note = (
            " The original configuration bytes are preserved in the pre-update backup."
            if snapshot.exists
            else ""
        )
        raise StateError(
            "State could not be saved and automatic rollback of the configuration failed "
            f"({exc}). External changes were left untouched.{backup_note}"
        ) from exc


class TransactionErrorRollback(Exception):
    pass
