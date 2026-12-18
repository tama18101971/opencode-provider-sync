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
import threading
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
    OperationCancelled,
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
class MetadataIssue:
    """A damaged or missing optional metadata field that affected normalization.

    The list itself remains usable, but destructive decisions that depend on the
    affected field must not be made from this response.
    """

    field: str
    tag: str | None = None
    model_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class FetchResult(Generic[_T]):
    data: _T
    source: str  # network | cache-fresh | cache-stale
    fetched_at: float | None = None
    warning: str | None = None
    fallback_reason: str | None = None
    metadata_issues: tuple[MetadataIssue, ...] = ()


@dataclass(frozen=True)
class _Loaded(Generic[_T]):
    data: _T
    issues: tuple[MetadataIssue, ...] = ()


@dataclass(frozen=True)
class _HttpResponse:
    status: int
    content_type: str
    content_length: int | None
    body: bytes


class _TimeoutNetworkError(NetworkError):
    """Transport timeout; carries the timeout reason code without message parsing."""


class _InvalidResponseError(IncompleteResponseError):
    """Malformed response body (JSON/encoding/content type), not a structural list issue."""


def _cancel_event_from(cancelled: Callable[[], bool] | None) -> threading.Event | None:
    """Return the threading.Event behind a cancellation callback when available."""
    if cancelled is None:
        return None
    if isinstance(cancelled, threading.Event):
        return cancelled
    owner = getattr(cancelled, "__self__", None)
    if isinstance(owner, threading.Event) and getattr(cancelled, "__name__", "") == "is_set":
        return owner
    for candidate in (cancelled, owner):
        if candidate is None:
            continue
        event = getattr(candidate, "event", None)
        if isinstance(event, threading.Event):
            return event
        cancel_event = getattr(candidate, "cancel_event", None)
        if isinstance(cancel_event, threading.Event):
            return cancel_event
    return None


def failure_reason_code(error: BaseException) -> str:
    """Map an API failure to the stable reason code used by V2 protection."""
    if isinstance(error, EmptyEndpointsError):
        return "empty"
    if isinstance(error, ModelNotFoundError):
        return "model_not_found"
    if isinstance(error, _TimeoutNetworkError):
        return "timeout"
    if isinstance(error, NetworkError):
        return "network_error"
    if isinstance(error, _InvalidResponseError):
        return "invalid_response"
    if isinstance(error, IncompleteResponseError):
        return "incomplete_response"
    if isinstance(error, ApiError):
        if error.status == 429:
            return "rate_limited"
        if error.status == 408:
            return "timeout"
        if error.status is not None:
            return "http_error"
        return "http_error"
    return "error"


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


def _same_resource_url(requested_url: str, actual_url: str | None) -> bool:
    if not isinstance(actual_url, str) or not actual_url:
        return False
    requested = urllib.parse.urlsplit(requested_url)
    actual = urllib.parse.urlsplit(actual_url)
    if actual.username or actual.password:
        return False

    def identity(parsed: urllib.parse.SplitResult) -> tuple[str, str, str, str, str] | None:
        try:
            port = parsed.port
        except ValueError:
            return None
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if scheme != "https" or host != ALLOWED_HOST:
            return None
        if port not in (None, 443):
            return None
        return (scheme, host, parsed.path, parsed.query, parsed.fragment)

    req_id = identity(requested)
    act_id = identity(actual)
    return req_id is not None and req_id == act_id


