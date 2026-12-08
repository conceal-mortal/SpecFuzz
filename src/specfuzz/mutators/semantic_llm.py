"""LLM-powered semantic mutator for cross-field conflicts and business edge cases.

Generates request bodies that strictly satisfy JSON Schema data types (bypassing
shallow 422 validation) while violating real-world domain logic (e.g. return date
earlier than departure date). Compatible with OpenAI, DeepSeek, and DashScope (Qwen).
"""

from __future__ import annotations

import copy
import json
import os
import re
from typing import Any

from openai import OpenAI
from pydantic import BaseModel, Field

from specfuzz.models import EndpointSpec, FuzzCase
from specfuzz.mutators.base import (
    BaseMutator,
    build_baseline_object,
    render_path,
    unwrap_schema,
)

DATE_PAIR_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("start_date", "end_date"),
    ("check_in", "check_out"),
    ("begin_date", "finish_date"),
    ("departure_date", "return_date"),
)


class SemanticPayloadItem(BaseModel):
    """Single semantic fuzz payload returned by the LLM."""

    description: str = Field(..., min_length=1)
    payload: dict[str, Any]


class SemanticMutationBatch(BaseModel):
    """Structured batch schema for validating LLM JSON responses."""

    cases: list[SemanticPayloadItem] = Field(default_factory=list)


def _resolve_llm_config(
    api_key: str | None,
    base_url: str | None,
    model: str | None,
) -> tuple[str | None, str | None, str]:
    """Resolve OpenAI-compatible credentials from explicit args or env vars."""
    if api_key:
        return api_key, base_url, model or "gpt-4o-mini"

    if env_key := os.getenv("SPECFUZZ_LLM_API_KEY"):
        return (
            env_key,
            base_url or os.getenv("SPECFUZZ_LLM_BASE_URL"),
            model or os.getenv("SPECFUZZ_LLM_MODEL") or "gpt-4o-mini",
        )
    if env_key := os.getenv("OPENAI_API_KEY"):
        return (
            env_key,
            base_url or os.getenv("OPENAI_BASE_URL"),
            model or os.getenv("OPENAI_MODEL") or "gpt-4o-mini",
        )
    if env_key := os.getenv("DEEPSEEK_API_KEY"):
        return (
            env_key,
            base_url or "https://api.deepseek.com/v1",
            model or "deepseek-chat",
        )
    if env_key := os.getenv("DASHSCOPE_API_KEY"):
        return (
            env_key,
            base_url or "https://dashscope.aliyuncs.com/compatible-mode/v1",
            model or "qwen-plus",
        )
    return None, base_url, model or "gpt-4o-mini"


def _strip_code_fence(raw_text: str) -> str:
    """Remove optional ```json ... ``` markdown fences around LLM JSON output."""
    text = raw_text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, flags=re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else text


def _build_semantic_prompt(endpoint: EndpointSpec, count: int) -> str:
    """Build a focused prompt instructing the LLM to generate 422-bypassing conflicts."""
    schema_json = json.dumps(endpoint.body_schema, ensure_ascii=False, indent=2)
    return (
        f"你是一名资深接口测试工程师。针对以下接口：\n"
        f"- 接口：{endpoint.method} {endpoint.path}\n"
        f"- 简介：{endpoint.summary or '无'}\n"
        f"- 请求体 JSON Schema：\n{schema_json}\n\n"
        f"请输出严格符合各字段数据类型与基本范围约束（能通过 Pydantic 422 校验），"
        f"但违反现实业务逻辑或跨字段约束的 {count} 组测试请求体"
        f"（例如：返程日期早于出发日期、跨字段数值倒置、极端业务组合）。\n"
        f"必须严格返回一个 JSON 对象，格式如下，不要输出多余解释：\n"
        f'{{"cases": [{{"description": "变异意图简述", "payload": {{...}}}}]}}'
    )


