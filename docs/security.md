# Threat model

This document describes the intended security boundary for Polaris Agent. For
private reporting and supported versions, see the repository
[security policy](../SECURITY.md).

## Assets

- daemon bearer token and provider credentials;
- prompts, model responses, tool arguments, evidence, and artifacts;
- files reachable through configured tool roots;
- journal integrity, approval decisions, receipts, and budget records;
- the authority of the local user and approved shell commands;
- provider quota and billing.
- curated memory content, provenance, and scope boundaries;
- scheduled prompts, delivery targets, and occurrence history;
- Telegram/Slack tokens, allowlists, messages, and approval decisions.

## Trust boundaries

```mermaid
flowchart LR
    User["Operator"] --> Client["CLI / Tauri console"]
    Client -->|"Bearer token<br/>loopback HTTP"| Daemon["polarisd"]
    Daemon --> State[("Local journal<br/>and artifacts")]
    Daemon --> Tools["Filesystem / HTTP / shell"]
    Daemon -->|"Provider credential"| Provider["Ollama or Foundry"]
    Remote["Remote/LAN client"] -. "Only when explicitly bound" .-> Daemon
```

The daemon, journal, artifacts, and tool processes run with the host user's
authority. The bearer token authenticates API clients; it does not isolate
processes already acting as that user.

Telegram long polling and Slack Socket Mode are additional remote trust
boundaries. An adapter authenticates to its platform, applies both sender and
conversation allowlists, then submits accepted commands to the same daemon
service and journal used by local clients.

### Curated memory poisoning

**Threat:** stored content impersonates instructions, crosses user boundaries,
contains a secret, or changes while a run is in progress.

**Controls:** explicit profile/subject scopes; no automatic inferred writes;
revision/hash checks; per-run frozen snapshots; trust/provenance metadata;
prompt-injection, known-secret, configured-secret, and integrity scanning; prompt
rendering that labels memory as untrusted data.

**Residual risk:** scanning is pattern-based and cannot prove content safe or
true. Memory is model-visible and backup-persistent. Never use it for secrets.

### Scheduled replay or burst

**Threat:** downtime causes an unexpected burst, DST changes timing, or a stale
occurrence is repeated after an ambiguous effect.

**Controls:** IANA timezone parsing and preview; explicit `skip`, `fire_once`, or
bounded catch-up (maximum 10); transactional occurrence dedupe; startup claim
cap; stale runs become interrupted and require explicit retry.

**Residual risk:** explicit retry can repeat billing or effects. Host clock and
timezone database correctness remain trusted dependencies.

### Channel impersonation and duplicate delivery

**Threat:** an untrusted account submits work/approval, a duplicate event creates
two runs, or an ambiguous send is repeated.

**Controls:** deny-by-default user plus chat/channel allowlists; Telegram long
polling only; Slack single-workspace Socket Mode only; durable event/downstream
dedupe, inbox/outbox leases, and Telegram offsets; unknown outbound status stops
without blind retry.

**Residual risk:** a compromised allowlisted account can exercise remote commands
and approve effects. Platform/workspace administrators retain their platform
authority. Message metadata and content enter local state. Scheduled Telegram
and Slack outbound delivery targets are revalidated against the configured
channel allowlist before entering the outbox; operators still control which
destinations are allowlisted.

## Threats and controls

### Unauthorized daemon access

**Threat:** another host or local process submits runs, reads artifacts, or
approves effects.

**Controls:** loopback bind by default; bearer authentication for every `/v1`
route; constant-time token comparison; private setup-created token file;
non-loopback bind requires `--allow-remote` and a token.

**Residual risk:** `/health` is public but reveals only service availability.
Polaris does not provide TLS, rate limiting, multi-user authorization, or token
rotation. A compromised user account can generally read local state.

### Remote bind interception

**Threat:** credentials or run data cross an untrusted network over plain HTTP.

**Controls:** remote binding is explicit and denied without a token.

**Operator requirement:** place the daemon behind an authenticated TLS reverse
proxy and firewall/VPN, restrict source addresses, and do not expose port 8765 to
the internet. Treat every remote client as having full operator API authority.

### Prompt-driven tool abuse

**Threat:** untrusted content instructs a model to read sensitive files, write
outside the task, fetch internal services, or execute shell commands.

**Controls:** explicit filesystem roots; path resolution checks; private HTTP
access off by default; read-only tools auto-approved; mutating and opaque tools
approval-gated by default; durable record of tool arguments and decisions.

