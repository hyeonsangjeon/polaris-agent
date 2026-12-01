#!/usr/bin/env python3
"""Honest loopback benchmark harness for local Ollama and Apple Silicon MLX servers."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import platform
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

try:
    from polaris.providers.mlx import is_loopback_url
    from polaris.providers.presets import get_preset, list_presets
except ImportError:  # pragma: no cover - fallback when executed without editable install
    _SRC_DIR = Path(__file__).resolve().parents[2] / "src"
    if str(_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(_SRC_DIR))
    from polaris.providers.mlx import is_loopback_url
    from polaris.providers.presets import get_preset, list_presets

SCHEMA_VERSION = "polaris.benchmark.local_llm.v1"
SYNTHETIC_BANNER = "SYNTHETIC HARNESS TEST — NOT REAL MODEL PERFORMANCE"
DEFAULT_PROMPT = (
    "Explain in three short sentences why durable execution matters for local AI agents."
)

BackendKind = Literal["ollama", "mlx_local"]


@dataclass(frozen=True, slots=True)
class RunSample:
    """Measured latency, token throughput, and optional server RSS for one run."""

    run_index: int
    ttft_ms: float
    latency_ms: float
    prompt_tokens: int | None
    completion_tokens: int | None
    prompt_tok_per_s: float | None
    generation_tok_per_s: float | None
    server_rss_mib: float | None
    timing_source: str


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _positive_float(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def _run_command(args: Sequence[str]) -> str | None:
    try:
        completed = subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    output = completed.stdout.strip()
    return output or None


def collect_host_fingerprint() -> dict[str, Any]:
    """Collect real host hardware and runtime metadata without estimation."""
    system = platform.system()
    cpu_brand: str | None = None
    memory_bytes: int | None = None
    if system == "Darwin":
        cpu_brand = _run_command(["sysctl", "-n", "machdep.cpu.brand_string"])
        raw_mem = _run_command(["sysctl", "-n", "hw.memsize"])
        if raw_mem is not None:
            with contextlib.suppress(ValueError):
                parsed = int(raw_mem)
                if parsed > 0:
                    memory_bytes = parsed
    else:
        cpu_brand = platform.processor() or None
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            with contextlib.suppress(OSError, ValueError):
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            memory_bytes = int(parts[1]) * 1024
                        break
    memory_gib = round(memory_bytes / (1024**3), 2) if memory_bytes is not None else None
    return {
        "system": system,
        "machine": platform.machine(),
        "platform": platform.platform(),
        "cpu_brand": cpu_brand,
        "memory_bytes": memory_bytes,
        "memory_gib": memory_gib,
        "python_version": platform.python_version(),
    }


def sample_process_rss_mib(pid: int | None) -> float | None:
    """Sample resident set size in MiB for *pid* using ``ps -o rss= -p PID``."""
    if pid is None or pid <= 0:
        return None
    raw = _run_command(["ps", "-o", "rss=", "-p", str(pid)])
    if raw is None:
        return None
    try:
        kib = int(raw.splitlines()[0].strip())
    except (IndexError, ValueError):
        return None
    if kib < 0:
        return None
    return round(kib / 1024.0, 2)


def _percentile(values: Sequence[float], pct: float) -> float:
    ordered = sorted(values)
    count = len(ordered)
    if count == 1:
        return ordered[0]
    rank = (pct / 100.0) * (count - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def summarize_series(values: Sequence[float | None]) -> dict[str, float] | None:
    """Return mean, median, and p95 for non-null numeric samples."""
    valid = [value for value in values if value is not None]
    if not valid:
        return None
    return {
        "mean": round(statistics.fmean(valid), 3),
        "median": round(statistics.median(valid), 3),
        "p95": round(_percentile(valid, 95.0), 3),
    }


def _mlx_chat_url(base_url: str) -> str:
    trimmed = base_url.rstrip("/")
    parsed = urlsplit(trimmed)
    if not parsed.path:
        return f"{trimmed}/v1/chat/completions"
    return f"{trimmed}/chat/completions"


def _ollama_chat_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/api/chat"


def _measure_ollama_run(
    client: httpx.Client,
    *,
    base_url: str,
    model: str,
    prompt: str,
    max_tokens: int,
    run_index: int,
    server_pid: int | None,
) -> RunSample:
    url = _ollama_chat_url(base_url)
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "options": {"num_predict": max_tokens, "temperature": 0.0},
    }
    t_start = time.perf_counter()
    t_first: float | None = None
    final_payload: Mapping[str, Any] = {}

    with client.stream("POST", url, json=body) as response:
        response.raise_for_status()
        for raw_line in response.iter_lines():
            line = raw_line.strip()
            if not line:
                continue
            chunk = json.loads(line)
            if not isinstance(chunk, Mapping):
                continue
            message = chunk.get("message")
            if t_first is None and isinstance(message, Mapping):
                content = message.get("content")
                if isinstance(content, str) and content:
                    t_first = time.perf_counter()
            if chunk.get("done") is True:
                final_payload = chunk

    t_end = time.perf_counter()
    rss_mib = sample_process_rss_mib(server_pid)
    latency_ms = (t_end - t_start) * 1000.0
    ttft_ms = ((t_first - t_start) * 1000.0) if t_first is not None else latency_ms

    prompt_tokens = _positive_int(final_payload.get("prompt_eval_count"))
    completion_tokens = _positive_int(final_payload.get("eval_count"))
    prompt_eval_ns = _positive_int(final_payload.get("prompt_eval_duration"))
    eval_ns = _positive_int(final_payload.get("eval_duration"))

    timing_source = "usage+monotonic"
    prompt_tps: float | None = None
    if prompt_tokens is not None and prompt_eval_ns is not None:
        prompt_tps = prompt_tokens / (prompt_eval_ns / 1e9)
        timing_source = "ollama_server_timing+monotonic"
    elif prompt_tokens is not None and ttft_ms > 0:
        prompt_tps = prompt_tokens / (ttft_ms / 1000.0)

    generation_tps: float | None = None
    if completion_tokens is not None and eval_ns is not None:
        generation_tps = completion_tokens / (eval_ns / 1e9)
        timing_source = "ollama_server_timing+monotonic"
    elif completion_tokens is not None:
        decode_s = (
            (t_end - t_first)
            if (t_first is not None and t_end > t_first)
            else (t_end - t_start)
        )
        if decode_s > 0:
            generation_tps = completion_tokens / decode_s

    return RunSample(
        run_index=run_index,
        ttft_ms=round(ttft_ms, 3),
        latency_ms=round(latency_ms, 3),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        prompt_tok_per_s=round(prompt_tps, 3) if prompt_tps is not None else None,
        generation_tok_per_s=round(generation_tps, 3) if generation_tps is not None else None,
        server_rss_mib=rss_mib,
        timing_source=timing_source,
    )


def _measure_mlx_run(
    client: httpx.Client,
    *,
    base_url: str,
    model: str,
    prompt: str,
    max_tokens: int,
    run_index: int,
    server_pid: int | None,
) -> RunSample:
    url = _mlx_chat_url(base_url)
    base_body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
    }
    bodies = [
        {**base_body, "stream_options": {"include_usage": True}},
        base_body,
    ]

    t_start = 0.0
    t_first: float | None = None
    t_end = 0.0
    usage: Mapping[str, Any] = {}
    server_prompt_tps: float | None = None
    server_generation_tps: float | None = None

    for attempt, payload in enumerate(bodies):
        t_start = time.perf_counter()
        t_first = None
        usage = {}
        server_prompt_tps = None
        server_generation_tps = None

        with client.stream("POST", url, json=payload) as response:
            if response.status_code in {400, 422} and attempt == 0:
                continue
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").lower()
            if "text/event-stream" in content_type:
                for raw_line in response.iter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    chunk = json.loads(data_str)
                    if not isinstance(chunk, Mapping):
                        continue
                    choices = chunk.get("choices")
                    if t_first is None and isinstance(choices, list) and choices:
                        first_choice = choices[0]
                        if isinstance(first_choice, Mapping):
                            delta = first_choice.get("delta")
                            if isinstance(delta, Mapping):
                                piece = delta.get("content") or delta.get("reasoning_content")
                                if isinstance(piece, str) and piece:
                                    t_first = time.perf_counter()
                    chunk_usage = chunk.get("usage")
                    if isinstance(chunk_usage, Mapping):
                        usage = chunk_usage
                    server_prompt_tps = (
                        _positive_float(chunk.get("prompt_tps")) or server_prompt_tps
                    )
                    server_generation_tps = (
                        _positive_float(chunk.get("generation_tps")) or server_generation_tps
                    )
            else:
                body_bytes = response.read()
                parsed = json.loads(body_bytes)
                if isinstance(parsed, Mapping):
                    parsed_usage = parsed.get("usage")
                    if isinstance(parsed_usage, Mapping):
                        usage = parsed_usage
                    server_prompt_tps = _positive_float(parsed.get("prompt_tps"))
                    server_generation_tps = _positive_float(parsed.get("generation_tps"))
        t_end = time.perf_counter()
        break

    rss_mib = sample_process_rss_mib(server_pid)
    latency_ms = (t_end - t_start) * 1000.0
    ttft_ms = ((t_first - t_start) * 1000.0) if t_first is not None else latency_ms

    prompt_tokens = _positive_int(usage.get("prompt_tokens"))
    completion_tokens = _positive_int(usage.get("completion_tokens"))

    timing_source = "usage+monotonic"
    prompt_tps = server_prompt_tps
    if prompt_tps is not None:
        timing_source = "server_tps+monotonic"
    elif prompt_tokens is not None and ttft_ms > 0:
        prompt_tps = prompt_tokens / (ttft_ms / 1000.0)

    generation_tps = server_generation_tps
    if generation_tps is not None:
        timing_source = "server_tps+monotonic"
    elif completion_tokens is not None:
        decode_s = (
            (t_end - t_first)
            if (t_first is not None and t_end > t_first)
            else (t_end - t_start)
        )
        if decode_s > 0:
            generation_tps = completion_tokens / decode_s

    return RunSample(
        run_index=run_index,
        ttft_ms=round(ttft_ms, 3),
        latency_ms=round(latency_ms, 3),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        prompt_tok_per_s=round(prompt_tps, 3) if prompt_tps is not None else None,
        generation_tok_per_s=round(generation_tps, 3) if generation_tps is not None else None,
        server_rss_mib=rss_mib,
        timing_source=timing_source,
    )


@contextlib.contextmanager
def _ephemeral_mock_server(kind: BackendKind, model: str) -> Iterator[str]:
    """Run a loopback-only synthetic stub HTTP server for deterministic harness self-tests."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path in {"/v1/models", "/models"}:
                payload = {"object": "list", "data": [{"id": model}]}
            elif self.path == "/api/tags":
                payload = {"models": [{"name": model}]}
            else:
                self.send_response(404)
                self.end_headers()
                return
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/v1/chat/completions":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    {
                        "id": "synthetic-1",
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": "Durable "}}],
                    },
                    {
                        "id": "synthetic-1",
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": "execution "}}],
                    },
                    {
                        "id": "synthetic-1",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "preserves state."},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 18,
                            "completion_tokens": 12,
                            "total_tokens": 30,
                        },
                    },
                ]
                for item in chunks:
                    time.sleep(0.002)
                    line = f"data: {json.dumps(item)}\n\n".encode()
                    self.wfile.write(line)
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return
            if self.path == "/api/chat":
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                chunks = [
                    {
                        "model": model,
                        "message": {"role": "assistant", "content": "Durable "},
                        "done": False,
                    },
                    {
                        "model": model,
                        "message": {"role": "assistant", "content": "execution "},
                        "done": False,
                    },
                    {
                        "model": model,
                        "message": {"role": "assistant", "content": "preserves state."},
                        "done": True,
                        "done_reason": "stop",
                        "prompt_eval_count": 18,
                        "eval_count": 12,
                        "prompt_eval_duration": 2_000_000,
                        "eval_duration": 6_000_000,
                        "total_duration": 8_000_000,
                    },
                ]
                for item in chunks:
                    time.sleep(0.002)
                    self.wfile.write((json.dumps(item) + "\n").encode("utf-8"))
                    self.wfile.flush()
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}/v1" if kind == "mlx_local" else f"http://127.0.0.1:{port}"
        yield base_url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _fmt_metric(stats: Mapping[str, float] | None, key: str) -> str:
    if stats is None or key not in stats:
        return "n/a"
    return f"{stats[key]:.2f}"