def _parse_content_length(headers: Any) -> int | None:
    if headers is None:
        return None
    get_all = getattr(headers, "get_all", None)
    values: list[Any]
    if callable(get_all):
        raw_values = get_all("Content-Length")
        values = list(raw_values) if raw_values else []
    else:
        getter = getattr(headers, "get", None)
        raw_value = getter("Content-Length") if callable(getter) else None
        if raw_value is None:
            return None
        values = list(raw_value) if isinstance(raw_value, (list, tuple)) else [raw_value]
    if not values:
        return None
    parsed: list[int] = []
    for raw_value in values:
        if not isinstance(raw_value, str):
            raise IncompleteResponseError("OpenRouter returned an invalid Content-Length")
        for piece in raw_value.split(","):
            text = piece.strip()
            if not text or not text.isascii() or not text.isdigit():
                raise IncompleteResponseError("OpenRouter returned an invalid Content-Length")
            parsed.append(int(text))
    if not parsed or len(set(parsed)) != 1:
        raise IncompleteResponseError("OpenRouter returned a contradictory Content-Length")
    return parsed[0]


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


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
        raise ApiError("Invalid OpenRouter model id (expected author/model)")
    allowed_extra = set("._~:@+-")
    for part in parts:
        if part in (".", ".."):
            raise ApiError("Invalid OpenRouter model id")
        for ch in part:
            if not (ch.isascii() and (ch.isalnum() or ch in allowed_extra)):
                raise ApiError("Invalid character in OpenRouter model id")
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
    if default_effort_raw is not None and not isinstance(default_effort_raw, str):
        return None
    for key in ("mandatory", "supports_max_tokens", "persistent"):
        if key in value and not isinstance(value[key], bool):
            return None
    if (
        "default_enabled" in value
        and value["default_enabled"] is not None
        and not isinstance(value["default_enabled"], bool)
    ):
        return None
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


def _legacy_metadata_issues(normalized: dict[str, Any], *, kind: str) -> tuple[MetadataIssue, ...]:
    if "incomplete_fields" in normalized:
        return ()
    issues: list[MetadataIssue] = []
    if kind == "models":
        raw_items = normalized.get("models")
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                model_id = item.get("id") if isinstance(item.get("id"), str) else None
                if item.get("supported_parameters") == []:
                    issues.append(
                        MetadataIssue(
                            field="supported_parameters",
                            model_id=model_id,
                            reason="legacy_cache",
                        )
                    )
                if item.get("context_length") is None:
                    issues.append(
                        MetadataIssue(
                            field="context_length",
                            model_id=model_id,
                            reason="legacy_cache",
                        )
                    )
                if item.get("reasoning") is None:
                    issues.append(
                        MetadataIssue(
                            field="reasoning",
                            model_id=model_id,
                            reason="legacy_cache",
                        )
                    )
    else:
        raw_items = normalized.get("endpoints")
        raw_model_id = normalized.get("model_id")
        model_id = raw_model_id if isinstance(raw_model_id, str) else None
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                tag = item.get("tag") if isinstance(item.get("tag"), str) else None
                if item.get("supported_parameters") == []:
                    issues.append(
                        MetadataIssue(
                            field="supported_parameters",
                            tag=tag,
                            model_id=model_id,
                            reason="legacy_cache",
                        )
                    )
                if item.get("context_length") is None:
                    issues.append(
                        MetadataIssue(
                            field="context_length",
                            tag=tag,
                            model_id=model_id,
                            reason="legacy_cache",
                        )
                    )
                if item.get("quantization") is None:
                    issues.append(
                        MetadataIssue(
                            field="quantization",
                            tag=tag,
                            model_id=model_id,
                            reason="legacy_cache",
                        )
                    )
    return tuple(issues)