**Residual risk:** a permitted root may contain secrets. An approved shell command
inherits broad user authority and can escape filesystem-root semantics. Approval
is a human checkpoint, not validation of command safety.

### Stdio MCP bridges

**Threat:** a local stdio MCP server performs unintended side effects, reads host
environment secrets, or bypasses run approval and audit controls.

**Controls:** bridged MCP tools fail closed with `OPAQUE_SIDE_EFFECT` by default
so invocations cross the SQLite approval boundary unless explicitly downgraded;
child processes receive only an explicit environment-variable name allowlist
rather than full host environment inheritance or inline secret values; arguments,
approvals, and receipts are recorded in the SQLite journal.

**Residual risk:** an approved MCP server runs with the host user's OS authority
and can perform effects outside Polaris's filesystem-root checks. Only configure
trusted local MCP server binaries.

### `SKILL.md` scheduled workflows

**Threat:** a tampered or malicious `SKILL.md` injects prompt instructions,
widens tool privileges, or silently changes behavior between scheduled runs.

**Controls:** `SKILL.md` bodies are threat-scanned before execution, pinned by
SHA-256 hash so unexpected content changes fail closed, and restricted to tool
narrowing only (a skill can reduce the allowed tool set for a run, never expand
capabilities beyond daemon policy).

**Residual risk:** pattern-based threat scanning cannot prove natural-language
instructions benign; review skill files before registering or updating a pin.

### SSRF and network exfiltration

**Threat:** HTTP/search tools reach loopback, link-local, private, or credentialed
URLs.

**Controls:** endpoints reject embedded credentials and fragments; private HTTP
is disabled unless explicitly enabled; offline configuration restricts provider
hosts.

**Residual risk:** DNS and network topology can change, and configuration policy
is not an operating-system sandbox. Use egress firewall policy for high-assurance
offline operation.

### Secret leakage

**Threat:** API keys or bearer tokens enter JSON, logs, backups, screenshots, or
bug reports.

**Controls:** provider/channel configuration names environment variables instead
of storing values; authentication headers are rejected in config; the strict
runtime secrets file is owner-only `0600`, non-shell parsed, and symlink-rejected;
encrypted backups omit credentials, runtime secrets, and the API token.

**Operator requirement:** keep secrets in a credential manager/environment,
restrict state-directory permissions, and apply the
[redaction checklist](../SECURITY.md#redaction-checklist). Model output and
evidence can still reproduce secrets found in input files.

### Recovery duplication

**Threat:** a crash occurs after an external effect or provider charge but before
the local commit, and retry duplicates it.

**Controls:** leases, deterministic step keys, receipts, safety classes,
reconciliation handlers, durable approvals, and uncertainty stops.

**Residual risk:** provider requests can be billed twice. Arbitrary shell/remote
effects have no exactly-once guarantee. Approving an uncertain retry accepts this
risk.

### Journal or artifact tampering

**Threat:** local malware or another process edits/deletes state, fabricates
approvals, or replaces artifacts.

**Controls:** SQLite constraints and append-only event triggers; full synchronous
commits; content hashes for artifacts; private directories.

**Residual risk:** hashes detect accidental/subsequent mismatch but do not provide
an external signature or transparency log. Anyone with write authority over both
journal and artifacts can rewrite history. Back up encrypted exports separately.

### Supply-chain compromise

**Threat:** a dependency, action, package, or release artifact is replaced.

**Controls:** lockfiles, Dependabot, CodeQL/dependency review, CI builds,
checksums, and release provenance attestations.

**Residual risk:** this v0.3 beta does not yet promise reproducible builds or signed
macOS distribution.

### Resource exhaustion and cost

**Threat:** large prompts, K workers, loops, or routed models consume memory,
time, tokens, or budget.

**Controls:** call/token/micro-USD/wall limits, budget reservations, maximum
iterations, no-progress detection, and fan-out capped at eight workers.

**Residual risk:** local models can exhaust host RAM; provider usage measurement
and price estimation depend on upstream responses/configuration.

## Deployment guidance

1. Use a dedicated OS account and a minimal workspace root.
2. Keep state and SQLite on local encrypted storage.
3. Leave the daemon on loopback unless remote operation is essential.
4. Keep shell approval enabled and inspect uncertainty before retrying.
5. Use an egress firewall for a true no-cloud profile.
6. Redact `doctor`, timelines, artifacts, and screenshots before sharing.
7. Test restore and crash recovery with disposable data before production use.
8. Keep channel allowlists minimal and inspect the identity attached to every
   remote approval.
