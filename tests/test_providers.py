from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from conftest import make_endpoint, make_endpoints
from opencode_provider_sync.providers import (
    ProviderEndpoint,
    filter_endpoints,
    format_price_per_million,
    format_usd,
    price_per_million,
    provider_matches,
    sort_endpoints,
    typical_request_cost,
)
from opencode_provider_sync.settings import CostSettings, Filters, RoutingSettings, Settings
from opencode_provider_sync.variants import (
    AUTO_VARIANT_ID,
    VARIANT_PREFIX,
    build_variant_specs,
    sanitize_label,
)


def _eps(model: str = "a/b") -> list[ProviderEndpoint]:
    return make_endpoints(
        model,
        make_endpoint(
            "venice/fp8", "Venice", prompt="0.000001", completion="0.000002", context_length=128000
        ),
        make_endpoint(
            "together/fp8",
            "Together",
            prompt="0.000002",
            completion="0.000001",
            context_length=64000,
            quantization="fp16",
            supported_parameters=["tools"],
        ),
        make_endpoint(
            "cheap/int4",
            "Cheap",
            prompt="0",
            completion="0",
            context_length=32000,
            quantization="int4",
            status=-2,
            supported_parameters=[],
        ),
        make_endpoint(
            "other/fp8",
            "Other",
            prompt="0.0000005",
            completion="0.000003",
            context_length=200000,
            request="0.01",
            discount=0.5,
        ),
    )


def test_typical_request_cost_defaults_and_request_fee() -> None:
    eps = make_endpoints("a/b", make_endpoint("p", "P", prompt="0.000001", completion="0.000002"))
    ep = eps[0]
    assert typical_request_cost(ep, CostSettings()) == Decimal("0.014")
    assert typical_request_cost(ep, CostSettings(input_tokens=1000, output_tokens=100)) == Decimal(
        "0.0012"
    )
    eps2 = make_endpoints(
        "a/b",
        make_endpoint(
            "p", "P", prompt="0.000001", completion="0.000002", request="0.01", discount=0.5
        ),
    )
    ep2 = eps2[0]
    assert ep2.input_price == Decimal("0.0000005")
    assert ep2.output_price == Decimal("0.000001")
    assert ep2.request_price == Decimal("0.005")
    assert typical_request_cost(ep2, CostSettings()) == Decimal("0.012")  # 0.005 + 0.002 + 0.005
    assert ep2.is_free is False


def test_free_endpoint_and_price_formatting() -> None:
    eps = make_endpoints("a/b", make_endpoint("free", "Free", prompt="0", completion="0"))
    ep = eps[0]
    assert ep.is_free is True
    assert price_per_million(ep.input_price) == Decimal("0")
    assert format_price_per_million(ep.input_price) == "0"
    assert format_price_per_million(Decimal("0.0000015")) == "1.5"
    assert format_price_per_million(Decimal("0.000000033")) == "0.033"
    assert format_price_per_million(None) == "n/a"
    assert format_usd(Decimal("0.0123")) == "0.0123"
    assert format_usd(Decimal("0")) == "0"
    assert format_usd(None) == "n/a"


def test_filter_endpoints_all_criteria() -> None:
    eps = _eps()
    # Default excludes status != 0.
    default = filter_endpoints(eps, Filters())
    assert {e.tag for e in default} == {"venice/fp8", "together/fp8", "other/fp8"}
    assert {e.tag for e in filter_endpoints(eps, Filters(include_unavailable=True))} == {
        "venice/fp8",
        "together/fp8",
        "other/fp8",
        "cheap/int4",
    }
    assert {e.tag for e in filter_endpoints(eps, Filters(), exclude_providers=["together"])} == {
        "venice/fp8",
        "other/fp8",
    }
    assert {
        e.tag for e in filter_endpoints(eps, Filters(), exclude_providers=["together/fp8"])
    } == {
        "venice/fp8",
        "other/fp8",
    }
    assert {e.tag for e in filter_endpoints(eps, Filters(include_providers=["venice"]))} == {
        "venice/fp8"
    }
    assert {e.tag for e in filter_endpoints(eps, Filters(min_context=100000))} == {
        "venice/fp8",
        "other/fp8",
    }
    # other effective input = 0.00000025 => 0.25/M; output = 0.0000015 => 1.5/M
    assert {
        e.tag for e in filter_endpoints(eps, Filters(max_input_price_per_million=Decimal("0.5")))
    } == {
        "other/fp8",
    }
    assert {
        e.tag for e in filter_endpoints(eps, Filters(max_input_price_per_million=Decimal("1.5")))
    } == {
        "venice/fp8",
        "other/fp8",
    }
    assert {
        e.tag for e in filter_endpoints(eps, Filters(max_output_price_per_million=Decimal("1.5")))
    } == {
        "together/fp8",
        "other/fp8",
    }
    assert {e.tag for e in filter_endpoints(eps, Filters(require_tools=True))} == {
        "venice/fp8",
        "together/fp8",
        "other/fp8",
    }
    assert {e.tag for e in filter_endpoints(eps, Filters(require_reasoning=True))} == {
        "venice/fp8",
        "other/fp8",
    }
    assert {
        e.tag for e in filter_endpoints(eps, Filters(require_parameters=["tools", "reasoning"]))
    } == {
        "venice/fp8",
        "other/fp8",
    }
    assert {e.tag for e in filter_endpoints(eps, Filters(quantizations=["FP16"]))} == {
        "together/fp8"
    }
    assert {e.tag for e in filter_endpoints(eps, Filters(quantizations=["unknown"]))} == set()


