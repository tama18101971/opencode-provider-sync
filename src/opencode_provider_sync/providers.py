"""Provider endpoint normalization, filtering, sorting and cost helpers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from .settings import CostSettings, Filters

_PRICE_SCALE = Decimal(1_000_000)
_UNKNOWN_LAST = Decimal("Infinity")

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


def typical_request_cost(endpoint: ProviderEndpoint, cost: CostSettings) -> Decimal:
    """Estimated cost in USD for configured input/output token counts.

    Does not model prompt caching, reasoning tokens, long-context price overrides,
    or other conditional tariffs reported by OpenRouter.
    """
    total = endpoint.input_price * Decimal(cost.input_tokens)
    total += endpoint.output_price * Decimal(cost.output_tokens)
    if endpoint.request_price is not None:
        total += endpoint.request_price
    return total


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


def endpoint_exclusion_reasons(
    endpoint: ProviderEndpoint,
    filters: Filters,
    *,
    exclude_providers: Sequence[str] = (),
) -> list[str]:
    """Return human-readable reasons an endpoint is rejected by the filters."""
    excluded = [p for p in exclude_providers if p.strip()]
    required_params = {p.casefold() for p in filters.require_parameters}
    allowed_quants = {q.casefold() for q in filters.quantizations}
    reasons: list[str] = []
    if not filters.include_unavailable and not endpoint.available:
        reasons.append(f"unavailable (status={endpoint.status})")
    for pattern in excluded:
        if provider_matches(endpoint, pattern):
            reasons.append(f"excluded by exclude_providers pattern {pattern!r}")
            break
    if filters.include_providers and not any(
        provider_matches(endpoint, pattern) for pattern in filters.include_providers
    ):
        reasons.append("not in filters.include_providers allow-list")
    if filters.min_context is not None:
        if endpoint.context_length is None:
            reasons.append(f"context_length unknown (min_context={filters.min_context})")
        elif endpoint.context_length < filters.min_context:
            reasons.append(
                f"context_length {endpoint.context_length} < min_context {filters.min_context}"
            )
    if filters.max_input_price_per_million is not None:
        million_price = price_per_million(endpoint.input_price)
        if million_price is None or million_price > filters.max_input_price_per_million:
            reasons.append(
                "input price "
                f"{format_price_per_million(endpoint.input_price)} > "
                f"max_input_price_per_million {filters.max_input_price_per_million}"
            )
    if filters.max_output_price_per_million is not None:
        million_price = price_per_million(endpoint.output_price)
        if million_price is None or million_price > filters.max_output_price_per_million:
            reasons.append(
                "output price "
                f"{format_price_per_million(endpoint.output_price)} > "
                f"max_output_price_per_million {filters.max_output_price_per_million}"
            )
    if filters.require_tools and not endpoint.supports_tools:
        reasons.append("does not support tools (require_tools=true)")
    if filters.require_reasoning and not endpoint.supports_reasoning:
        reasons.append("does not support reasoning (require_reasoning=true)")
    if required_params:
        params = {p.casefold() for p in endpoint.supported_parameters}
        missing = sorted(required_params - params)
        if missing:
            reasons.append(f"missing required parameter(s): {', '.join(missing)}")
    if allowed_quants:
        quant = (endpoint.quantization or "unknown").casefold()
        if quant not in allowed_quants:
            reasons.append(f"quantization {quant!r} not in allowed list")
    return reasons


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

    def cost_key(endpoint: ProviderEndpoint) -> Decimal:
        return typical_request_cost(endpoint, cost)

    if sort == "name":
        return sorted(items, key=name_key)
    if sort == "input":
        return sorted(items, key=lambda e: (price_or_inf(e.input_price), *name_key(e)))
    if sort == "output":
        return sorted(items, key=lambda e: (price_or_inf(e.output_price), *name_key(e)))
    if sort == "request_cost":
        return sorted(items, key=lambda e: (price_or_inf(cost_key(e)), *name_key(e)))
    if sort == "priority":
        return sorted(
            items, key=lambda e: (preferred_rank(e), price_or_inf(cost_key(e)), *name_key(e))
        )
    raise ValueError(f"Unknown sort mode: {sort}")
