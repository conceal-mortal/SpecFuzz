"""Export failed SpecFuzz CaseResults into a standalone pytest regression script."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from specfuzz.checkers import DEFAULT_MAX_LATENCY_MS
from specfuzz.models import CaseResult, EndpointSpec

TEMPLATES_DIR = Path(__file__).parent / "templates"


def save_results_json(
    results: list[CaseResult],
    output_path: str | Path,
    *,
    base_url: str = "",
) -> Path:
    """Persist CaseResult list to JSON so `specfuzz export-pytest` can run offline."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "base_url": base_url,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "results": [item.model_dump(mode="json") for item in results],
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_results_json(input_path: str | Path) -> tuple[str, list[CaseResult]]:
    """Load previously saved `(base_url, list[CaseResult])` from JSON."""
    raw = json.loads(Path(input_path).read_text(encoding="utf-8"))
    base_url = str(raw.get("base_url", "http://127.0.0.1:8000"))
    results = [CaseResult.model_validate(item) for item in raw.get("results", [])]
    return base_url, results


def _compact_request_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Keep generated pytest files readable while preserving faithful payloads."""
    return kwargs


def _find_endpoint_meta(
    case_result: CaseResult,
    endpoints_by_key: dict[tuple[str, str], EndpointSpec],
) -> tuple[bool, dict[str, Any] | None]:
    exact = endpoints_by_key.get((case_result.case.method, case_result.case.path))
    if exact is not None:
        return exact.is_streaming, exact.response_schemas.get("200")
    # 兼容带路径参数的端点（如 /api/attractions/1 匹配 /api/attractions/{attraction_id}）
    for (method, template), ep in endpoints_by_key.items():
        if method == case_result.case.method and "{" in template:
            prefix = template.split("{", 1)[0]
            if case_result.case.path.startswith(prefix):
                return ep.is_streaming, ep.response_schemas.get("200")
    return False, None


def generate_pytest_file(
    results: list[CaseResult],
    output_path: str | Path,
    *,
    base_url: str = "http://127.0.0.1:8000",
    endpoints: list[EndpointSpec] | None = None,
    max_latency_ms: float = DEFAULT_MAX_LATENCY_MS,
) -> Path:
    """Render all failed CaseResults into a standalone parametrized pytest file."""
    failed = [item for item in results if not item.passed]
    endpoints_by_key = {(ep.method, ep.path): ep for ep in (endpoints or [])}

    rendered_cases: list[dict[str, Any]] = []
    for item in failed:
        is_streaming, resp_schema = _find_endpoint_meta(item, endpoints_by_key)
        rendered_cases.append(
            {
                "case_id": item.case.case_id,
                "method": item.case.method,
                "path": item.case.path,
                "description": item.case.description,
                "request_kwargs": _compact_request_kwargs(item.case.request_kwargs),
                "is_streaming": is_streaming,
                "status_code": item.status_code,
                "violations": item.violations,
                "response_schema": resp_schema,
            }
        )

    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=False)
    env.filters["to_py"] = repr
    template = env.get_template("regression.py.j2")

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = template.render(
        base_url=base_url,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        output_filename=target.name,
        max_latency_ms=max_latency_ms,
        cases=rendered_cases,
    )
    target.write_text(rendered, encoding="utf-8")
    return target
