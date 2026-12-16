"""Provider endpoint normalization, filtering, sorting and cost helpers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from .settings import CostSettings, Filters

_PRICE_SCALE = Decimal(1_000_000)
_UNKNOWN_LAST = Decimal("Infinity")


@dataclass(frozen=True)
class ModelInfo:
    id: str
    name: str
    context_length: int | None
    prompt_price: Decimal | None  # USD per token
    completion_price: Decimal | None  # USD per token
    supported_parameters: tuple[str, ...] = ()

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

    @property
    def supports_tools(self) -> bool:
        return "tools" in self.supported_parameters

    @property
    def supports_reasoning(self) -> bool:
        params = set(self.supported_parameters)
        return bool(params & {"reasoning", "include_reasoning", "reasoning_effort"})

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


def filter_endpoints(
    endpoints: Iterable[ProviderEndpoint],
    filters: Filters,
    *,
    exclude_providers: Sequence[str] = (),
) -> list[ProviderEndpoint]:
    excluded = [p for p in exclude_providers if p.strip()]
    required_params = {p.casefold() for p in filters.require_parameters}
    allowed_quants = {q.casefold() for q in filters.quantizations}
    result: list[ProviderEndpoint] = []
    for endpoint in endpoints:
        if not filters.include_unavailable and not endpoint.available:
            continue
        if any(provider_matches(endpoint, pattern) for pattern in excluded):
            continue
        if filters.include_providers and not any(
            provider_matches(endpoint, pattern) for pattern in filters.include_providers
        ):
            continue
        if filters.min_context is not None:
            if endpoint.context_length is None or endpoint.context_length < filters.min_context:
                continue
        if filters.max_input_price_per_million is not None:
            million_price = price_per_million(endpoint.input_price)
            if million_price is None or million_price > filters.max_input_price_per_million:
                continue
        if filters.max_output_price_per_million is not None:
            million_price = price_per_million(endpoint.output_price)
            if million_price is None or million_price > filters.max_output_price_per_million:
                continue
        if filters.require_tools and not endpoint.supports_tools:
            continue
        if filters.require_reasoning and not endpoint.supports_reasoning:
            continue
        if required_params:
            params = {p.casefold() for p in endpoint.supported_parameters}
            if not required_params.issubset(params):
                continue
        if allowed_quants:
            quant = (endpoint.quantization or "unknown").casefold()
            if quant not in allowed_quants:
                continue
        result.append(endpoint)
    return result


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
