"""Deterministic endpoint selection and variant planning pipeline.

Order of operations:
1. normalize endpoint metadata (done by the API layer);
2. apply include/exclude filters and compatibility requirements;
3. check reasoning capabilities (supported / unsupported / unknown);
4. sort;
5. reserve slots for always_include_providers endpoints;
6. apply max_providers;
7. generate provider reasoning variants and Auto variants;
8. apply max_variants (without removing user variants or mandatory favorites);
9. report conflicts / truncation / long-list diagnostics.

This module is shared by ``update`` and ``list-providers --explain``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from .logging_utils import safe_display_text
from .providers import (
    SUPPORT_SUPPORTED,
    SUPPORT_UNKNOWN,
    ModelReasoning,
    ProviderEndpoint,
    clean_endpoint_tags,
    endpoint_effort_support,
    endpoint_exclusion_diagnostics,
    missing_endpoint_tag_warnings,
    missing_endpoint_tags,
    model_effort_support,
    provider_matches,
    sort_endpoints,
)
from .settings import Settings
from .variants import VariantSpec, build_variant_specs, requested_efforts

LONG_VARIANT_LIST_WARNING = 12


@dataclass
class EndpointDiagnostic:
    endpoint: ProviderEndpoint
    filter_ok: bool
    filter_reasons: tuple[str, ...] = ()
    filter_codes: tuple[str, ...] = ()
    reasoning_support: dict[str, str] = field(default_factory=dict)
    kept_efforts: tuple[str, ...] = ()
    reasoning_reasons: tuple[str, ...] = ()
    favorite: bool = False
    selected: bool = False
    decision: str = ""


@dataclass(frozen=True)
class MinProvidersShortfall:
    actual: int
    minimum: int


@dataclass
class SelectionPlan:
    settings: Settings
    diagnostics: list[EndpointDiagnostic]
    filtered: list[ProviderEndpoint]
    eligible: list[ProviderEndpoint]
    sorted_eligible: list[ProviderEndpoint]
    selected: list[ProviderEndpoint]
    efforts_by_tag: dict[str, tuple[str, ...]]
    auto_efforts: tuple[str, ...]
    auto_support: dict[str, str]
    auto_reasons: tuple[str, ...]
    specs: list[VariantSpec]
    favorite_tags: set[str]
    favorite_patterns: list[str]
    favorite_warnings: list[str]
    warnings: list[str]
    conflicts: list[str]
    dropped_variants: list[str]
    selected_endpoint_count: int
    reasoning_variants: int
    auto_variants: int
    missing_endpoint_tags: tuple[str, ...] = ()
    min_providers_shortfall: MinProvidersShortfall | None = None


def plan_selection(
    endpoints: Sequence[ProviderEndpoint],
    settings: Settings,
    *,
    model_key: str,
    model_reasoning: ModelReasoning | None,
    sort_override: str | None = None,
    extra_exclude_providers: Sequence[str] = (),
) -> SelectionPlan:
    requested = requested_efforts(settings.reasoning)
    mode = settings.reasoning.mode
    policy = settings.reasoning.unsupported_policy
    exclude_providers = list(settings.exclude_providers) + list(extra_exclude_providers)
    favorite_patterns = [p for p in settings.always_include_providers if p.strip()]

    diagnostics: list[EndpointDiagnostic] = []
    conflicts: list[str] = []
    favorite_warnings: list[str] = []
    endpoint_tags = [endpoint.tag for endpoint in endpoints]
    missing_tags = tuple(missing_endpoint_tags(settings.filters, endpoint_tags))
    endpoint_tag_warnings = missing_endpoint_tag_warnings(
        settings.filters, endpoint_tags, model_key=model_key
    )
    included_tags = clean_endpoint_tags(settings.filters.include_endpoint_tags)
    excluded_tag_set = set(clean_endpoint_tags(settings.filters.exclude_endpoint_tags))
    tag_conflicts: list[str] = []
    for tag in included_tags:
        if tag in excluded_tag_set and tag not in tag_conflicts:
            tag_conflicts.append(tag)

    for endpoint in endpoints:
        filter_details = endpoint_exclusion_diagnostics(
            endpoint, settings.filters, exclude_providers=exclude_providers
        )
        filter_reasons = [detail.message for detail in filter_details]
        diag = EndpointDiagnostic(
            endpoint=endpoint,
            filter_ok=not filter_reasons,
            filter_reasons=tuple(filter_reasons),
            filter_codes=tuple(detail.code for detail in filter_details),
        )
        if requested:
            support: dict[str, str] = {}
            kept: list[str] = []
            reasoning_reasons: list[str] = []
            for effort in requested:
                status = endpoint_effort_support(endpoint, model_reasoning, effort)
                support[effort] = status
                if diag.filter_ok:
                    if status == SUPPORT_SUPPORTED or (
                        status == SUPPORT_UNKNOWN and policy == "include_unknown"
                    ):
                        kept.append(effort)
                    elif policy == "error":
                        reasoning_reasons.append(
                            f"reasoning effort {effort!r} is {status} for this endpoint"
                        )
                    else:
                        reasoning_reasons.append(
                            f"skipped reasoning effort {effort!r}: support is {status}"
                        )
            diag.reasoning_support = support
            diag.kept_efforts = tuple(kept)
            diag.reasoning_reasons = tuple(reasoning_reasons)
            if diag.filter_ok and policy == "error" and reasoning_reasons:
                conflicts.append(
                    f"Model {model_key}: endpoint {endpoint.tag}: " + "; ".join(reasoning_reasons)
                )
        diagnostics.append(diag)

    filtered = [d.endpoint for d in diagnostics if d.filter_ok]
    if mode == "disabled":
        for diag in diagnostics:
            if diag.filter_ok:
                diag.kept_efforts = ()
        eligible = list(filtered)
    else:
        eligible = [d.endpoint for d in diagnostics if d.filter_ok and d.kept_efforts]

    sorted_eligible = sort_endpoints(
        eligible,
        sort_override or settings.sort,
        preferred_providers=settings.preferred_providers,
        cost=settings.cost,
    )
    sorted_tags = [ep.tag for ep in sorted_eligible]

    # Always-include favorites: reserve places only for endpoints that passed all
    # filters and reasoning checks. Report why unavailable matches were skipped.
    favorite_tags: set[str] = set()
    for pattern in favorite_patterns:
        matched = [d for d in diagnostics if provider_matches(d.endpoint, pattern)]
        if not matched:
            favorite_warnings.append(
                f"Model {model_key}: always_include_providers {pattern!r} "
                "did not match any OpenRouter endpoint"
            )
            continue
        eligible_matches = 0
        for diag in matched:
            if not diag.filter_ok:
                favorite_warnings.append(
                    f"Model {model_key}: always_include_providers {pattern!r} endpoint "
                    f"{diag.endpoint.tag} excluded by filters: " + "; ".join(diag.filter_reasons)
                )
            elif mode != "disabled" and not diag.kept_efforts:
                reason = "; ".join(diag.reasoning_reasons) or "no supported reasoning effort"
                favorite_warnings.append(
                    f"Model {model_key}: always_include_providers {pattern!r} endpoint "
                    f"{diag.endpoint.tag} excluded by reasoning support: {reason}"
                )
            else:
                diag.favorite = True
                favorite_tags.add(diag.endpoint.tag)
                eligible_matches += 1
        if eligible_matches == 0 and not any(
            d.filter_ok or (mode != "disabled" and not d.kept_efforts) for d in matched
        ):  # pragma: no cover - defensive; individual warnings already emitted
            favorite_warnings.append(
                f"Model {model_key}: always_include_providers {pattern!r} matched no eligible endpoint"
            )

    # Apply max_providers after sort with favorite reservation.
    max_providers = settings.max_providers
    if max_providers > 0 and max_providers < settings.min_providers:
        conflicts.append(
            f"Model {model_key}: max_providers={max_providers} is less than "
            f"min_providers={settings.min_providers}; cannot satisfy both limits"
        )
    favorites_sorted = [ep for ep in sorted_eligible if ep.tag in favorite_tags]
    if max_providers > 0 and len(favorites_sorted) > max_providers:
        conflicts.append(
            f"Model {model_key}: always_include_providers matches "
            f"{len(favorites_sorted)} eligible endpoint(s) "
            f"({', '.join(ep.tag for ep in favorites_sorted)}) which exceeds "
            f"max_providers={max_providers}"
        )
    if max_providers <= 0:
        selected = list(sorted_eligible)
    else:
        favorite_tag_set = {ep.tag for ep in favorites_sorted}
        non_favorites = [ep for ep in sorted_eligible if ep.tag not in favorite_tag_set]
        remaining = max(0, max_providers - len(favorites_sorted))
        chosen_tags = set(favorite_tag_set) | {ep.tag for ep in non_favorites[:remaining]}
        selected = [ep for ep in sorted_eligible if ep.tag in chosen_tags]

    selected_tag_set = {ep.tag for ep in selected}
    for diag in diagnostics:
        tag = diag.endpoint.tag
        if not diag.filter_ok:
            diag.decision = "excluded by filters: " + "; ".join(diag.filter_reasons)
        elif mode != "disabled" and not diag.kept_efforts:
            diag.decision = "excluded by reasoning support: " + "; ".join(diag.reasoning_reasons)
        elif tag in selected_tag_set:
            diag.selected = True
            if tag in favorite_tags:
                diag.decision = "selected (always_include_providers reserved slot)"
            elif (
                max_providers > 0
                and len(selected) >= max_providers
                and len(sorted_eligible) > max_providers
            ):
                diag.decision = "selected by sort order within max_providers"
            else:
                diag.decision = "selected"
        elif tag in sorted_tags:
            if max_providers > 0:
                diag.decision = f"not selected: max_providers={max_providers} limit after sort"
            else:  # pragma: no cover - defensive
                diag.decision = "not selected"
        else:
            diag.decision = "excluded"

    # Auto variant reasoning capability is model-level; OpenRouter enforces the
    # requirement at routing time via provider.require_parameters=true.
    auto_support: dict[str, str] = {}
    auto_reasons: list[str] = []
    auto_kept: list[str] = []
    if requested and settings.routing.include_auto_variant:
        for effort in requested:
            status = model_effort_support(model_reasoning, effort)
            auto_support[effort] = status
            if status == SUPPORT_SUPPORTED or (
                status == SUPPORT_UNKNOWN and policy == "include_unknown"
            ):
                auto_kept.append(effort)
            elif policy == "error":
                auto_reasons.append(f"Auto reasoning effort {effort!r} is {status} at model level")
                conflicts.append(
                    f"Model {model_key}: Auto variant: reasoning effort {effort!r} is {status}"
                )
            else:
                auto_reasons.append(
                    f"skipped Auto reasoning effort {effort!r}: support is {status}"
                )

    efforts_by_tag = {
        d.endpoint.tag: d.kept_efforts
        for d in diagnostics
        if d.filter_ok and mode != "disabled" and d.kept_efforts
    }
    specs: list[VariantSpec] = []
    dropped_variants: list[str] = []
    warnings: list[str] = []
    min_providers_shortfall: MinProvidersShortfall | None = None
    if settings.filters.min_quantization_bits > 0 and not filtered:
        quant_excluded = any(
            "quant_low" in reason or "quant_unknown" in reason
            for diag in diagnostics
            for reason in diag.filter_reasons
        )
        if quant_excluded or settings.filters.min_quantization_bits > 32:
            warnings.append(
                f"Model {model_key}: filters.min_quantization_bits="
                f"{settings.filters.min_quantization_bits} leaves no eligible endpoints "
                "(empty result)"
            )
    if mode != "disabled" and requested:
        excluded_reasoning = [
            d.endpoint.tag for d in diagnostics if d.filter_ok and not d.kept_efforts
        ]
        partial_reasoning = [
            d
            for d in diagnostics
            if d.filter_ok and d.kept_efforts and len(d.kept_efforts) < len(requested)
        ]
        if excluded_reasoning:
            warnings.append(
                f"Model {model_key}: {len(excluded_reasoning)} endpoint(s) excluded by "
                "reasoning capability: "
                + ", ".join(excluded_reasoning[:6])
                + (" ..." if len(excluded_reasoning) > 6 else "")
                + " (use --explain for details)"
            )
        if partial_reasoning:
            detail = ", ".join(
                f"{d.endpoint.tag} ({'/'.join(e for e in requested if e not in d.kept_efforts)})"
                for d in partial_reasoning[:6]
            )
            warnings.append(
                f"Model {model_key}: {len(partial_reasoning)} endpoint(s) lack support for "
                f"some requested reasoning effort(s): {detail}"
                + (" ..." if len(partial_reasoning) > 6 else "")
            )
    for reason in auto_reasons:
        warnings.append(f"Model {model_key}: Auto variant {reason}")
    for tag in tag_conflicts:
        safe_tag = repr(safe_display_text(tag, max_length=120))
        warnings.append(
            f"Model {model_key}: endpoint tag {safe_tag} is listed in both "
            "filters.include_endpoint_tags and filters.exclude_endpoint_tags "
            "(exclusion wins)"
        )
    warnings.extend(endpoint_tag_warnings)
    if not conflicts:
        if settings.min_providers > 0 and len(selected) < settings.min_providers:
            min_providers_shortfall = MinProvidersShortfall(
                actual=len(selected),
                minimum=settings.min_providers,
            )
        specs = build_variant_specs(
            selected,
            settings,
            efforts_by_tag=efforts_by_tag if mode != "disabled" else None,
            auto_efforts=tuple(auto_kept) if mode != "disabled" else None,
        )
        max_variants = settings.max_variants
        if max_variants > 0 and len(specs) > max_variants:
            mandatory_ids = {
                spec.id for spec in specs if spec.tag is not None and spec.tag in favorite_tags
            }
            if len(mandatory_ids) > max_variants:
                conflicts.append(
                    f"Model {model_key}: always_include_providers require "
                    f"{len(mandatory_ids)} variant(s), exceeding max_variants={max_variants}; "
                    "mandatory variants are never silently dropped"
                )
                specs = []
            else:
                mandatory = [spec for spec in specs if spec.id in mandatory_ids]
                free_slots = max_variants - len(mandatory)
                kept_specs: list[VariantSpec] = []
                for spec in specs:
                    if spec.id in mandatory_ids:
                        kept_specs.append(spec)
                    elif free_slots > 0:
                        kept_specs.append(spec)
                        free_slots -= 1
                    else:
                        dropped_variants.append(spec.id)
                if settings.min_providers > 0:
                    kept_tags = {spec.tag for spec in kept_specs if spec.tag is not None}
                    if len(kept_tags) < settings.min_providers:
                        conflicts.append(
                            f"Model {model_key}: max_variants={max_variants} leaves only "
                            f"{len(kept_tags)} provider endpoint(s), fewer than "
                            f"min_providers={settings.min_providers}; cannot satisfy both limits"
                        )
                        specs = []
                        kept_specs = []
                if not conflicts:
                    warning = (
                        f"Model {model_key}: max_variants={max_variants} truncated "
                        f"{len(dropped_variants)} managed variant(s): "
                        + ", ".join(dropped_variants[:6])
                        + (" ..." if len(dropped_variants) > 6 else "")
                    )
                    warnings.append(warning)
                    specs = kept_specs
    if conflicts:
        specs = []
        dropped_variants = []

    selected_endpoint_count = sum(1 for d in diagnostics if d.selected)
    reasoning_variants = sum(1 for spec in specs if spec.effort is not None and not spec.is_auto)
    auto_variants = sum(1 for spec in specs if spec.is_auto)
    return SelectionPlan(
        settings=settings,
        diagnostics=diagnostics,
        filtered=filtered,
        eligible=eligible,
        sorted_eligible=sorted_eligible,
        selected=selected,
        efforts_by_tag=efforts_by_tag,
        auto_efforts=tuple(auto_kept),
        auto_support=auto_support,
        auto_reasons=tuple(auto_reasons),
        specs=specs,
        favorite_tags=favorite_tags,
        favorite_patterns=favorite_patterns,
        favorite_warnings=favorite_warnings,
        warnings=warnings,
        conflicts=conflicts,
        dropped_variants=dropped_variants,
        selected_endpoint_count=selected_endpoint_count,
        reasoning_variants=reasoning_variants,
        auto_variants=auto_variants,
        missing_endpoint_tags=missing_tags,
        min_providers_shortfall=min_providers_shortfall,
    )