def _heuristic_semantic_items(endpoint: EndpointSpec) -> list[SemanticPayloadItem]:
    """Offline fallback for obvious cross-field conflicts when no LLM is available."""
    if not endpoint.body_schema:
        return []
    core = unwrap_schema(endpoint.body_schema)
    props = core.get("properties", {})
    if not isinstance(props, dict):
        return []

    baseline = build_baseline_object(endpoint.body_schema)
    items: list[SemanticPayloadItem] = []

    # 1. 检测成对日期字段（如 start_date / end_date），构造返程早于出发
    for start_key, end_key in DATE_PAIR_CANDIDATES:
        if start_key in props and end_key in props:
            inverted = copy.deepcopy(baseline)
            inverted[start_key] = "2026-06-10"
            inverted[end_key] = "2026-06-01"
            items.append(
                SemanticPayloadItem(
                    description=f"[离线语义回退] 跨字段日期倒置：{end_key} 早于 {start_key}",
                    payload=inverted,
                )
            )

    # 2. 检测成对数值区间字段（min_X / max_X），构造最小值大于最大值
    for key in props:
        if key.startswith("min_"):
            counterpart = f"max_{key.removeprefix('min_')}"
            if counterpart in props:
                inverted = copy.deepcopy(baseline)
                inverted[key] = 500
                inverted[counterpart] = 100
                items.append(
                    SemanticPayloadItem(
                        description=f"[离线语义回退] 区间倒置：{key} 大于 {counterpart}",
                        payload=inverted,
                    )
                )

    return items


class SemanticLLMMutator(BaseMutator):
    """Semantic mutator using an OpenAI-compatible LLM with structured Pydantic parsing."""

    name: str = "SemanticLLMMutator"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        count: int = 5,
        timeout: float = 30.0,
        client: Any | None = None,
        enable_fallback: bool = True,
    ) -> None:
        resolved_key, resolved_url, resolved_model = _resolve_llm_config(api_key, base_url, model)
        self.api_key = resolved_key
        self.base_url = resolved_url
        self.model = resolved_model
        self.count = count
        self.timeout = timeout
        self._client = client
        self.enable_fallback = enable_fallback
        self.last_error: str | None = None

    def _get_client(self) -> Any | None:
        if self._client is not None:
            return self._client
        if not self.api_key:
            return None
        kwargs: dict[str, Any] = {"api_key": self.api_key, "timeout": self.timeout}
        if self.base_url:
            kwargs["base_url"] = self.base_url
        self._client = OpenAI(**kwargs)
        return self._client

    def _request_llm_items(self, endpoint: EndpointSpec) -> list[SemanticPayloadItem]:
        client = self._get_client()
        if client is None:
            return []

        completion = client.chat.completions.create(
            model=self.model,
            messages=[
                {
                    "role": "system",
                    "content": "You generate strict JSON test payloads for API semantic fuzzing.",
                },
                {"role": "user", "content": _build_semantic_prompt(endpoint, self.count)},
            ],
            response_format={"type": "json_object"},
            temperature=0.3,
        )
        raw_content = completion.choices[0].message.content or ""
        batch = SemanticMutationBatch.model_validate_json(_strip_code_fence(raw_content))
        return batch.cases[: self.count]

    def generate(self, endpoint: EndpointSpec) -> list[FuzzCase]:
        """Generate semantic-conflict FuzzCases for endpoints accepting a JSON body."""
        if not endpoint.body_schema:
            return []

        items: list[SemanticPayloadItem] = []
        self.last_error = None
        try:
            items = self._request_llm_items(endpoint)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            items = []

        if not items and self.enable_fallback:
            items = _heuristic_semantic_items(endpoint)

        base_path = render_path(endpoint)
        base_query = build_baseline_object(endpoint.query_schema) if endpoint.query_schema else None

        cases: list[FuzzCase] = []
        for idx, item in enumerate(items, start=1):
            request_kwargs: dict[str, Any] = {"json": item.payload}
            if base_query is not None:
                request_kwargs["params"] = base_query
            cases.append(
                FuzzCase(
                    case_id=f"{endpoint.method}_{endpoint.path}#semantic-{idx:03d}",
                    method=endpoint.method,
                    path=base_path,
                    mutator_name=self.name,
                    category="semantic_conflict",
                    description=item.description,
                    request_kwargs=request_kwargs,
                )
            )
        return cases
