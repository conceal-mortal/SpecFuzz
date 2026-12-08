"""Unit tests for HTML report exporter and standalone pytest regression generator."""

from __future__ import annotations

import ast
from pathlib import Path

from demo_target.buggy_travel_app import app
from specfuzz.exporters.html_report import generate_html_report
from specfuzz.exporters.pytest_gen import (
    generate_pytest_file,
    load_results_json,
    save_results_json,
)
from specfuzz.models import CaseResult, FuzzCase
from specfuzz.parser import parse_openapi


def _sample_results() -> list[CaseResult]:
    pass_case = FuzzCase(
        case_id="POST_/api/chat#ai-001",
        method="POST",
        path="/api/chat",
        mutator_name="BoundaryMutator",
        category="baseline",
        description="正常聊天请求",
        request_kwargs={"json": {"message": "成都三天攻略"}},
    )
    fail_500 = FuzzCase(
        case_id="POST_/api/trips/plan#semantic-001",
        method="POST",
        path="/api/trips/plan",
        mutator_name="SemanticLLMMutator",
        category="semantic_conflict",
        description="返程日期早于出发日期",
        request_kwargs={
            "json": {
                "destination": "成都",
                "start_date": "2026-06-10",
                "end_date": "2026-06-01",
                "budget": 3000,
            }
        },
    )
    fail_schema = FuzzCase(
        case_id="GET_/api/attractions/{attraction_id}#boundary-001",
        method="GET",
        path="/api/attractions/1",
        mutator_name="BoundaryMutator",
        category="baseline",
        description="正常基准请求",
        request_kwargs={"params": {"city": "成都"}},
    )
    return [
        CaseResult(
            case=pass_case,
            status_code=200,
            elapsed_ms=15.2,
            response_excerpt='{"reply":"ok"}',
            passed=True,
        ),
        CaseResult(
            case=fail_500,
            status_code=500,
            elapsed_ms=22.4,
            response_excerpt="Internal Server Error",
            passed=False,
            violations=["[5xx] 服务端崩溃异常：HTTP 500"],
        ),
        CaseResult(
            case=fail_schema,
            status_code=200,
            elapsed_ms=18.0,
            response_excerpt='{"rating":"4.8"}',
            passed=False,
            violations=["[Schema] HTTP 200 字段 'rating' 违反契约：'4.8' is not of type 'integer'"],
            ttft_ms=12.5,
            stream_chunks=3,
        ),
    ]


def test_generate_html_report_renders_stats_filters_and_escapes_html(tmp_path: Path) -> None:
    results = _sample_results()
    results[1].response_excerpt = "<script>alert('xss')</script>"
    results.append(
        CaseResult(
            case=results[0].case,
            status_code=429,
            elapsed_ms=5.0,
            response_excerpt='{"code":"rate_limited"}',
            passed=True,
        )
    )
    report_path = generate_html_report(
        results,
        tmp_path / "report.html",
        base_url="http://127.0.0.1:8000",
    )

    html = report_path.read_text(encoding="utf-8")
    assert "SpecFuzz Contract &amp; Semantic Fuzzing Report" in html
    assert "POST /api/trips/plan" in html
    assert "[5xx]: 1" in html
    assert "[Schema]: 1" in html
    assert "Rate Limited (HTTP 429): 1" in html
    assert "TTFT 12.5 ms / 3 chunks" in html
    # Jinja2 autoescape must neutralize raw script tags in target responses
    assert "<script>alert('xss')</script>" not in html
    assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in html


def test_generate_pytest_file_is_valid_python_and_roundtrips_json(tmp_path: Path) -> None:
    results = _sample_results()
    endpoints = parse_openapi(app.openapi())

    json_path = save_results_json(
        results, tmp_path / "results.json", base_url="http://127.0.0.1:8000"
    )
    loaded_url, loaded_results = load_results_json(json_path)
    assert loaded_url == "http://127.0.0.1:8000"
    assert len(loaded_results) == 3

    py_path = generate_pytest_file(
        loaded_results,
        tmp_path / "test_specfuzz_regression.py",
        base_url=loaded_url,
        endpoints=endpoints,
    )
    source = py_path.read_text(encoding="utf-8")
    # 必须是语法完全合法的独立 Python 文件
    ast.parse(source)
    assert "@pytest.mark.parametrize" in source
    assert "POST_/api/trips/plan#semantic-001" in source
    assert "GET_/api/attractions/{attraction_id}#boundary-001" in source
    # 通过的用例不应该被写进失败回归脚本
    assert "POST_/api/chat#ai-001" not in source
