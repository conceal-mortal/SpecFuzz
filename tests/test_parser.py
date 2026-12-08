"""Unit tests for OpenAPI loading, $ref dereferencing, and EndpointSpec parsing."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import yaml
from rich.console import Console

from demo_target.buggy_travel_app import app
from specfuzz.parser import (
    load_openapi_spec,
    parse_openapi,
    parse_spec_dict,
    print_endpoints_summary,
    resolve_refs,
)


def _contains_ref_key(obj: Any) -> bool:
    """Return True if any nested dict still contains an unresolved '$ref' key."""
    if isinstance(obj, dict):
        if "$ref" in obj:
            return True
        return any(_contains_ref_key(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_ref_key(item) for item in obj)
    return False


def test_parse_buggy_travel_app_openapi_spec() -> None:
    endpoints = parse_openapi(app.openapi())
    by_key = {ep.endpoint_key: ep for ep in endpoints}

    assert set(by_key.keys()) == {
        "POST /api/trips/plan",
        "GET /api/attractions/{attraction_id}",
        "GET /api/hotels/search",
        "POST /api/chat",
        "POST /api/chat/stream",
    }

    # 1. Nested $ref expansion on POST /api/trips/plan
    plan_ep = by_key["POST /api/trips/plan"]
    assert plan_ep.body_schema is not None
    assert not _contains_ref_key(plan_ep.body_schema)
    assert "destination" in plan_ep.body_schema["properties"]
    pref_any_of = plan_ep.body_schema["properties"]["preferences"]["anyOf"]
    pref_object = next(item for item in pref_any_of if item.get("type") == "object")
    assert set(pref_object["properties"]["pace"]["enum"]) == {
        "relaxed",
        "balanced",
        "intensive",
    }
    assert "200" in plan_ep.response_schemas
    assert not _contains_ref_key(plan_ep.response_schemas["200"])

    # 2. Path params + query params + response contract on GET /api/attractions/{attraction_id}
    attr_ep = by_key["GET /api/attractions/{attraction_id}"]
    assert "attraction_id" in attr_ep.path_params
    assert attr_ep.path_params["attraction_id"]["type"] == "integer"
    assert attr_ep.query_schema is not None
    assert set(attr_ep.query_schema["properties"].keys()) == {"city", "min_rating"}
    assert attr_ep.response_schemas["200"]["properties"]["rating"]["type"] == "integer"

    # 3. Required query param + nested array item $ref on GET /api/hotels/search
    hotel_ep = by_key["GET /api/hotels/search"]
    assert hotel_ep.query_schema is not None
    assert hotel_ep.query_schema["required"] == ["city"]
    hotel_item_schema = hotel_ep.response_schemas["200"]["properties"]["items"]["items"]
    assert not _contains_ref_key(hotel_item_schema)
    assert {"name", "city", "price_per_night"} <= set(hotel_item_schema["properties"].keys())

    # 4. SSE detection on /api/chat vs /api/chat/stream
    assert by_key["POST /api/chat"].is_streaming is False
    assert by_key["POST /api/chat/stream"].is_streaming is True


def test_load_openapi_from_json_and_yaml_files(tmp_path: Path) -> None:
    raw_spec = app.openapi()

    json_file = tmp_path / "openapi.json"
    json_file.write_text(json.dumps(raw_spec, ensure_ascii=False), encoding="utf-8")

    yaml_file = tmp_path / "openapi.yaml"
    yaml_file.write_text(yaml.safe_dump(raw_spec, allow_unicode=True), encoding="utf-8")

    from_json = parse_openapi(json_file)
    from_yaml = parse_openapi(yaml_file)
    assert len(from_json) == 5
    assert {ep.endpoint_key for ep in from_json} == {ep.endpoint_key for ep in from_yaml}


def test_print_endpoints_summary_renders_table() -> None:
    endpoints = parse_openapi(app.openapi())
    buf = io.StringIO()
    print_endpoints_summary(endpoints, console=Console(file=buf, width=120))
    rendered = buf.getvalue()
    assert "/api/trips/plan" in rendered
    assert "/api/chat/stream" in rendered
    assert "YES" in rendered


@respx.mock
def test_load_openapi_from_http_url() -> None:
    url = "http://127.0.0.1:8000/openapi.json"
    respx.get(url).mock(return_value=httpx.Response(200, json=app.openapi()))

    endpoints = parse_openapi(url)
    assert len(endpoints) == 5
    assert any(ep.is_streaming for ep in endpoints)


def test_shared_sibling_refs_expand_and_circular_refs_truncate() -> None:
    spec_with_refs = {
        "openapi": "3.0.3",
        "info": {"title": "Ref Edge Cases", "version": "1.0.0"},
        "paths": {
            "/nodes": {
                "post": {
                    "summary": "Create node tree",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/TreePayload"}
                            }
                        }
                    },
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
        "components": {
            "schemas": {
                "Tag": {"type": "object", "properties": {"label": {"type": "string"}}},
                "TreeNode": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/TreeNode"},
                    },
                },
                "TreePayload": {
                    "type": "object",
                    "properties": {
                        "primary_tag": {"$ref": "#/components/schemas/Tag"},
                        "secondary_tag": {"$ref": "#/components/schemas/Tag"},
                        "root": {"$ref": "#/components/schemas/TreeNode"},
                    },
                },
            }
        },
    }

    resolved = resolve_refs(spec_with_refs)
    endpoints = parse_spec_dict(resolved)
    body = endpoints[0].body_schema
    assert body is not None

    # Both sibling refs to Tag must expand completely (not treated as circular)
    assert body["properties"]["primary_tag"]["properties"]["label"]["type"] == "string"
    assert body["properties"]["secondary_tag"]["properties"]["label"]["type"] == "string"

    # Self-referencing TreeNode.child must safely truncate instead of infinite recursion
    child_schema = body["properties"]["root"]["properties"]["child"]
    assert child_schema["description"] == "[circular $ref truncated]"
    # Result must remain cleanly JSON-serializable
    assert json.dumps(endpoints[0].model_dump())


def test_path_level_parameters_merged_and_overridden_by_operation() -> None:
    raw_spec = {
        "openapi": "3.0.3",
        "info": {"title": "Param Merge", "version": "1.0.0"},
        "paths": {
            "/items/{item_id}": {
                "parameters": [
                    {
                        "name": "item_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                    },
                    {
                        "name": "lang",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "default": "zh"},
                    },
                ],
                "get": {
                    "summary": "Get item",
                    "parameters": [
                        {
                            "name": "lang",
                            "in": "query",
                            "required": True,
                            "schema": {"type": "string", "enum": ["zh", "en"]},
                        }
                    ],
                    "responses": {"200": {"description": "ok"}},
                },
            }
        },
    }

    endpoints = parse_spec_dict(raw_spec)
    ep = endpoints[0]
    assert ep.path_params["item_id"]["type"] == "integer"
    assert ep.query_schema is not None
    assert ep.query_schema["required"] == ["lang"]
    assert ep.query_schema["properties"]["lang"]["enum"] == ["zh", "en"]


def test_invalid_spec_and_missing_file_raise_clear_errors(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_openapi_spec(tmp_path / "does_not_exist.json")

    bad_file = tmp_path / "bad.json"
    bad_file.write_text('{"info": {"title": "No paths"}}', encoding="utf-8")
    with pytest.raises(ValueError, match="paths"):
        load_openapi_spec(bad_file)
