from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import (
    FakeOpener,
    FakeResponse,
    http_error,
    make_endpoint,
    make_model_entry,
    make_models_payload,
)
from opencode_provider_sync.api import (
    FetchResult,
    OpenRouterClient,
    _validate_official_url,
    endpoints_from_normalized,
    endpoints_url,
    models_from_normalized,
    models_url,
    normalize_endpoints_payload,
    normalize_models_payload,
    validate_model_id,
)
from opencode_provider_sync.cache import ApiCache
from opencode_provider_sync.errors import (
    ApiError,
    CacheError,
    IncompleteResponseError,
    ModelNotFoundError,
    NetworkError,
    OfflineCacheMiss,
    StaleCacheError,
)
from opencode_provider_sync.settings import CacheSettings, NetworkSettings, Settings


def _settings(
    *, retries: int = 2, base: float = 0.5, ttl: int = 3600, cache: bool = True
) -> Settings:
    settings = Settings(
        cache=CacheSettings(enabled=cache, ttl_seconds=ttl, allow_stale_updates=False),
        network=NetworkSettings(
            timeout_seconds=5.0,
            retries=retries,
            backoff_base_seconds=base,
            backoff_max_seconds=10.0,
            max_concurrency=2,
        ),
    )
    return settings


def _endpoints_payload(model_id: str, *endpoints: dict[str, object]) -> dict[str, object]:
    return {"data": {"id": model_id, "endpoints": list(endpoints)}}


def _cache(tmp_path: Path, ttl: int = 3600, now: float = 1000.0) -> tuple[ApiCache, list[float]]:
    clock = [now]
    cache = ApiCache(tmp_path / "cache", ttl_seconds=ttl, now_fn=lambda: clock[0])
    return cache, clock


# --------------------------------------------------------------------------- #
# URL validation
# --------------------------------------------------------------------------- #
def test_model_id_validation_and_urls() -> None:
    for model_id in (
        "deepseek/deepseek-v4.1-flash-1214",
        "deepseek/deepseek-v4.1-flash-1214:free",
        "~recursive/flint-latest:free",
        "meta-llama/llama-3.3-70b-instruct",
        "a_b/c.d+e@f-g",
    ):
        assert validate_model_id(model_id) == model_id
    for bad in (
        "",
        "no-slash",
        "a/b/c",
        "a//b",
        "/b",
        "a/",
        "a/..",
        "../b",
        "a/b?x=1",
        "a/b#frag",
        "a b/c",
        " a/b",
        "a/b ",
        "a\\b/c",
        "a/%2e%2e",
        "a/" + "b" * 200,
    ):
        with pytest.raises(ApiError):
            validate_model_id(bad)
    assert models_url() == "https://openrouter.ai/api/v1/models"
    url = endpoints_url("~recursive/flint-latest:free")
    assert url.startswith("https://openrouter.ai/api/v1/models/")
    assert url.endswith("/endpoints")
    assert "~recursive" in url
    assert "%3Afree" in url


def test_redirect_host_restriction() -> None:
    _validate_official_url("https://openrouter.ai/api/v1/models")
    for bad in (
        "http://openrouter.ai/api/v1/models",
        "https://evil.example/api/v1/models",
        "https://openrouter.ai.evil.example/api/v1/models",
        "https://user:pass@openrouter.ai/api/v1/models",
        "https://openrouter.ai:8443/api/v1/models",
    ):
        with pytest.raises(NetworkError):
            _validate_official_url(bad)


