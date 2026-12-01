# Local Ollama & Apple Silicon MLX Presets and Benchmark Harness

Polaris supports loopback-only local inference presets for both Ollama and
Apple Silicon `mlx_lm.server`, paired with a reproducible benchmark harness in
[`scripts/benchmarks/bench_local_llm.py`](../../scripts/benchmarks/bench_local_llm.py).

> **Honest measurement notice — zero fabricated numbers:** This repository
> contains **no fabricated, estimated, or extrapolated tok/s, latency, or memory
> figures**. Real throughput and unified-memory usage depend on your exact Apple
> Silicon chip, memory bandwidth, quantization, model revision, and background
> load. Measure directly on your own machine with Ollama or `mlx-lm` installed.

## Loopback-only security boundary

- [`MLXLocalProvider`](../../src/polaris/providers/mlx.py) fails closed at
  construction time if `base_url` is not a clean loopback `http`/`https` URL
  (`localhost`, `*.localhost`, `127.0.0.0/8`, or `::1`, with no credentials,
  query string, or fragment).
- Its `httpx.AsyncClient` enforces `trust_env=False` so `HTTP_PROXY` and
  `HTTPS_PROXY` environment variables cannot redirect local traffic.
- `probe()` calls `GET /v1/models` (normalizing both `http://127.0.0.1:8080/v1`
  and `http://127.0.0.1:8080`, with fallback to `/models` on root URLs) and
  returns a structured `ProviderProbe` with `ok`, `model_available`, `models`,
  and a clear error message when the server is unreachable or missing the model.

See [`docs/providers/ollama.md`](ollama.md) for Ollama's native provider, tool
probe, and LAN/NAS deployment notes.

## Built-in loopback presets

Defined in [`src/polaris/providers/presets.py`](../../src/polaris/providers/presets.py):

| Preset | Family | Kind | Model | Loopback `base_url` | Apple Silicon only |
| --- | --- | --- | --- | --- | --- |
| `ollama-llama3.2` | `ollama` | `ollama` | `llama3.2` | `http://127.0.0.1:11434` | No |
| `ollama-qwen2.5-coder` | `ollama` | `ollama` | `qwen2.5-coder:7b` | `http://127.0.0.1:11434` | No |
| `ollama-mlx-qwen2.5` | `ollama` | `ollama` | `qwen2.5:7b` | `http://127.0.0.1:11434` | No (Apple Silicon Metal comparison) |
| `mlx-qwen2.5-7b` | `mlx` | `mlx_local` | `mlx-community/Qwen2.5-7B-Instruct-4bit` | `http://127.0.0.1:8080/v1` | Yes |
| `mlx-llama3.2-3b` | `mlx` | `mlx_local` | `mlx-community/Llama-3.2-3B-Instruct-4bit` | `http://127.0.0.1:8080/v1` | Yes |
| `mlx-deepseek-r1-8b` | `mlx` | `mlx_local` | `mlx-community/DeepSeek-R1-Distill-Llama-8B-4bit` | `http://127.0.0.1:8080/v1` | Yes |

Secret-free offline example configurations:

- [`examples/config.mlx-local.json`](../../examples/config.mlx-local.json):
  loopback MLX-only ensemble configuration.
- [`examples/config.ollama-mlx-hybrid.json`](../../examples/config.ollama-mlx-hybrid.json):
  loopback hybrid Ollama + MLX ensemble configuration.
- [`examples/config.ollama.json`](../../examples/config.ollama.json):
  baseline loopback Ollama configuration.

Replace every `/ABSOLUTE/PATH/...` placeholder with real directories on your
host before running Polaris.

## Reproducing Apple Silicon MLX benchmarks (3 commands)

Install `mlx-lm` in a separate local environment on an Apple Silicon Mac, then
run these three commands:

```bash
# 1. Start mlx_lm.server bound strictly to loopback (record its PID if you want RSS sampling)
mlx_lm.server --host 127.0.0.1 --port 8080 --model mlx-community/Qwen2.5-7B-Instruct-4bit &
MLX_PID=$!

# 2. Run the Polaris benchmark harness against the MLX preset (writes JSON + prints Markdown)
uv run python scripts/benchmarks/bench_local_llm.py \
  --preset mlx-qwen2.5-7b \
  --runs 5 \
  --max-tokens 128 \
  --server-pid "$MLX_PID" \
  --output-json mlx-qwen2.5-7b.bench.json \
  --markdown

# 3. Stop the local server when finished
kill "$MLX_PID"
```