def metadata_issues_from_normalized(normalized: Any) -> tuple[MetadataIssue, ...]:
    """Read and validate incompleteness markers stored with normalized cache data."""
    if not isinstance(normalized, dict):
        raise IncompleteResponseError("Normalized metadata payload is malformed")
    raw_issues = normalized.get("incomplete_fields")
    if raw_issues is None:
        return ()
    if not isinstance(raw_issues, list):
        raise IncompleteResponseError("Normalized metadata issues are malformed")
    issues: list[MetadataIssue] = []
    for item in raw_issues:
        if not isinstance(item, dict):
            raise IncompleteResponseError("Normalized metadata issue entry is malformed")
        field = item.get("field")
        if not isinstance(field, str) or not field.strip():
            raise IncompleteResponseError("Normalized metadata issue lacks a valid field")
        tag = item.get("tag")
        model_id = item.get("model_id")
        reason = item.get("reason")
        if tag is not None and not isinstance(tag, str):
            raise IncompleteResponseError("Normalized metadata issue has invalid tag")
        if model_id is not None and not isinstance(model_id, str):
            raise IncompleteResponseError("Normalized metadata issue has invalid model_id")
        if reason is not None and not isinstance(reason, str):
            raise IncompleteResponseError("Normalized metadata issue has invalid reason")
        issues.append(MetadataIssue(field=field, tag=tag, model_id=model_id, reason=reason))
    return tuple(issues)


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
    issues: list[dict[str, Any]] = []

    def add_issue(model_id: str, field: str, reason: str) -> None:
        issues.append({"field": field, "tag": None, "model_id": model_id, "reason": reason})

    for index, item in enumerate(data):
        if not isinstance(item, dict):
            raise IncompleteResponseError(f"Model list entry #{index} is not an object")
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            raise IncompleteResponseError(f"Model list entry #{index} has no valid id")
        if model_id in seen:
            raise IncompleteResponseError(f"Model list entry #{index} duplicates an earlier id")
        seen.add(model_id)
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            name = model_id
        pricing = item.get("pricing")
        if not isinstance(pricing, dict):
            raise IncompleteResponseError(f"Model list entry #{index} has no pricing object")
        prompt_valid, prompt = _parse_model_list_price(pricing.get("prompt"))
        completion_valid, completion = _parse_model_list_price(pricing.get("completion"))
        if not prompt_valid or not completion_valid:
            raise IncompleteResponseError(f"Model list entry #{index} has invalid pricing")
        raw_context = item.get("context_length")
        context = _int_or_none(raw_context)
        if raw_context is not None and context is None:
            add_issue(model_id, "context_length", "invalid")
        raw_supported = item.get("supported_parameters")
        if raw_supported is None:
            supported: list[str] = []
            add_issue(model_id, "supported_parameters", "missing")
        elif not isinstance(raw_supported, list):
            supported = []
            add_issue(model_id, "supported_parameters", "invalid")
        else:
            supported = [
                param for param in raw_supported if isinstance(param, str) and param.strip()
            ]
            if len(supported) != len(raw_supported):
                add_issue(model_id, "supported_parameters", "invalid")
        raw_reasoning = item.get("reasoning")
        reasoning = _normalize_reasoning_raw(raw_reasoning)
        if raw_reasoning is None:
            add_issue(model_id, "reasoning", "missing")
        elif reasoning is None:
            add_issue(model_id, "reasoning", "invalid")
        models.append(
            {
                "id": model_id,
                "name": name,
                "context_length": context,
                "prompt_price": None if prompt is None else str(prompt),
                "completion_price": None if completion is None else str(completion),
                "supported_parameters": supported,
                "reasoning": reasoning,
            }
        )
    return {"models": models, "incomplete_fields": issues}


def _normalized_optional_int(item: dict[str, Any], key: str, *, minimum: int = 0) -> int | None:
    value = item.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise IncompleteResponseError(f"Normalized entry has invalid {key}")
    return value


def _normalized_supported_parameters(item: dict[str, Any]) -> tuple[str, ...]:
    if "supported_parameters" not in item:
        raise IncompleteResponseError("Normalized entry lacks supported_parameters")
    raw = item.get("supported_parameters")
    if not isinstance(raw, list):
        raise IncompleteResponseError("Normalized entry has invalid supported_parameters")
    if any(not isinstance(param, str) or not param.strip() for param in raw):
        raise IncompleteResponseError("Normalized entry has invalid supported_parameters")
    return tuple(raw)


