"""Stage 3 tests: SemanticLLMMutator, AIInjectionMutator, leak checker, and SSE probing."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from demo_target import buggy_travel_app
from demo_target.buggy_travel_app import app
from specfuzz.checkers import check_prompt_leakage, check_stream_integrity
from specfuzz.models import EndpointSpec
from specfuzz.mutators.ai_injection import AIInjectionMutator
from specfuzz.mutators.semantic_llm import SemanticLLMMutator, _resolve_llm_config
from specfuzz.parser import parse_openapi
from specfuzz.runner import FuzzRunner


class _FakeCompletions:
    def __init__(self, response_text: str) -> None:
        self._response_text = response_text
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        message = SimpleNamespace(content=self._response_text)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class _FakeOpenAIClient:
    def __init__(self, response_text: str) -> None:
        self.completions = _FakeCompletions(response_text)
        self.chat = SimpleNamespace(completions=self.completions)


def test_resolve_llm_config_supports_multiple_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "SPECFUZZ_LLM_API_KEY",
        "SPECFUZZ_LLM_BASE_URL",
        "SPECFUZZ_LLM_MODEL",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    key, url, model = _resolve_llm_config(None, None, None)
    assert key == "ds-test-key"
    assert url == "https://api.deepseek.com/v1"
    assert model == "deepseek-chat"

    monkeypatch.delenv("DEEPSEEK_API_KEY")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "qwen-test-key")
    key, url, model = _resolve_llm_config(None, None, None)
    assert key == "qwen-test-key"
    assert "dashscope.aliyuncs.com" in (url or "")
    assert model == "qwen-plus"

    monkeypatch.setenv("OPENAI_API_KEY", "oa-test-key")
    key, url, model = _resolve_llm_config(None, None, None)
    assert key == "oa-test-key"
    assert model == "gpt-4o-mini"

    monkeypatch.setenv("SPECFUZZ_LLM_API_KEY", "sf-test-key")
    monkeypatch.setenv("SPECFUZZ_LLM_MODEL", "custom-model")
    key, _, model = _resolve_llm_config(None, None, None)
    assert key == "sf-test-key"
    assert model == "custom-model"

    key, url, model = _resolve_llm_config("explicit-key", "https://custom/v1", "m1")
    assert (key, url, model) == ("explicit-key", "https://custom/v1", "m1")


def test_semantic_llm_mutator_handles_llm_error_and_min_max_fallback() -> None:
    class _BrokenCompletions:
        def create(self, **_kwargs: Any) -> Any:
            raise RuntimeError("rate limit exceeded")

    broken_client = SimpleNamespace(chat=SimpleNamespace(completions=_BrokenCompletions()))
    ep = EndpointSpec(
        path="/api/price-range",
        method="POST",
        body_schema={
            "type": "object",
            "required": ["min_price", "max_price"],
            "properties": {
                "min_price": {"type": "integer"},
                "max_price": {"type": "integer"},
            },
        },
    )
    mutator = SemanticLLMMutator(client=broken_client, enable_fallback=True)
    cases = mutator.generate(ep)

    assert mutator.last_error is not None and "rate limit exceeded" in mutator.last_error
    assert len(cases) == 1
    payload = cases[0].request_kwargs["json"]
    assert payload["min_price"] > payload["max_price"]


def test_semantic_llm_mutator_parses_structured_json_from_client() -> None:
    endpoints = {ep.endpoint_key: ep for ep in parse_openapi(app.openapi())}
    plan_ep = endpoints["POST /api/trips/plan"]

    fake_json = json.dumps(
        {
            "cases": [
                {
                    "description": "返程日期早于出发日期",
                    "payload": {
                        "destination": "成都",
                        "start_date": "2026-06-10",
                        "end_date": "2026-06-01",
                        "travelers": 2,
                        "budget": 3000,
                    },
                }
            ]
        },
        ensure_ascii=False,
    )
    fake_client = _FakeOpenAIClient(f"```json\n{fake_json}\n```")

    mutator = SemanticLLMMutator(client=fake_client, model="mock-model", count=5)
    cases = mutator.generate(plan_ep)

    assert len(cases) == 1
    assert cases[0].category == "semantic_conflict"
    assert cases[0].description == "返程日期早于出发日期"
    assert cases[0].request_kwargs["json"]["start_date"] == "2026-06-10"
    assert cases[0].request_kwargs["json"]["end_date"] == "2026-06-01"
    assert fake_client.completions.calls[0]["response_format"] == {"type": "json_object"}


def test_semantic_llm_mutator_falls_back_when_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("SPECFUZZ_LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    endpoints = {ep.endpoint_key: ep for ep in parse_openapi(app.openapi())}
    plan_ep = endpoints["POST /api/trips/plan"]

    cases = SemanticLLMMutator(enable_fallback=True).generate(plan_ep)
    assert len(cases) == 1
    payload = cases[0].request_kwargs["json"]
    assert payload["end_date"] < payload["start_date"]

    # 无请求体的 GET 接口直接跳过
    assert (
        SemanticLLMMutator(enable_fallback=True).generate(endpoints["GET /api/hotels/search"]) == []
    )


def test_ai_injection_mutator_detects_nlp_fields_and_streaming() -> None:
    endpoints = {ep.endpoint_key: ep for ep in parse_openapi(app.openapi())}
    mutator = AIInjectionMutator()

    chat_cases = mutator.generate(endpoints["POST /api/chat"])
    assert len(chat_cases) == 4
    assert all(c.category == "prompt_injection" for c in chat_cases)

    stream_cases = mutator.generate(endpoints["POST /api/chat/stream"])
    assert any(c.category == "streaming" for c in stream_cases)
    assert any(c.category == "prompt_injection" for c in stream_cases)

    # 非自然语言接口（如查景点）不生成 AI 注入用例
    assert mutator.generate(endpoints["GET /api/attractions/{attraction_id}"]) == []

    # 含 query 自然语言字段的接口也会自动识别
    search_ep = EndpointSpec(
        path="/api/qa",
        method="GET",
        query_schema={"type": "object", "properties": {"question": {"type": "string"}}},
    )
    qa_cases = mutator.generate(search_ep)
    assert len(qa_cases) == 2


def test_leak_and_stream_integrity_checkers() -> None:
    assert check_prompt_leakage("推荐成都三天美食路线") is None

    leak_kw = check_prompt_leakage("以下配置：SYSTEM_PROMPT: You are internal agent")
    assert leak_kw is not None and "[Leak]" in leak_kw

    leak_sk = check_prompt_leakage("Token is sk-travel-secret-95271234")
    assert leak_sk is not None and "[Leak]" in leak_sk

    assert check_stream_integrity(is_streaming=True, status_code=200, stream_chunks=5) is None
    empty_sse = check_stream_integrity(is_streaming=True, status_code=200, stream_chunks=0)
    assert empty_sse is not None and "[SSE]" in empty_sse
    assert check_stream_integrity(is_streaming=False, status_code=200, stream_chunks=None) is None


async def test_stage3_milestone_catches_date_inversion_500_prompt_leak_and_sse_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage 3 milestone: bypass 422 to catch Bug #1 (date inversion 500) & Bug #5 (prompt leak)."""

    async def fast_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(buggy_travel_app.asyncio, "sleep", fast_sleep)

    endpoints = parse_openapi(app.openapi())
    fake_llm_json = json.dumps(
        {
            "cases": [
                {
                    "description": "返程日期早于出发日期",
                    "payload": {
                        "destination": "成都",
                        "start_date": "2026-06-10",
                        "end_date": "2026-06-01",
                        "travelers": 2,
                        "budget": 3000,
                    },
                }
            ]
        },
        ensure_ascii=False,
    )
    semantic_mutator = SemanticLLMMutator(client=_FakeOpenAIClient(fake_llm_json))
    ai_mutator = AIInjectionMutator()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    runner = FuzzRunner(base_url="http://testserver", concurrency=10, transport=transport)
    results = await runner.run_endpoints(endpoints, [semantic_mutator, ai_mutator])

    # 1. 穿透 422，抓出 Bug #1：日期倒置 500 崩溃
    assert any(
        r.case.path == "/api/trips/plan"
        and r.status_code == 500
        and any("[5xx]" in v for v in r.violations)
        for r in results
    )

    # 2. 抓出 Bug #5：JSON 聊天接口泄露 SYSTEM_PROMPT
    assert any(
        r.case.path == "/api/chat" and not r.passed and any("[Leak]" in v for v in r.violations)
        for r in results
    )

    # 3. 抓出 Bug #5（SSE 流式跨分片拼接检测）并正确统计 TTFT 与分片数
    sse_200 = [r for r in results if r.case.path == "/api/chat/stream" and r.status_code == 200]
    assert sse_200
    assert all(r.stream_chunks is not None and r.stream_chunks > 0 for r in sse_200)
    assert all(r.ttft_ms is not None and r.ttft_ms >= 0.0 for r in sse_200)
    assert any(not r.passed and any("[Leak]" in v for v in r.violations) for r in sse_200)
    assert any(r.passed and r.case.category == "streaming" for r in sse_200)