# --------------------------------------------------------------------------- #
# Successful fetch, headers, cache
# --------------------------------------------------------------------------- #
def test_models_fetch_normalizes_headers_timeout_and_caches(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    payload = make_models_payload(
        [make_model_entry("deepseek/a", name="A", prompt="0", completion="0")]
    )
    client = OpenRouterClient(
        _settings(), cache, now=lambda: clock[0], opener=FakeOpener([FakeResponse(payload)])
    )
    result = client.get_models()
    assert result.source == "network"
    assert len(result.data) == 1
    assert result.data[0].id == "deepseek/a"
    assert result.data[0].is_free is True
    assert isinstance(result, FetchResult)

    # Cache hit: no network outcome needed.
    client2 = OpenRouterClient(_settings(), cache, now=lambda: clock[0], opener=FakeOpener([]))
    cached = client2.get_models()
    assert cached.source == "cache-fresh"
    assert cached.data[0].id == "deepseek/a"

    # Expired cache triggers network again.
    clock[0] += 3601
    client3 = OpenRouterClient(
        _settings(), cache, now=lambda: clock[0], opener=FakeOpener([FakeResponse(payload)])
    )
    assert client3.get_models().source == "network"


def test_endpoints_fetch_headers_no_auth_and_normalization(tmp_path: Path) -> None:
    opener = FakeOpener(
        [
            FakeResponse(
                _endpoints_payload(
                    "a/b",
                    make_endpoint(
                        "venice/fp8",
                        "Venice",
                        prompt="0.000001",
                        completion="0.000002",
                        discount=0.5,
                        request="0.02",
                        status=0,
                    ),
                )
            )
        ]
    )
    client = OpenRouterClient(_settings(), None, opener=opener)
    result = client.get_endpoints("a/b")
    assert result.source == "network"
    ep = result.data[0]
    assert ep.input_price == Decimal("0.0000005")
    assert ep.output_price == Decimal("0.000001")
    assert ep.request_price == Decimal("0.01")
    assert ep.supports_tools and ep.supports_reasoning and ep.available
    request = opener.requests[0]
    assert request.full_url == "https://openrouter.ai/api/v1/models/a/b/endpoints"
    headers = {k.lower(): v for k, v in request.header_items()}
    assert "authorization" not in headers
    assert headers["accept"] == "application/json"
    assert headers["user-agent"].startswith("opencode-provider-sync/")
    assert opener.timeouts == [5.0]


def test_dry_run_does_not_write_cache(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    payload = make_models_payload([make_model_entry("deepseek/a")])
    client = OpenRouterClient(
        _settings(),
        cache,
        dry_run=True,
        now=lambda: clock[0],
        opener=FakeOpener([FakeResponse(payload)]),
    )
    assert client.get_models().source == "network"
    assert cache.stats()["entries"] == 0


def test_no_cache_disables_reads_and_writes(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    payload = make_models_payload([make_model_entry("deepseek/a")])
    client = OpenRouterClient(
        _settings(),
        cache,
        no_cache=True,
        now=lambda: clock[0],
        opener=FakeOpener([FakeResponse(payload), FakeResponse(payload)]),
    )
    assert client.get_models().source == "network"
    assert client.get_models().source == "network"
    assert cache.stats()["entries"] == 0


# --------------------------------------------------------------------------- #
# Malformed/incomplete responses
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw",
    [
        [],
        {},
        {"data": None},
        {"data": []},
        {"data": [1]},
        {"data": [{"name": "no id"}]},
        {"data": [{"id": "a/b"}]},
        {"data": [{"id": "a/b", "pricing": {}}]},
        {"data": [{"id": "a/b", "pricing": {"prompt": "x", "completion": "0"}}]},
        {
            "data": [
                {"id": "a/b", "pricing": {"prompt": "0", "completion": "0"}},
                {"id": "a/b", "pricing": {"prompt": "0", "completion": "0"}},
            ]
        },
    ],
)
def test_malformed_models_payload_raises(raw: object) -> None:
    with pytest.raises(IncompleteResponseError):
        normalize_models_payload(raw)


@pytest.mark.parametrize(
    "raw,model",
    [
        ([], "a/b"),
        ({}, "a/b"),
        ({"data": {}}, "a/b"),
        ({"data": {"endpoints": []}}, "a/b"),
        ({"data": {"endpoints": "nope"}}, "a/b"),
        ({"data": {"id": "other/model", "endpoints": [make_endpoint()]}}, "a/b"),
        ({"data": {"id": "a/b", "endpoints": [1]}}, "a/b"),
        ({"data": {"id": "a/b", "endpoints": [{"provider_name": "X"}]}}, "a/b"),
        ({"data": {"id": "a/b", "endpoints": [{"tag": "x"}]}}, "a/b"),
        ({"data": {"id": "a/b", "endpoints": [{"tag": "x", "provider_name": "X"}]}}, "a/b"),
        (
            {
                "data": {
                    "id": "a/b",
                    "endpoints": [{"tag": "x", "provider_name": "X", "pricing": {}}],
                }
            },
            "a/b",
        ),
        (
            {
                "data": {
                    "id": "a/b",
                    "endpoints": [
                        {
                            "tag": "x",
                            "provider_name": "X",
                            "pricing": {"prompt": "bad", "completion": "0"},
                        }
                    ],
                }
            },
            "a/b",
        ),
        (
            {
                "data": {
                    "id": "a/b",
                    "endpoints": [
                        make_endpoint("x", "X", supported_parameters=[]),
                        make_endpoint("x", "Y", supported_parameters=[]),
                    ],
                }
            },
            "a/b",
        ),
        (
            {
                "data": {
                    "id": "a/b",
                    "endpoints": [{**make_endpoint(), "supported_parameters": "tools"}],
                }
            },
            "a/b",
        ),
    ],
)
def test_malformed_or_partial_endpoints_payload_raises(raw: object, model: str) -> None:
    with pytest.raises(IncompleteResponseError):
        normalize_endpoints_payload(raw, model)


def test_models_variable_router_pricing_is_unknown_not_free() -> None:
    raw = {
        "data": [
            {
                "id": "openrouter/auto",
                "name": "Auto Router",
                "pricing": {"prompt": "-1", "completion": "-1"},
                "supported_parameters": [],
            },
            {
                "id": "meta/free",
                "name": "Free",
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": [],
            },
        ]
    }
    normalized = normalize_models_payload(raw)
    models = models_from_normalized(normalized)
    by_id = {m.id: m for m in models}
    assert by_id["openrouter/auto"].prompt_price is None
    assert by_id["openrouter/auto"].completion_price is None
    assert by_id["openrouter/auto"].is_free is False
    assert by_id["meta/free"].is_free is True
    # Round-trip through the normalized (cache) form preserves unknown pricing.
    assert [m.is_free for m in models_from_normalized(normalize_models_payload(raw))] == [
        False,
        True,
    ]


def test_endpoints_optional_fields_are_tolerated() -> None:
    ep = make_endpoint()
    ep["quantization"] = 123
    ep["status"] = True
    ep["uptime_last_1d"] = 999
    ep["service_tier"] = 5
    ep["pricing"]["discount"] = 7
    norm = normalize_endpoints_payload(_endpoints_payload("a/b", ep), "a/b")
    item = norm["endpoints"][0]
    assert item["quantization"] is None
    assert item["status"] is None
    assert item["uptime_last_1d"] is None
    assert item["service_tier"] is None
    assert item["discount"] == "0"


# --------------------------------------------------------------------------- #
# HTTP errors and retries
# --------------------------------------------------------------------------- #
def test_http_429_retry_after_then_success(tmp_path: Path) -> None:
    sleeps: list[float] = []
    payload = make_models_payload([make_model_entry("deepseek/a")])
    opener = FakeOpener([http_error(429, headers={"Retry-After": "2"}), FakeResponse(payload)])
    client = OpenRouterClient(_settings(retries=2), None, sleep=sleeps.append, opener=opener)
    result = client.get_models()
    assert result.source == "network"
    assert sleeps == [2.0]
    assert len(opener.requests) == 2


def test_http_429_retry_after_capped(tmp_path: Path) -> None:
    sleeps: list[float] = []
    payload = make_models_payload([make_model_entry("deepseek/a")])
    opener = FakeOpener([http_error(429, headers={"Retry-After": "99999"}), FakeResponse(payload)])
    client = OpenRouterClient(_settings(retries=1), None, sleep=sleeps.append, opener=opener)
    client.get_models()
    assert sleeps == [10.0]  # backoff_max_seconds


def test_http_408_retries_then_success() -> None:
    sleeps: list[float] = []
    payload = make_models_payload([make_model_entry("deepseek/a")])
    opener = FakeOpener([http_error(408), FakeResponse(payload)])
    client = OpenRouterClient(
        _settings(retries=1, base=0.0), None, sleep=sleeps.append, opener=opener
    )
    assert client.get_models().source == "network"
    assert len(opener.requests) == 2
    assert sleeps == [0.0]


def test_parse_retry_after_formats() -> None:
    import email.utils
    from datetime import datetime, timedelta, timezone

    from opencode_provider_sync.api import _parse_retry_after

    assert _parse_retry_after("3") == 3.0
    assert _parse_retry_after("0") == 0.0
    assert _parse_retry_after("-5") is None
    assert _parse_retry_after("garbage") is None
    assert _parse_retry_after(None) is None
    future = datetime.now(timezone.utc) + timedelta(seconds=5)
    parsed = _parse_retry_after(email.utils.format_datetime(future, usegmt=True))
    assert parsed is not None and 0.0 <= parsed <= 6.0
    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    assert _parse_retry_after(email.utils.format_datetime(past, usegmt=True)) == 0.0


def test_http_500_exponential_backoff_then_success() -> None:
    sleeps: list[float] = []
    payload = make_models_payload([make_model_entry("deepseek/a")])
    opener = FakeOpener([http_error(500), http_error(503), FakeResponse(payload)])
    client = OpenRouterClient(
        _settings(retries=2, base=1.0), None, sleep=sleeps.append, opener=opener
    )
    result = client.get_models()
    assert result.source == "network"
    assert len(sleeps) == 2
    assert 1.0 <= sleeps[0] <= 1.25
    assert 2.0 <= sleeps[1] <= 2.25


def test_http_500_exhausts_retries() -> None:
    sleeps: list[float] = []
    opener = FakeOpener([http_error(500), http_error(500), http_error(500)])
    client = OpenRouterClient(
        _settings(retries=2, base=0.0), None, sleep=sleeps.append, opener=opener
    )
    with pytest.raises(ApiError) as info:
        client.get_models()
    assert info.value.status == 500
    assert len(opener.requests) == 3
    assert sleeps == [0.0, 0.0]


@pytest.mark.parametrize("code", [400, 401, 403, 422])
def test_non_retryable_4xx(code: int) -> None:
    opener = FakeOpener([http_error(code)])
    client = OpenRouterClient(_settings(retries=3), None, sleep=lambda _: None, opener=opener)
    with pytest.raises(ApiError) as info:
        client.get_models()
    assert info.value.status == code
    assert len(opener.requests) == 1


def test_http_404_is_model_not_found_without_retry() -> None:
    opener = FakeOpener([http_error(404, url=endpoints_url("a/b"))])
    client = OpenRouterClient(_settings(retries=3), None, sleep=lambda _: None, opener=opener)
    with pytest.raises(ModelNotFoundError):
        client.get_endpoints("a/b")
    assert len(opener.requests) == 1


def test_network_timeout_and_connection_error_retry_then_fail() -> None:
    sleeps: list[float] = []
    opener = FakeOpener(
        [TimeoutError("timed out"), ConnectionError("refused"), TimeoutError("again")]
    )
    client = OpenRouterClient(
        _settings(retries=2, base=0.0), None, sleep=sleeps.append, opener=opener
    )
    with pytest.raises(NetworkError):
        client.get_models()
    assert len(opener.requests) == 3
    assert sleeps == [0.0, 0.0]


def test_invalid_json_and_bad_content_type_not_retried() -> None:
    for response in (
        FakeResponse(b"{not json"),
        FakeResponse(b"", headers={"Content-Type": "application/json"}),
        FakeResponse(b'{"data": []}', headers={"Content-Type": "text/html"}),
        FakeResponse('"just a string"'),
    ):
        opener = FakeOpener(
            [response, FakeResponse(make_models_payload([make_model_entry("a/b")]))]
        )
        client = OpenRouterClient(
            _settings(retries=1, base=0.0), None, sleep=lambda _: None, opener=opener
        )
        with pytest.raises(IncompleteResponseError):
            client.get_models()
        assert len(opener.requests) == 1


def test_oversized_response_rejected() -> None:
    big = b'{"data": "' + b"x" * (17 * 1024 * 1024) + b'"}'
    opener = FakeOpener([FakeResponse(big)])
    client = OpenRouterClient(_settings(retries=0), None, sleep=lambda _: None, opener=opener)
    with pytest.raises(IncompleteResponseError):
        client.get_models()

    opener2 = FakeOpener(
        [
            FakeResponse(
                b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(20 * 1024 * 1024),
                },
            )
        ]
    )
    client2 = OpenRouterClient(_settings(retries=0), None, sleep=lambda _: None, opener=opener2)
    with pytest.raises(IncompleteResponseError):
        client2.get_models()


def test_unexpected_status_value_rejected() -> None:
    opener = FakeOpener([FakeResponse(b"{}", status=201)])
    client = OpenRouterClient(_settings(retries=0), None, sleep=lambda _: None, opener=opener)
    with pytest.raises(ApiError):
        client.get_models()


# --------------------------------------------------------------------------- #
# Stale cache, offline
# --------------------------------------------------------------------------- #
def _prime_cache(tmp_path: Path, ttl: int = 3600) -> tuple[ApiCache, list[float], str]:
    cache, clock = _cache(tmp_path, ttl=ttl, now=1000.0)
    payload = _endpoints_payload("a/b", make_endpoint("p/fp8", "P"))
    client = OpenRouterClient(
        _settings(ttl=ttl), cache, now=lambda: clock[0], opener=FakeOpener([FakeResponse(payload)])
    )
    assert client.get_endpoints("a/b").source == "network"
    return cache, clock, "endpoints:a/b"


def test_stale_cache_not_used_for_update_without_permission(tmp_path: Path) -> None:
    cache, clock, key = _prime_cache(tmp_path)
    clock[0] += 3601
    failing = FakeOpener([TimeoutError("down"), TimeoutError("down"), TimeoutError("down")])
    client = OpenRouterClient(
        _settings(retries=2, base=0.0, ttl=3600),
        cache,
        now=lambda: clock[0],
        sleep=lambda _: None,
        opener=failing,
    )
    with pytest.raises(NetworkError):
        client.get_endpoints("a/b", allow_stale=False)
    # Explicit permission allows stale fallback and marks the result.
    failing2 = FakeOpener([TimeoutError("down"), TimeoutError("down"), TimeoutError("down")])
    client2 = OpenRouterClient(
        _settings(retries=2, base=0.0, ttl=3600),
        cache,
        now=lambda: clock[0],
        sleep=lambda _: None,
        opener=failing2,
    )
    stale = client2.get_endpoints("a/b", allow_stale=True)
    assert stale.source == "cache-stale"
    assert stale.warning
    assert stale.data[0].tag == "p/fp8"


def test_stale_cache_still_used_for_stale_ok_404_not_fallback(tmp_path: Path) -> None:
    cache, clock, _key = _prime_cache(tmp_path)
    clock[0] += 3601
    # 404 is authoritative: no stale fallback.
    client = OpenRouterClient(
        _settings(retries=0, ttl=3600),
        cache,
        now=lambda: clock[0],
        sleep=lambda _: None,
        opener=FakeOpener([http_error(404, url=endpoints_url("a/b"))]),
    )
    with pytest.raises(ModelNotFoundError):
        client.get_endpoints("a/b", allow_stale=True)


def test_offline_mode_fresh_stale_and_miss(tmp_path: Path) -> None:
    cache, clock, _key = _prime_cache(tmp_path)
    offline_fresh = OpenRouterClient(
        _settings(ttl=3600), cache, offline=True, now=lambda: clock[0], opener=FakeOpener([])
    )
    assert offline_fresh.get_endpoints("a/b").source == "cache-fresh"

    clock[0] += 4000
    offline_no_permission = OpenRouterClient(
        _settings(ttl=3600), cache, offline=True, now=lambda: clock[0], opener=FakeOpener([])
    )
    with pytest.raises(StaleCacheError):
        offline_no_permission.get_endpoints("a/b", allow_stale=False)

    offline_stale_allowed = OpenRouterClient(
        _settings(ttl=3600), cache, offline=True, now=lambda: clock[0], opener=FakeOpener([])
    )
    stale = offline_stale_allowed.get_endpoints("a/b", allow_stale=True)
    assert stale.source == "cache-stale"

    offline_miss = OpenRouterClient(
        _settings(ttl=3600), cache, offline=True, now=lambda: clock[0], opener=FakeOpener([])
    )
    with pytest.raises(OfflineCacheMiss):
        offline_miss.get_endpoints("missing/model")


def test_corrupt_cache_is_ignored(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    cache.directory.mkdir(parents=True, exist_ok=True)
    # Write a broken entry for the models key.
    import hashlib

    digest = hashlib.sha256(b"models").hexdigest()
    (cache.directory / f"{digest}.json").write_text("{broken", encoding="utf-8")
    payload = make_models_payload([make_model_entry("deepseek/a")])
    client = OpenRouterClient(
        _settings(), cache, now=lambda: clock[0], opener=FakeOpener([FakeResponse(payload)])
    )
    assert client.get_models().source == "network"
    # A structurally invalid cache payload is ignored too.
    (cache.directory / f"{digest}.json").write_text(
        json.dumps(
            {"schema": 1, "key": "models", "fetched_at": 1000.0, "data": {"models": [{"id": 1}]}}
        ),
        encoding="utf-8",
    )
    client2 = OpenRouterClient(
        _settings(), cache, now=lambda: 1001.0, opener=FakeOpener([FakeResponse(payload)])
    )
    assert client2.get_models().source == "network"


def test_cache_stats(tmp_path: Path) -> None:
    cache, clock, _key = _prime_cache(tmp_path)
    stats = cache.stats()
    assert stats == {"entries": 1, "fresh": 1, "stale": 0}
    clock[0] += 5000
    cache._now = lambda: clock[0]  # type: ignore[method-assign]
    assert cache.stats() == {"entries": 1, "fresh": 0, "stale": 1}


def test_cache_entry_for_another_model_is_rejected(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    key = "endpoints:a/b"
    other = normalize_endpoints_payload(
        {"data": {"id": "other/model", "endpoints": [make_endpoint("other/fp8", "Other")]}},
        "other/model",
    )
    assert cache.set(key, other) is True
    correct_payload = _endpoints_payload("a/b", make_endpoint("right/fp8", "Right"))

    # Online: mismatched fresh cache is ignored and refetched.
    opener = FakeOpener([FakeResponse(correct_payload)])
    client = OpenRouterClient(_settings(), cache, now=lambda: clock[0], opener=opener)
    result = client.get_endpoints("a/b")
    assert result.source == "network"
    assert [ep.tag for ep in result.data] == ["right/fp8"]
    assert len(opener.requests) == 1

    # Offline: a mismatched cache entry is treated as missing/invalid, never used silently.
    assert cache.set(key, other) is True
    offline = OpenRouterClient(
        _settings(), cache, offline=True, now=lambda: clock[0], opener=FakeOpener([])
    )
    with pytest.raises(OfflineCacheMiss):
        offline.get_endpoints("a/b")


def test_offline_invalid_cached_payload_raises_offline_miss(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    client = OpenRouterClient(
        _settings(), cache, offline=True, now=lambda: clock[0], opener=FakeOpener([])
    )
    import hashlib

    cache.directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(b"models").hexdigest()
    (cache.directory / f"{digest}.json").write_text(
        json.dumps({"schema": 1, "key": "models", "fetched_at": 1000.0, "data": {"models": []}}),
        encoding="utf-8",
    )
    with pytest.raises(CacheError):
        client.get_models()


# --------------------------------------------------------------------------- #
# R3 · untrusted responses and cache validation
# --------------------------------------------------------------------------- #
def test_404_is_limited_to_exact_requested_resource() -> None:
    target = endpoints_url("a/b")
    for foreign_url in (models_url(), endpoints_url("other/model"), ""):
        client = OpenRouterClient(
            _settings(retries=0),
            None,
            sleep=lambda _: None,
            opener=FakeOpener([http_error(404, url=foreign_url)]),
        )
        with pytest.raises(ApiError) as info:
            client.get_endpoints("a/b")
        assert not isinstance(info.value, ModelNotFoundError)
        assert info.value.status == 404

    exact = OpenRouterClient(
        _settings(retries=0),
        None,
        sleep=lambda _: None,
        opener=FakeOpener([http_error(404, url=target)]),
    )
    with pytest.raises(ModelNotFoundError):
        exact.get_endpoints("a/b")


@pytest.mark.parametrize(
    "length",
    ["x", "-1", "", "10, 20", "+5"],
)
def test_invalid_or_contradictory_content_length_rejected(length: str) -> None:
    payload = make_models_payload([make_model_entry("deepseek/a")])
    body = json.dumps(payload).encode("utf-8")
    opener = FakeOpener(
        [
            FakeResponse(
                body,
                headers={"Content-Type": "application/json", "Content-Length": length},
            )
        ]
    )
    client = OpenRouterClient(_settings(retries=0), None, sleep=lambda _: None, opener=opener)
    with pytest.raises(IncompleteResponseError):
        client.get_models()


@pytest.mark.parametrize("include_length", [False, True])
def test_missing_or_matching_content_length_is_accepted(include_length: bool) -> None:
    payload = make_models_payload([make_model_entry("deepseek/a")])
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if include_length:
        headers["Content-Length"] = str(len(body))
    client = OpenRouterClient(
        _settings(retries=0, base=0.0),
        None,
        sleep=lambda _: None,
        opener=FakeOpener([FakeResponse(body, headers=headers)]),
    )
    assert client.get_models().source == "network"


def test_duplicate_json_keys_rejected_and_not_cached(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    payload = _endpoints_payload("a/b", make_endpoint())
    valid = json.dumps(payload)
    duplicate = valid[:-1] + ', "data": ' + json.dumps(payload["data"]) + "}"
    client = OpenRouterClient(
        _settings(retries=0),
        cache,
        now=lambda: clock[0],
        sleep=lambda _: None,
        opener=FakeOpener([FakeResponse(duplicate)]),
    )
    with pytest.raises(IncompleteResponseError):
        client.get_endpoints("a/b")
    assert cache.stats()["entries"] == 0


def test_cache_rejects_duplicate_json_keys(tmp_path: Path) -> None:
    import hashlib

    cache, _clock = _cache(tmp_path)
    cache.directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(b"models").hexdigest()
    payload = make_models_payload([make_model_entry("a/b")])
    text = (
        '{"schema": 1, "key": "models", "fetched_at": 1000.0, "data": {"models": []}, '
        '"data": ' + json.dumps(payload) + "}"
    )
    (cache.directory / f"{digest}.json").write_text(text, encoding="utf-8")
    assert cache.get("models") is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("supported_parameters", False),
        ("context_length", "128000"),
        ("quantization", 123),
        ("status", True),
        ("service_tier", 5),
        ("discount", "garbage"),
    ],
)
def test_normalized_endpoint_cache_types_are_validated(field: str, value: object) -> None:
    normalized = normalize_endpoints_payload(_endpoints_payload("a/b", make_endpoint()), "a/b")
    normalized["endpoints"][0][field] = value
    with pytest.raises(IncompleteResponseError):
        endpoints_from_normalized(normalized)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("supported_parameters", False),
        ("supported_parameters", ["tools", 1]),
        ("context_length", "128000"),
    ],
)
def test_normalized_model_cache_types_are_validated(field: str, value: object) -> None:
    normalized = normalize_models_payload(make_models_payload([make_model_entry("a/b")]))
    normalized["models"][0][field] = value
    with pytest.raises(IncompleteResponseError):
        models_from_normalized(normalized)


def test_whitespace_supported_parameter_is_marked_invalid() -> None:
    endpoint = make_endpoint("p/fp8", "P", supported_parameters=[" "])
    normalized = normalize_endpoints_payload(_endpoints_payload("a/b", endpoint), "a/b")
    assert any(
        item["field"] == "supported_parameters" and item["reason"] == "invalid"
        for item in normalized["incomplete_fields"]
    )
    models = normalize_models_payload(
        make_models_payload(
            [
                {
                    "id": "a/b",
                    "pricing": {"prompt": "0", "completion": "0"},
                    "supported_parameters": [" "],
                }
            ]
        )
    )
    assert any(
        item["field"] == "supported_parameters" and item["reason"] == "invalid"
        for item in models["incomplete_fields"]
    )


def test_old_cache_without_markers_reports_ambiguous_fields(tmp_path: Path) -> None:
    cache, clock = _cache(tmp_path)
    normalized = normalize_endpoints_payload(
        _endpoints_payload("a/b", make_endpoint("p/fp8", "P", supported_parameters=[])),
        "a/b",
    )
    normalized.pop("incomplete_fields")
    assert cache.set("endpoints:a/b", normalized) is True
    old_models = normalize_models_payload(make_models_payload([make_model_entry("a/b")]))
    old_models["models"][0].pop("reasoning", None)
    old_models.pop("incomplete_fields")
    assert cache.set("models", old_models) is True
    client = OpenRouterClient(
        _settings(ttl=3600), cache, offline=True, now=lambda: clock[0], opener=FakeOpener([])
    )
    result = client.get_endpoints("a/b")
    assert any(
        issue.field == "supported_parameters" and issue.model_id == "a/b"
        for issue in result.metadata_issues
    )
    models = client.get_models()
    assert any(
        issue.field == "reasoning" and issue.model_id == "a/b" for issue in models.metadata_issues
    )
