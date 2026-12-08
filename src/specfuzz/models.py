"""Core Pydantic data models for SpecFuzz.

Three models define the contract across the entire pipeline:
- EndpointSpec: Normalized OpenAPI endpoint specification (Parser -> Mutators / Checkers)
- FuzzCase: Single executable fuzz test case (Mutators -> Runner)
- CaseResult: Execution outcome and oracle violations (Runner / Checkers -> Exporters)
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
FuzzCategory = Literal[
    "baseline",
    "boundary",
    "semantic_conflict",
    "prompt_injection",
    "streaming",
]


def _normalize_http_method(value: Any) -> Any:
    """Normalize HTTP method strings (e.g. 'post' -> 'POST') before Literal validation."""
    if isinstance(value, str):
        return value.strip().upper()
    return value


class EndpointSpec(BaseModel):
    """Parsed and $ref-resolved definition of a single OpenAPI operation."""

    path: str = Field(..., description="URL path template, e.g. '/api/trips/{trip_id}'")
    method: HttpMethod = Field(..., description="HTTP method in uppercase")
    summary: str = Field(default="", description="Human-readable endpoint summary or description")
    path_params: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Mapping of path parameter name -> resolved JSON Schema",
    )
    query_schema: dict[str, Any] | None = Field(
        default=None,
        description="Resolved JSON Schema object representing query parameters",
    )
    body_schema: dict[str, Any] | None = Field(
        default=None,
        description="Resolved JSON Schema for application/json request body",
    )
    response_schemas: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Mapping of HTTP status code (e.g. '200') -> resolved response JSON Schema",
    )
    is_streaming: bool = Field(
        default=False,
        description="True when the endpoint declares a text/event-stream (SSE) response",
    )

    @field_validator("method", mode="before")
    @classmethod
    def _upper_method(cls, value: Any) -> Any:
        return _normalize_http_method(value)

    @property
    def endpoint_key(self) -> str:
        """Stable display key such as 'POST /api/trips/plan'."""
        return f"{self.method} {self.path}"


class FuzzCase(BaseModel):
    """Single generated fuzz test case ready for HTTP execution."""

    case_id: str = Field(..., description="Unique case identifier")
    method: HttpMethod = Field(..., description="Target HTTP method")
    path: str = Field(..., description="Concrete request path (path params filled)")
    mutator_name: str = Field(..., description="Name of the mutator that produced this case")
    category: FuzzCategory = Field(..., description="Mutation strategy category")
    description: str = Field(
        ...,
        description="Human-readable intent, e.g. '返程日期早于出发日期'",
    )
    request_kwargs: dict[str, Any] = Field(
        default_factory=dict,
        description="Keyword arguments for httpx request (headers / params / json)",
    )
    expected_behavior: str = Field(
        default="Should not return 5xx and must satisfy the response schema contract",
        description="Expected oracle behavior for reporting and regression generation",
    )

    @field_validator("method", mode="before")
    @classmethod
    def _upper_method(cls, value: Any) -> Any:
        return _normalize_http_method(value)


class CaseResult(BaseModel):
    """Observed HTTP execution result and contract oracle evaluation."""

    case: FuzzCase = Field(..., description="The executed FuzzCase")
    status_code: int | None = Field(
        default=None,
        description="HTTP response status code, or None on transport/timeout error",
    )
    elapsed_ms: float = Field(default=0.0, ge=0.0, description="Total request latency in ms")
    response_excerpt: str = Field(
        default="",
        description="Truncated response body excerpt for reports and debugging",
    )
    passed: bool = Field(default=True, description="True if all checkers passed")
    violations: list[str] = Field(
        default_factory=list,
        description="List of checker violation descriptions when passed is False",
    )
    ttft_ms: float | None = Field(
        default=None,
        ge=0.0,
        description="Time To First Token in ms for SSE streaming endpoints",
    )
    stream_chunks: int | None = Field(
        default=None,
        ge=0,
        description="Number of received SSE data chunks for streaming endpoints",
    )
