"""Render a self-contained interactive HTML report from SpecFuzz CaseResults."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from specfuzz.models import CaseResult

TEMPLATES_DIR = Path(__file__).parent / "templates"
TAG_PATTERN = re.compile(r"^\[([^\]]+)\]")


def _summarize_violations(results: list[CaseResult]) -> dict[str, int]:
    """Count failures grouped by checker tag such as [5xx], [Schema], [Latency], [Leak]."""
    counter: Counter[str] = Counter()
    for item in results:
        for violation in item.violations:
            match = TAG_PATTERN.match(violation)
            tag = f"[{match.group(1)}]" if match else "[Other]"
            counter[tag] += 1
    return dict(counter.most_common())


def generate_html_report(
    results: list[CaseResult],
    output_path: str | Path,
    *,
    base_url: str = "http://127.0.0.1:8000",
) -> Path:
    """Render a standalone HTML report with summary cards, filters, and request/response diffs."""
    total = len(results)
    failed = sum(1 for r in results if not r.passed)
    passed = total - failed
    rate_limited = sum(1 for r in results if r.status_code == 429)
    pass_rate = round((passed / total) * 100, 1) if total else 100.0

    # 失败用例置顶展示，便于第一时间定位问题
    ordered = sorted(results, key=lambda r: (r.passed, r.case.path, r.case.case_id))
    rows: list[dict[str, Any]] = []
    for item in ordered:
        rows.append(
            {
                "passed": item.passed,
                "method": item.case.method,
                "path": item.case.path,
                "mutator_name": item.case.mutator_name,
                "category": item.case.category,
                "description": item.case.description,
                "status_code": item.status_code,
                "elapsed_ms": f"{item.elapsed_ms:.1f}",
                "ttft_ms": f"{item.ttft_ms:.1f}" if item.ttft_ms is not None else None,
                "stream_chunks": item.stream_chunks,
                "violations": item.violations,
                "request_json": json.dumps(item.case.request_kwargs, ensure_ascii=False, indent=2),
                "response_excerpt": item.response_excerpt,
            }
        )

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    template = env.get_template("report.html.j2")
    html = template.render(
        base_url=base_url,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        stats={
            "total": total,
            "passed": passed,
            "failed": failed,
            "pass_rate": pass_rate,
            "rate_limited": rate_limited,
        },
        violation_counts=_summarize_violations(results),
        rows=rows,
    )

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html, encoding="utf-8")
    return target
