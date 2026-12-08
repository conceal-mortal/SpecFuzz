"""Asynchronous HTTP fuzzing runner with concurrency control and Bearer auth.

Uses `httpx.AsyncClient` together with `asyncio.Semaphore` (default concurrency=10)
to send generated FuzzCases in parallel, then evaluates each response via `checkers.py`.
"""

from __future__ import annotations

import asyncio
import sys
import time
from typing import Any

import httpx
from rich.console import Console
from rich.table import Table

from specfuzz.checkers import DEFAULT_MAX_LATENCY_MS, evaluate_response
from specfuzz.models import CaseResult, EndpointSpec, FuzzCase
from specfuzz.mutators.base import BaseMutator


class FuzzRunner:
    """Async concurrent executor for SpecFuzz test cases."""

    def __init__(
        self,
        base_url: str,
        *,
        concurrency: int = 10,
        timeout: float = 10.0,
        max_latency_ms: float = DEFAULT_MAX_LATENCY_MS,
        delay_seconds: float = 0.0,
        bearer_token: str | None = None,
        default_headers: dict[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if delay_seconds < 0:
            raise ValueError("delay_seconds must be >= 0")
        self.base_url = base_url.rstrip("/")
        self.concurrency = concurrency
        self.timeout = timeout
        self.max_latency_ms = max_latency_ms
        self.delay_seconds = delay_seconds
        self.bearer_token = bearer_token
        self.default_headers = dict(default_headers or {})
        self.transport = transport

    def _build_headers(self, case_headers: dict[str, str] | None = None) -> dict[str, str]:
        """Merge default headers, optional Bearer token, and per-case headers."""
        headers = dict(self.default_headers)
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        if case_headers:
            headers.update(case_headers)
        return headers

    async def _execute_streaming(
        self,
        client: httpx.AsyncClient,
        endpoint: EndpointSpec,
        case: FuzzCase,
        request_kwargs: dict[str, Any],
    ) -> CaseResult:
        """Execute an SSE streaming request, tracking TTFT, chunk count, and full text."""
        start = time.perf_counter()
        ttft_ms: float | None = None
        chunks: list[str] = []
        raw_fallback_lines: list[str] = []

        async with client.stream(case.method, case.path, **request_kwargs) as response:
            status_code = response.status_code
            async for line in response.aiter_lines():
                if not line:
                    continue
                if line.startswith("data:"):
                    payload = line.removeprefix("data:").strip()
                    if payload == "[DONE]":
                        break
                    if ttft_ms is None:
                        ttft_ms = (time.perf_counter() - start) * 1000.0
                    chunks.append(payload)
                else:
                    raw_fallback_lines.append(line)

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        assembled_text = "".join(chunks) if chunks else "\n".join(raw_fallback_lines)
        return evaluate_response(
            case=case,
            endpoint=endpoint,
            status_code=status_code,
            elapsed_ms=elapsed_ms,
            response_text=assembled_text,
            response_json=None,
            max_latency_ms=self.max_latency_ms,
            ttft_ms=ttft_ms,
            stream_chunks=len(chunks),
        )

    async def _execute_one(
        self,
        client: httpx.AsyncClient,
        semaphore: asyncio.Semaphore,
        pacing_lock: asyncio.Lock | None,
        endpoint: EndpointSpec,
        case: FuzzCase,
    ) -> CaseResult:
        """Execute a single FuzzCase under semaphore concurrency limit."""
        async with semaphore:
            if pacing_lock is not None and self.delay_seconds > 0:
                async with pacing_lock:
                    await asyncio.sleep(self.delay_seconds)

            request_kwargs = dict(case.request_kwargs)
            case_headers = request_kwargs.pop("headers", None)
            merged_headers = self._build_headers(
                case_headers if isinstance(case_headers, dict) else None
            )
            if merged_headers:
                request_kwargs["headers"] = merged_headers

            start = time.perf_counter()
            try:
                if endpoint.is_streaming:
                    return await self._execute_streaming(client, endpoint, case, request_kwargs)
                response = await client.request(case.method, case.path, **request_kwargs)
            except httpx.HTTPError as exc:
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                return evaluate_response(
                    case=case,
                    endpoint=endpoint,
                    status_code=None,
                    elapsed_ms=elapsed_ms,
                    max_latency_ms=self.max_latency_ms,
                    transport_error=f"[Transport] {type(exc).__name__}: {exc}",
                )

            elapsed_ms = (time.perf_counter() - start) * 1000.0
            response_text = response.text

            response_json: Any = None
            try:
                response_json = response.json()
            except ValueError:
                response_json = None

            return evaluate_response(
                case=case,
                endpoint=endpoint,
                status_code=response.status_code,
                elapsed_ms=elapsed_ms,
                response_text=response_text,
                response_json=response_json,
                max_latency_ms=self.max_latency_ms,
            )

    async def run(self, work_items: list[tuple[EndpointSpec, FuzzCase]]) -> list[CaseResult]:
        """Execute all (EndpointSpec, FuzzCase) pairs concurrently with bounded semaphore."""
        if not work_items:
            return []

        # 在事件循环内创建信号量，避免跨事件循环复用报错
        semaphore = asyncio.Semaphore(self.concurrency)
        pacing_lock = asyncio.Lock() if self.delay_seconds > 0 else None
        client_kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": self.timeout,
        }
        if self.transport is not None:
            client_kwargs["transport"] = self.transport
        else:
            # 模糊测试会触发被测服务 500 并断开长连接，禁用 keep-alive 复用可防误报 ReadError
            client_kwargs["limits"] = httpx.Limits(
                max_connections=max(self.concurrency * 2, 20),
                max_keepalive_connections=0,
            )

        async with httpx.AsyncClient(**client_kwargs) as client:
            tasks = [
                self._execute_one(client, semaphore, pacing_lock, endpoint, case)
                for endpoint, case in work_items
            ]
            return list(await asyncio.gather(*tasks))

    async def run_endpoints(
        self,
        endpoints: list[EndpointSpec],
        mutators: list[BaseMutator],
    ) -> list[CaseResult]:
        """Generate cases across all endpoints/mutators and execute them."""
        work_items: list[tuple[EndpointSpec, FuzzCase]] = [
            (endpoint, case)
            for endpoint in endpoints
            for mutator in mutators
            for case in mutator.generate(endpoint)
        ]
        return await self.run(work_items)


def print_results_summary(
    results: list[CaseResult],
    console: Console | None = None,
) -> None:
    """Render a terminal summary table highlighting failed fuzz cases."""
    target_console = console or Console()
    failed = [item for item in results if not item.passed]
    passed_count = len(results) - len(failed)
    rate_limited = sum(1 for item in results if item.status_code == 429)

    target_console.print(
        f"\n[bold]SpecFuzz Run Complete[/bold]: "
        f"total={len(results)}, [green]passed={passed_count}[/green], "
        f"[red]failed={len(failed)}[/red]"
    )
    if rate_limited:
        target_console.print(
            f"[yellow]Warning: {rate_limited} requests hit HTTP 429 (rate limited) and may not "
            f"have reached business logic. Consider lowering --concurrency, adding --delay, "
            f"or filtering endpoints with --include.[/yellow]"
        )

    if not failed:
        return

    table = Table(title=f"Detected Failures ({len(failed)} cases)")
    table.add_column("Endpoint", style="bold cyan", overflow="fold")
    table.add_column("Intent", overflow="fold")
    table.add_column("Status", justify="center", no_wrap=True)
    table.add_column("Elapsed", justify="right", no_wrap=True)
    table.add_column("Violations", style="red", overflow="fold")

    for item in failed:
        status_str = str(item.status_code) if item.status_code is not None else "ERR"
        timing = f"{item.elapsed_ms:.0f}ms"
        if item.ttft_ms is not None and item.stream_chunks is not None:
            timing += f"\n(TTFT {item.ttft_ms:.0f}ms / {item.stream_chunks} chunks)"
        table.add_row(
            f"{item.case.method} {item.case.path}",
            item.case.description,
            status_str,
            timing,
            "\n".join(item.violations),
        )

    target_console.print(table)


if __name__ == "__main__":
    from specfuzz.mutators.boundary import BoundaryMutator
    from specfuzz.parser import parse_openapi

    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    spec_url = f"{base_url.rstrip('/')}/openapi.json"
    parsed = parse_openapi(spec_url)
    runner = FuzzRunner(base_url=base_url)
    run_results = asyncio.run(runner.run_endpoints(parsed, [BoundaryMutator()]))
    print_results_summary(run_results)
