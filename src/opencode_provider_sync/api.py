"""OpenRouter public API client.

Security properties:
* only ``https://openrouter.ai`` is contacted (redirects are validated too);
* TLS certificates are verified with the system trust store;
* no API key is read, stored or transmitted;
* every request has a timeout and a response size limit;
* all response data is treated as untrusted and validated before use;
* HTTP 429/5xx/transport errors are retried with exponential backoff and jitter;
* empty, partial or malformed responses raise ``IncompleteResponseError`` and are
  never interpreted as "the model has no providers".
"""

from __future__ import annotations

import email.utils
import json
import logging
import random
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Generic, TypeVar

from . import __version__
from .cache import ApiCache, CacheEntry
from .errors import (
    ApiError,
    EmptyEndpointsError,
    IncompleteResponseError,
    ModelNotFoundError,
    NetworkError,
    OfflineCacheMiss,
    StaleCacheError,
)
from .providers import ModelInfo, ModelReasoning, ProviderEndpoint
from .settings import Settings

API_BASE = "https://openrouter.ai/api/v1"
ALLOWED_HOST = "openrouter.ai"
USER_AGENT = f"opencode-provider-sync/{__version__}"
MAX_MODELS_BYTES = 16 * 1024 * 1024
MAX_ENDPOINTS_BYTES = 8 * 1024 * 1024
MAX_ENDPOINTS = 1000
MAX_MODELS = 5000

_T = TypeVar("_T")


@dataclass(frozen=True)
class FetchResult(Generic[_T]):
    data: _T
    source: str  # network | cache-fresh | cache-stale
    fetched_at: float | None = None
    warning: str | None = None


@dataclass(frozen=True)
class _HttpResponse:
    status: int
    content_type: str
    content_length: int | None
    body: bytes


class _RestrictedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        _validate_official_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_official_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise NetworkError("Refusing redirect to a non-HTTPS URL")
    if (parsed.hostname or "").lower() != ALLOWED_HOST:
        raise NetworkError("Refusing redirect to a non-OpenRouter host")
    if parsed.username or parsed.password:
        raise NetworkError("Refusing redirect URL with credentials")
    if parsed.port not in (None, 443):
        raise NetworkError("Refusing redirect to a non-standard port")


def build_default_opener() -> urllib.request.OpenerDirector:
    context = ssl.create_default_context()
    return urllib.request.build_opener(
        _RestrictedRedirectHandler(),
        urllib.request.HTTPSHandler(context=context),
    )


def validate_model_id(model_id: str) -> str:
    """Validate an OpenRouter model id (``author/slug``) to safely place it in a URL path."""
    if not isinstance(model_id, str) or not model_id:
        raise ApiError("OpenRouter model id must be a non-empty string")
    if len(model_id) > 200:
        raise ApiError("OpenRouter model id is too long")
    if model_id != model_id.strip():
        raise ApiError("Invalid OpenRouter model id: leading/trailing whitespace")
    parts = model_id.split("/")
    if len(parts) != 2 or any(not part for part in parts):
        raise ApiError(f"Invalid OpenRouter model id (expected author/model): {model_id!r}")
    allowed_extra = set("._~:@+-")
    for part in parts:
        if part in (".", ".."):
            raise ApiError(f"Invalid OpenRouter model id: {model_id!r}")
        for ch in part:
            if not (ch.isascii() and (ch.isalnum() or ch in allowed_extra)):
                raise ApiError(f"Invalid character in OpenRouter model id: {model_id!r}")
    return model_id


def models_url() -> str:
    return f"{API_BASE}/models"


def endpoints_url(model_id: str) -> str:
    validate_model_id(model_id)
    author, slug = model_id.split("/")
    return f"{API_BASE}/models/{urllib.parse.quote(author, safe='')}/{urllib.parse.quote(slug, safe='')}/endpoints"


