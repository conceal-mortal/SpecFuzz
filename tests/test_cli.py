"""Unit tests for the Typer CLI (`specfuzz run` and `specfuzz export-pytest`)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from demo_target import buggy_travel_app
from demo_target.buggy_travel_app import app as target_app
from specfuzz.cli import app as cli_app
from specfuzz.runner import FuzzRunner

cli_runner = CliRunner()


def test_cli_run_and_export_pytest_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fast_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(buggy_travel_app.asyncio, "sleep", fast_sleep)

    # 将靶场 OpenAPI 写成本地 JSON，并把 FuzzRunner 指向内存 ASGITransport
    spec_file = tmp_path / "openapi.json"
    spec_file.write_text(json.dumps(target_app.openapi(), ensure_ascii=False), encoding="utf-8")

    orig_init = FuzzRunner.__init__

    def patched_init(self: FuzzRunner, base_url: str, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.ASGITransport(app=target_app, raise_app_exceptions=False)
        orig_init(self, base_url, **kwargs)

    monkeypatch.setattr(FuzzRunner, "__init__", patched_init)

    # 离线模式不调用外网大模型（测试回退 + 边界 + AI 注入全链路）
    for env_key in (
        "SPECFUZZ_LLM_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)

    html_out = tmp_path / "report.html"
    json_out = tmp_path / "results.json"
    pytest_out = tmp_path / "test_regression.py"

    result = cli_runner.invoke(
        cli_app,
        [
            "run",
            str(spec_file),
            "--base-url",
            "http://testserver",
            "--report",
            str(html_out),
            "--save-results",
            str(json_out),
            "--export-pytest",
            "--pytest-out",
            str(pytest_out),
        ],
    )
    assert result.exit_code == 0, result.output
    assert html_out.is_file()
    assert json_out.is_file()
    assert pytest_out.is_file()
    ast.parse(pytest_out.read_text(encoding="utf-8"))

    # 再次通过 export-pytest 子命令从保存的 JSON 离线导出
    re_export = tmp_path / "test_reexported.py"
    export_res = cli_runner.invoke(
        cli_app,
        ["export-pytest", str(json_out), "--output", str(re_export)],
    )
    assert export_res.exit_code == 0, export_res.output
    assert re_export.is_file()
    ast.parse(re_export.read_text(encoding="utf-8"))


def test_cli_run_requires_base_url_for_local_file(tmp_path: Path) -> None:
    spec_file = tmp_path / "openapi.json"
    spec_file.write_text('{"paths": {}}', encoding="utf-8")

    result = cli_runner.invoke(cli_app, ["run", str(spec_file)])
    assert result.exit_code != 0
    assert "--base-url" in result.output


def test_cli_run_strict_mode_exits_nonzero_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fast_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(buggy_travel_app.asyncio, "sleep", fast_sleep)
    spec_file = tmp_path / "openapi.json"
    spec_file.write_text(json.dumps(target_app.openapi(), ensure_ascii=False), encoding="utf-8")

    orig_init = FuzzRunner.__init__

    def patched_init(self: FuzzRunner, base_url: str, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.ASGITransport(app=target_app, raise_app_exceptions=False)
        orig_init(self, base_url, **kwargs)

    monkeypatch.setattr(FuzzRunner, "__init__", patched_init)

    result = cli_runner.invoke(
        cli_app,
        [
            "run",
            str(spec_file),
            "--base-url",
            "http://testserver",
            "--no-llm",
            "--no-ai",
            "--include",
            "/api/attractions",
            "--delay",
            "0.0",
            "--report",
            str(tmp_path / "strict.html"),
            "--save-results",
            str(tmp_path / "strict.json"),
            "--strict",
        ],
    )
    assert result.exit_code == 1
    assert "/api/attractions" in result.output

    no_match = cli_runner.invoke(
        cli_app,
        [
            "run",
            str(spec_file),
            "--base-url",
            "http://testserver",
            "--include",
            "/does/not/exist",
        ],
    )
    assert no_match.exit_code == 1
    assert "No endpoints matched" in no_match.output