def render_markdown(report: Mapping[str, Any]) -> str:
    """Render a benchmark report as honest Markdown."""
    lines: list[str] = []
    if report.get("synthetic_harness_test"):
        lines.append(f"> **{SYNTHETIC_BANNER}**")
        lines.append("")
    target = report["target"]
    host = report["host"]
    summary = report["summary"]
    lines.extend(
        [
            "## Local LLM Benchmark Report",
            "",
            f"- **Target**: `{target['kind']}` / `{target['model']}` @ `{target['base_url']}`",
            f"- **Preset**: `{target['preset'] or 'custom'}` | "
            f"**Runs**: `{target['runs_requested']}` | **Max tokens**: `{target['max_tokens']}`",
            f"- **Host**: `{host['platform']}` (`{host['machine']}`) | "
            f"**CPU**: `{host['cpu_brand'] or 'unknown'}` | "
            f"**Memory**: `{host['memory_gib']} GiB` | "
            f"**Python**: `{host['python_version']}`",
            "",
            "| Metric | Mean | Median | P95 |",
            "| --- | ---: | ---: | ---: |",
            f"| TTFT (ms) | {_fmt_metric(summary['ttft_ms'], 'mean')} "
            f"| {_fmt_metric(summary['ttft_ms'], 'median')} "
            f"| {_fmt_metric(summary['ttft_ms'], 'p95')} |",
            f"| Latency (ms) | {_fmt_metric(summary['latency_ms'], 'mean')} "
            f"| {_fmt_metric(summary['latency_ms'], 'median')} "
            f"| {_fmt_metric(summary['latency_ms'], 'p95')} |",
            f"| Prompt tok/s | {_fmt_metric(summary['prompt_tok_per_s'], 'mean')} "
            f"| {_fmt_metric(summary['prompt_tok_per_s'], 'median')} "
            f"| {_fmt_metric(summary['prompt_tok_per_s'], 'p95')} |",
            f"| Generation tok/s | {_fmt_metric(summary['generation_tok_per_s'], 'mean')} "
            f"| {_fmt_metric(summary['generation_tok_per_s'], 'median')} "
            f"| {_fmt_metric(summary['generation_tok_per_s'], 'p95')} |",
            f"| Server RSS (MiB) | {_fmt_metric(summary['server_rss_mib'], 'mean')} "
            f"| {_fmt_metric(summary['server_rss_mib'], 'median')} "
            f"| {_fmt_metric(summary['server_rss_mib'], 'p95')} |",
        ]
    )
    return "\n".join(lines)


