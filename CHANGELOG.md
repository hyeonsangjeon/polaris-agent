# Changelog

All notable changes to Polaris Agent are documented here. This project follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses semantic
versioning.

## [Unreleased]

## [0.3.0] - 2026-12-01

Promotes Polaris Agent from alpha to **v0.3 beta** across the Python runtime,
CLI, independent macOS Tauri console, Docker/NAS packaging, and CI/security
workflows. Durability honesty is unchanged: Polaris never claims arbitrary
exactly-once execution for opaque external side effects.

### Added

- Loopback-only Ollama and Apple Silicon MLX provider presets
  (`ollama-llama3.2`, `ollama-qwen2.5-coder`, `ollama-mlx-qwen2.5`,
  `mlx-qwen2.5-7b`, `mlx-llama3.2-3b`, `mlx-deepseek-r1-8b`), the fail-closed
  `mlx_local` provider (`trust_env=False`, `/v1/models` doctor probe), and CLI
  support via `polaris presets` and `polaris setup --preset <name>`.
- Reproducible local LLM benchmark harness (`scripts/benchmarks/bench_local_llm.py`)
  and honest Apple Silicon MLX guide (`docs/providers/mlx-benchmark.md`) with
  explicit zero-fabrication policy and deterministic `--mock-server` CI checks.
- Lightweight stdlib-only stdio MCP client/server bridge (`src/polaris/mcp/`)
  and `polaris mcp serve` CLI. Discovered external MCP tools default fail-closed
  to `opaque_side_effect`, inherit scrubbed env-name allowlists only, and pass
  through Polaris's SQLite journal and approval boundary.
- `SKILL.md` parser, `ThreatScanner` guardrails, raw-byte SHA-256 pinning,
  fail-closed tool narrowing, `SchedulerEngine` bridge (`src/polaris/skills/`),
  `polaris skills list/inspect/run/schedule` CLI, and `examples/skills/daily-repo-audit/SKILL.md`.
- Reproducible real `kill -9` crash-recovery + fail-closed approval-gate demo
  recorder (`scripts/demo/record_crash_recovery_demo.py`), lightweight demo GIF
  (`docs/assets/crash-recovery-demo.gif`), and automated media-size/frame guard
  tests.
- One-command 60-second NAS bootstrap helper (`deploy/docker/init-nas.sh`),
  updated NAS quickstart, and Zero-Telemetry / v0.3 Beta README badges.

### Changed

- Upgraded package status from Alpha to Beta (`0.3.0`) across `pyproject.toml`,
  `src/polaris`, `apps/desktop`, Tauri bundle metadata, `CITATION.cff`,
  `SECURITY.md`, `README.md`, and `docs/korean/README.md`.
- Fixed `.github/dependabot.yml` (`pip` → `uv`) so future Python dependency
  updates regenerate `uv.lock` cleanly; added ignore rules for breaking major
  desktop npm bumps and Python 3.14 Docker bumps until supported in CI.
- Upgraded GitHub Actions in CI, CodeQL, and Release workflows
  (`codeql-action@v4`, `docker/bake-action@v7`, `download-artifact@v8`,
  `dependency-review-action@v5`, `attest-build-provenance@v4`) and bumped the
  Docker builder `uv` image from `0.8.17` to `0.12.23`.
- Replaced stale v0.2 systemd copy in `LaunchdServiceManager` and fixed the
  stale scheduler outbound allowlist wording in `docs/security.md` to match the
  actual channel allowlist revalidation behavior.

### Fixed

- Recursively thawed frozen `MappingProxyType` / tuple payloads in provider HTTP
  requests (`OllamaProvider`, `OpenAICompatibleProvider`, `MLXLocalProvider`) so
  resuming an interrupted model step with persisted tool schemas no longer fails
  JSON serialization.

### Security

- `mlx_local` rejects non-loopback URLs, embedded credentials, query/fragment
  strings, and proxy environment variables (`trust_env=False`).
- External stdio MCP tools require human approval by default
  (`opaque_side_effect`), and `polaris mcp serve` disables approval decisions
  unless `--allow-approvals` is explicitly passed.
- Scheduled `SKILL.md` runs verify pinned SHA-256 digests before execution when
  `skills.verify_digest_on_run` is enabled.

## [0.2.0] - 2026-07-11

### Added

- Explicitly curated SQLite memory with profile/subject isolation, trust and
  provenance, threat-scanned FTS/LIKE recall, frozen per-run snapshots, CLI/API,
  and scope-bound model tools.
- Durable once, interval, and five-field cron jobs with IANA timezone/DST
  handling, catch-up policy, transactional occurrence dedupe, CLI/API, and
  optional channel delivery.
- Telegram text commands through long polling and single-workspace Slack Socket
  Mode, with deny-by-default user/conversation allowlists and durable
  inbox/outbox/event dedupe.
- Shared remote commands for runs, status, approvals, curated memory, schedule
  listing, and help; final and approval-paused run notifications.
- Owner-only `runtime-secrets.env` with strict non-shell parsing and
  `polaris secrets set/list/remove/check`.
- Memory, Schedules, and Channels views in the independent desktop client.

### Changed

- Backups explicitly exclude the API token and runtime secrets file.
- Launchd service configuration includes only the runtime secrets file path.
- Optional Telegram/Slack dependencies are available through the `channels`
  extra; `--all-extras` installs every optional integration.

### Migration from v0.1

- Existing v0.1 journals and Ollama/Foundry configurations remain compatible.
  Memory, scheduler, and channel tables are created automatically at daemon
  startup.
- Memory and scheduler default to enabled. Telegram and Slack default to
  disabled and require explicit token-variable names plus non-empty user and
  channel/chat allowlists.
- Existing runs, approvals, replay, artifacts, provider selection, and tool
  durability semantics are unchanged.

### Security

- Remote channel input is denied unless both sender and destination are
  allowlisted. Unknown outbound outcomes are persisted and never blindly
  retried.
- Scheduled Telegram and Slack delivery targets are revalidated against the
  configured channel allowlist before entering the outbox.
- Memory writes remain explicit; stored content is untrusted and must never be
  used for secrets.

## [0.1.0] - 2026-07-11

### Added

- Durable SQLite journal with leases, receipts, approvals, budgets, events, and
  content-addressed artifacts.
- Single-agent, bounded Ollama fan-out, and thin Foundry Model Router modes.
- Crash recovery for eligible expired work and operator stops for uncertain
  opaque effects.
- Deterministic replay of committed records and evidence-oriented ensemble
  outputs.
- Bearer-authenticated loopback daemon, CLI, launchd integration, independent
  Tauri macOS console, and Docker Compose deployment surfaces.
- Ollama and Foundry provider contracts with API-key and Entra authentication.

[Unreleased]: https://github.com/hyeonsangjeon/polaris-agent/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/hyeonsangjeon/polaris-agent/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/hyeonsangjeon/polaris-agent/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/hyeonsangjeon/polaris-agent/releases/tag/v0.1.0
