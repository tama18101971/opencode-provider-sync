"""Provider endpoint normalization, filtering, sorting and cost helpers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from .logging_utils import safe_display_text
from .settings import CostSettings, Filters

_PRICE_SCALE = Decimal(1_000_000)
_UNKNOWN_LAST = Decimal("Infinity")

_QUANTIZATION_BITS: dict[str, int] = {
    "fp32": 32,
    "fp16": 16,
    "bf16": 16,
    "fp8": 8,
    "mxfp8": 8,
    "int8": 8,
    "q8": 8,
    "fp6": 6,
    "int6": 6,
    "q6": 6,
    "fp4": 4,
    "mxfp4": 4,
    "nvfp4": 4,
    "int4": 4,
    "q4": 4,
    "int3": 3,
    "q3": 3,
    "int2": 2,
    "q2": 2,
}

SUPPORT_SUPPORTED = "supported"
SUPPORT_UNSUPPORTED = "unsupported"
SUPPORT_UNKNOWN = "unknown"


@dataclass(frozen=True)
class ModelReasoning:
    """Reasoning metadata advertised by the public OpenRouter models catalog.

    ``efforts_specified`` distinguishes an omitted ``supported_efforts`` field
    (the model does not expose effort selection) from an explicit ``null``
    (all gateway effort values are accepted, when ``supported_efforts is None``).
    """

    efforts_specified: bool = False
    supported_efforts: tuple[str, ...] | None = None
    mandatory: bool = False
    default_effort: str | None = None
    default_enabled: bool | None = None
    supports_max_tokens: bool = False
    persistent: bool = False

    @property
    def accepts_all_efforts(self) -> bool:
        return self.efforts_specified and self.supported_efforts is None

    def supports_effort(self, effort: str) -> bool:
        value = effort.strip().casefold()
        if not self.efforts_specified:
            return False
        if value == "none" and self.mandatory:
            return False
        if self.supported_efforts is None:
            return True
        return value in {item.casefold() for item in self.supported_efforts}


@dataclass(frozen=True)
class ModelInfo:
    id: str
    name: str
    context_length: int | None
    prompt_price: Decimal | None  # USD per token
    completion_price: Decimal | None  # USD per token
    supported_parameters: tuple[str, ...] = ()
    reasoning: ModelReasoning | None = None

    @property
    def is_free(self) -> bool:
        return (
            self.prompt_price is not None
            and self.completion_price is not None
            and self.prompt_price == 0
            and self.completion_price == 0
        )


@dataclass(frozen=True)
class ProviderEndpoint:
    tag: str
    provider_name: str
    input_price: Decimal  # effective USD per prompt token
    output_price: Decimal  # effective USD per completion token
    request_price: Decimal | None  # effective USD per request, if reported
    cache_read_price: Decimal | None
    discount: Decimal
    context_length: int | None
    max_completion_tokens: int | None
    quantization: str | None
    supported_parameters: tuple[str, ...]
    status: int | None
    service_tier: str | None
    uptime_last_1d: float | None
    cache_write_price: Decimal | None = None  # effective USD per cached-write token
    cache_write_1h_price: Decimal | None = None  # effective USD per 1h cached-write token

    @property
    def supports_tools(self) -> bool:
        return "tools" in self.supported_parameters

    @property
    def supports_reasoning(self) -> bool:
        params = set(self.supported_parameters)
        return bool(params & {"reasoning", "include_reasoning", "reasoning_effort"})

    @property
    def supports_reasoning_effort(self) -> bool:
        """Whether the endpoint accepts the unified reasoning / effort parameters."""
        params = {item.casefold() for item in self.supported_parameters}
        return bool(params & {"reasoning", "reasoning_effort"})

    @property
    def is_free(self) -> bool:
        return (
            self.input_price == 0
            and self.output_price == 0
            and (self.request_price is None or self.request_price == 0)
        )

    @property
    def available(self) -> bool:
        # status == 0 is the documented "available" value; None means not reported.
        return self.status is None or self.status == 0


def missing_cost_category(endpoint: ProviderEndpoint, cost: CostSettings) -> str | None:
    """Return the missing tariff needed for the configured cache shares, if any."""
    input_tokens = Decimal(cost.input_tokens)
    read_tokens = input_tokens * cost.cache_read_percent / Decimal(100)
    write_tokens = input_tokens * cost.cache_write_percent / Decimal(100)
    if read_tokens > 0 and endpoint.cache_read_price is None:
        return "cache_read_price"
    if write_tokens > 0 and endpoint.cache_write_price is None:
        return "cache_write_price"
    return None


def typical_request_cost(endpoint: ProviderEndpoint, cost: CostSettings) -> Decimal | None:
    """Estimated cost in USD for configured token counts and cache shares.

    The result is ``None`` when a positive cache share requires a tariff that the
    endpoint does not publish. Does not model reasoning tokens, long-context price
    overrides, one-hour cache writes or other conditional tariffs.
    """
    input_tokens = Decimal(cost.input_tokens)
    output_tokens = Decimal(cost.output_tokens)
    read_tokens = input_tokens * cost.cache_read_percent / Decimal(100)
    write_tokens = input_tokens * cost.cache_write_percent / Decimal(100)
    regular_tokens = input_tokens - read_tokens - write_tokens
    total = Decimal(0)
    if regular_tokens != 0:
        total += regular_tokens * endpoint.input_price
    if read_tokens != 0:
        if endpoint.cache_read_price is None:
            return None
        total += read_tokens * endpoint.cache_read_price
    if write_tokens != 0:
        if endpoint.cache_write_price is None:
            return None
        total += write_tokens * endpoint.cache_write_price
    if output_tokens != 0:
        total += output_tokens * endpoint.output_price
    if endpoint.request_price is not None:
        total += endpoint.request_price
    return total


def sort_value_unavailable_for_all(
    endpoints: Iterable[ProviderEndpoint], sort: str, cost: CostSettings
) -> str | None:
    """Return a human label when every endpoint lacks the selected sort value."""
    items = list(endpoints)
    if not items:
        return None
    if sort in ("request_cost", "priority") and all(
        typical_request_cost(endpoint, cost) is None for endpoint in items
    ):
        return "request cost estimate"
    if sort == "cache_read" and all(endpoint.cache_read_price is None for endpoint in items):
        return "cache read price"
    if sort == "cache_write" and all(endpoint.cache_write_price is None for endpoint in items):
        return "cache write price"
    return None


def price_per_million(price_per_token: Decimal | None) -> Decimal | None:
    if price_per_token is None:
        return None
    return price_per_token * _PRICE_SCALE


def format_price_per_million(price_per_token: Decimal | None) -> str:
    if price_per_token is None:
        return "n/a"
    value = price_per_token * _PRICE_SCALE
    if value == 0:
        return "0"
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def format_usd(value: Decimal | None) -> str:
    if value is None:
        return "n/a"
    if value == 0:
        return "0"
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def quantization_bits(raw: str | None) -> int | None:
    """Return the whitelisted bit width for a quantization label, or ``None``.

    Only a full match after ``strip().casefold()`` is recognized. No digits,
    provider names, tags or model names are inspected.
    """
    if not isinstance(raw, str):
        return None
    key = raw.strip().casefold()
    if not key:
        return None
    return _QUANTIZATION_BITS.get(key)


@dataclass(frozen=True)
class FilterReason:
    """Structured exclusion reason: stable code, safe message and parameters."""

    code: str
    message: str
    params: tuple[tuple[str, str], ...] = ()


def _display_quantization_raw(raw: str | None) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "missing"
    return repr(safe_display_text(raw, max_length=120))


def provider_matches(endpoint: ProviderEndpoint, pattern: str) -> bool:
    """Match a provider filter pattern against provider name or endpoint tag slug.

    * ``venice`` matches provider name "Venice" and tag ``venice/fp8`` (base slug).
    * ``venice/fp8`` matches only that exact tag.
    """
    needle = pattern.strip().casefold()
    if not needle:
        return False
    if needle == endpoint.provider_name.casefold() or needle == endpoint.tag.casefold():
        return True
    base_slug = endpoint.tag.split("/", 1)[0].casefold()
    return needle == base_slug


def clean_endpoint_tags(values: Sequence[str]) -> list[str]:
    """Trim configured exact endpoint tags and drop empty entries, preserving case."""
    cleaned: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        tag = value.strip()
        if tag:
            cleaned.append(tag)
    return cleaned


def missing_endpoint_tags(
    filters: Filters,
    endpoint_tags: Iterable[str],
) -> list[str]:
    """Return configured exact tags absent from the current API response tags."""
    present = set(endpoint_tags)
    missing: list[str] = []
    for tag in clean_endpoint_tags(
        [*filters.include_endpoint_tags, *filters.exclude_endpoint_tags]
    ):
        if tag not in present and tag not in missing:
            missing.append(tag)
    return missing


def missing_endpoint_tag_warnings(
    filters: Filters,
    endpoint_tags: Iterable[str],
    *,
    model_key: str,
) -> list[str]:
    """Return one safe diagnostic line per configured endpoint tag missing from API data."""
    present = set(endpoint_tags)
    fields_by_tag: dict[str, list[str]] = {}
    for field_name, raw_values in (
        ("include_endpoint_tags", filters.include_endpoint_tags),
        ("exclude_endpoint_tags", filters.exclude_endpoint_tags),
    ):
        for tag in clean_endpoint_tags(raw_values):
            if tag in present:
                continue
            names = fields_by_tag.setdefault(tag, [])
            if field_name not in names:
                names.append(field_name)
    warnings: list[str] = []
    for tag, names in fields_by_tag.items():
        fields_text = " and ".join(f"filters.{name}" for name in names)
        safe_tag = repr(safe_display_text(tag, max_length=120))
        warnings.append(
            f"Model {model_key}: configured endpoint tag {safe_tag} from {fields_text} "
            "is absent from OpenRouter response; missing endpoint tag kept in settings "
            "until explicitly removed"
        )
    return warnings


def endpoint_exclusion_diagnostics(
    endpoint: ProviderEndpoint,
    filters: Filters,
    *,
    exclude_providers: Sequence[str] = (),
) -> list[FilterReason]:
    """Return structured reasons an endpoint is rejected by the filters."""
    excluded = [p for p in exclude_providers if p.strip()]
    required_params = {p.casefold() for p in filters.require_parameters}
    allowed_quants = {q.casefold() for q in filters.quantizations}
    reasons: list[FilterReason] = []
    if not filters.include_unavailable and not endpoint.available:
        reasons.append(
            FilterReason(
                "unavailable",
                f"unavailable (status={endpoint.status})",
                (("status", str(endpoint.status)),),
            )
        )
    for pattern in excluded:
        if provider_matches(endpoint, pattern):
            reasons.append(
                FilterReason(
                    "excluded_provider",
                    f"excluded by exclude_providers pattern {pattern!r}",
                    (("pattern", pattern),),
                )
            )
            break
    if filters.include_providers and not any(
        provider_matches(endpoint, pattern) for pattern in filters.include_providers
    ):
        reasons.append(
            FilterReason("not_included_provider", "not in filters.include_providers allow-list")
        )
    included_tags = clean_endpoint_tags(filters.include_endpoint_tags)
    excluded_tags = clean_endpoint_tags(filters.exclude_endpoint_tags)
    if included_tags and endpoint.tag not in included_tags:
        reasons.append(
            FilterReason(
                "not_included_endpoint_tag",
                f"endpoint tag {endpoint.tag!r} is not in filters.include_endpoint_tags",
                (("tag", endpoint.tag),),
            )
        )
    if endpoint.tag in excluded_tags:
        if endpoint.tag in included_tags:
            reasons.append(
                FilterReason(
                    "endpoint_tag_conflict",
                    f"endpoint tag {endpoint.tag!r} conflicts: present in both "
                    "filters.include_endpoint_tags and filters.exclude_endpoint_tags "
                    "(exclusion wins)",
                    (("tag", endpoint.tag),),
                )
            )
        else:
            reasons.append(
                FilterReason(
                    "excluded_endpoint_tag",
                    f"excluded by filters.exclude_endpoint_tags: endpoint tag {endpoint.tag!r}",
                    (("tag", endpoint.tag),),
                )
            )
    if filters.min_context is not None:
        if endpoint.context_length is None:
            reasons.append(
                FilterReason(
                    "min_context_unknown",
                    f"context_length unknown (min_context={filters.min_context})",
                    (("minimum", str(filters.min_context)),),
                )
            )
        elif endpoint.context_length < filters.min_context:
            reasons.append(
                FilterReason(
                    "min_context",
                    f"context_length {endpoint.context_length} < min_context {filters.min_context}",
                    (
                        ("actual", str(endpoint.context_length)),
                        ("minimum", str(filters.min_context)),
                    ),
                )
            )
    if filters.max_input_price_per_million is not None:
        million_price = price_per_million(endpoint.input_price)
        if million_price is None or million_price > filters.max_input_price_per_million:
            reasons.append(
                FilterReason(
                    "max_input_price",
                    "input price "
                    f"{format_price_per_million(endpoint.input_price)} > "
                    f"max_input_price_per_million {filters.max_input_price_per_million}",
                )
            )
    if filters.max_output_price_per_million is not None:
        million_price = price_per_million(endpoint.output_price)
        if million_price is None or million_price > filters.max_output_price_per_million:
            reasons.append(
                FilterReason(
                    "max_output_price",
                    "output price "
                    f"{format_price_per_million(endpoint.output_price)} > "
                    f"max_output_price_per_million {filters.max_output_price_per_million}",
                )
            )
    if filters.require_tools and not endpoint.supports_tools:
        reasons.append(FilterReason("require_tools", "does not support tools (require_tools=true)"))
    if filters.require_reasoning and not endpoint.supports_reasoning:
        reasons.append(
            FilterReason(
                "require_reasoning",
                "does not support reasoning (require_reasoning=true)",
            )
        )
    if required_params:
        params = {p.casefold() for p in endpoint.supported_parameters}
        missing = sorted(required_params - params)
        if missing:
            reasons.append(
                FilterReason(
                    "required_parameters",
                    f"missing required parameter(s): {', '.join(missing)}",
                )
            )
    minimum = filters.min_quantization_bits
    min_active = minimum > 0
    if allowed_quants:
        raw_for_exact = endpoint.quantization if isinstance(endpoint.quantization, str) else None
        quant = (raw_for_exact or "unknown").casefold()
        if quant not in allowed_quants:
            message = f"quantization {quant!r} not in allowed list"
            if min_active:
                message += " (quant_exact)"
            reasons.append(
                FilterReason(
                    "quant_exact",
                    message,
                    (("quantization", quant),),
                )
            )
    if min_active:
        raw_display = _display_quantization_raw(endpoint.quantization)
        bits = quantization_bits(endpoint.quantization)
        if bits is None:
            if not filters.allow_unknown_quantization:
                code = f"quant_unknown(minimum={minimum})"
                reasons.append(
                    FilterReason(
                        code,
                        f"{code}: quantization {raw_display} is unknown "
                        f"for min_quantization_bits={minimum}",
                        (("minimum", str(minimum)),),
                    )
                )
        elif bits < minimum:
            code = f"quant_low(actual={bits},minimum={minimum})"
            reasons.append(
                FilterReason(
                    code,
                    f"{code}: quantization {raw_display} is below min_quantization_bits={minimum}",
                    (("actual", str(bits)), ("minimum", str(minimum))),
                )
            )
    return reasons


def endpoint_exclusion_reasons(
    endpoint: ProviderEndpoint,
    filters: Filters,
    *,
    exclude_providers: Sequence[str] = (),
) -> list[str]:
    """Return human-readable reasons an endpoint is rejected by the filters."""
    return [
        reason.message
        for reason in endpoint_exclusion_diagnostics(
            endpoint, filters, exclude_providers=exclude_providers
        )
    ]


def filter_endpoints(
    endpoints: Iterable[ProviderEndpoint],
    filters: Filters,
    *,
    exclude_providers: Sequence[str] = (),
) -> list[ProviderEndpoint]:
    return [
        endpoint
        for endpoint in endpoints
        if not endpoint_exclusion_reasons(endpoint, filters, exclude_providers=exclude_providers)
    ]


def model_effort_support(model_reasoning: ModelReasoning | None, effort: str) -> str:
    """Classify model-level support for a reasoning effort.

    ``unknown`` means no catalog metadata was available; no guessing is done.
    """
    if model_reasoning is None:
        return SUPPORT_UNKNOWN
    if not model_reasoning.efforts_specified:
        return SUPPORT_UNSUPPORTED
    return SUPPORT_SUPPORTED if model_reasoning.supports_effort(effort) else SUPPORT_UNSUPPORTED


def endpoint_effort_support(
    endpoint: ProviderEndpoint,
    model_reasoning: ModelReasoning | None,
    effort: str,
) -> str:
    """Classify endpoint support for a specific reasoning effort.

    Requires both an endpoint that accepts reasoning parameters and model-level
    metadata confirming the effort. Anything else is reported as unsupported
    or unknown, never silently assumed.
    """
    if not endpoint.supports_reasoning_effort:
        return SUPPORT_UNSUPPORTED
    status = model_effort_support(model_reasoning, effort)
    return status


def sort_endpoints(
    endpoints: Iterable[ProviderEndpoint],
    sort: str,
    *,
    preferred_providers: Sequence[str] = (),
    cost: CostSettings | None = None,
) -> list[ProviderEndpoint]:
    cost = cost or CostSettings()
    items = list(endpoints)

    def preferred_rank(endpoint: ProviderEndpoint) -> int:
        for index, pattern in enumerate(preferred_providers):
            if pattern.strip() and provider_matches(endpoint, pattern):
                return index
        return len(preferred_providers)

    def name_key(endpoint: ProviderEndpoint) -> tuple[str, str]:
        return (endpoint.provider_name.casefold(), endpoint.tag.casefold())

    def price_or_inf(value: Decimal | None) -> Decimal:
        return _UNKNOWN_LAST if value is None else value

    def cost_key(endpoint: ProviderEndpoint) -> Decimal | None:
        return typical_request_cost(endpoint, cost)

    if sort == "name":
        return sorted(items, key=name_key)
    if sort == "input":
        return sorted(items, key=lambda e: (price_or_inf(e.input_price), *name_key(e)))
    if sort == "output":
        return sorted(items, key=lambda e: (price_or_inf(e.output_price), *name_key(e)))
    if sort == "cache_read":
        return sorted(items, key=lambda e: (price_or_inf(e.cache_read_price), *name_key(e)))
    if sort == "cache_write":
        return sorted(items, key=lambda e: (price_or_inf(e.cache_write_price), *name_key(e)))
    if sort == "request_cost":
        return sorted(items, key=lambda e: (price_or_inf(cost_key(e)), *name_key(e)))
    if sort == "priority":
        return sorted(
            items, key=lambda e: (preferred_rank(e), price_or_inf(cost_key(e)), *name_key(e))
        )
    raise ValueError(f"Unknown sort mode: {sort}")