def _parse_decimal(value: Any, *, allow_zero: bool = True) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
    elif isinstance(value, (int, float)):
        text = str(value)
    else:
        return None
    try:
        result = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not result.is_finite() or result < 0:
        return None
    if not allow_zero and result == 0:
        return None
    return result


def _parse_discount(value: Any) -> Decimal:
    discount = _parse_decimal(value)
    if discount is None or discount > 1:
        return Decimal(0)
    return discount


def _parse_model_list_price(value: Any) -> tuple[bool, Decimal | None]:
    """Parse a model-list price. OpenRouter uses negative values (e.g. -1) for
    variable/router pricing; those are kept as unknown (None), not treated as free.
    Returns ``(is_valid_value, price_or_None)``.
    """
    if value is None or isinstance(value, bool):
        return False, None
    if isinstance(value, (int, float)):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return False, None
    else:
        return False, None
    try:
        result = Decimal(text)
    except (InvalidOperation, ValueError):
        return False, None
    if not result.is_finite():
        return False, None
    if result < 0:
        return True, None
    return True, result


def _int_or_none(value: Any, *, minimum: int = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < minimum:
        return None
    return value


def _uptime_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number < 0 or number > 100:
        return None
    return number


# --------------------------------------------------------------------------- #
# Response normalization (untrusted input -> JSON-safe normalized structure)
# --------------------------------------------------------------------------- #
def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _normalize_reasoning_raw(value: Any) -> dict[str, Any] | None:
    """Leniently normalize optional model reasoning metadata from /models.

    Malformed metadata is treated as unknown (``None``) rather than failing the
    whole model list or inventing capabilities.
    """
    if not isinstance(value, dict):
        return None
    efforts_specified = "supported_efforts" in value
    supported_efforts: list[str] | None = None
    if efforts_specified:
        raw_efforts = value.get("supported_efforts")
        if raw_efforts is None:
            supported_efforts = None
        elif isinstance(raw_efforts, list) and all(
            isinstance(item, str) and item.strip() for item in raw_efforts
        ):
            supported_efforts = [item.strip().casefold() for item in raw_efforts]
        else:
            return None
    default_effort_raw = value.get("default_effort")
    default_effort = (
        default_effort_raw.strip().casefold()
        if isinstance(default_effort_raw, str) and default_effort_raw.strip()
        else None
    )
    return {
        "efforts_specified": efforts_specified,
        "supported_efforts": supported_efforts,
        "mandatory": value.get("mandatory") is True,
        "default_effort": default_effort,
        "default_enabled": _optional_bool(value.get("default_enabled")),
        "supports_max_tokens": value.get("supports_max_tokens") is True,
        "persistent": value.get("persistent") is True,
    }


def _reasoning_from_normalized(value: Any) -> ModelReasoning | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise IncompleteResponseError("Normalized model reasoning metadata is malformed")
    efforts_specified = value.get("efforts_specified")
    if not isinstance(efforts_specified, bool):
        raise IncompleteResponseError("Normalized model reasoning metadata lacks efforts_specified")
    supported_raw = value.get("supported_efforts")
    supported: tuple[str, ...] | None
    if supported_raw is None:
        supported = None
    elif isinstance(supported_raw, list) and all(isinstance(item, str) for item in supported_raw):
        supported = tuple(supported_raw)
    else:
        raise IncompleteResponseError("Normalized model reasoning metadata has invalid efforts")
    mandatory = value.get("mandatory", False)
    supports_max_tokens = value.get("supports_max_tokens", False)
    persistent = value.get("persistent", False)
    if not all(isinstance(flag, bool) for flag in (mandatory, supports_max_tokens, persistent)):
        raise IncompleteResponseError("Normalized model reasoning metadata has invalid flags")
    default_effort = value.get("default_effort")
    if default_effort is not None and not isinstance(default_effort, str):
        raise IncompleteResponseError(
            "Normalized model reasoning metadata has invalid default_effort"
        )
    default_enabled = value.get("default_enabled")
    if default_enabled is not None and not isinstance(default_enabled, bool):
        raise IncompleteResponseError(
            "Normalized model reasoning metadata has invalid default_enabled"
        )
    return ModelReasoning(
        efforts_specified=efforts_specified,
        supported_efforts=supported,
        mandatory=mandatory,
        default_effort=default_effort,
        default_enabled=default_enabled,
        supports_max_tokens=supports_max_tokens,
        persistent=persistent,
    )


def normalize_models_payload(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise IncompleteResponseError("OpenRouter model list response is not a JSON object")
    data = raw.get("data")
    if not isinstance(data, list):
        raise IncompleteResponseError("OpenRouter model list response has no 'data' array")
    if not data:
        raise IncompleteResponseError("OpenRouter model list response is empty")
    if len(data) > MAX_MODELS:
        raise IncompleteResponseError("OpenRouter model list response is unreasonably large")
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            raise IncompleteResponseError(f"Model list entry #{index} is not an object")
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            raise IncompleteResponseError(f"Model list entry #{index} has no valid id")
        if model_id in seen:
            raise IncompleteResponseError(f"Model list contains duplicate id {model_id!r}")
        seen.add(model_id)
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            name = model_id
        pricing = item.get("pricing")
        if not isinstance(pricing, dict):
            raise IncompleteResponseError(f"Model {model_id!r} has no pricing object")
        prompt_valid, prompt = _parse_model_list_price(pricing.get("prompt"))
        completion_valid, completion = _parse_model_list_price(pricing.get("completion"))
        if not prompt_valid or not completion_valid:
            raise IncompleteResponseError(f"Model {model_id!r} has invalid pricing")
        context = _int_or_none(item.get("context_length"))
        supported_raw = item.get("supported_parameters")
        supported = (
            [param for param in supported_raw if isinstance(param, str)]
            if isinstance(supported_raw, list)
            else []
        )
        models.append(
            {
                "id": model_id,
                "name": name,
                "context_length": context,
                "prompt_price": None if prompt is None else str(prompt),
                "completion_price": None if completion is None else str(completion),
                "supported_parameters": supported,
                "reasoning": _normalize_reasoning_raw(item.get("reasoning")),
            }
        )
    return {"models": models}


def models_from_normalized(normalized: Any) -> list[ModelInfo]:
    if not isinstance(normalized, dict) or not isinstance(normalized.get("models"), list):
        raise IncompleteResponseError("Cached/normalized model list is malformed")
    result: list[ModelInfo] = []
    for item in normalized["models"]:
        if not isinstance(item, dict):
            raise IncompleteResponseError("Normalized model entry is malformed")
        model_id = item.get("id")
        name = item.get("name")
        if not isinstance(model_id, str) or not model_id or not isinstance(name, str):
            raise IncompleteResponseError("Normalized model entry lacks id/name")

        raw_prompt = item.get("prompt_price")
        raw_completion = item.get("completion_price")
        prompt = None if raw_prompt is None else _parse_decimal(raw_prompt)
        completion = None if raw_completion is None else _parse_decimal(raw_completion)
        if (raw_prompt is not None and prompt is None) or (
            raw_completion is not None and completion is None
        ):
            raise IncompleteResponseError("Normalized model entry has invalid pricing")
        supported_raw = item.get("supported_parameters")
        supported = (
            tuple(p for p in supported_raw if isinstance(p, str))
            if isinstance(supported_raw, list)
            else ()
        )
        result.append(
            ModelInfo(
                id=model_id,
                name=name,
                context_length=_int_or_none(item.get("context_length")),
                prompt_price=prompt,
                completion_price=completion,
                supported_parameters=supported,
                reasoning=_reasoning_from_normalized(item.get("reasoning")),
            )
        )
    if not result:
        raise IncompleteResponseError("Model list is empty")
    return result


def normalize_endpoints_payload(raw: Any, expected_model_id: str) -> dict[str, Any]:
    validate_model_id(expected_model_id)
    if not isinstance(raw, dict):
        raise IncompleteResponseError("Endpoints response is not a JSON object")
    data = raw.get("data")
    if not isinstance(data, dict):
        raise IncompleteResponseError("Endpoints response has no 'data' object")
    response_id = data.get("id")
    if response_id is not None and response_id != expected_model_id:
        raise IncompleteResponseError(
            f"Endpoints response is for a different model ({response_id!r} != {expected_model_id!r})"
        )
    endpoints_raw = data.get("endpoints")
    if not isinstance(endpoints_raw, list):
        raise IncompleteResponseError("Endpoints response has no 'endpoints' array")
    if not endpoints_raw:
        raise EmptyEndpointsError(
            "OpenRouter returned an empty endpoints list; keeping existing variants (not treated as removal)"
        )
    if len(endpoints_raw) > MAX_ENDPOINTS:
        raise IncompleteResponseError("Endpoints response is unreasonably large")
    endpoints: list[dict[str, Any]] = []
    seen_tags: set[str] = set()
    for index, item in enumerate(endpoints_raw):
        if not isinstance(item, dict):
            raise IncompleteResponseError(f"Endpoint #{index} is not an object")
        tag = item.get("tag")
        provider_name = item.get("provider_name")
        if not isinstance(tag, str) or not tag.strip():
            raise IncompleteResponseError(f"Endpoint #{index} has no valid tag")
        if not isinstance(provider_name, str) or not provider_name.strip():
            raise IncompleteResponseError(f"Endpoint #{index} ({tag}) has no valid provider_name")
        tag = tag.strip()
        provider_name = provider_name.strip()
        if tag in seen_tags:
            raise IncompleteResponseError(f"Endpoints response contains duplicate tag {tag!r}")
        seen_tags.add(tag)
        pricing = item.get("pricing")
        if not isinstance(pricing, dict):
            raise IncompleteResponseError(f"Endpoint {tag} has no pricing object")
        prompt = _parse_decimal(pricing.get("prompt"))
        completion = _parse_decimal(pricing.get("completion"))
        if prompt is None or completion is None:
            raise IncompleteResponseError(f"Endpoint {tag} has invalid prompt/completion pricing")
        discount = _parse_discount(pricing.get("discount"))
        factor = Decimal(1) - discount
        request_price = _parse_decimal(pricing.get("request"))
        cache_read_price = _parse_decimal(pricing.get("input_cache_read"))
        supported_raw = item.get("supported_parameters")
        if supported_raw is not None and not isinstance(supported_raw, list):
            raise IncompleteResponseError(f"Endpoint {tag} has invalid supported_parameters")
        supported = (
            [param for param in supported_raw if isinstance(param, str)]
            if isinstance(supported_raw, list)
            else []
        )
        quantization = item.get("quantization")
        if not isinstance(quantization, str) or not quantization.strip():
            quantization = None
        service_tier = item.get("service_tier")
        if not isinstance(service_tier, str) or not service_tier.strip():
            service_tier = None
        endpoints.append(
            {
                "tag": tag,
                "provider_name": provider_name,
                "input_price": str(prompt * factor),
                "output_price": str(completion * factor),
                "request_price": None if request_price is None else str(request_price * factor),
                "cache_read_price": None
                if cache_read_price is None
                else str(cache_read_price * factor),
                "discount": str(discount),
                "context_length": _int_or_none(item.get("context_length")),
                "max_completion_tokens": _int_or_none(item.get("max_completion_tokens")),
                "quantization": quantization,
                "supported_parameters": supported,
                "status": _int_or_none(item.get("status"), minimum=-(10**9)),
                "service_tier": service_tier,
                "uptime_last_1d": _uptime_or_none(item.get("uptime_last_1d")),
            }
        )
    return {"model_id": expected_model_id, "endpoints": endpoints}


def endpoints_from_normalized(normalized: Any) -> list[ProviderEndpoint]:
    if not isinstance(normalized, dict) or not isinstance(normalized.get("endpoints"), list):
        raise IncompleteResponseError("Cached/normalized endpoints list is malformed")
    result: list[ProviderEndpoint] = []
    seen: set[str] = set()
    for item in normalized["endpoints"]:
        if not isinstance(item, dict):
            raise IncompleteResponseError("Normalized endpoint entry is malformed")
        tag = item.get("tag")
        provider_name = item.get("provider_name")
        if (
            not isinstance(tag, str)
            or not tag
            or not isinstance(provider_name, str)
            or not provider_name
        ):
            raise IncompleteResponseError("Normalized endpoint entry lacks tag/provider_name")
        if tag in seen:
            raise IncompleteResponseError(f"Normalized endpoints contain duplicate tag {tag!r}")
        seen.add(tag)
        input_price = _parse_decimal(item.get("input_price"))
        output_price = _parse_decimal(item.get("output_price"))
        if input_price is None or output_price is None:
            raise IncompleteResponseError(f"Normalized endpoint {tag} has invalid pricing")
        discount = _parse_decimal(item.get("discount"))
        supported_raw = item.get("supported_parameters")
        supported = (
            tuple(p for p in supported_raw if isinstance(p, str))
            if isinstance(supported_raw, list)
            else ()
        )
        result.append(
            ProviderEndpoint(
                tag=tag,
                provider_name=provider_name,
                input_price=input_price,
                output_price=output_price,
                request_price=_parse_decimal(item.get("request_price")),
                cache_read_price=_parse_decimal(item.get("cache_read_price")),
                discount=discount if discount is not None else Decimal(0),
                context_length=_int_or_none(item.get("context_length")),
                max_completion_tokens=_int_or_none(item.get("max_completion_tokens")),
                quantization=item.get("quantization")
                if isinstance(item.get("quantization"), str)
                else None,
                supported_parameters=supported,
                status=_int_or_none(item.get("status"), minimum=-(10**9)),
                service_tier=item.get("service_tier")
                if isinstance(item.get("service_tier"), str)
                else None,
                uptime_last_1d=_uptime_or_none(item.get("uptime_last_1d")),
            )
        )
    if not result:
        raise IncompleteResponseError("Endpoints list is empty")
    return result


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class OpenRouterClient:
    def __init__(
        self,
        settings: Settings,
        cache: ApiCache | None,
        *,
        offline: bool = False,
        no_cache: bool = False,
        dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
        logger: logging.Logger | None = None,
        opener: Any | None = None,
    ) -> None:
        self.settings = settings
        self.offline = offline
        self.no_cache = no_cache
        self.dry_run = dry_run
        self._sleep = sleep
        self._now = now
        self._log = logger or logging.getLogger(__name__)
        self._opener = opener if opener is not None else build_default_opener()
        self._cache = None if no_cache else cache

    # ---------------------------------------------------------------- public
    def get_models(self, *, allow_stale: bool = True) -> FetchResult[list[ModelInfo]]:
        key = "models"
        entry = self._cache_lookup(key)
        if self.offline:
            if entry is None:
                raise OfflineCacheMiss("No cached OpenRouter model list available in offline mode")
            data = self._cached_or_none(lambda: models_from_normalized(entry.data))
            if data is None:
                raise OfflineCacheMiss(
                    "Cached OpenRouter model list is invalid; cannot use offline mode"
                )
            return self._from_entry(entry, data, allow_stale=allow_stale)
        if entry is not None and entry.fresh:
            data = self._cached_or_none(lambda: models_from_normalized(entry.data))
            if data is not None:
                return FetchResult(data, "cache-fresh", entry.fetched_at, None)
        try:
            raw = self._request_json(models_url(), max_bytes=MAX_MODELS_BYTES)
            normalized = normalize_models_payload(raw)
            data = models_from_normalized(normalized)
            self._cache_store(key, normalized)
            return FetchResult(data, "network", float(self._now()), None)
        except ModelNotFoundError:  # pragma: no cover - models endpoint has no 404 semantics
            raise
        except ApiError as exc:
            return self._stale_fallback(entry, allow_stale, exc, models_from_normalized)

    def get_endpoints(
        self, model_id: str, *, allow_stale: bool = False
    ) -> FetchResult[list[ProviderEndpoint]]:
        validate_model_id(model_id)
        key = f"endpoints:{model_id}"
        entry = self._cache_lookup(key)

        def load_endpoints(raw_normalized: Any) -> list[ProviderEndpoint]:
            if not isinstance(raw_normalized, dict) or raw_normalized.get("model_id") != model_id:
                raise IncompleteResponseError(
                    f"Cached endpoints for {model_id} belong to a different model or are malformed"
                )
            return endpoints_from_normalized(raw_normalized)

        if self.offline:
            if entry is None:
                raise OfflineCacheMiss(f"No cached endpoints for {model_id} in offline mode")
            data = self._cached_or_none(lambda: load_endpoints(entry.data))
            if data is None:
                raise OfflineCacheMiss(f"Cached endpoints for {model_id} are invalid")
            return self._from_entry(entry, data, allow_stale=allow_stale)
        if entry is not None and entry.fresh:
            data = self._cached_or_none(lambda: load_endpoints(entry.data))
            if data is not None:
                return FetchResult(data, "cache-fresh", entry.fetched_at, None)
        try:
            raw = self._request_json(endpoints_url(model_id), max_bytes=MAX_ENDPOINTS_BYTES)
            normalized = normalize_endpoints_payload(raw, model_id)
            data = endpoints_from_normalized(normalized)
            self._cache_store(key, normalized)
            return FetchResult(data, "network", float(self._now()), None)
        except ModelNotFoundError:
            raise
        except ApiError as exc:
            return self._stale_fallback(entry, allow_stale, exc, load_endpoints)

    # --------------------------------------------------------------- helpers
    def _cache_lookup(self, key: str) -> CacheEntry | None:
        if self._cache is None:
            return None
        return self._cache.get(key)

    def _cache_store(self, key: str, normalized: Any) -> None:
        if self._cache is None or self.dry_run:
            return
        self._cache.set(key, normalized)

    def _cached_or_none(self, loader: Callable[[], _T]) -> _T | None:
        try:
            return loader()
        except ApiError as exc:
            self._log.warning("Ignoring invalid cache entry: %s", exc)
            return None

    def _from_entry(self, entry: CacheEntry, data: _T, *, allow_stale: bool) -> FetchResult[_T]:
        if entry.fresh:
            return FetchResult(data, "cache-fresh", entry.fetched_at, None)
        if not allow_stale:
            raise StaleCacheError(
                "Only stale cache is available and stale-cache use was not explicitly allowed"
            )
        return FetchResult(
            data,
            "cache-stale",
            entry.fetched_at,
            "Using stale cached OpenRouter data",
        )

    def _stale_fallback(
        self,
        entry: CacheEntry | None,
        allow_stale: bool,
        error: ApiError,
        loader: Callable[[Any], _T],
    ) -> FetchResult[_T]:
        if entry is not None and allow_stale:
            data = self._cached_or_none(lambda: loader(entry.data))
            if data is not None:
                self._log.warning("OpenRouter request failed (%s); using stale cache", error)
                return FetchResult(
                    data,
                    "cache-stale",
                    entry.fetched_at,
                    f"OpenRouter request failed; using stale cache: {error}",
                )
        raise error

    def _request_json(self, url: str, *, max_bytes: int) -> Any:
        _validate_official_url(url)
        network = self.settings.network
        attempts = network.retries + 1
        last_error: ApiError | None = None
        for attempt in range(attempts):
            try:
                response = self._http_get(url, max_bytes=max_bytes)
                try:
                    text = response.body.decode("utf-8-sig")
                    data = json.loads(text)
                except (UnicodeDecodeError, ValueError) as exc:
                    raise IncompleteResponseError(
                        f"OpenRouter returned invalid JSON: {exc}"
                    ) from None
                if not isinstance(data, (dict, list)):
                    raise IncompleteResponseError("OpenRouter returned an unexpected JSON value")
                return data
            except ModelNotFoundError:
                raise
            except _RetryableHttpError as exc:
                last_error = exc.error
                if attempt < attempts - 1:
                    delay = self._retry_delay(attempt, retry_after=exc.retry_after)
                    self._log.debug(
                        "OpenRouter HTTP %s; retrying in %.2fs", exc.error.status, delay
                    )
                    self._sleep(delay)
                    continue
                raise exc.error from exc
            except NetworkError as exc:
                last_error = exc
                if attempt < attempts - 1:
                    delay = self._retry_delay(attempt, retry_after=None)
                    self._log.debug("OpenRouter network error (%s); retrying in %.2fs", exc, delay)
                    self._sleep(delay)
                    continue
                raise
        if last_error is not None:  # pragma: no cover - loop always returns or raises
            raise last_error
        raise ApiError("OpenRouter request failed")  # pragma: no cover

    def _retry_delay(self, attempt: int, *, retry_after: float | None) -> float:
        network = self.settings.network
        if retry_after is not None:
            return float(max(0.0, min(float(retry_after), float(network.backoff_max_seconds))))
        base = network.backoff_base_seconds * (2**attempt)
        jitter = random.uniform(0.0, network.backoff_base_seconds * 0.25)
        return float(min(float(network.backoff_max_seconds), float(base + jitter)))

    def _http_get(self, url: str, *, max_bytes: int) -> _HttpResponse:
        request = urllib.request.Request(
            url,
            method="GET",
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with self._opener.open(
                request, timeout=self.settings.network.timeout_seconds
            ) as response:
                status = int(getattr(response, "status", 200))
                headers = getattr(response, "headers", None)
                content_type = ""
                content_length: int | None = None
                if headers is not None:
                    content_type = headers.get("Content-Type", "") or ""
                    raw_length = headers.get("Content-Length")
                    if raw_length is not None:
                        try:
                            content_length = int(raw_length)
                        except (TypeError, ValueError):
                            content_length = None
                if status != 200:
                    raise ApiError(
                        f"OpenRouter returned unexpected HTTP status {status}", status=status
                    )
                if content_length is not None and content_length > max_bytes:
                    raise IncompleteResponseError("OpenRouter response exceeds size limit")
                body = response.read(max_bytes + 1)
                if not isinstance(body, (bytes, bytearray)):
                    raise IncompleteResponseError("OpenRouter response body is not bytes")
                if len(body) > max_bytes:
                    raise IncompleteResponseError("OpenRouter response exceeds size limit")
                if not body:
                    raise IncompleteResponseError("OpenRouter returned an empty response body")
                if content_type and "json" not in content_type.lower():
                    raise IncompleteResponseError(
                        f"OpenRouter returned unexpected Content-Type {content_type!r}"
                    )
                return _HttpResponse(
                    status=status,
                    content_type=content_type,
                    content_length=content_length,
                    body=bytes(body),
                )
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            retry_after = _parse_retry_after(
                exc.headers.get("Retry-After") if exc.headers else None
            )
            try:
                exc.read(256)
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            if status == 404:
                raise ModelNotFoundError(
                    "OpenRouter returned HTTP 404 (model not found)", status=404
                ) from None
            if status == 429 or status == 408 or 500 <= status <= 599:
                raise _RetryableHttpError(
                    ApiError(f"OpenRouter API returned HTTP {status}", status=status),
                    retry_after=retry_after,
                ) from None
            raise ApiError(f"OpenRouter API returned HTTP {status}", status=status) from None
        except ApiError:
            raise
        except NetworkError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise NetworkError(f"Network error while contacting OpenRouter: {reason}") from None


class _RetryableHttpError(Exception):
    def __init__(self, error: ApiError, *, retry_after: float | None) -> None:
        super().__init__(str(error))
        self.error = error
        self.retry_after = retry_after


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    try:
        seconds = float(text)
        if seconds >= 0:
            return seconds
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        delta = (when - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None