def render_plain(report: Mapping[str, Any]) -> str:
    """Render a compact plain-text summary."""
    lines: list[str] = []
    if report.get("synthetic_harness_test"):
        lines.append(f"=== {SYNTHETIC_BANNER} ===")
    target = report["target"]
    summary = report["summary"]
    lines.append(
        f"Target: kind={target['kind']} model={target['model']} "
        f"base_url={target['base_url']} runs={target['runs_requested']}"
    )
    lines.append(
        "TTFT (ms): "
        f"mean={_fmt_metric(summary['ttft_ms'], 'mean')} "
        f"median={_fmt_metric(summary['ttft_ms'], 'median')} "
        f"p95={_fmt_metric(summary['ttft_ms'], 'p95')}"
    )
    lines.append(
        "Latency (ms): "
        f"mean={_fmt_metric(summary['latency_ms'], 'mean')} "
        f"median={_fmt_metric(summary['latency_ms'], 'median')} "
        f"p95={_fmt_metric(summary['latency_ms'], 'p95')}"
    )
    lines.append(
        "Prompt tok/s: "
        f"mean={_fmt_metric(summary['prompt_tok_per_s'], 'mean')} "
        f"median={_fmt_metric(summary['prompt_tok_per_s'], 'median')} "
        f"p95={_fmt_metric(summary['prompt_tok_per_s'], 'p95')}"
    )
    lines.append(
        "Generation tok/s: "
        f"mean={_fmt_metric(summary['generation_tok_per_s'], 'mean')} "
        f"median={_fmt_metric(summary['generation_tok_per_s'], 'median')} "
        f"p95={_fmt_metric(summary['generation_tok_per_s'], 'p95')}"
    )
    if summary["server_rss_mib"] is not None:
        lines.append(
            "Server RSS (MiB): "
            f"mean={_fmt_metric(summary['server_rss_mib'], 'mean')} "
            f"median={_fmt_metric(summary['server_rss_mib'], 'median')} "
            f"p95={_fmt_metric(summary['server_rss_mib'], 'p95')}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Benchmark a local Ollama or Apple Silicon MLX server over loopback. "
            "Reports real measured timings only; never fabricates numbers."
        )
    )
    parser.add_argument("--preset", help="Built-in local preset name (e.g. mlx-qwen2.5-7b).")
    parser.add_argument(
        "--list-presets",
        action="store_true",
        help="List built-in loopback presets and exit.",
    )
    parser.add_argument(
        "--kind",
        choices=("ollama", "mlx_local"),
        help="Backend protocol kind when not using --preset.",
    )
    parser.add_argument("--base-url", help="Server base URL (loopback required by default).")
    parser.add_argument("--model", help="Model identifier to benchmark.")
    parser.add_argument("--runs", type=int, default=3, help="Number of measured runs (default: 3).")
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=128,
        help="Maximum generated tokens per run (default: 128).",
    )
    parser.add_argument("--prompt", default=DEFAULT_PROMPT, help="Prompt text for each run.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Per-request HTTP timeout in seconds (default: 120.0).",
    )
    parser.add_argument(
        "--server-pid",
        type=int,
        default=None,
        help="Optional local server PID to sample resident memory via ps -o rss= -p PID.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write the JSON benchmark report.",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Render summary output as Markdown.",
    )
    parser.add_argument(
        "--mock-server",
        action="store_true",
        help=(
            "Start a local loopback synthetic stub server for deterministic CI/harness "
            "self-tests only. Marks synthetic_harness_test=true."
        ),
    )
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Explicitly allow benchmarking a non-loopback endpoint.",
    )
    return parser


