"""Unit tests for Stage 2 response checkers (5xx, JSON Schema, latency)."""

from __future__ import annotations

from specfuzz.checkers import (
    check_latency,
    check_no_server_error,
    check_response_schema,
    evaluate_response,
)
from specfuzz.models import EndpointSpec, FuzzCase


def _sample_case() -> FuzzCase:
    return FuzzCase(
        case_id="GET_/api/attractions/{attraction_id}#boundary-001",
        method="GET",
        path="/api/attractions/1",
        mutator_name="BoundaryMutator",
        category="baseline",
        description="baseline",
    )


def test_check_no_server_error() -> None:
    assert check_no_server_error(200) is None
    assert check_no_server_error(422) is None
    assert check_no_server_error(None) is None
    err = check_no_server_error(500)
    assert err is not None and "[5xx]" in err
    err_503 = check_no_server_error(503)
    assert err_503 is not None and "503" in err_503


def test_check_response_schema_catches_type_violation_and_nested_path() -> None:
    schemas = {
        "200": {
            "type": "object",
            "required": ["rating", "items"],
            "properties": {
                "rating": {"type": "integer"},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"price": {"type": "integer"}},
                    },
                },
            },
        }
    }

    # 合法响应通过
    assert check_response_schema(200, {"rating": 5, "items": [{"price": 300}]}, schemas) is None

    # 顶层字段类型违约（模拟靶场 Bug #3：int 声明返回 "4.8" 字符串）
    err = check_response_schema(200, {"rating": "4.8", "items": []}, schemas)
    assert err is not None
    assert "[Schema]" in err
    assert "'rating'" in err

    # 嵌套数组元素类型违约
    nested_err = check_response_schema(
        200,
        {"rating": 5, "items": [{"price": "free"}]},
        schemas,
    )
    assert nested_err is not None
    assert "items[0].price" in nested_err

    # 声明返回 JSON 但实际不是合法 JSON
    non_json_err = check_response_schema(200, None, schemas)
    assert non_json_err is not None and "[Schema]" in non_json_err

    # 流式 SSE 与 5xx 自动跳过单包 JSON Schema 校验
    assert check_response_schema(200, None, schemas, is_streaming=True) is None
    assert check_response_schema(500, None, schemas) is None


def test_check_response_schema_supports_wildcard_and_default_keys() -> None:
    wildcard_schemas = {"2XX": {"type": "object", "required": ["ok"]}}
    assert check_response_schema(201, {"ok": True}, wildcard_schemas) is None
    assert check_response_schema(201, {}, wildcard_schemas) is not None

    default_schemas = {"default": {"type": "object", "required": ["detail"]}}
    assert check_response_schema(400, {"detail": "bad"}, default_schemas) is None
    assert check_response_schema(400, {}, default_schemas) is not None


def test_check_latency_and_evaluate_response_combined() -> None:
    assert check_latency(120.0, max_latency_ms=3000.0) is None
    slow = check_latency(4012.5, max_latency_ms=3000.0)
    assert slow is not None and "[Latency]" in slow

    endpoint = EndpointSpec(
        path="/api/attractions/{attraction_id}",
        method="GET",
        response_schemas={
            "200": {
                "type": "object",
                "required": ["rating"],
                "properties": {"rating": {"type": "integer"}},
            }
        },
    )
    long_body = "x" * 700
    result = evaluate_response(
        case=_sample_case(),
        endpoint=endpoint,
        status_code=200,
        elapsed_ms=4100.0,
        response_text=long_body,
        response_json={"rating": "4.8"},
        max_latency_ms=3000.0,
    )
    assert result.passed is False
    assert len(result.violations) == 2
    assert any("[Schema]" in v for v in result.violations)
    assert any("[Latency]" in v for v in result.violations)
    assert result.response_excerpt.endswith("...[truncated]")
