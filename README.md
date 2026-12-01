# Polaris Agent

**Give a model useful hands without giving up the operator's memory, schedule,
or recovery boundary.**

[![CI](https://github.com/hyeonsangjeon/polaris-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/hyeonsangjeon/polaris-agent/actions/workflows/ci.yml)
[![CodeQL](https://github.com/hyeonsangjeon/polaris-agent/actions/workflows/codeql.yml/badge.svg)](https://github.com/hyeonsangjeon/polaris-agent/actions/workflows/codeql.yml)
[![Python 3.11–3.13](https://img.shields.io/badge/python-3.11--3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Status: v0.3 beta](https://img.shields.io/badge/status-v0.3%20beta-0A7EA4.svg)](#beta-limitations)
[![Telemetry: None](https://img.shields.io/badge/telemetry-none-brightgreen.svg)](#security-boundary)

![Real kill -9 crash recovery and fail-closed approval gate demo](docs/assets/crash-recovery-demo.gif)

*Recorded live with [`scripts/demo/record_crash_recovery_demo.py`](scripts/demo/record_crash_recovery_demo.py): real `kill -9` termination, SQLite WAL auto-resume without re-running committed steps, and a fail-closed CLI/Telegram approval gate.*

Polaris is a local-first harness around Ollama, Apple Silicon MLX loopback
servers, or Microsoft Foundry Model Router. The model reasons; explicit
filesystem, HTTP, shell, and fail-closed stdio MCP tools are its OS hands. A
SQLite WAL journal keeps work recoverable, curated memory keeps operator
context scoped, and durable cron, `SKILL.md` workflows, plus allowlisted
Telegram/Slack connections bring the same approval boundary to unattended work.
The CLI and independent macOS console remain clients of one local daemon.

> **Beta (v0.3):** start with a disposable workspace before pointing Polaris at
> production files. Polaris still deliberately stops when an opaque side effect
> may have happened but cannot be proven, and does not claim arbitrary
> exactly-once execution.

[한국어 요약과 빠른 시작 →](docs/korean/README.md)

## The harness in one minute

Ask a local or routed model to work inside explicit tool roots. Polaris records
intent before execution, pauses ambiguous effects for approval, and reuses
committed work after restart. Each run sees a frozen, scoped memory snapshot.
Optional schedules create runs later; optional private channel connections carry
commands, approval requests, and final results without exposing a public webhook.
Replay reads the record without calling the model or tools again.

## Why not another agent framework?

Polaris is intentionally narrower than a general orchestration SDK. Choose it when
the behavior after interruption matters as much as the happy path.

| Behavior | Typical in-memory loop | Polaris |
|---|---|---|
| Process death | Restart the whole request | Journal steps, reclaim expired leases, resume eligible work |
| Ambiguous write | Often retry or fail | Reconcile when supported; otherwise pause for a person |
| Multi-worker result | Collect text | Validate evidence, record disagreement, emit hashed artifacts |
| Model routing | Application selects a model | Local fan-out is explicit; Foundry Router delegates selection to its deployment |
| Remember and return | Ad hoc prompt history | Curated scoped memory, durable schedules, and allowlisted private channels |
| Audit | Logs | Runs, events, calls, approvals, budgets, receipts, and artifacts |
| Revisit result | Rerun providers/tools | Replay committed records without execution |

Polaris can sit beside an existing framework: it is not trying to replace every
prompt graph, SDK, or hosted control plane.

## Three-minute Ollama quickstart

Prerequisites: Python 3.11+, [uv](https://docs.astral.sh/uv/), and
[Ollama](https://ollama.com/) listening on `127.0.0.1:11434`.

```bash
git clone https://github.com/hyeonsangjeon/polaris-agent.git
cd polaris-agent
uv sync --dev
ollama pull llama3.2
uv run polaris setup --root "$PWD"
```

`setup` creates a private API token and defaults to `llama3.2` at
`http://127.0.0.1:11434`. Keep this next command running in **terminal 1**:

```bash
uv run polarisd
```

The foreground daemon stops when that terminal closes. On macOS, install it as a
launchd user service instead with `uv run polaris daemon install`, then
`uv run polaris daemon start`. Launchd receives only the owner-only runtime
secrets file path, never its values; see [runtime secrets](docs/secrets.md).

In **terminal 2**:

```bash
uv run polaris doctor
uv run polaris run "Write a short inventory of this repository." \
  --provider ollama --call-limit 8 --token-limit 12000 --wait
uv run polaris runs
```

Read-only tools are auto-approved. Writes and shell commands pause by default.
The desktop console shows pending decisions; the API also exposes
`GET /v1/runs/{run_id}/approvals?pending=true`. Approve only after checking the
arguments. A `--wait` client remains attached while the run is paused, so use a
third terminal (or the desktop) to inspect and decide:

```bash
uv run polaris runs --status paused
RUN_ID=run_REPLACE_ME
TOKEN="$(cat "$HOME/.local/share/polaris/api-token")"
curl -fsS -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8765/v1/runs/$RUN_ID/approvals?pending=true"
uv run polaris approve APPROVAL_ID --reason "Reviewed path and command"
# or
uv run polaris deny APPROVAL_ID --reason "Outside the intended workspace"
```

Run local fan-out with the same Ollama provider:

```bash
uv run polaris run "Compare the durability risks in this repository." \
  --mode fan-out \
  --worker ollama:recovery --worker ollama:security --worker ollama:operations \
  --verifier ollama --synthesizer ollama \
  --call-limit 24 --token-limit 32000 --wait
```

The K workers are concurrent tasks in the Polaris engine. Ollama remains the model
server; Polaris does not claim Ollama itself provides fan-out orchestration.

See [Ollama configuration and probes](docs/providers/ollama.md) and the
[fan-out example](examples/fanout/README.md).

## 60-second NAS `docker compose up` quickstart

Initialize local state directories, an example config, a private `0600` bearer
token, and an empty `0600` runtime secrets file, then start the unprivileged,
read-only container and verify health:

```bash
./deploy/docker/init-nas.sh
docker compose -f compose.yaml -f deploy/docker/compose.secrets.yaml up -d
curl -fsS http://127.0.0.1:8765/health
```

- **Zero telemetry:** no analytics, crash reports, or usage pings leave the
  container.
- **Fail-closed approval firewall:** binds to `127.0.0.1:8765` with bearer-token
  auth by default and pauses mutating, shell, and external MCP calls for
  explicit operator approval.
- **Keep SQLite local:** keep `.polaris-data` (especially `journal.sqlite3`) on
  local host/container storage—never on SMB or NFS—and mount NAS shares at
  `/exports` for encrypted backups and exported artifacts. On Linux NAS hosts,
  export `POLARIS_UID=$(id -u)` and `POLARIS_GID=$(id -g)` before `up -d`.

See [Docker and NAS deployment](deploy/docker/README.md) for custom paths,
external Ollama overrides, and secrets permissions.

## Ollama & Apple Silicon MLX loopback presets and benchmark harness

List built-in loopback presets for Ollama and Apple Silicon `mlx_lm.server`, or
bootstrap an MLX configuration directly:

```bash
uv run polaris presets
uv run polaris setup --preset mlx-qwen2.5-7b --root "$PWD"
```

- **Loopback-only `mlx_local` policy:** rejects non-loopback `base_url` values,
  embedded credentials, query strings, and fragments fail-closed at construction
  time; sets `trust_env=False` so `HTTP_PROXY`/`HTTPS_PROXY` cannot redirect
  local inference; and checks `/v1/models` in `polaris doctor`.
- **Honest local benchmarks:** this repository publishes **zero fabricated or
  estimated tok/s, latency, or memory numbers**. Measure live Apple Silicon
  throughput directly on your own machine with
  [`scripts/benchmarks/bench_local_llm.py`](scripts/benchmarks/bench_local_llm.py)
  (`--mock-server` is a deterministic synthetic CI self-test only, not real
  model performance).

See [Local Ollama & Apple Silicon MLX presets and benchmark harness](docs/providers/mlx-benchmark.md),
[`examples/config.mlx-local.json`](examples/config.mlx-local.json), and
[`examples/config.ollama-mlx-hybrid.json`](examples/config.ollama-mlx-hybrid.json).

## Fail-closed stdio MCP bridge and `SKILL.md` scheduled workflows

Polaris v0.3 brings external stdio Model Context Protocol (MCP) tools and
file-backed `SKILL.md` workflows inside the same SQLite journal and approval
boundary:

- **Stdio MCP bridge (`polaris mcp serve`):** exposes configured root-scoped
  Polaris tools over stdio while keeping approval decisions disabled unless
  `--allow-approvals` is explicitly passed. External stdio servers configured
  under `mcp.servers` receive only an explicit environment-variable allowlist,
  and every imported tool defaults fail-closed to `opaque_side_effect`—pausing
  for operator approval before execution and stopping as `uncertain` on crash
  ambiguity.
- **Hardened `SKILL.md` workflows:** parsed with stdlib-only YAML-subset
  frontmatter (no PyYAML dependency), scanned fail-closed by `ThreatScanner` for
  prompt injection and credentials, pinned by raw-byte SHA-256 verified before
  scheduled dispatch, and constrained to narrow-only `allowed_tools` scoping
  without ever widening permissions or bypassing approvals.

```bash
uv run polaris mcp serve
uv run polaris skills list --root examples/skills
uv run polaris skills inspect examples/skills/daily-repo-audit/SKILL.md
uv run polaris skills run examples/skills/daily-repo-audit/SKILL.md
uv run polaris skills schedule examples/skills/daily-repo-audit/SKILL.md
```

See [MCP Bridge and SKILL.md Workflows](docs/mcp-and-skills.md),
[`examples/skills/daily-repo-audit/SKILL.md`](examples/skills/daily-repo-audit/SKILL.md),
and [`examples/config.mcp-skills.json`](examples/config.mcp-skills.json).

## v0.2 harness expansion

The quickstart above remains the shortest Ollama path. Add only the surfaces you
need:

- **Curated memory:** explicit profile/subject scopes, provenance and trust,
  frozen per-run snapshots, and threat-scanned recall. No automatic inferred
  writes. [Memory guide →](docs/memory.md)
- **Durable schedules:** once, interval, or five-field cron in an IANA timezone,
  with bounded catch-up and explicit retry after interruption.
  [Scheduler guide →](docs/scheduler.md)
- **Private channels:** Telegram long polling or single-workspace Slack Socket
  Mode, both denied unless user and channel IDs are allowlisted. Install with
  `uv sync --extra channels` or `uv sync --all-extras`.
  [Telegram →](docs/channels/telegram.md) ·
  [Slack →](docs/channels/slack.md)
- **Owner-only secrets:** strict non-shell `runtime-secrets.env` managed by
  `polaris secrets`. [Secrets guide →](docs/secrets.md)

The desktop console adds Memory, Schedules, and Channels views. Existing durable
run, Ollama, and Foundry behavior remains compatible.

![Polaris Agent desktop console showing a durable run timeline, budget, and artifacts](docs/assets/desktop-overview.png)

## Foundry Model Router quickstart

Deploy a Microsoft Foundry model router first. Routing mode
(`Balanced`, `Cost`, or `Quality`) and the allowed model subset are **deployment
settings**, not Polaris settings. The smallest model in the subset limits the
effective context window.

API-key configuration:

```json
{
  "kind": "foundry_router",
  "model": "model-router",
  "base_url": "https://YOUR-RESOURCE.services.ai.azure.com/openai/v1",
  "api_key_env": "AZURE_FOUNDRY_API_KEY",
  "api_mode": "responses",
  "azure_auth": "api_key"
}
```

Entra configuration:

```json
{
  "kind": "foundry_router",
  "model": "model-router",
  "base_url": "https://YOUR-RESOURCE.services.ai.azure.com/openai/v1",
  "api_mode": "responses",
  "azure_auth": "entra",
  "entra_scope": "https://ai.azure.com/.default"
}
```

Use the complete examples. First replace their absolute path and resource
placeholders as described in [`examples/README.md`](examples/README.md). Set
`POLARIS_HOME` below to the same `data_dir` used in the selected example, then
create the configured bearer-token path without changing the Foundry provider
configuration:

```bash
export POLARIS_HOME='/absolute/path/used/as/data_dir'
install -d -m 700 "$POLARIS_HOME"
POLARIS_TOKEN_FILE="$POLARIS_HOME/api-token" uv run python - <<'PY'
import os
import secrets

path = os.environ["POLARIS_TOKEN_FILE"]
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as token_file:
    token_file.write(secrets.token_urlsafe(48) + "\n")
os.chmod(path, 0o600)
PY
```

Keep the configured daemon running in one terminal. The model secret remains only
in that foreground process's environment:

```bash
export AZURE_FOUNDRY_API_KEY='set-in-your-shell-or-secret-manager'
uv run polarisd --config examples/config.foundry-router-key.json
```

In another terminal:

```bash
uv run polaris --config examples/config.foundry-router-key.json doctor
uv run polaris --config examples/config.foundry-router-key.json run \
  "Assess these claims and preserve disagreement." \
  --mode foundry-router --provider foundry-router \
  --call-limit 8 --token-limit 24000 --wait
```

For Entra, install the existing optional extra (`uv sync --extra azure`), sign in
through a credential supported by `DefaultAzureCredential`, and use
`examples/config.foundry-router-entra.json` for both daemon and client.

Polaris sends only Responses API calls to the configured `model-router`
deployment. The deployment owns underlying selection and failover. Polaris adds
the durable journal, evidence checks, budget accounting, replay, and logging of
the actual `response.model` returned for every completed call.

- Microsoft: [Responses API model routing](https://learn.microsoft.com/azure/foundry/openai/how-to/responses-model-routing)
- Microsoft: [Model Router concepts](https://learn.microsoft.com/azure/foundry/openai/concepts/model-router)
- Polaris: [provider contract and configuration](docs/providers/foundry-model-router.md)

![Polaris run showing the requested model-router deployment and the actual routed model](docs/assets/foundry-router-run.png)

## Architecture

```text
CLI · macOS console · Telegram/Slack adapters · stdio MCP clients
                     │ authenticated local control
                     ▼
         polarisd: run + approval harness
           ├─ model loops ───── Ollama / MLX loopback / Foundry Router
           ├─ OS hands ──────── scoped + fail-closed stdio MCP tools
           ├─ curated memory ── frozen run snapshots
           └─ scheduler ─────── once / interval / cron / SKILL.md
                     │
             SQLite WAL journal + artifacts
```

Details: [architecture](docs/architecture.md) ·
[durability contract](docs/durability.md) ·
[security boundary](docs/security.md) ·
[design rationale](docs/design-rationale.md) ·
[memory](docs/memory.md) · [scheduler](docs/scheduler.md) ·
[MCP & skills](docs/mcp-and-skills.md) ·
[MLX presets & benchmark](docs/providers/mlx-benchmark.md)

Docker Compose is available for NAS-adjacent deployments, but keep the SQLite
journal on local storage; see [Docker and NAS deployment](deploy/docker/README.md).

## Durability contract

Polaris resumes work according to a tool's safety class:

- **Read-only:** safe to execute again after an expired lease.
- **Idempotent:** retry only where the operation's contract makes duplicates
  equivalent.
- **Reconcilable:** inspect durable state/receipt first, then commit the observed
  result or request an approved retry.
- **Opaque side effect:** if the process died in the ambiguity window, mark it
  uncertain and stop for operator approval.

Committed steps are not executed again. Active leases are not stolen. Provider
calls may be billed twice if a response arrived but the process died before it was
committed; the journal records that warning.

**Polaris does not promise arbitrary exactly-once execution.** See
[crash windows and state machines](docs/durability.md).

## Security boundary

- **Zero telemetry:** Polaris sends no analytics, crash reports, or usage pings
  anywhere.
- The daemon binds to `127.0.0.1:8765` by default and requires a bearer token.
- A non-loopback bind requires both `--allow-remote` and a token; add trusted
  network transport controls because Polaris does not terminate TLS.
- Tool filesystem roots are explicit. Private HTTP access is off by default.
- Shell is an opaque side effect and requires approval by default.
- `mlx_local` enforces loopback-only endpoints and disables proxy environment
  inheritance (`trust_env=False`). External stdio MCP servers receive only an
  explicit env-name allowlist and default fail-closed to `opaque_side_effect`.
  `SKILL.md` workflows are threat-scanned, SHA-256 pinned, and limited to
  narrow-only tool scoping.
- Provider/channel secrets are read from an owner-only strict runtime file or
  named process environment variables, never embedded in JSON examples. Backups
  exclude credentials, runtime secrets, and the API token.
- Telegram and Slack require non-empty user and conversation allowlists. Their
  outbound unknown state requires explicit reconciliation rather than blind retry.
- The Tauri console is a separate client; it does not make the daemon a sandbox.

Read the [threat model](docs/security.md) and [security policy](SECURITY.md)
before exposing the service.

## Beta limitations

Polaris v0.3 Beta stabilizes core local-first durability and operator controls,
while keeping pre-1.0 interfaces and recovery limits explicit:

- Interfaces, journal schema, and artifact contracts may still change before
  1.0.
- The tested primary desktop path is macOS; the console is not the daemon, and
  signed/reproducible desktop packaging is not yet promised.
- Recovery cannot prove the outcome of arbitrary shell commands, external MCP
  tools, or remote APIs.
- Provider retries can duplicate billing across a crash window.
- Model quality, tool calling, and context capacity depend on the selected local
  Ollama/MLX model or Foundry deployment.
- Fan-out is bounded to eight workers and uses fixed budget allocation.
- A CLI using `--wait` stays attached while an approval-paused run is
  non-terminal; decide from the desktop or another terminal.
- Offline mode constrains configured endpoints; it is not an OS-level network
  sandbox.
- Telegram supports long polling text interactions only; Slack supports one
  workspace through Socket Mode only.
- Memory and `SKILL.md` threat scanning are defense in depth, not a secret
  manager or proof that arbitrary content is safe; approved shell commands and
  stdio MCP servers run with the host user's OS authority.
- CI enforces the repository's lint, type, test, coverage, packaging, and
  documentation quality gates across supported environments.

## Roadmap

- Stabilize the run/artifact schema and migration policy.
- Keep crash-window and recovery coverage above the enforced gate.
- Improve operator-facing uncertainty reconciliation and approval inspection.
- Exercise memory, scheduler, and channel restart behavior in longer-lived drills.
- Expand signed, reproducible desktop packaging.
- Validate longer recovery drills across macOS, Linux, and NAS-adjacent hosts.

Plans are directional, not promises. See the
[D0–D30 project experiment](docs/experiments/100-stars.md) for adoption
guardrails.

## Project

- [Contributing](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- [Changelog](CHANGELOG.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)
- [Citation](CITATION.cff)

Polaris is MIT licensed. Selected, attributed Hermes Agent ports are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and the
[provenance note](docs/upstream-hermes.md). Polaris uses its own name, prose,
prompts, and visual assets.