def test_provider_matches() -> None:
    eps = _eps()
    venice = eps[0]
    assert provider_matches(venice, "venice")
    assert provider_matches(venice, "Venice")
    assert provider_matches(venice, "venice/fp8")
    assert not provider_matches(venice, "venice/other")
    assert not provider_matches(venice, "")


def test_sort_modes() -> None:
    eps = filter_endpoints(_eps(), Filters())
    # venice input 1/M, output 2/M; together 2/M,1/M; other 0.25/M,1.5/M (+request 0.005 effective)
    assert [e.tag for e in sort_endpoints(eps, "name")] == [
        "other/fp8",
        "together/fp8",
        "venice/fp8",
    ]
    assert [e.tag for e in sort_endpoints(eps, "input")] == [
        "other/fp8",
        "venice/fp8",
        "together/fp8",
    ]
    assert [e.tag for e in sort_endpoints(eps, "output")] == [
        "together/fp8",
        "other/fp8",
        "venice/fp8",
    ]
    # cost: together 0.022, venice 0.014, other 0.005+0.0025+0.003=0.0105
    assert [e.tag for e in sort_endpoints(eps, "request_cost")] == [
        "other/fp8",
        "venice/fp8",
        "together/fp8",
    ]
    assert [
        e.tag for e in sort_endpoints(eps, "priority", preferred_providers=["together", "venice"])
    ] == [
        "together/fp8",
        "venice/fp8",
        "other/fp8",
    ]
    assert [e.tag for e in sort_endpoints(eps, "priority", preferred_providers=["missing"])] == [
        "other/fp8",
        "venice/fp8",
        "together/fp8",
    ]
    with pytest.raises(ValueError):
        sort_endpoints(eps, "unknown")


def test_build_variant_specs_and_labels() -> None:
    settings = Settings()
    eps = filter_endpoints(_eps(), Filters())
    sorted_eps = sort_endpoints(eps, "request_cost")
    specs = build_variant_specs(sorted_eps, settings)
    assert [s.id for s in specs] == [
        "Provider: Other",
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    assert specs[0].body == {"provider": {"only": ["other/fp8"], "allow_fallbacks": False}}
    assert specs[-1].id == AUTO_VARIANT_ID
    assert specs[-1].body == {"provider": {"sort": "price"}}

    with_fallbacks = build_variant_specs(
        sorted_eps,
        replace(
            settings, routing=RoutingSettings(allow_fallbacks=True, include_auto_variant=False)
        ),
    )
    assert all(s.body["provider"]["allow_fallbacks"] is True for s in with_fallbacks)
    assert [s.id for s in with_fallbacks] == [
        "Provider: Other",
        "Provider: Venice",
        "Provider: Together",
    ]

    # Fewer than min_providers -> no specs at all.
    assert build_variant_specs(sorted_eps[:1], Settings()) == []
    one = build_variant_specs(sorted_eps[:1], replace(settings, min_providers=1))
    assert [s.id for s in one] == ["Provider: Other", "Provider: Auto (OpenRouter)"]


def test_duplicate_provider_names_get_tag_suffix() -> None:
    eps = make_endpoints(
        "a/b",
        make_endpoint("fireworks/fp8", "Fireworks", prompt="0.000001", completion="0.000002"),
        make_endpoint("fireworks/turbo", "Fireworks", prompt="0.000002", completion="0.000002"),
        make_endpoint("other/fp8", "Other", prompt="0.000003", completion="0.000002"),
    )
    specs = build_variant_specs(eps, Settings())
    ids = [s.id for s in specs]
    assert ids[:2] == [
        "Provider: Fireworks (fireworks/fp8)",
        "Provider: Fireworks (fireworks/turbo)",
    ]
    assert len(set(ids)) == len(ids)


def test_sanitize_label_and_reserved_auto_collision() -> None:
    assert sanitize_label("  A#B\nC  ") == "A-B C"
    assert sanitize_label("") == "provider"
    assert len(sanitize_label("x" * 100)) == 60
    eps = make_endpoints(
        "a/b",
        make_endpoint("auto", "Auto (OpenRouter)", prompt="0.000001", completion="0.000002"),
        make_endpoint("other", "Other", prompt="0.000001", completion="0.000002"),
    )
    specs = build_variant_specs(eps, Settings())
    ids = [s.id for s in specs]
    assert all(i.startswith(VARIANT_PREFIX) for i in ids)
    assert len(set(ids)) == len(ids)
