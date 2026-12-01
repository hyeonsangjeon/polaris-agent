# Polaris Demo Scripts

This directory contains two complementary demo scripts with distinct roles:

1. [`record_crash_recovery_demo.py`](record_crash_recovery_demo.py) — **live
   reproducible crash-recovery & fail-closed approval drill** against real
   `polarisd` OS processes and a real SQLite WAL journal, producing the compact
   README GIF [`docs/assets/crash-recovery-demo.gif`](../../docs/assets/crash-recovery-demo.gif).
2. [`create_fixture.py`](create_fixture.py) — **deterministic offline synthetic
   storyboard** used by CI to compare artifact schemas without running a daemon,
   model, tool, or network call.

## 1. Live `kill -9` crash-recovery & approval-gate recorder

[`record_crash_recovery_demo.py`](record_crash_recovery_demo.py) runs an
isolated end-to-end Polaris drill inside a temporary directory against a local
loopback Ollama HTTP stub (`/api/tags`, `/api/show`, `/api/chat`, and
`/demo/status`) so anyone can reproduce it without GPU model weights or external
network calls:

```bash
# Run the live drill and regenerate the lightweight GIF (requires ffmpeg):
uv run python scripts/demo/record_crash_recovery_demo.py \
  --output docs/assets/crash-recovery-demo.gif

# Run the live drill and assert all invariants without writing a GIF:
uv run python scripts/demo/record_crash_recovery_demo.py --verify-only
```

What the live drill executes and asserts:

1. Starts a real `polarisd` subprocess backed by a fresh SQLite WAL
   `journal.sqlite3` and an owner-only `0600` API token (never printed to stdout
   or rendered frames).
2. Submits `POST /v1/runs/single`, commits read-only `read_file(inventory.txt)`,
   and enters read-only `http_fetch` against the loopback stub.
3. Sends a real OS `SIGKILL` (`os.kill(pid, signal.SIGKILL)` / `kill -9`) to the
   live `polarisd` process mid-step (`exit code = -9`).
4. Waits for the genuine 30-second SQLite step lease to expire without editing
   the database.
5. Restarts a fresh `polarisd` process on the same `journal.sqlite3`, verifies
   `step.lease_expired` reclaim, confirms committed `read_file` is reused
   without re-execution (`steps == 1`, `attempts == 1`), confirms `http_fetch`
   recovers (`attempts == 2`), and confirms mutating `write_file(report.md)`
   stops at the fail-closed approval boundary (`status == "paused"`, `report.md`
   absent on disk).
6. Inspects `GET /v1/runs/<run_id>/approvals?pending=true` (matching CLI
   `polaris approve <approval_id>` and Telegram `/approve <approval_id>` parity;
   see [Telegram channel](../../docs/channels/telegram.md)), approves via
   `POST /v1/approvals/<approval_id>`, verifies `report.md` is written once with
   a durable receipt, and verifies `GET /v1/runs/<run_id>/replay` executes zero
   provider or tool calls.
7. Renders PNG frames inside a temporary directory and encodes directly to GIF
   via `ffmpeg` (`palettegen` + `paletteuse`) with zero intermediate `.mp4`
   files.

### Media budget guards

Automated checks in
[`tests/integration/test_demo_media_guards.py`](../../tests/integration/test_demo_media_guards.py)
enforce:

- GIF header `GIF89a` / `GIF87a`, width `<= 720px`, frame count `1 <= frames <= 60`
  (script produces 48 frames @ 2 fps = 24.0 s), and file size `<= 2 MiB`;
- zero `.mp4` files committed anywhere in the repository.

See the [durability contract](../../docs/durability.md) for the full crash
window and safety-class specification.

## 2. Deterministic offline demo fixture

[`create_fixture.py`](create_fixture.py) creates a **synthetic storyboard**, not
a fake provider and not a production journal. It makes no daemon, model, tool,
or network call and uses fixed IDs/timestamps so CI can compare output
deterministically.

```bash
uv run python scripts/demo/create_fixture.py --output demo-output
find demo-output -type f -maxdepth 2 -print
```

The generated files show the intended narrative:

1. a fan-out run exists;
2. two worker records are already committed;
3. a storyboard marker represents daemon death;
4. one expired read-only worker resumes;
5. the verifier records a disagreement with unsafe blanket retry; and
6. replayable report/evidence/disagreement files have SHA-256 entries.

Every generated surface is labeled `fixture` or `synthetic`. It must not be used
as evidence that a live Ollama/Foundry run succeeded or that web research
completed in 30 seconds.

For a real drill against your own Ollama server, follow the
[README quickstart](../../README.md), record the run ID, terminate only the
foreground daemon, restart it after the lease expires, inspect the timeline, and
run `polaris replay RUN_ID`.
