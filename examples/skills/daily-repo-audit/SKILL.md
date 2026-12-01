---
name: daily-repo-audit
description: Inspect repository structure, configuration drift, and recent documentation updates on weekday mornings.
provider: ollama
mode: single
schedule:
  kind: cron
  cron: "0 9 * * 1-5"
  timezone: Asia/Seoul
  catchup_policy: bounded
  max_catchup: 3
allowed_tools:
  - list_directory
  - read_file
mcp_servers: []
call_limit: 8
token_limit: 12000
require_approval: true
tags: [audit, operations, daily]
---
# Daily Repository Audit

Review the configured workspace root and produce a concise operational status brief.

## Checklist

1. Inspect top-level repository entries with `list_directory` to identify new or unexpected artifacts.
2. Read `README.md`, `CHANGELOG.md`, and key configuration files with `read_file` to confirm documented defaults match files on disk.
3. Flag missing documentation updates, stale operational notes, or unexpected files in the workspace.
4. Cite exact relative file paths and short excerpts only—never reproduce credentials, tokens, or private keys.

## Output Format

- **Status**: `healthy`, `attention`, or `action-required`
- **Verified Files**: list of relative paths inspected
- **Findings**: bullet list of concrete discrepancies or risks
- **Recommended Next Steps**: read-only follow-ups for an operator to review