def run_benchmark(
    *,
    kind: BackendKind,
    base_url: str,
    model: str,
    preset_name: str | None,
    runs: int,
    max_tokens: int,
    prompt: str,
    timeout: float,
    server_pid: int | None,
    synthetic_harness_test: bool,
) -> dict[str, Any]:
    measure = _measure_ollama_run if kind == "ollama" else _measure_mlx_run
    samples: list[RunSample] = []
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        for index in range(1, runs + 1):
            samples.append(
                measure(
                    client,
                    base_url=base_url,
                    model=model,
                    prompt=prompt,
                    max_tokens=max_tokens,
                    run_index=index,
                    server_pid=server_pid,
                )
            )
    return {
        "schema": SCHEMA_VERSION,
        "synthetic_harness_test": synthetic_harness_test,
        "notice": SYNTHETIC_BANNER if synthetic_harness_test else None,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "host": collect_host_fingerprint(),
        "target": {
            "preset": preset_name,
            "kind": kind,
            "base_url": base_url,
            "model": model,
            "max_tokens": max_tokens,
            "runs_requested": runs,
            "server_pid": server_pid,
        },
        "runs": [asdict(sample) for sample in samples],
        "summary": {
            "ttft_ms": summarize_series([sample.ttft_ms for sample in samples]),
            "latency_ms": summarize_series([sample.latency_ms for sample in samples]),
            "prompt_tok_per_s": summarize_series([sample.prompt_tok_per_s for sample in samples]),
            "generation_tok_per_s": summarize_series(
                [sample.generation_tok_per_s for sample in samples]
            ),
            "server_rss_mib": summarize_series([sample.server_rss_mib for sample in samples]),
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_presets:
        for preset in list_presets():
            arch = " [Apple Silicon only]" if preset.apple_silicon_only else ""
            print(
                f"{preset.name}: kind={preset.kind} "
                f"model={preset.model} url={preset.base_url}{arch}"
            )
        return 0

    if args.runs < 1:
        parser.error("--runs must be >= 1")
    if args.max_tokens < 1:
        parser.error("--max-tokens must be >= 1")
    if args.timeout <= 0:
        parser.error("--timeout must be > 0")

    preset_name: str | None = None
    kind: BackendKind | None = args.kind
    base_url: str | None = args.base_url
    model: str | None = args.model

    if args.preset:
        try:
            preset = get_preset(args.preset)
        except (KeyError, ValueError) as exc:
            parser.error(str(exc))
        preset_name = preset.name
        kind = kind or preset.kind
        base_url = base_url or preset.base_url
        model = model or preset.model

    if args.mock_server:
        resolved_kind: BackendKind = kind or "mlx_local"
        resolved_model = model or "synthetic-mock-model"
        with _ephemeral_mock_server(resolved_kind, resolved_model) as mock_url:
            report = run_benchmark(
                kind=resolved_kind,
                base_url=mock_url,
                model=resolved_model,
                preset_name=preset_name,
                runs=args.runs,
                max_tokens=args.max_tokens,
                prompt=args.prompt,
                timeout=args.timeout,
                server_pid=args.server_pid,
                synthetic_harness_test=True,
            )
    else:
        if kind is None or not base_url or not model:
            parser.error(
                "specify --preset NAME or provide --kind, --base-url, and --model "
                "(or pass --mock-server for a synthetic harness self-test)"
            )
        if not args.allow_non_loopback and not is_loopback_url(base_url):
            print(
                "Error: refusing non-loopback endpoint by default. "
                "Use a loopback http/https URL or pass --allow-non-loopback explicitly.",
                file=sys.stderr,
            )
            return 2
        try:
            report = run_benchmark(
                kind=kind,
                base_url=base_url,
                model=model,
                preset_name=preset_name,
                runs=args.runs,
                max_tokens=args.max_tokens,
                prompt=args.prompt,
                timeout=args.timeout,
                server_pid=args.server_pid,
                synthetic_harness_test=False,
            )
        except httpx.HTTPError as exc:
            print(f"Error: benchmark request failed: {exc}", file=sys.stderr)
            return 1

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    print(render_markdown(report) if args.markdown else render_plain(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
