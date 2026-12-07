"""OpenAPI 3.x document loader, $ref resolver, and EndpointSpec extractor.

Workflow:
1. Load raw OpenAPI spec from HTTP(S) URL, local JSON/YAML file, or in-memory dict.
2. Expand all `$ref` pointers via `jsonref` and materialize into plain dicts (guarding cycles).
3. Normalize each (path, method) operation into a typed `EndpointSpec` model.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import jsonref
import yaml
from rich.console import Console
from rich.table import Table

from specfuzz.models import EndpointSpec

SUPPORTED_HTTP_METHODS: frozenset[str] = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options"}
)


def _decode_spec_text(raw_text: str) -> dict[str, Any]:
    """Parse raw OpenAPI text as JSON first, falling back to YAML."""
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed = yaml.safe_load(raw_text)

    if not isinstance(parsed, dict) or "paths" not in parsed:
        raise ValueError("Invalid OpenAPI specification: top-level mapping with 'paths' required.")
    return parsed


def load_openapi_spec(source: str | Path, timeout: float = 15.0) -> dict[str, Any]:
    """Load an OpenAPI JSON/YAML document from an HTTP(S) URL or local file path."""
    source_str = str(source)
    if source_str.startswith(("http://", "https://")):
        response = httpx.get(source_str, timeout=timeout, follow_redirects=True)
        response.raise_for_status()
        return _decode_spec_text(response.text)

    file_path = Path(source)
    if not file_path.is_file():
        raise FileNotFoundError(f"OpenAPI spec file not found: {file_path}")
    return _decode_spec_text(file_path.read_text(encoding="utf-8"))


def _materialize(node: Any, active_ids: frozenset[int] = frozenset()) -> Any:
    """Recursively convert JsonRef proxies into plain JSON-serializable structures.

    Tracks object identities along the *current ancestor chain* (not globally),
    so shared sibling `$ref` targets expand fully while circular `$ref` loops
    are safely truncated instead of raising RecursionError.
    """
    target = node.__subject__ if isinstance(node, jsonref.JsonRef) else node

    if isinstance(target, dict):
        obj_id = id(target)
        if obj_id in active_ids:
            return {"type": "object", "description": "[circular $ref truncated]"}
        next_active = active_ids | {obj_id}
        return {key: _materialize(val, next_active) for key, val in target.items()}

    if isinstance(target, list):
        obj_id = id(target)
        if obj_id in active_ids:
            return []
        next_active = active_ids | {obj_id}
        return [_materialize(item, next_active) for item in target]

    return target


def resolve_refs(raw_spec: dict[str, Any]) -> dict[str, Any]:
    """Expand `$ref` pointers across an OpenAPI document using jsonref."""
    resolved = jsonref.replace_refs(
        raw_spec,
        proxies=True,
        lazy_load=False,
        merge_props=True,
    )
    materialized = _materialize(resolved)
    if not isinstance(materialized, dict):
        raise ValueError("Resolved OpenAPI document must be a JSON object.")
    return materialized


def _merge_parameters(
    path_level: list[dict[str, Any]],
    operation_level: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge path-level and operation-level parameters (operation wins on same name + in)."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for param in (*path_level, *operation_level):
        if isinstance(param, dict) and "name" in param and "in" in param:
            merged[(str(param["name"]), str(param["in"]))] = param
    return list(merged.values())


def _extract_parameters(
    parameters: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Split OpenAPI parameters into path_params mapping and a unified query JSON Schema."""
    path_params: dict[str, dict[str, Any]] = {}
    query_properties: dict[str, dict[str, Any]] = {}
    query_required: list[str] = []

    for param in parameters:
        location = param.get("in")
        name = param.get("name")
        if not name:
            continue

        raw_schema = param.get("schema")
        schema = dict(raw_schema) if isinstance(raw_schema, dict) else {"type": "string"}
        if param.get("description") and "description" not in schema:
            schema["description"] = param["description"]

        if location == "path":
            path_params[name] = schema
        elif location == "query":
            query_properties[name] = schema
            if param.get("required"):
                query_required.append(name)

    query_schema: dict[str, Any] | None = None
    if query_properties:
        query_schema = {"type": "object", "properties": query_properties}
        if query_required:
            query_schema["required"] = query_required

    return path_params, query_schema


def _pick_json_schema(content: dict[str, Any]) -> dict[str, Any] | None:
    """Select the JSON Schema from an OpenAPI content mapping (preferring application/json)."""
    if not isinstance(content, dict):
        return None

    for media_type in ("application/json",):
        media_obj = content.get(media_type)
        if isinstance(media_obj, dict) and isinstance(media_obj.get("schema"), dict):
            return media_obj["schema"]

    for media_type, media_obj in content.items():
        if "json" in media_type.lower() and isinstance(media_obj, dict):
            schema = media_obj.get("schema")
            if isinstance(schema, dict):
                return schema

    return None


