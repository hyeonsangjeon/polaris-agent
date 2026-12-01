# Example SKILL.md workflows

This directory contains secret-free example skills that follow Polaris's
`SKILL.md` format:

- [`daily-repo-audit/SKILL.md`](daily-repo-audit/SKILL.md): weekday 09:00
  `Asia/Seoul` read-only repository audit narrowed to `list_directory` and
  `read_file`, with `require_approval: true` and bounded catch-up.

Pair these skills with [`../config.mcp-skills.json`](../config.mcp-skills.json)
(replace all `/ABSOLUTE/PATH/TO/...` placeholders first; see
[`../README.md`](../README.md)).

## Inspecting, running, and scheduling skills

```bash
# Discover skills under configured roots
uv run polaris skills list

# Inspect parsed metadata, pinned SHA-256, and schedule
uv run polaris skills inspect daily-repo-audit

# Run once through the durable agent runtime
uv run polaris skills run daily-repo-audit

# Register the skill's embedded cron schedule in the durable scheduler
uv run polaris skills schedule daily-repo-audit
```

## Security properties

1. **Threat scanning**: Every `SKILL.md` file is scanned fail-closed via
   `polaris.memory.security.ThreatScanner` before loading. Files containing
   prompt-injection patterns or embedded credentials are rejected unless an
   operator explicitly passes `allow_flagged=True`.
2. **SHA-256 pinning**: `load_skill` hashes raw file bytes and stores
   `skill_sha256` inside scheduled `JobPayload` records. Scheduled execution
   verifies the on-disk digest before dispatch so silent tampering fails closed.
3. **Narrow-only tool scoping**: `allowed_tools` can only narrow the runtime's
   registered tools. It never adds unregistered tools and never bypasses
   `require_approval` or Polaris's approval policy.

For complete MCP and skill documentation, see
[MCP Bridge and SKILL.md Workflows](../../docs/mcp-and-skills.md),
[Durable scheduler](../../docs/scheduler.md), and
[Threat model](../../docs/security.md).
