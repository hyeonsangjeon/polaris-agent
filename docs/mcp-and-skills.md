# MCP Bridge and SKILL.md Workflows

Polaris v0.3 Beta adds two interoperable building blocks on top of its durable
journal, approval checkpoints, and SQLite scheduler:

1. A **stdio Model Context Protocol (MCP) client/server bridge** for integrating
   external tools and exposing Polaris's local tools over stdio.
2. **File-backed `SKILL.md` workflows** with a zero-dependency frontmatter
   parser, fail-closed threat scanning, SHA-256 content pinning, narrow-only
   tool scoping, and scheduled execution.

See [`examples/config.mcp-skills.json`](../examples/config.mcp-skills.json) and
[`examples/skills/daily-repo-audit/SKILL.md`](../examples/skills/daily-repo-audit/SKILL.md)
for secret-free starting points.

## Stdio MCP Client and Server Bridge

Polaris uses **stdio** JSON-RPC transport for MCP integration so local servers
inherit an explicit environment allowlist without opening extra network ports.

- **Server mode (`polaris mcp serve`)**: exposes configured Polaris tools over
  standard input/output so external MCP clients can discover schemas and invoke
  root-scoped tools through Polaris's existing safety guards.
- **Client mode (`mcp.servers`)**: spawns configured stdio MCP servers on
  demand, registers discovered remote tools into the isolated run
  `ToolRegistry`, and enforces per-call timeouts.

### Fail-Closed `OPAQUE_SIDE_EFFECT` Default

External MCP servers are treated as untrusted side-effect boundaries:

- Every tool imported from an MCP server defaults to
  `SafetyClass.OPAQUE_SIDE_EFFECT`.
- Polaris's `DefaultApprovalPolicy` auto-approves only `SafetyClass.READ_ONLY`
  tools, so external MCP tools pause for explicit operator approval before
  execution.
- If a crash or lease expiry leaves an `OPAQUE_SIDE_EFFECT` step in an
  `UNCERTAIN` state, Polaris stops recovery instead of blindly re-executing the
  remote call.

See [Prompt-driven tool abuse](security.md#prompt-driven-tool-abuse) and
[Durability](durability.md) for the underlying approval and recovery contracts.

## SKILL.md Format

A skill is a UTF-8 Markdown file named `SKILL.md` (either directly inside a
skill root or one level deep as `<skill-dir>/SKILL.md`) with YAML-subset
frontmatter delimited by `---` lines followed by a non-empty prompt body.

Polaris parses frontmatter using only the Python standard library (no PyYAML
dependency) and rejects malformed frontmatter, tab indentation, unknown keys,
NUL bytes, empty bodies, files larger than 64 KiB, and symlinks that escape the
configured skill root.

### Frontmatter Reference

| Field | Required | Default | Notes |
|---|---|---|---|
| `name` | Yes | — | Identifier matching `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` |
| `description` | Yes | — | Non-empty summary embedded in rendered prompt header |
| `provider` | No | `null` | Configured provider name; falls back to daemon default |
| `mode` | No | `single` | Allowed values: `single`, `fanout`, or `fan-out` |
| `schedule` | No | `null` | Nested mapping: `kind` (`cron`/`interval`/`once`), matching `cron`/`interval_seconds`/`once_at`, optional `timezone` (IANA, default `UTC`), `catchup_policy` (`skip`/`fire_once`/`bounded`, default `bounded`), `max_catchup` (`1..10`, bounded only) |
| `allowed_tools` | No | `[]` | Inline (`[a, b]`) or block list (`- item`); narrows runtime tools |
| `mcp_servers` | No | `[]` | Named stdio MCP servers referenced by the skill |
| `call_limit` | No | `8` | Positive integer model/tool call budget |
| `token_limit` | No | `12000` | Positive integer token budget |
| `require_approval` | No | `true` | Boolean flag embedded into durable job payloads |
| `tags` | No | `[]` | Operator classification labels |

For a complete example, inspect
[`examples/skills/daily-repo-audit/SKILL.md`](../examples/skills/daily-repo-audit/SKILL.md)
and [`examples/skills/README.md`](../examples/skills/README.md).

## Security Guardrails

### Threat Scanning (Fail-Closed)

`load_skill` scans the full `SKILL.md` text (frontmatter and body) with
`polaris.memory.security.ThreatScanner` before returning a `SkillDefinition`.
If prompt-injection patterns (role takeover, instruction override, fence or tag
breakout, shell/tool injection) or credentials (private keys, JWTs, API tokens,
or configured runtime secrets) are detected, loading raises `SkillSecurityError`
by default (`allow_flagged=False`).

### SHA-256 Content Pinning

`load_skill` hashes the exact raw bytes of `SKILL.md` into `SkillDefinition.sha256`.
When a skill is scheduled, `build_skill_job_payload` pins `skill_path` and
`skill_sha256` into the immutable `JobPayload.request`. Before dispatching a
scheduled occurrence, operators and runtime bridges verify the on-disk file with
`verify_skill_digest(skill_path, expected_sha256)` using constant-time digest
comparison. Any post-schedule edit, truncation, missing file, or escaping
symlink causes verification to return `False` so tampered skills fail closed.

### Narrow-Only Tool Scoping and Approval Preservation

`narrow_allowed_tools(available, skill)` computes the strict intersection of the
runtime's available tools with `skill.allowed_tools`:

- Listing an unknown tool or wildcard in `SKILL.md` never expands available
  tools.
- An empty `allowed_tools` list preserves the runtime's existing tool set.
- A disjoint `allowed_tools` list yields an empty tuple (fail-closed).
- Tool narrowing never preapproves tools and never bypasses `require_approval`
  or Polaris's `DefaultApprovalPolicy`.

## Scheduled Skill Execution

`schedule_skill` converts a skill's `SkillScheduleSpec` (or explicit CLI
override for `--cron`, `--interval`, `--once`, and `--timezone`) into Polaris's
canonical `ScheduleSpec` and persists a `Job` via `SchedulerStore.create_job`.
Each scheduled `JobPayload.request` carries:

- `prompt` (bounded rendered prompt with skill name and SHA-256 prefix)
- `provider`, `call_limit`, `token_limit`, and `budget` (`{"call_limit", "token_limit"}`)
- `skill_name`, `skill_path`, `skill_sha256`, `allowed_tools`, `mcp_servers`,
  and `require_approval`

Because scheduled skills execute through the same durable `SchedulerEngine`,
`Journal`, and `AgentRuntime` pipeline as ordinary jobs, approval-gated tools
pause the run cleanly until an operator approves or rejects them, and completed
runs replay deterministically from the journal. See
[Durable scheduler](scheduler.md) for DST, catch-up, and retry semantics.

## CLI Commands

Replace placeholder absolute paths in
[`examples/config.mcp-skills.json`](../examples/config.mcp-skills.json) before
running commands against a local workspace (see
[`examples/README.md`](../examples/README.md)):

```bash
# Serve configured Polaris tools as a stdio MCP server
uv run polaris mcp serve

# List discovered SKILL.md workflows sorted deterministically by name
uv run polaris skills list

# Inspect parsed frontmatter, schedule, allowed tools, and pinned SHA-256
uv run polaris skills inspect daily-repo-audit

# Execute a skill once through the durable runtime
uv run polaris skills run daily-repo-audit

# Register a skill with Polaris's durable SQLite scheduler
uv run polaris skills schedule daily-repo-audit
uv run polaris skills schedule daily-repo-audit \
  --cron "0 9 * * 1-5" --timezone Asia/Seoul
```