def _extract_responses(responses: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], bool]:
    """Extract per-status-code JSON Schemas and detect SSE (text/event-stream) responses."""
    response_schemas: dict[str, dict[str, Any]] = {}
    is_streaming = False

    for status_code, resp_obj in responses.items():
        if not isinstance(resp_obj, dict):
            continue
        content = resp_obj.get("content")
        if not isinstance(content, dict):
            continue

        for media_type in content:
            if media_type.lower().startswith("text/event-stream"):
                is_streaming = True

        schema = _pick_json_schema(content)
        if schema is not None:
            response_schemas[str(status_code)] = schema

    return response_schemas, is_streaming


def parse_spec_dict(raw_spec: dict[str, Any]) -> list[EndpointSpec]:
    """Resolve `$ref`s and extract all `EndpointSpec` entries from an OpenAPI dict."""
    if not isinstance(raw_spec, dict) or "paths" not in raw_spec:
        raise ValueError("Invalid OpenAPI specification: missing 'paths' section.")

    spec = resolve_refs(raw_spec)
    endpoints: list[EndpointSpec] = []

    for path, path_item in spec.get("paths", {}).items():
        if not isinstance(path_item, dict):
            continue

        path_level_params = path_item.get("parameters", [])
        if not isinstance(path_level_params, list):
            path_level_params = []

        for method, operation in path_item.items():
            if method.lower() not in SUPPORTED_HTTP_METHODS or not isinstance(operation, dict):
                continue

            op_params = operation.get("parameters", [])
            if not isinstance(op_params, list):
                op_params = []

            merged_params = _merge_parameters(path_level_params, op_params)
            path_params, query_schema = _extract_parameters(merged_params)

            request_body = operation.get("requestBody")
            body_schema = (
                _pick_json_schema(request_body.get("content", {}))
                if isinstance(request_body, dict)
                else None
            )

            responses = operation.get("responses", {})
            response_schemas, is_streaming = (
                _extract_responses(responses) if isinstance(responses, dict) else ({}, False)
            )

            summary = str(operation.get("summary") or operation.get("description") or "").strip()

            endpoints.append(
                EndpointSpec(
                    path=path,
                    method=method.upper(),  # type: ignore[arg-type]
                    summary=summary,
                    path_params=path_params,
                    query_schema=query_schema,
                    body_schema=body_schema,
                    response_schemas=response_schemas,
                    is_streaming=is_streaming,
                )
            )

    return endpoints


def parse_openapi(source: str | Path | dict[str, Any], timeout: float = 15.0) -> list[EndpointSpec]:
    """Parse an OpenAPI spec from a URL, local file path, or raw dict into EndpointSpecs."""
    raw_spec = source if isinstance(source, dict) else load_openapi_spec(source, timeout=timeout)
    return parse_spec_dict(raw_spec)


def print_endpoints_summary(
    endpoints: list[EndpointSpec],
    console: Console | None = None,
) -> None:
    """Render parsed EndpointSpecs as a readable Rich table in the terminal."""
    target_console = console or Console()
    table = Table(title=f"SpecFuzz Parsed OpenAPI Endpoints ({len(endpoints)} found)")
    table.add_column("Method", style="bold cyan", no_wrap=True)
    table.add_column("Path", style="bold white", overflow="fold")
    table.add_column("Summary", overflow="fold")
    table.add_column("Path Params", overflow="fold")
    table.add_column("Query Props", overflow="fold")
    table.add_column("Body Props", overflow="fold")
    table.add_column("Responses", no_wrap=True)
    table.add_column("SSE", justify="center", no_wrap=True)

    for ep in endpoints:
        path_keys = ", ".join(ep.path_params.keys()) or "-"
        query_keys = (
            ", ".join(ep.query_schema.get("properties", {}).keys()) if ep.query_schema else "-"
        )
        body_keys = (
            ", ".join(ep.body_schema.get("properties", {}).keys()) if ep.body_schema else "-"
        )
        resp_codes = ", ".join(ep.response_schemas.keys()) or "-"
        sse_flag = "YES" if ep.is_streaming else "-"
        table.add_row(
            ep.method,
            ep.path,
            ep.summary or "-",
            path_keys,
            query_keys,
            body_keys,
            resp_codes,
            sse_flag,
        )

    target_console.print(table)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/openapi.json"
    parsed_endpoints = parse_openapi(target)
    print_endpoints_summary(parsed_endpoints)
