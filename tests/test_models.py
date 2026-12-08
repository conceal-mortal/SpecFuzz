"""Unit tests for core SpecFuzz Pydantic models."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from specfuzz.models import CaseResult, EndpointSpec, FuzzCase


def test_endpoint_spec_normalizes_method_and_key() -> None:
    spec = EndpointSpec(
        path="/api/trips/plan",
        method="post",  # type: ignore[arg-type]
        summary="Plan a trip",
        body_schema={"type": "object", "properties": {"destination": {"type": "string"}}},
        response_schemas={"200": {"type": "object"}},
    )
    assert spec.method == "POST"
    assert spec.endpoint_key == "POST /api/trips/plan"
    assert spec.path_params == {}
    assert spec.query_schema is None
    assert spec.is_streaming is False


def test_endpoint_spec_rejects_invalid_http_method() -> None:
    with pytest.raises(ValidationError):
        EndpointSpec(path="/api/test", method="INVALID")  # type: ignore[arg-type]


def test_fuzz_case_and_case_result_roundtrip() -> None:
    case = FuzzCase(
        case_id="POST_/api/trips/plan#semantic-001",
        method="post",  # type: ignore[arg-type]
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
    assert case.method == "POST"

    result = CaseResult(
        case=case,
        status_code=500,
        elapsed_ms=18.4,
        response_excerpt="Internal Server Error",
        passed=False,
        violations=["[5xx] Unexpected server error: 500"],
    )
    restored = CaseResult.model_validate_json(result.model_dump_json())
    assert restored == result
    assert restored.passed is False
    assert len(restored.violations) == 1


def test_case_result_rejects_negative_elapsed_ms() -> None:
    case = FuzzCase(
        case_id="c1",
        method="GET",
        path="/api/hotels/search",
        mutator_name="BoundaryMutator",
        category="boundary",
        description="baseline",
    )
    with pytest.raises(ValidationError):
        CaseResult(case=case, status_code=200, elapsed_ms=-1.0)
