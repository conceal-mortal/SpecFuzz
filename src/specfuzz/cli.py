"""Typer + Rich command-line interface for SpecFuzz (`run` and `export-pytest`)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

import typer
from rich.console import Console

from specfuzz.checkers import DEFAULT_MAX_LATENCY_MS
from specfuzz.exporters.html_report import generate_html_report
from specfuzz.exporters.pytest_gen import (
    generate_pytest_file,
    load_results_json,
    save_results_json,
)
from specfuzz.mutators.ai_injection import AIInjectionMutator
from specfuzz.mutators.base import BaseMutator
from specfuzz.mutators.boundary import BoundaryMutator
from specfuzz.mutators.semantic_llm import SemanticLLMMutator
from specfuzz.parser import parse_openapi, print_endpoints_summary
from specfuzz.runner import FuzzRunner, print_results_summary

app = typer.Typer(
    name="specfuzz",
    help="AI-driven OpenAPI contract and semantic fuzzing tool.",
    no_args_is_help=True,
)
console = Console()


def _infer_base_url(spec_source: str, explicit_base_url: str | None) -> str:
    """Derive target base URL from explicit option or OpenAPI HTTP URL origin."""
    if explicit_base_url:
        return explicit_base_url.rstrip("/")
    parsed = urlparse(spec_source)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    raise typer.BadParameter(
        "When parsing a local OpenAPI file, please provide --base-url (e.g. http://127.0.0.1:8000)."
    )


@app.command()
def run(
    spec_source: Annotated[str, typer.Argument(help="OpenAPI URL or local JSON/YAML file path.")],
    base_url: Annotated[
        str | None,
        typer.Option(
            "--base-url",
            "-u",
            help="Target service base URL (auto-inferred from HTTP spec URL).",
        ),
    ] = None,
    concurrency: Annotated[
        int, typer.Option("--concurrency", "-c", min=1, help="Max concurrent requests.")
    ] = 10,
    delay: Annotated[
        float,
        typer.Option(
            "--delay", "-d", min=0.0, help="Delay (seconds) between requests for RPM APIs."
        ),
    ] = 0.0,
    include: Annotated[
        list[str] | None,
        typer.Option(
            "--include",
            "-i",
            help="Only fuzz endpoints whose path contains this substring (repeatable).",
        ),
    ] = None,
    timeout: Annotated[
        float, typer.Option("--timeout", help="Per-request HTTP timeout in seconds.")
    ] = 10.0,
    max_latency: Annotated[
        float, typer.Option("--max-latency", help="Latency violation threshold in ms.")
    ] = DEFAULT_MAX_LATENCY_MS,
    bearer_token: Annotated[
        str | None,
        typer.Option("--bearer-token", "-t", help="Optional Bearer token for authenticated APIs."),
    ] = None,
    enable_llm: Annotated[
        bool,
        typer.Option(
            "--llm/--no-llm",
            help="Enable SemanticLLMMutator (falls back offline if no API key).",
        ),
    ] = True,
    enable_ai: Annotated[
        bool,
        typer.Option("--ai/--no-ai", help="Enable AIInjectionMutator for NLP & SSE endpoints."),
    ] = True,
    llm_model: Annotated[
        str | None, typer.Option("--llm-model", help="Override LLM model name.")
    ] = None,
    llm_base_url: Annotated[
        str | None,
        typer.Option("--llm-base-url", help="Override OpenAI-compatible API base URL."),
    ] = None,
    report: Annotated[Path, typer.Option("--report", "-r", help="Output HTML report path.")] = Path(
        "reports/specfuzz_report.html"
    ),
    export_pytest: Annotated[
        bool,
        typer.Option("--export-pytest", help="Export failed cases to a standalone pytest file."),
    ] = False,
    pytest_out: Annotated[
        Path,
        typer.Option("--pytest-out", help="Output path when --export-pytest is set."),
    ] = Path("test_specfuzz_regression.py"),
    save_results: Annotated[
        Path,
        typer.Option("--save-results", help="Path to save raw CaseResult JSON for later export."),
    ] = Path("reports/specfuzz_results.json"),
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Exit with code 1 if any fuzz case fails (CI gate mode)."),
    ] = False,
) -> None:
    """Parse an OpenAPI spec, execute fuzz mutators, and emit HTML / pytest assets."""
    target_base_url = _infer_base_url(spec_source, base_url)
    token = bearer_token or os.getenv("SPECFUZZ_BEARER_TOKEN")

    endpoints = parse_openapi(spec_source)
    if include:
        endpoints = [ep for ep in endpoints if any(pattern in ep.path for pattern in include)]
        if not endpoints:
            console.print(f"[red]No endpoints matched --include={include}[/red]")
            raise typer.Exit(code=1)
    print_endpoints_summary(endpoints, console=console)

    mutators: list[BaseMutator] = [BoundaryMutator()]
    if enable_llm:
        mutators.append(SemanticLLMMutator(base_url=llm_base_url, model=llm_model))
    if enable_ai:
        mutators.append(AIInjectionMutator())

    runner = FuzzRunner(
        base_url=target_base_url,
        concurrency=concurrency,
        timeout=timeout,
        max_latency_ms=max_latency,
        delay_seconds=delay,
        bearer_token=token,
    )
    results = asyncio.run(runner.run_endpoints(endpoints, mutators))
    print_results_summary(results, console=console)

    html_path = generate_html_report(results, report, base_url=target_base_url)
    json_path = save_results_json(results, save_results, base_url=target_base_url)
    console.print(f"[green]HTML report saved:[/green] {html_path}")
    console.print(f"[green]Raw results saved:[/green] {json_path}")

    if export_pytest:
        py_path = generate_pytest_file(
            results,
            pytest_out,
            base_url=target_base_url,
            endpoints=endpoints,
            max_latency_ms=max_latency,
        )
        console.print(f"[green]Pytest regression file saved:[/green] {py_path}")

    if strict and any(not item.passed for item in results):
        raise typer.Exit(code=1)


@app.command("export-pytest")
def export_pytest_cmd(
    results_file: Annotated[
        Path, typer.Argument(exists=True, help="Saved SpecFuzz JSON results file.")
    ],
    output: Annotated[Path, typer.Option("--output", "-o", help="Output pytest file path.")] = Path(
        "test_specfuzz_regression.py"
    ),
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", "-u", help="Override target base URL in generated tests."),
    ] = None,
) -> None:
    """Generate a standalone pytest regression script from a saved results JSON file."""
    saved_url, results = load_results_json(results_file)
    target_url = (base_url or saved_url).rstrip("/")
    py_path = generate_pytest_file(results, output, base_url=target_url)
    failed_count = sum(1 for r in results if not r.passed)
    console.print(f"[green]Exported {failed_count} failed cases to:[/green] {py_path}")


if __name__ == "__main__":
    app()
