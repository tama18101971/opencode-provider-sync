"""Build OpenCode v2 variant specifications for OpenRouter endpoints."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .providers import ProviderEndpoint
from .settings import ReasoningSettings, Settings

VARIANT_PREFIX = "Provider: "
AUTO_VARIANT_ID = VARIANT_PREFIX + "Auto (OpenRouter)"
EFFORT_LABELS = {
    "none": "None",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "XHigh",
    "max": "Max",
}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class VariantSpec:
    id: str
    label: str
    body: dict[str, Any]
    tag: str | None = None
    provider_name: str | None = None
    settings: dict[str, Any] | None = None
    effort: str | None = None
    is_auto: bool = False

    def to_config(self) -> dict[str, Any]:
        config: dict[str, Any] = {"id": self.id}
        if self.settings is not None:
            config["settings"] = self.settings
        config["body"] = self.body
        return config


def sanitize_label(text: str, *, fallback: str = "provider", max_length: int = 60) -> str:
    """Make a readable, safe variant label (no control chars, no '#', bounded length)."""
    cleaned = _CONTROL_RE.sub(" ", text).replace("#", "-")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip()
    return cleaned or fallback


def _variant_id(label: str) -> str:
    return VARIANT_PREFIX + label


def effort_label(effort: str) -> str:
    return EFFORT_LABELS.get(effort.casefold(), effort.capitalize())


def requested_efforts(reasoning: ReasoningSettings) -> tuple[str, ...]:
    """Return the configured effort list in stable, duplicate-free order."""
    if reasoning.mode == "disabled":
        return ()
    if reasoning.mode == "fixed":
        return (reasoning.default_effort,)
    if reasoning.mode == "matrix":
        return tuple(dict.fromkeys(reasoning.efforts))
    return ()


def _variant_ids_for_label(label: str, efforts: tuple[str, ...]) -> list[str]:
    if not efforts:
        return [_variant_id(label)]
    return [_variant_id(f"{label} | {effort_label(effort)}") for effort in efforts]


def _reasoning_settings(effort: str) -> dict[str, Any]:
    # OpenCode's native OpenRouter protocol maps variant settings.reasoning to the
    # outgoing OpenRouter request body's ``reasoning`` object; verified by capture tests.
    return {"reasoning": {"effort": effort}}


def _select_endpoint_label(
    endpoint: ProviderEndpoint,
    *,
    duplicate_name: bool,
    used_ids: set[str],
    efforts: tuple[str, ...],
    max_length_base: int = 60,
) -> str:
    base_name = sanitize_label(
        endpoint.provider_name, fallback=endpoint.tag, max_length=max_length_base
    )

    def with_suffix(suffix: int | None) -> str:
        suffix_text = "" if suffix is None else f" {suffix}"
        max_length = 80
        # Reserve room for the numeric suffix so truncating a long tag can never
        # collapse every suffix attempt to the same 80-character label.
        available = max(1, max_length - len(suffix_text))
        prefix = sanitize_label(
            f"{base_name} ({endpoint.tag})", fallback=endpoint.tag, max_length=available
        )
        return f"{prefix}{suffix_text}"

    candidate = base_name
    if duplicate_name or any(
        item.casefold() in used_ids for item in _variant_ids_for_label(candidate, efforts)
    ):
        candidate = with_suffix(None)
    suffix = 2
    while any(item.casefold() in used_ids for item in _variant_ids_for_label(candidate, efforts)):
        candidate = with_suffix(suffix)
        suffix += 1
    return candidate


def build_variant_specs(
    endpoints: Sequence[ProviderEndpoint],
    settings: Settings,
    *,
    efforts_by_tag: dict[str, tuple[str, ...]] | None = None,
    auto_efforts: tuple[str, ...] | None = None,
) -> list[VariantSpec]:
    """Return pinned provider variants in endpoint order, plus the optional Auto variant.

    Managed variant ids always start with ``Provider: `` so they cannot collide with
    built-in reasoning variants such as ``low``, ``high``, ``max``.

    In reasoning modes each provider variant carries a `` | Effort`` suffix and
    sets ``settings.reasoning.effort``; the ``body.provider`` pin is preserved in
    the same variant so provider and reasoning can be selected together.
    """
    if len(endpoints) < settings.min_providers:
        return []
    reasoning_efforts = requested_efforts(settings.reasoning)
    if settings.reasoning.mode == "disabled":
        reasoning_efforts = ()
    name_counts = Counter(ep.provider_name.casefold() for ep in endpoints)
    auto_effort_values = (
        reasoning_efforts if auto_efforts is None else tuple(dict.fromkeys(auto_efforts))
    )
    reserved_auto_ids: set[str] = {AUTO_VARIANT_ID.casefold()}
    for effort in set(reasoning_efforts) | set(auto_effort_values):
        reserved_auto_ids.add(_variant_id(f"Auto (OpenRouter) | {effort_label(effort)}").casefold())
    used_ids: set[str] = set(reserved_auto_ids)
    specs: list[VariantSpec] = []
    for endpoint in endpoints:
        if reasoning_efforts:
            if efforts_by_tag is not None:
                efforts = tuple(dict.fromkeys(efforts_by_tag.get(endpoint.tag, ())))
            else:
                efforts = reasoning_efforts
            if not efforts:
                continue
        else:
            efforts = ()
        duplicate_name = name_counts[endpoint.provider_name.casefold()] > 1
        label = _select_endpoint_label(
            endpoint,
            duplicate_name=duplicate_name,
            used_ids=used_ids,
            efforts=efforts,
        )
        for variant_id in _variant_ids_for_label(label, efforts):
            used_ids.add(variant_id.casefold())
        if not efforts:
            specs.append(
                VariantSpec(
                    id=_variant_id(label),
                    label=label,
                    body={
                        "provider": {
                            "only": [endpoint.tag],
                            "allow_fallbacks": settings.routing.allow_fallbacks,
                        }
                    },
                    tag=endpoint.tag,
                    provider_name=endpoint.provider_name,
                )
            )
            continue
        for effort in efforts:
            provider_cfg: dict[str, Any] = {
                "only": [endpoint.tag],
                "allow_fallbacks": settings.routing.allow_fallbacks,
            }
            if settings.routing.allow_fallbacks:
                # Avoid a silent fallback to an endpoint that lacks reasoning support.
                provider_cfg["require_parameters"] = True
            specs.append(
                VariantSpec(
                    id=_variant_id(f"{label} | {effort_label(effort)}"),
                    label=f"{label} | {effort_label(effort)}",
                    body={"provider": provider_cfg},
                    tag=endpoint.tag,
                    provider_name=endpoint.provider_name,
                    settings=_reasoning_settings(effort),
                    effort=effort,
                )
            )
    if settings.routing.include_auto_variant:
        if not reasoning_efforts:
            specs.append(
                VariantSpec(
                    id=AUTO_VARIANT_ID,
                    label="Auto (OpenRouter)",
                    body={"provider": {"sort": "price"}},
                    tag=None,
                    provider_name=None,
                    is_auto=True,
                )
            )
        else:
            for effort in auto_effort_values:
                label = f"Auto (OpenRouter) | {effort_label(effort)}"
                specs.append(
                    VariantSpec(
                        id=_variant_id(label),
                        label=label,
                        body={"provider": {"sort": "price", "require_parameters": True}},
                        tag=None,
                        provider_name=None,
                        settings=_reasoning_settings(effort),
                        effort=effort,
                        is_auto=True,
                    )
                )
    return specs