To compare against Ollama on the same Apple Silicon host (Metal backend):

```bash
ollama pull qwen2.5:7b
uv run python scripts/benchmarks/bench_local_llm.py \
  --preset ollama-mlx-qwen2.5 \
  --runs 5 \
  --max-tokens 128 \
  --output-json ollama-qwen2.5.bench.json \
  --markdown
```

By default `bench_local_llm.py` refuses non-loopback URLs. Pass
`--allow-non-loopback` only when intentionally benchmarking a trusted LAN host.

## Deterministic CI self-test (`--mock-server`)

For CI and harness regression testing without downloading model weights, run:

```bash
uv run python scripts/benchmarks/bench_local_llm.py \
  --mock-server \
  --preset mlx-qwen2.5-7b \
  --runs 3 \
  --markdown
```

`--mock-server` starts an ephemeral `127.0.0.1` stub HTTP server, sets
`"synthetic_harness_test": true` in JSON output, and prints
`SYNTHETIC HARNESS TEST — NOT REAL MODEL PERFORMANCE`. Never treat `--mock-server`
output as model performance data.

## Output schema

### JSON (`--output-json PATH`)

```json
{
  "schema": "polaris.benchmark.local_llm.v1",
  "synthetic_harness_test": false,
  "notice": null,
  "timestamp_utc": "2026-01-01T00:00:00+00:00",
  "host": {
    "system": "Darwin",
    "machine": "arm64",
    "platform": "<platform.platform()>",
    "cpu_brand": "<sysctl machdep.cpu.brand_string>",
    "memory_bytes": 0,
    "memory_gib": 0.0,
    "python_version": "3.12.x"
  },
  "target": {
    "preset": "mlx-qwen2.5-7b",
    "kind": "mlx_local",
    "base_url": "http://127.0.0.1:8080/v1",
    "model": "mlx-community/Qwen2.5-7B-Instruct-4bit",
    "max_tokens": 128,
    "runs_requested": 5,
    "server_pid": null
  },
  "runs": [
    {
      "run_index": 1,
      "ttft_ms": 0.0,
      "latency_ms": 0.0,
      "prompt_tokens": 0,
      "completion_tokens": 0,
      "prompt_tok_per_s": 0.0,
      "generation_tok_per_s": 0.0,
      "server_rss_mib": null,
      "timing_source": "usage+monotonic"
    }
  ],
  "summary": {
    "ttft_ms": { "mean": 0.0, "median": 0.0, "p95": 0.0 },
    "latency_ms": { "mean": 0.0, "median": 0.0, "p95": 0.0 },
    "prompt_tok_per_s": { "mean": 0.0, "median": 0.0, "p95": 0.0 },
    "generation_tok_per_s": { "mean": 0.0, "median": 0.0, "p95": 0.0 },
    "server_rss_mib": null
  }
}
```

> Placeholder zeros above illustrate field types only and are not measured
> results.

### Metric definitions & Markdown table (`--markdown`)

- **TTFT (ms)**: monotonic wall-clock time from request dispatch to first
  non-empty streamed token chunk (falls back to full latency on non-streaming
  responses).
- **Latency (ms)**: monotonic wall-clock time from request dispatch to stream
  completion.
- **Prompt tok/s**: computed from Ollama's `prompt_eval_count / prompt_eval_duration`
  when available, server-reported `prompt_tps`, or `usage.prompt_tokens / ttft_s`.
- **Generation tok/s**: computed from Ollama's `eval_count / eval_duration` when
  available, server-reported `generation_tps`, or
  `usage.completion_tokens / decode_s` (`latency_s - ttft_s`).
- **Server RSS (MiB)**: sampled via `ps -o rss= -p <PID>` when `--server-pid` is
  supplied; `null` / `n/a` otherwise.
- **Summary statistics**: `mean`, `median`, and linear-interpolated `p95` across
  all runs in the invocation.
