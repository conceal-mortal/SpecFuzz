"""Unit tests for BaseMutator helpers and BoundaryMutator rules."""

from __future__ import annotations

from demo_target.buggy_travel_app import app
from specfuzz.models import EndpointSpec
from specfuzz.mutators.base import (
    build_baseline_object,
    build_sample_value,
    render_path,
    unwrap_schema,
)
from specfuzz.mutators.boundary import BoundaryMutator
from specfuzz.parser import parse_openapi


def test_build_sample_value_respects_formats_defaults_and_bounds() -> None:
    assert build_sample_value({"type": "string", "format": "date"}) == "2026-06-01"
    assert build_sample_value({"type": "string", "format": "email"}) == "tester@example.com"
    assert build_sample_value({"type": "string", "minLength": 10}) == "sampleaaaa"
    assert build_sample_value({"type": "string", "maxLength": 3}) == "sam"
    assert build_sample_value({"type": "integer", "minimum": 5}) == 5
    assert build_sample_value({"type": "number", "minimum": 0}) == 100.0
    assert build_sample_value({"type": "string", "enum": ["relaxed", "balanced"]}) == "relaxed"
    assert build_sample_value({"type": "boolean"}) is True
    assert build_sample_value({"type": "array", "items": {"type": "integer"}}) == [1]

    wrapped = {"anyOf": [{"type": "integer", "minimum": 2}, {"type": "null"}], "default": 3}
    assert unwrap_schema(wrapped)["default"] == 3
    assert build_sample_value(wrapped) == 3


def test_render_path_substitutes_baseline_and_overrides() -> None:
    endpoint = EndpointSpec(
        path="/api/attractions/{attraction_id}",
        method="GET",
        path_params={"attraction_id": {"type": "integer", "minimum": 1}},
    )
    assert render_path(endpoint) == "/api/attractions/1"
    assert render_path(endpoint, overrides={"attraction_id": 999999999}) == (
        "/api/attractions/999999999"
    )


def test_boundary_mutator_covers_all_five_strategies_on_trip_plan() -> None:
    endpoints = {ep.endpoint_key: ep for ep in parse_openapi(app.openapi())}
    plan_ep = endpoints["POST /api/trips/plan"]

    cases = BoundaryMutator().generate(plan_ep)
    assert len(cases) > 20

    # 1. 第一条必须是合法基准请求
    baseline = cases[0]
    assert baseline.category == "baseline"
    base_json = baseline.request_kwargs["json"]
    assert base_json["destination"] == "sample"
    assert base_json["start_date"] == "2026-06-01"
    assert base_json["end_date"] == "2026-06-01"
    assert base_json["budget"] == 100.0

    # 2. 删必填项（例如缺少 budget）
    assert any("budget" not in c.request_kwargs["json"] for c in cases[1:])

    # 3. 填 null
    assert any(c.request_kwargs["json"].get("destination") is None for c in cases[1:])

    # 4. 数字极值 0 / -1 / 999999999（其中 budget=0 将穿透 422 触发除零 500）
    budget_values = [
        c.request_kwargs["json"].get("budget")
        for c in cases[1:]
        if "budget" in c.request_kwargs["json"]
    ]
    assert 0 in budget_values
    assert -1 in budget_values
    assert 999_999_999 in budget_values

    # 5. 字符串极值 "" 和 10000 字符
    dest_values = [c.request_kwargs["json"].get("destination") for c in cases[1:]]
    assert "" in dest_values
    assert ("A" * 10_000) in dest_values

    # 6. 类型互换（数字改字符串、字符串改数字）
    assert "not_a_number" in budget_values
    assert 12345 in dest_values


def test_boundary_mutator_mutates_query_and_path_params() -> None:
    endpoints = {ep.endpoint_key: ep for ep in parse_openapi(app.openapi())}
    attr_ep = endpoints["GET /api/attractions/{attraction_id}"]

    cases = BoundaryMutator().generate(attr_ep)
    paths = {c.path for c in cases}
    assert "/api/attractions/1" in paths
    assert "/api/attractions/0" in paths
    assert "/api/attractions/-1" in paths
    assert "/api/attractions/not_a_number" in paths

    query_cities = [
        c.request_kwargs["params"].get("city") for c in cases if "params" in c.request_kwargs
    ]
    assert "null" in query_cities
    assert "" in query_cities
    assert 12345 in query_cities


def test_boundary_mutator_handles_boolean_array_and_object_fields() -> None:
    ep = EndpointSpec(
        path="/api/misc",
        method="POST",
        body_schema={
            "type": "object",
            "required": ["active"],
            "properties": {
                "active": {"type": "boolean"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "meta": {"type": "object", "properties": {"k": {"type": "string"}}},
            },
        },
    )
    baseline = build_baseline_object(ep.body_schema or {})
    assert baseline == {"active": True}

    cases = BoundaryMutator(oversized_str_len=16, include_baseline=False).generate(ep)
    payloads = [c.request_kwargs["json"] for c in cases]
    assert any(p.get("active") is False for p in payloads)
    assert any(p.get("active") == "not_a_bool" for p in payloads)
    assert any(p.get("tags") == [] for p in payloads)
    assert any(p.get("tags") == "not_an_array" for p in payloads)
    assert any(p.get("meta") == {} for p in payloads)
    assert any(p.get("meta") == "not_an_object" for p in payloads)
