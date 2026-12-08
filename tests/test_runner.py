"""Unit & integration tests for async FuzzRunner (Semaphore, Bearer auth, Stage 2 milestone)."""

from __future__ import annotations

import asyncio
import io

import httpx
import pytest
import respx
from rich.console import Console

from demo_target import buggy_travel_app
from demo_target.buggy_travel_app import app
from specfuzz.models import EndpointSpec, FuzzCase
from specfuzz.mutators.boundary import BoundaryMutator
from specfuzz.parser import parse_openapi
from specfuzz.runner import FuzzRunner, print_results_summary


@respx.mock
async def test_runner_forwards_bearer_token_and_merges_headers() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(200, json={"ok": True})

    respx.get("http://test.local/api/ping").mock(side_effect=handler)

    ep = EndpointSpec(
        path="/api/ping",
        method="GET",
        response_schemas={"200": {"type": "object", "required": ["ok"]}},
    )
    case = FuzzCase(
        case_id="c1",
        method="GET",
        path="/api/ping",
        mutator_name="BoundaryMutator",
        category="baseline",
        description="auth test",
        request_kwargs={"headers": {"X-Trace-Id": "trace-123"}},
    )

    runner = FuzzRunner(
        base_url="http://test.local",
        bearer_token="secret-jwt-token",
        default_headers={"X-Client": "SpecFuzz"},
    )
    results = await runner.run([(ep, case)])

    assert len(results) == 1
    assert results[0].passed is True
    assert seen_headers[0]["authorization"] == "Bearer secret-jwt-token"
    assert seen_headers[0]["x-client"] == "SpecFuzz"
    assert seen_headers[0]["x-trace-id"] == "trace-123"


async def test_runner_enforces_semaphore_concurrency_limit() -> None:
    active = 0
    max_active = 0

    class DelayedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.03)
            active -= 1
            return httpx.Response(200, json={"ok": True})

    ep = EndpointSpec(path="/api/items", method="GET")
    work = [
        (
            ep,
            FuzzCase(
                case_id=f"c-{i}",
                method="GET",
                path="/api/items",
                mutator_name="BoundaryMutator",
                category="boundary",
                description=f"case {i}",
            ),
        )
        for i in range(9)
    ]

    runner = FuzzRunner(base_url="http://test.local", concurrency=3, transport=DelayedTransport())
    results = await runner.run(work)

    assert len(results) == 9
    assert all(r.passed for r in results)
    assert max_active <= 3
    assert max_active >= 2


@respx.mock
async def test_runner_captures_transport_timeout_gracefully() -> None:
    respx.get("http://test.local/api/slow").mock(side_effect=httpx.ReadTimeout("timed out"))
    ep = EndpointSpec(path="/api/slow", method="GET")
    case = FuzzCase(
        case_id="timeout-1",
        method="GET",
        path="/api/slow",
        mutator_name="BoundaryMutator",
        category="baseline",
        description="timeout check",
    )

    runner = FuzzRunner(base_url="http://test.local", timeout=0.5)
    results = await runner.run([(ep, case)])

    assert results[0].passed is False
    assert results[0].status_code is None
    assert any("[Transport]" in v and "ReadTimeout" in v for v in results[0].violations)


async def test_stage2_milestone_catches_zero_division_and_schema_violation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage 2 milestone: BoundaryMutator + FuzzRunner automatically catches Bug #2 & Bug #3."""

    async def fast_sleep(_seconds: float) -> None:
        return None

    # 单测里跳过 4 秒真实睡眠，加速验证（慢查询检测另有专门断言）
    monkeypatch.setattr(buggy_travel_app.asyncio, "sleep", fast_sleep)

    endpoints = parse_openapi(app.openapi())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    runner = FuzzRunner(base_url="http://testserver", concurrency=10, transport=transport)

    results = await runner.run_endpoints(endpoints, [BoundaryMutator()])
    failed = [r for r in results if not r.passed]

    # 里程碑 1：自动抓出 POST /api/trips/plan budget=0 触发的除零 500 崩溃
    assert any(
        r.case.path == "/api/trips/plan"
        and r.status_code == 500
        and r.case.request_kwargs.get("json", {}).get("budget") == 0
        and any("[5xx]" in v for v in r.violations)
        for r in failed
    )

    # 里程碑 2：自动抓出 GET /api/attractions/{id} 返回 rating="4.8" 的 Schema 违约
    assert any(
        r.case.path.startswith("/api/attractions/")
        and r.status_code == 200
        and any("[Schema]" in v and "'rating'" in v for v in r.violations)
        for r in failed
    )

    # 验证终端汇总打印正常工作
    buf = io.StringIO()
    print_results_summary(results, console=Console(file=buf, width=120))
    rendered = buf.getvalue()
    assert "SpecFuzz Run Complete" in rendered
    assert "/api/trips/plan" in rendered
    assert "/api/attractions/" in rendered


def test_runner_rejects_non_positive_concurrency() -> None:
    with pytest.raises(ValueError, match="concurrency"):
        FuzzRunner(base_url="http://test.local", concurrency=0)
    with pytest.raises(ValueError, match="delay_seconds"):
        FuzzRunner(base_url="http://test.local", delay_seconds=-0.1)


@respx.mock
async def test_runner_delay_and_rate_limit_429_warning() -> None:
    respx.get("http://test.local/api/limited").mock(
        return_value=httpx.Response(429, json={"message": "too many requests"})
    )
    ep = EndpointSpec(path="/api/limited", method="GET")
    work = [
        (
            ep,
            FuzzCase(
                case_id=f"rl-{i}",
                method="GET",
                path="/api/limited",
                mutator_name="BoundaryMutator",
                category="baseline",
                description="rate limit test",
            ),
        )
        for i in range(2)
    ]

    runner = FuzzRunner(base_url="http://test.local", delay_seconds=0.01)
    results = await runner.run(work)
    assert all(r.status_code == 429 for r in results)

    buf = io.StringIO()
    print_results_summary(results, console=Console(file=buf, width=120))
    rendered = buf.getvalue()
    assert "HTTP 429" in rendered
    assert "--delay" in rendered
