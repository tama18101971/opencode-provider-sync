"""Build OpenCode v2 variant specifications for OpenRouter endpoints."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .providers import ProviderEndpoint
from .settings import Settings

VARIANT_PREFIX = "Provider: "
AUTO_VARIANT_ID = VARIANT_PREFIX + "Auto (OpenRouter)"
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class VariantSpec:
    id: str
    label: str
    body: dict[str, Any]
    tag: str | None = None
    provider_name: str | None = None

    def to_config(self) -> dict[str, Any]:
        return {"id": self.id, "body": self.body}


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


def build_variant_specs(
    endpoints: Sequence[ProviderEndpoint], settings: Settings
) -> list[VariantSpec]:
    """Return pinned provider variants in endpoint order, plus the optional Auto variant.

    Managed variant ids always start with ``Provider: `` so they cannot collide with
    built-in reasoning variants such as ``low``, ``high``, ``max``.
    """
    if len(endpoints) < settings.min_providers:
        return []
    name_counts = Counter(ep.provider_name.casefold() for ep in endpoints)
    used_ids: set[str] = {AUTO_VARIANT_ID.casefold()}
    specs: list[VariantSpec] = []
    for endpoint in endpoints:
        base_name = sanitize_label(endpoint.provider_name, fallback=endpoint.tag)
        duplicate_name = name_counts[endpoint.provider_name.casefold()] > 1
        if duplicate_name or _variant_id(base_name).casefold() in used_ids:
            label = sanitize_label(
                f"{base_name} ({endpoint.tag})", fallback=endpoint.tag, max_length=80
            )
        else:
            label = base_name
        variant_id = _variant_id(label)
        suffix = 2
        while variant_id.casefold() in used_ids:
            label = sanitize_label(
                f"{base_name} ({endpoint.tag}) {suffix}", fallback=endpoint.tag, max_length=80
            )
            variant_id = _variant_id(label)
            suffix += 1
        used_ids.add(variant_id.casefold())
        body = {
            "provider": {
                "only": [endpoint.tag],
                "allow_fallbacks": settings.routing.allow_fallbacks,
            }
        }
        specs.append(
            VariantSpec(
                id=variant_id,
                label=label,
                body=body,
                tag=endpoint.tag,
                provider_name=endpoint.provider_name,
            )
        )
    if settings.routing.include_auto_variant:
        specs.append(
            VariantSpec(
                id=AUTO_VARIANT_ID,
                label="Auto (OpenRouter)",
                body={"provider": {"sort": "price"}},
                tag=None,
                provider_name=None,
            )
        )
    return specs
