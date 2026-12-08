"""Deterministic rule-based boundary mutator (no LLM calls required).

Applies 5 classic single-field mutation strategies to request body, query params,
and path params while keeping all other fields at valid baseline values:
1. Delete required field
2. Set field to null (None in JSON / "null" in query)
3. Numeric extremes: 0, -1, 999999999
4. String extremes: "" (empty) and 10,000-character oversized string
5. Type confusion: swap numbers <-> strings, booleans/arrays/objects -> strings
"""

from __future__ import annotations

import copy
from typing import Any

from specfuzz.models import EndpointSpec, FuzzCase
from specfuzz.mutators.base import (
    BaseMutator,
    build_baseline_object,
    render_path,
    unwrap_schema,
)

NUMERIC_EXTREMES: tuple[int, ...] = (0, -1, 999_999_999)


class BoundaryMutator(BaseMutator):
    """Pure deterministic mutator for boundary, null, missing, and type-swap cases."""

    name: str = "BoundaryMutator"

    def __init__(self, oversized_str_len: int = 10_000, include_baseline: bool = True) -> None:
        self.oversized_str_len = oversized_str_len
        self.include_baseline = include_baseline

    def _boundary_values_for_type(self, field_schema: dict[str, Any]) -> list[tuple[str, Any]]:
        """Return (label, mutated_value) pairs for a single field's JSON Schema type."""
        core = unwrap_schema(field_schema)
        field_type = core.get("type", "string")

        if field_type in ("integer", "number"):
            values: list[tuple[str, Any]] = [(f"数字极值 {num}", num) for num in NUMERIC_EXTREMES]
            values.append(("类型互换（数字改字符串）", "not_a_number"))
            return values

        if field_type == "string":
            return [
                ("空字符串 ''", ""),
                (f"超长字符串（{self.oversized_str_len} 字符）", "A" * self.oversized_str_len),
                ("类型互换（字符串改数字）", 12345),
            ]

        if field_type == "boolean":
            return [
                ("布尔值取反 False", False),
                ("类型互换（布尔改字符串）", "not_a_bool"),
            ]

        if field_type == "array":
            return [
                ("空数组 []", []),
                ("类型互换（数组改字符串）", "not_an_array"),
            ]

        if field_type == "object":
            return [
                ("空对象 {}", {}),
                ("类型互换（对象改字符串）", "not_an_object"),
            ]

        return [("空字符串 ''", "")]

    def _mutate_object_fields(
        self,
        schema: dict[str, Any],
        baseline_obj: dict[str, Any],
        *,
        is_query: bool,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Generate (description, mutated_dict) variations for every field in an object schema."""
        core = unwrap_schema(schema)
        properties = core.get("properties", {})
        if not isinstance(properties, dict):
            return []

        required_fields = set(core.get("required", []))
        mutations: list[tuple[str, dict[str, Any]]] = []
        location_label = "Query 参数" if is_query else "请求体字段"

        for field_name, field_schema in properties.items():
            if not isinstance(field_schema, dict):
                continue

            # 1. 删除必填项
            if field_name in required_fields and field_name in baseline_obj:
                missing = copy.deepcopy(baseline_obj)
                del missing[field_name]
                mutations.append((f"删除必填{location_label} '{field_name}'", missing))

            # 2. 填 null（JSON body 直接传 None；Query 参数传字面量 "null" 防止 httpx 忽略）
            null_payload = copy.deepcopy(baseline_obj)
            null_payload[field_name] = "null" if is_query else None
            mutations.append((f"{location_label} '{field_name}' 置为 null", null_payload))

            # 3. 极值 + 类型互换
            for label, mutated_val in self._boundary_values_for_type(field_schema):
                mutated = copy.deepcopy(baseline_obj)
                mutated[field_name] = mutated_val
                mutations.append((f"{location_label} '{field_name}' -> {label}", mutated))

        return mutations

    def generate(self, endpoint: EndpointSpec) -> list[FuzzCase]:
        """Generate baseline + boundary/null/missing/type-swap cases for an endpoint."""
        cases: list[FuzzCase] = []
        counter = 0

        base_path = render_path(endpoint)
        base_query = build_baseline_object(endpoint.query_schema) if endpoint.query_schema else None
        base_body = build_baseline_object(endpoint.body_schema) if endpoint.body_schema else None

        def add_case(
            *,
            category: str,
            description: str,
            path: str = base_path,
            query: dict[str, Any] | None = base_query,
            body: dict[str, Any] | None = base_body,
        ) -> None:
            nonlocal counter
            counter += 1
            request_kwargs: dict[str, Any] = {}
            if query is not None:
                request_kwargs["params"] = query
            if body is not None:
                request_kwargs["json"] = body

            cases.append(
                FuzzCase(
                    case_id=f"{endpoint.method}_{endpoint.path}#boundary-{counter:03d}",
                    method=endpoint.method,
                    path=path,
                    mutator_name=self.name,
                    category=category,  # type: ignore[arg-type]
                    description=description,
                    request_kwargs=request_kwargs,
                )
            )

        # 先发一条正常基准请求：用来验证接口本身可用，同时能直接抓出响应 Schema 违约和慢查询
        if self.include_baseline:
            add_case(category="baseline", description="正常基准请求（校验基础可用性与响应契约）")

        # 变异 JSON Request Body
        if endpoint.body_schema and base_body is not None:
            for desc, mutated_body in self._mutate_object_fields(
                endpoint.body_schema, base_body, is_query=False
            ):
                add_case(category="boundary", description=desc, body=mutated_body)

        # 变异 Query 参数
        if endpoint.query_schema and base_query is not None:
            for desc, mutated_query in self._mutate_object_fields(
                endpoint.query_schema, base_query, is_query=True
            ):
                add_case(category="boundary", description=desc, query=mutated_query)

        # 变异 Path 参数（如 /api/attractions/{attraction_id}）
        for param_name, param_schema in endpoint.path_params.items():
            for label, mutated_val in self._boundary_values_for_type(param_schema):
                # 路径参数跳过空字符串和超长串，避免把 URL 拼成另一个路径或直接被本地路由拒绝
                if mutated_val == "" or (isinstance(mutated_val, str) and len(mutated_val) > 200):
                    continue
                mutated_path = render_path(endpoint, overrides={param_name: mutated_val})
                add_case(
                    category="boundary",
                    description=f"路径参数 '{param_name}' -> {label}",
                    path=mutated_path,
                )

        return cases
