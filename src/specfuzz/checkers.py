"""Automated response oracles (checkers) for SpecFuzz.

Stage 2 checkers:
1. 5xx zero-tolerance check (`status_code >= 500`)
2. OpenAPI JSON Schema response contract validation (`jsonschema.validate`)
3. Response latency threshold check (`elapsed_ms > max_latency_ms`)
"""

from __future__ import annotations

from typing import Any

import jsonschema

from specfuzz.models import CaseResult, EndpointSpec, FuzzCase

DEFAULT_MAX_LATENCY_MS: float = 3000.0
DEFAULT_EXCERPT_LIMIT: int = 500


def check_no_server_error(status_code: int | None) -> str | None:
    """Flag any 5xx HTTP status code as an unhandled server crash."""
    if status_code is not None and status_code >= 500:
        return f"[5xx] 服务端崩溃异常：HTTP {status_code}"
    return None


def _find_response_schema(
    status_code: int,
    response_schemas: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Look up the matching response schema by exact code, 2XX wildcard, or default."""
    candidates = (str(status_code), f"{status_code // 100}XX", "default")
    for key in candidates:
        schema = response_schemas.get(key)
        if isinstance(schema, dict):
            return schema
    return None


def _format_error_path(error: jsonschema.ValidationError) -> str:
    """Format jsonschema ValidationError.absolute_path into readable dot/bracket notation."""
    if not error.absolute_path:
        return "<root>"
    parts: list[str] = []
    for segment in error.absolute_path:
        if isinstance(segment, int):
            parts.append(f"[{segment}]")
        elif not parts:
            parts.append(str(segment))
        else:
            parts.append(f".{segment}")
    return "".join(parts)


def check_response_schema(
    status_code: int | None,
    response_json: Any,
    response_schemas: dict[str, dict[str, Any]],
    *,
    is_streaming: bool = False,
) -> str | None:
    """Validate response JSON against the OpenAPI response schema for that status code."""
    # 网络异常、5xx 崩溃或 SSE 流式响应不做单包 JSON Schema 校验
    if status_code is None or is_streaming or status_code >= 500:
        return None

    schema = _find_response_schema(status_code, response_schemas)
    if schema is None:
        return None

    if response_json is None:
        return f"[Schema] HTTP {status_code} 声明返回 JSON，但实际响应不是合法 JSON"

    try:
        jsonschema.validate(instance=response_json, schema=schema)
    except jsonschema.ValidationError as exc:
        field_path = _format_error_path(exc)
        return f"[Schema] HTTP {status_code} 字段 '{field_path}' 违反契约：{exc.message}"
    except jsonschema.SchemaError as exc:
        return f"[Schema] OpenAPI 响应 Schema 定义本身不合法：{exc.message}"

    return None


def check_latency(elapsed_ms: float, max_latency_ms: float = DEFAULT_MAX_LATENCY_MS) -> str | None:
    """Flag responses whose latency exceeds the configured threshold."""
    if elapsed_ms > max_latency_ms:
        return f"[Latency] 响应耗时 {elapsed_ms:.1f}ms，超过阈值 {max_latency_ms:.0f}ms"
    return None


def _truncate_excerpt(text: str, limit: int = DEFAULT_EXCERPT_LIMIT) -> str:
    """Keep response excerpts compact for reports and terminal summaries."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...[truncated]"


def evaluate_response(
    *,
    case: FuzzCase,
    endpoint: EndpointSpec,
    status_code: int | None,
    elapsed_ms: float,
    response_text: str = "",
    response_json: Any = None,
    max_latency_ms: float = DEFAULT_MAX_LATENCY_MS,
    transport_error: str | None = None,
) -> CaseResult:
    """Run all Stage 2 checkers and return a finalized CaseResult."""
    violations: list[str] = []

    if transport_error:
        violations.append(transport_error)

    for violation in (
        check_no_server_error(status_code),
        check_response_schema(
            status_code,
            response_json,
            endpoint.response_schemas,
            is_streaming=endpoint.is_streaming,
        ),
        check_latency(elapsed_ms, max_latency_ms=max_latency_ms),
    ):
        if violation:
            violations.append(violation)

    return CaseResult(
        case=case,
        status_code=status_code,
        elapsed_ms=round(elapsed_ms, 2),
        response_excerpt=_truncate_excerpt(response_text),
        passed=len(violations) == 0,
        violations=violations,
    )