def models_from_normalized(normalized: Any) -> list[ModelInfo]:
    if not isinstance(normalized, dict) or not isinstance(normalized.get("models"), list):
        raise IncompleteResponseError("Cached/normalized model list is malformed")
    metadata_issues_from_normalized(normalized)
    result: list[ModelInfo] = []
    seen_ids: set[str] = set()
    for item in normalized["models"]:
        if not isinstance(item, dict):
            raise IncompleteResponseError("Normalized model entry is malformed")
        model_id = item.get("id")
        name = item.get("name")
        if (
            not isinstance(model_id, str)
            or not model_id
            or not model_id.strip()
            or not isinstance(name, str)
        ):
            raise IncompleteResponseError("Normalized model entry lacks id/name")
        if model_id in seen_ids:
            raise IncompleteResponseError("Normalized model list contains a duplicate id")
        seen_ids.add(model_id)

        raw_prompt = item.get("prompt_price")
        raw_completion = item.get("completion_price")
        prompt = None if raw_prompt is None else _parse_decimal(raw_prompt)
        completion = None if raw_completion is None else _parse_decimal(raw_completion)
        if (raw_prompt is not None and prompt is None) or (
            raw_completion is not None and completion is None
        ):
            raise IncompleteResponseError("Normalized model entry has invalid pricing")
        supported = _normalized_supported_parameters(item)
        result.append(
            ModelInfo(
                id=model_id,
                name=name,
                context_length=_normalized_optional_int(item, "context_length"),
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
    if not isinstance(response_id, str) or response_id != expected_model_id:
        raise IncompleteResponseError(
            "Endpoints response field 'id' does not match the requested model"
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
    issues: list[dict[str, Any]] = []
    seen_tags: set[str] = set()

    def add_issue(tag: str, field: str, reason: str) -> None:
        issues.append(
            {
                "field": field,
                "tag": tag,
                "model_id": expected_model_id,
                "reason": reason,
            }
        )

    def optional_price(pricing: dict[str, Any], key: str, field: str, tag: str) -> Decimal | None:
        if key not in pricing or pricing.get(key) is None:
            return None
        parsed = _parse_decimal(pricing.get(key))
        if parsed is None:
            add_issue(tag, field, "invalid")
        return parsed

    for index, item in enumerate(endpoints_raw):
        if not isinstance(item, dict):
            raise IncompleteResponseError(f"Endpoint #{index} is not an object")
        tag = item.get("tag")
        provider_name = item.get("provider_name")
        if not isinstance(tag, str) or not tag.strip():
            raise IncompleteResponseError(f"Endpoint #{index} has no valid tag field")
        if not isinstance(provider_name, str) or not provider_name.strip():
            raise IncompleteResponseError(f"Endpoint #{index} has no valid provider_name field")
        tag = tag.strip()
        provider_name = provider_name.strip()
        if tag in seen_tags:
            raise IncompleteResponseError(f"Endpoints response duplicates tag at index #{index}")
        seen_tags.add(tag)
        pricing = item.get("pricing")
        if not isinstance(pricing, dict):
            raise IncompleteResponseError(f"Endpoint #{index} has no pricing object")
        prompt = _parse_decimal(pricing.get("prompt"))
        completion = _parse_decimal(pricing.get("completion"))
        if prompt is None or completion is None:
            raise IncompleteResponseError(
                f"Endpoint #{index} has invalid prompt/completion pricing"
            )
        raw_discount = pricing.get("discount")
        discount = _parse_discount(raw_discount)
        if "discount" in pricing and raw_discount is not None:
            parsed_discount = _parse_decimal(raw_discount)
            if parsed_discount is None or parsed_discount > 1:
                add_issue(tag, "discount", "invalid")
        factor = Decimal(1) - discount
        request_price = optional_price(pricing, "request", "request_price", tag)
        cache_read_price = optional_price(pricing, "input_cache_read", "cache_read_price", tag)
        cache_write_price = optional_price(pricing, "input_cache_write", "cache_write_price", tag)
        cache_write_1h_price = optional_price(
            pricing, "input_cache_write_1h", "cache_write_1h_price", tag
        )
        if "supported_parameters" not in item or item.get("supported_parameters") is None:
            supported: list[str] = []
            add_issue(tag, "supported_parameters", "missing")
        else:
            supported_raw = item.get("supported_parameters")
            if not isinstance(supported_raw, list):
                raise IncompleteResponseError(f"Endpoint #{index} has invalid supported_parameters")
            if any(not isinstance(param, str) for param in supported_raw):
                raise IncompleteResponseError(f"Endpoint #{index} has invalid supported_parameters")
            supported = [param for param in supported_raw if param.strip()]
            if len(supported) != len(supported_raw):
                add_issue(tag, "supported_parameters", "invalid")
        raw_context = item.get("context_length")
        context_length = _int_or_none(raw_context)
        if raw_context is None:
            add_issue(tag, "context_length", "missing")
        elif context_length is None:
            add_issue(tag, "context_length", "invalid")
        raw_quantization = item.get("quantization")
        if raw_quantization is None:
            quantization = None
            add_issue(tag, "quantization", "missing")
        elif not isinstance(raw_quantization, str) or not raw_quantization.strip():
            quantization = None
            add_issue(tag, "quantization", "invalid")
        else:
            quantization = raw_quantization
        raw_status = item.get("status")
        status = _int_or_none(raw_status, minimum=-(10**9))
        if raw_status is not None and status is None:
            add_issue(tag, "status", "invalid")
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
                "cache_write_price": None
                if cache_write_price is None
                else str(cache_write_price * factor),
                "cache_write_1h_price": None
                if cache_write_1h_price is None
                else str(cache_write_1h_price * factor),
                "discount": str(discount),
                "context_length": context_length,
                "max_completion_tokens": _int_or_none(item.get("max_completion_tokens")),
                "quantization": quantization,
                "supported_parameters": supported,
                "status": status,
                "service_tier": service_tier,
                "uptime_last_1d": _uptime_or_none(item.get("uptime_last_1d")),
            }
        )
    return {
        "model_id": expected_model_id,
        "endpoints": endpoints,
        "incomplete_fields": issues,
    }


def endpoints_from_normalized(normalized: Any) -> list[ProviderEndpoint]:
    if not isinstance(normalized, dict) or not isinstance(normalized.get("endpoints"), list):
        raise IncompleteResponseError("Cached/normalized endpoints list is malformed")
    if "model_id" in normalized and (
        not isinstance(normalized.get("model_id"), str) or not normalized["model_id"].strip()
    ):
        raise IncompleteResponseError("Normalized endpoints have an invalid model_id")
    metadata_issues_from_normalized(normalized)
    result: list[ProviderEndpoint] = []
    seen: set[str] = set()

    def optional_cached_price(item: dict[str, Any], key: str, tag: str) -> Decimal | None:
        raw = item.get(key)
        if raw is None:
            return None
        parsed = _parse_decimal(raw)
        if parsed is None:
            raise IncompleteResponseError(f"Normalized endpoint has invalid {key}")
        return parsed

    def optional_cached_string(item: dict[str, Any], key: str) -> str | None:
        raw = item.get(key)
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise IncompleteResponseError(f"Normalized endpoint has invalid {key}")
        return raw

    def optional_cached_uptime(item: dict[str, Any]) -> float | None:
        raw = item.get("uptime_last_1d")
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise IncompleteResponseError("Normalized endpoint has invalid uptime_last_1d")
        number = float(raw)
        if number != number or number < 0 or number > 100:
            raise IncompleteResponseError("Normalized endpoint has invalid uptime_last_1d")
        return number

    for index, item in enumerate(normalized["endpoints"]):
        if not isinstance(item, dict):
            raise IncompleteResponseError(f"Normalized endpoint #{index} is malformed")
        tag = item.get("tag")
        provider_name = item.get("provider_name")
        if (
            not isinstance(tag, str)
            or not tag.strip()
            or not isinstance(provider_name, str)
            or not provider_name.strip()
        ):
            raise IncompleteResponseError(f"Normalized endpoint #{index} lacks tag/provider_name")
        if tag in seen:
            raise IncompleteResponseError(f"Normalized endpoints duplicate tag at index #{index}")
        seen.add(tag)
        input_price = _parse_decimal(item.get("input_price"))
        output_price = _parse_decimal(item.get("output_price"))
        if input_price is None or output_price is None:
            raise IncompleteResponseError(f"Normalized endpoint #{index} has invalid pricing")
        discount = _parse_decimal(item.get("discount"))
        if discount is None or discount > 1:
            raise IncompleteResponseError(f"Normalized endpoint #{index} has invalid discount")
        supported = _normalized_supported_parameters(item)
        result.append(
            ProviderEndpoint(
                tag=tag,
                provider_name=provider_name,
                input_price=input_price,
                output_price=output_price,
                request_price=optional_cached_price(item, "request_price", tag),
                cache_read_price=optional_cached_price(item, "cache_read_price", tag),
                discount=discount,
                context_length=_normalized_optional_int(item, "context_length"),
                max_completion_tokens=_normalized_optional_int(item, "max_completion_tokens"),
                quantization=optional_cached_string(item, "quantization"),
                supported_parameters=supported,
                status=_normalized_optional_int(item, "status", minimum=-(10**9)),
                service_tier=optional_cached_string(item, "service_tier"),
                uptime_last_1d=optional_cached_uptime(item),
                cache_write_price=optional_cached_price(item, "cache_write_price", tag),
                cache_write_1h_price=optional_cached_price(item, "cache_write_1h_price", tag),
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
        refresh: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
        logger: logging.Logger | None = None,
        opener: Any | None = None,
        cancelled: Callable[[], bool] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if offline and refresh:
            raise ApiError("Offline mode cannot be combined with refresh")
        self.settings = settings
        self.offline = offline
        self.no_cache = no_cache
        self.dry_run = dry_run
        self.refresh = refresh
        self._sleep = sleep
        self._use_event_wait = sleep is time.sleep
        self._now = now
        self._log = logger or logging.getLogger(__name__)
        self._opener = opener if opener is not None else build_default_opener()
        self._cache = None if no_cache else cache
        self._cancelled = cancelled
        self._cancel_event = cancel_event

    def _set_cancellation(
        self,
        cancelled: Callable[[], bool] | None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Attach an additional cancellation source without replacing an existing one."""
        previous = self._cancelled

        def combined() -> bool:
            if previous is not None and previous():
                return True
            return cancelled is not None and cancelled()

        self._cancelled = (
            combined
            if previous is not None and cancelled is not None
            else (cancelled if cancelled is not None else previous)
        )
        if cancel_event is not None:
            self._cancel_event = cancel_event

    def _is_cancelled(self) -> bool:
        if self._cancel_event is not None and self._cancel_event.is_set():
            return True
        return bool(self._cancelled is not None and self._cancelled())

    def _check_cancelled(self) -> None:
        if self._is_cancelled():
            raise OperationCancelled("Operation cancelled")

    def _wait_retry(self, delay: float) -> None:
        self._check_cancelled()
        event = self._cancel_event or _cancel_event_from(self._cancelled)
        if not self._use_event_wait:
            # Keep custom sleep seams (tests) compatible; the cancellation flag is
            # checked immediately before and after the injected wait.
            self._sleep(delay)
            self._check_cancelled()
            return
        if event is not None:
            if event.wait(max(0.0, delay)):
                raise OperationCancelled("Operation cancelled")
            return
        if self._cancelled is not None:
            remaining = max(0.0, delay)
            if remaining <= 0:
                return
            # Default sleep without an Event: poll so a callable cancellation flag
            # can still interrupt a long backoff interval.
            while remaining > 0:
                self._check_cancelled()
                step = min(remaining, 0.05)
                self._sleep(step)
                remaining -= step
                self._check_cancelled()
            return
        self._sleep(delay)

    # ---------------------------------------------------------------- public
    def get_models(self, *, allow_stale: bool = True) -> FetchResult[list[ModelInfo]]:
        self._check_cancelled()
        key = "models"
        entry = self._cache_lookup(key)

        def load_models(raw_normalized: Any) -> _Loaded[list[ModelInfo]]:
            issues = metadata_issues_from_normalized(raw_normalized)
            if isinstance(raw_normalized, dict):
                issues = issues + _legacy_metadata_issues(raw_normalized, kind="models")
            return _Loaded(models_from_normalized(raw_normalized), issues)

        if self.offline:
            if entry is None:
                raise OfflineCacheMiss("No cached OpenRouter model list available in offline mode")
            loaded = self._cached_or_none(lambda: load_models(entry.data))
            if loaded is None:
                raise OfflineCacheMiss(
                    "Cached OpenRouter model list is invalid; cannot use offline mode"
                )
            return self._from_entry(entry, loaded, allow_stale=allow_stale)
        if entry is not None and entry.fresh and not self.refresh:
            loaded = self._cached_or_none(lambda: load_models(entry.data))
            if loaded is not None:
                return FetchResult(
                    loaded.data,
                    "cache-fresh",
                    entry.fetched_at,
                    None,
                    metadata_issues=loaded.issues,
                )
        try:
            raw = self._request_json(models_url(), max_bytes=MAX_MODELS_BYTES)
            self._check_cancelled()
            normalized = normalize_models_payload(raw)
            loaded = _Loaded(
                models_from_normalized(normalized),
                metadata_issues_from_normalized(normalized),
            )
            self._check_cancelled()
            self._cache_store(key, normalized)
            return FetchResult(
                loaded.data,
                "network",
                float(self._now()),
                None,
                metadata_issues=loaded.issues,
            )
        except ModelNotFoundError:  # pragma: no cover - models endpoint has no 404 semantics
            raise
        except ApiError as exc:
            return self._stale_fallback(entry, allow_stale, exc, load_models)

    def get_endpoints(
        self, model_id: str, *, allow_stale: bool = False
    ) -> FetchResult[list[ProviderEndpoint]]:
        self._check_cancelled()
        validate_model_id(model_id)
        key = f"endpoints:{model_id}"
        entry = self._cache_lookup(key)

        def load_endpoints(raw_normalized: Any) -> _Loaded[list[ProviderEndpoint]]:
            if not isinstance(raw_normalized, dict) or raw_normalized.get("model_id") != model_id:
                raise IncompleteResponseError(
                    f"Cached endpoints for {model_id} belong to a different model or are malformed"
                )
            issues = metadata_issues_from_normalized(raw_normalized)
            if isinstance(raw_normalized, dict):
                issues = issues + _legacy_metadata_issues(raw_normalized, kind="endpoints")
            return _Loaded(endpoints_from_normalized(raw_normalized), issues)

        if self.offline:
            if entry is None:
                raise OfflineCacheMiss(f"No cached endpoints for {model_id} in offline mode")
            loaded = self._cached_or_none(lambda: load_endpoints(entry.data))
            if loaded is None:
                raise OfflineCacheMiss(f"Cached endpoints for {model_id} are invalid")
            return self._from_entry(entry, loaded, allow_stale=allow_stale)
        if entry is not None and entry.fresh and not self.refresh:
            loaded = self._cached_or_none(lambda: load_endpoints(entry.data))
            if loaded is not None:
                return FetchResult(
                    loaded.data,
                    "cache-fresh",
                    entry.fetched_at,
                    None,
                    metadata_issues=loaded.issues,
                )
        try:
            raw = self._request_json(endpoints_url(model_id), max_bytes=MAX_ENDPOINTS_BYTES)
            self._check_cancelled()
            normalized = normalize_endpoints_payload(raw, model_id)
            loaded = _Loaded(
                endpoints_from_normalized(normalized),
                metadata_issues_from_normalized(normalized),
            )
            self._check_cancelled()
            self._cache_store(key, normalized)
            return FetchResult(
                loaded.data,
                "network",
                float(self._now()),
                None,
                metadata_issues=loaded.issues,
            )
        except ModelNotFoundError:
            raise
        except EmptyEndpointsError:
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

    def _cached_or_none(self, loader: Callable[[], _Loaded[_T]]) -> _Loaded[_T] | None:
        try:
            return loader()
        except ApiError as exc:
            self._log.warning("Ignoring invalid cache entry: %s", exc)
            return None

    def _from_entry(
        self, entry: CacheEntry, loaded: _Loaded[_T], *, allow_stale: bool
    ) -> FetchResult[_T]:
        if entry.fresh:
            return FetchResult(
                loaded.data,
                "cache-fresh",
                entry.fetched_at,
                None,
                metadata_issues=loaded.issues,
            )
        if not allow_stale:
            raise StaleCacheError(
                "Only stale cache is available and stale-cache use was not explicitly allowed"
            )
        return FetchResult(
            loaded.data,
            "cache-stale",
            entry.fetched_at,
            "Using stale cached OpenRouter data",
            metadata_issues=loaded.issues,
        )

    def _stale_fallback(
        self,
        entry: CacheEntry | None,
        allow_stale: bool,
        error: ApiError,
        loader: Callable[[Any], _Loaded[_T]],
    ) -> FetchResult[_T]:
        if entry is not None and allow_stale:
            loaded = self._cached_or_none(lambda: loader(entry.data))
            if loaded is not None:
                self._log.warning("OpenRouter request failed (%s); using stale cache", error)
                return FetchResult(
                    loaded.data,
                    "cache-stale",
                    entry.fetched_at,
                    f"OpenRouter request failed; using stale cache: {error}",
                    fallback_reason=failure_reason_code(error),
                    metadata_issues=loaded.issues,
                )
        raise error

    def _request_json(self, url: str, *, max_bytes: int) -> Any:
        _validate_official_url(url)
        network = self.settings.network
        attempts = network.retries + 1
        last_error: ApiError | None = None
        for attempt in range(attempts):
            self._check_cancelled()
            try:
                response = self._http_get(url, max_bytes=max_bytes)
                self._check_cancelled()
                try:
                    text = response.body.decode("utf-8-sig")
                    data = json.loads(text, object_pairs_hook=_reject_duplicate_json_keys)
                except (UnicodeDecodeError, ValueError):
                    raise _InvalidResponseError("OpenRouter returned invalid JSON") from None
                if not isinstance(data, (dict, list)):
                    raise _InvalidResponseError("OpenRouter returned an unexpected JSON value")
                return data
            except ModelNotFoundError:
                raise
            except _RetryableHttpError as exc:
                last_error = exc.error
                if attempt < attempts - 1:
                    self._check_cancelled()
                    delay = self._retry_delay(attempt, retry_after=exc.retry_after)
                    self._log.debug(
                        "OpenRouter HTTP %s; retrying in %.2fs", exc.error.status, delay
                    )
                    self._wait_retry(delay)
                    continue
                raise exc.error from exc
            except NetworkError as exc:
                last_error = exc
                if attempt < attempts - 1:
                    self._check_cancelled()
                    delay = self._retry_delay(attempt, retry_after=None)
                    self._log.debug("OpenRouter network error (%s); retrying in %.2fs", exc, delay)
                    self._wait_retry(delay)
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
                    content_length = _parse_content_length(headers)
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
                if content_length is not None and len(body) != content_length:
                    raise IncompleteResponseError(
                        "OpenRouter response length does not match Content-Length "
                        f"({len(body)} != {content_length})"
                    )
                if not body:
                    raise IncompleteResponseError("OpenRouter returned an empty response body")
                if content_type and "json" not in content_type.lower():
                    raise _InvalidResponseError("OpenRouter returned unexpected Content-Type")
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
            if status == 404 and _same_resource_url(url, getattr(exc, "url", None)):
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
            if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
                raise _TimeoutNetworkError("Network timeout while contacting OpenRouter") from None
            raise NetworkError("Network error while contacting OpenRouter") from None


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
