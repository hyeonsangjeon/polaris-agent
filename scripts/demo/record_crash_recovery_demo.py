#!/usr/bin/env python3
"""Run a genuine kill -9 crash-recovery + fail-closed approval drill and render a GIF.

This script exercises real `polarisd` OS subprocesses backed by a real SQLite WAL
journal (`journal.sqlite3`) against a local loopback Ollama HTTP stub server
(`/api/tags`, `/api/show`, `/api/chat`, and `/demo/status`):

1. Start `polarisd` #1 on a temporary workspace with `inventory.txt`.
2. Submit a real `POST /v1/runs/single` run whose Turn 1 commits `read_file(inventory.txt)`
   and enters read-only `http_fetch(http://127.0.0.1:<port>/demo/status)`.
3. Terminate `polarisd` #1 mid-step with a real `os.kill(pid, signal.SIGKILL)` (`kill -9`).
4. Wait for the real 30-second SQLite step lease to expire (no manual DB edits).
5. Restart `polarisd` #2 on the same `journal.sqlite3`, verify automatic lease reclaim
   (`step.lease_expired`), verify committed `read_file` reuse (`steps == 1`,
   `attempts == 1`), verify `http_fetch` resumes (`attempts == 2`), and verify the
   mutating `write_file(report.md)` step stops at the fail-closed approval gate.
6. Approve via `POST /v1/approvals/<approval_id>`, verify `report.md` is written once
   and the run completes, then verify `GET /v1/runs/<run_id>/replay` triggers zero
   provider or tool re-calls.
7. Render a compact 720x420 GIF (48 frames @ 2 fps = 24 s) directly from PNG frames
   via `ffmpeg` (`palettegen`/`paletteuse`) with zero intermediate `.mp4` files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

GIF_WIDTH = 720
GIF_HEIGHT = 420
DEFAULT_FPS = 2
MIN_FRAMES = 24
MAX_FRAMES = 60
MAX_GIF_BYTES = 2 * 1024 * 1024
MAX_LINE_CHARS = 82
DEMO_MODEL = "llama3.2"

_DEFAULT_FONT_CANDIDATES: tuple[Path, ...] = (
    Path("/System/Library/Fonts/Menlo.ttc"),
    Path("/System/Library/Fonts/Monaco.ttf"),
    Path("/System/Library/Fonts/SFNSMono.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf"),
)

_BG_OUTER = "0x0D1117"
_BG_CARD = "0x161B22"
_BG_BAR = "0x1F242C"
_BORDER = "0x30363D"
_COLOR_CMD = "#58A6FF"
_COLOR_TEXT = "#E6EDF3"
_COLOR_MUTED = "#8B949E"
_COLOR_OK = "#3FB950"
_COLOR_DANGER = "#F85149"
_COLOR_WARN = "#D29922"
_COLOR_ACCENT = "#79C0FF"


@dataclass(frozen=True, slots=True)
class DrillResult:
    """Verified facts captured from one genuine live Polaris crash-recovery drill."""

    model: str
    daemon_pid_before: int
    daemon_pid_after: int
    kill_returncode: int
    run_id: str
    lease_expires_at: str
    lease_wait_seconds: float
    approval_id: str
    approval_kind: str
    approval_tool: str
    read_file_step_count: int
    read_file_attempts: int
    http_fetch_step_count: int
    http_fetch_attempts: int
    write_file_step_count: int
    write_file_attempts: int
    report_existed_before_approval: bool
    report_existed_after_approval: bool
    report_size_bytes: int
    report_sha256: str
    write_receipt_recorded: bool
    lease_expired_event_recorded: bool
    replay_event_count: int
    replay_total_tokens: int
    replay_actual_models: tuple[str, ...]
    replay_final_output: str
    replay_provider_calls_delta: int
    replay_tool_steps_delta: int


@dataclass(frozen=True, slots=True)
class SceneLine:
    """One styled line inside a terminal scene."""

    text: str
    color: str = _COLOR_TEXT


@dataclass(frozen=True, slots=True)
class DemoScene:
    """One logical scene rendered across multiple consecutive GIF frames."""

    scene_index: int
    total_scenes: int
    badge: str
    badge_bg: str
    lines: tuple[SceneLine, ...]
    footer: str
    frame_count: int


@dataclass(frozen=True, slots=True)
class FrameSpec:
    """One expanded output frame specification."""

    frame_index: int
    total_frames: int
    elapsed_seconds: float
    scene: DemoScene


@dataclass(frozen=True, slots=True)
class GifMetadata:
    """Parsed metadata from a GIF87a/GIF89a byte stream."""

    header: bytes
    width: int
    height: int
    frame_count: int
    size_bytes: int


class _OllamaStubState:
    """Thread-safe state shared between the stub HTTP server and the drill driver."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.stub_port = 0
        self._lock = threading.Lock()
        self.chat_calls = 0
        self.fetch_attempts = 0
        self.fetch_inflight = threading.Event()
        self.release_fetch_attempt1 = threading.Event()

    def record_chat_call(self) -> int:
        with self._lock:
            self.chat_calls += 1
            return self.chat_calls

    def next_fetch_attempt(self) -> int:
        with self._lock:
            self.fetch_attempts += 1
            return self.fetch_attempts

    def get_chat_calls(self) -> int:
        with self._lock:
            return self.chat_calls


class _StubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], state: _OllamaStubState) -> None:
        self.stub_state = state
        super().__init__(server_address, _OllamaStubHandler)


class _OllamaStubHandler(BaseHTTPRequestHandler):
    server: _StubHTTPServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return None

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return None

    def do_GET(self) -> None:  # noqa: N802
        state = self.server.stub_state
        if self.path == "/api/tags":
            self._send_json(
                200,
                {"models": [{"name": state.model, "model": state.model}]},
            )
            return
        if self.path == "/demo/status":
            attempt = state.next_fetch_attempt()
            if attempt == 1:
                state.fetch_inflight.set()
                state.release_fetch_attempt1.wait(timeout=30.0)
                self._send_json(503, {"error": "daemon terminated by SIGKILL"})
                return
            self._send_json(
                200,
                {
                    "service": "polaris-local-demo",
                    "health": "healthy",
                    "recovered_attempt": attempt,
                },
            )
            return
        self._send_json(404, {"error": f"unsupported GET path {self.path}"})

    def do_POST(self) -> None:  # noqa: N802
        state = self.server.stub_state
        content_length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid json"})
            return

        if self.path == "/api/show":
            self._send_json(
                200,
                {
                    "capabilities": ["completion", "tools"],
                    "model_info": {"llama.context_length": 32768},
                },
            )
            return

        if self.path != "/api/chat":
            self._send_json(404, {"error": f"unsupported POST path {self.path}"})
            return

        state.record_chat_call()
        raw_messages = payload.get("messages", [])
        messages = [item for item in raw_messages if isinstance(item, dict)]
        tool_messages = [item for item in messages if item.get("role") == "tool"]

        if len(tool_messages) == 0:
            self._send_json(
                200,
                {
                    "model": state.model,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_read_inventory",
                                "function": {
                                    "name": "read_file",
                                    "arguments": {"path": "inventory.txt"},
                                },
                            },
                            {
                                "id": "call_fetch_status",
                                "function": {
                                    "name": "http_fetch",
                                    "arguments": {
                                        "url": f"http://127.0.0.1:{state.stub_port}/demo/status",
                                    },
                                },
                            },
                        ],
                    },
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 152,
                    "eval_count": 44,
                },
            )
            return

        if len(tool_messages) == 2:
            report_body = _build_report_from_tool_messages(tool_messages)
            self._send_json(
                200,
                {
                    "model": state.model,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_write_report",
                                "function": {
                                    "name": "write_file",
                                    "arguments": {
                                        "path": "report.md",
                                        "content": report_body,
                                    },
                                },
                            }
                        ],
                    },
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 236,
                    "eval_count": 58,
                },
            )
            return

        self._send_json(
            200,
            {
                "model": state.model,
                "message": {
                    "role": "assistant",
                    "content": (
                        "Inventory reused from inventory.txt, status recovered via "
                        "http_fetch, and report.md written after approval."
                    ),
                },
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 294,
                "eval_count": 28,
            },
        )


def _build_report_from_tool_messages(tool_messages: list[dict[str, Any]]) -> str:
    extracted = "service=polaris-local-demo"
    health = "healthy"
    for item in tool_messages:
        raw_content = item.get("content", "")
        if not isinstance(raw_content, str):
            continue
        try:
            parsed = json.loads(raw_content)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if item.get("name") == "read_file" and isinstance(parsed.get("content"), str):
            extracted = parsed["content"].strip()
        elif item.get("name") == "http_fetch" and isinstance(parsed.get("content"), str):
            try:
                status_json = json.loads(parsed["content"])
                if isinstance(status_json, dict) and isinstance(status_json.get("health"), str):
                    health = status_json["health"]
            except json.JSONDecodeError:
                pass
    lines = [line.strip() for line in extracted.splitlines() if line.strip()]
    bullets = "\n".join(f"- `{line}`" for line in lines)
    return (
        "# Polaris Inventory Report\n\n"
        f"Health: `{health}` (reused committed `read_file` after `SIGKILL`)\n\n"
        f"{bullets}\n"
    )


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clean_daemon_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("POLARIS_")
    }


def _start_daemon(
    config_path: Path,
    port: int,
    log_path: Path,
) -> tuple[subprocess.Popen[bytes], Any]:
    log_file = log_path.open("wb")
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "polaris.daemon.main",
                "--config",
                str(config_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env=_clean_daemon_env(),
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    except BaseException:
        log_file.close()
        raise
    return proc, log_file


def _stop_daemon(proc: subprocess.Popen[bytes] | None, log_file: Any | None) -> None:
    try:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
    finally:
        if log_file is not None:
            log_file.close()


def _read_log_tail(log_path: Path, max_chars: int = 1200) -> str:
    if not log_path.exists():
        return ""
    text = log_path.read_text(encoding="utf-8", errors="replace")
    return text[-max_chars:]


def _wait_for_health(
    base_url: str,
    proc: subprocess.Popen[bytes],
    log_path: Path,
    *,
    timeout: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout
    with httpx.Client(timeout=2.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = _read_log_tail(log_path)
                raise RuntimeError(
                    f"polarisd exited prematurely (rc={proc.returncode}):\n{tail}"
                )
            try:
                response = client.get(f"{base_url}/health")
                if response.status_code == 200 and response.json().get("status") == "ok":
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
    tail = _read_log_tail(log_path)
    raise TimeoutError(f"polarisd did not become healthy within {timeout:.1f}s:\n{tail}")


def _query_journal_readonly(
    journal_path: Path,
    query: str,
    params: tuple[object, ...] = (),
) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(journal_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _wait_for_run_status(
    client: httpx.Client,
    base_url: str,
    headers: dict[str, str],
    run_id: str,
    expected_status: str,
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_status = "unknown"
    while time.monotonic() < deadline:
        response = client.get(f"{base_url}/v1/runs/{run_id}", headers=headers)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("unexpected run response payload")
        last_status = str(data.get("status"))
        if last_status == expected_status:
            return data
        if last_status in {"failed", "cancelled"} and expected_status != last_status:
            timeline_resp = client.get(
                f"{base_url}/v1/runs/{run_id}/timeline", headers=headers
            )
            events_preview = (
                timeline_resp.text[-1200:] if timeline_resp.status_code == 200 else ""
            )
            raise RuntimeError(
                f"run {run_id} entered unexpected terminal status {last_status!r}; "
                f"timeline={events_preview}"
            )
        time.sleep(0.15)
    raise TimeoutError(
        f"run {run_id} stayed at {last_status!r} instead of {expected_status!r}"
    )


def _write_private_token(token_file: Path, token: str) -> None:
    token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, f"{token}\n".encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(token_file, 0o600)


def run_live_drill(*, verbose: bool = True) -> DrillResult:
    """Execute a genuine kill -9 crash recovery + approval gate + replay drill."""
    with tempfile.TemporaryDirectory(prefix="polaris-demo-") as raw_dir:
        root = Path(raw_dir).resolve()
        workspace = root / "workspace"
        data_dir = root / "data"
        workspace.mkdir(mode=0o700)
        data_dir.mkdir(mode=0o700)

        inventory_path = workspace / "inventory.txt"
        inventory_path.write_text(
            "service=polaris-local-demo\nregion=loopback-sandbox\nitems=3\n",
            encoding="utf-8",
        )

        api_token = secrets.token_urlsafe(32)
        token_file = data_dir / "api-token"
        _write_private_token(token_file, api_token)
        auth_headers = {"Authorization": f"Bearer {api_token}"}

        stub_state = _OllamaStubState(DEMO_MODEL)
        stub_server = _StubHTTPServer(("127.0.0.1", 0), stub_state)
        stub_port = int(stub_server.server_address[1])
        stub_state.stub_port = stub_port
        stub_thread = threading.Thread(
            target=stub_server.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        stub_thread.start()

        port1 = _pick_free_port()
        config_path = data_dir / "config.json"
        config_payload = {
            "data_dir": str(data_dir),
            "providers": {
                "ollama": {
                    "kind": "ollama",
                    "model": DEMO_MODEL,
                    "base_url": f"http://127.0.0.1:{stub_port}",
                    "timeout_seconds": 30.0,
                }
            },
            "tools": {
                "roots": [str(workspace)],
                "allow_private_http": True,
            },
            "daemon": {
                "host": "127.0.0.1",
                "port": port1,
                "token_file": str(token_file),
            },
            "memory": {"enabled": False, "tool_enabled": False},
            "scheduler": {"enabled": False},
            "offline": {"enabled": False},
        }
        config_path.write_text(
            json.dumps(config_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(config_path, 0o600)

        journal_path = data_dir / "journal.sqlite3"
        log1 = data_dir / "polarisd-1.log"
        log2 = data_dir / "polarisd-2.log"
        daemon1: subprocess.Popen[bytes] | None = None
        daemon1_log: Any | None = None
        daemon2: subprocess.Popen[bytes] | None = None
        daemon2_log: Any | None = None

        try:
            # 1. Boot polarisd #1 and verify loopback Ollama stub via /v1/providers/doctor.
            daemon1, daemon1_log = _start_daemon(config_path, port1, log1)
            pid1 = daemon1.pid
            url1 = f"http://127.0.0.1:{port1}"
            _wait_for_health(url1, daemon1, log1)
            if verbose:
                print(f"[1/6] polarisd #1 ready (pid={pid1})")

            with httpx.Client(timeout=15.0, trust_env=False) as client:
                doctor_resp = client.get(
                    f"{url1}/v1/providers/doctor", headers=auth_headers
                )
                doctor_resp.raise_for_status()
                doctor_data = doctor_resp.json()
                ollama_status = doctor_data.get("ollama", {})
                if not (ollama_status.get("ok") and ollama_status.get("tools")):
                    raise RuntimeError(f"provider doctor failed: {doctor_data!r}")

                # 2. Submit real single run; wait until read_file commits & http_fetch is in-flight.
                submit_resp = client.post(
                    f"{url1}/v1/runs/single",
                    headers=auth_headers,
                    json={
                        "prompt": (
                            "Read inventory.txt, check local status, and write report.md."
                        ),
                        "provider": "ollama",
                        "budget": {"call_limit": 8, "token_limit": 12000},
                        "allowed_tools": ["read_file", "http_fetch", "write_file"],
                    },
                )
                submit_resp.raise_for_status()
                run_id = str(submit_resp.json()["id"])

            if not stub_state.fetch_inflight.wait(timeout=15.0):
                raise TimeoutError("http_fetch request never reached loopback stub")

            pre_crash_steps = _query_journal_readonly(
                journal_path,
                "SELECT id, kind, name, status, attempt_count, lease_expires_at "
                "FROM steps WHERE run_id = ? ORDER BY sequence, created_at",
                (run_id,),
            )
            read_steps_before = [
                row
                for row in pre_crash_steps
                if row["kind"] == "tool" and row["name"] == "read_file"
            ]
            if len(read_steps_before) != 1 or read_steps_before[0]["status"] != "committed":
                raise AssertionError(
                    f"expected committed read_file before kill -9, got {read_steps_before!r}"
                )
            executing_fetch = [
                row
                for row in pre_crash_steps
                if row["kind"] == "tool"
                and row["name"] == "http_fetch"
                and row["status"] == "executing"
            ]
            if len(executing_fetch) != 1 or not executing_fetch[0]["lease_expires_at"]:
                raise AssertionError(
                    f"expected executing http_fetch step, got {pre_crash_steps!r}"
                )

            # 3. Real OS SIGKILL (kill -9) on live polarisd #1.
            os.kill(pid1, signal.SIGKILL)
            kill_rc = daemon1.wait(timeout=10.0)
            stub_state.release_fetch_attempt1.set()
            if daemon1_log is not None:
                daemon1_log.close()
                daemon1_log = None
            daemon1 = None
            if kill_rc != -signal.SIGKILL:
                raise AssertionError(f"expected returncode -9 from SIGKILL, got {kill_rc}")
            if verbose:
                print(f"[2/6] Sent real SIGKILL (kill -9) to polarisd pid={pid1} (rc={kill_rc})")

            # 4. Wait for the genuine 30s SQLite lease to expire (zero DB writes).
            lease_rows = _query_journal_readonly(
                journal_path,
                "SELECT lease_expires_at FROM steps "
                "WHERE run_id = ? AND kind = 'tool' AND name = 'http_fetch'",
                (run_id,),
            )
            lease_expires_at = str(lease_rows[0]["lease_expires_at"])
            expiry_dt = datetime.fromisoformat(lease_expires_at.replace("Z", "+00:00"))
            wait_seconds = max(0.0, (expiry_dt - datetime.now(UTC)).total_seconds() + 0.6)
            if verbose:
                print(
                    f"[3/6] Waiting {wait_seconds:.1f}s for real step lease expiry "
                    f"({lease_expires_at})..."
                )
            time.sleep(wait_seconds)

            # 5. Restart fresh polarisd #2 on the exact same config & journal.sqlite3.
            port2 = _pick_free_port()
            daemon2, daemon2_log = _start_daemon(config_path, port2, log2)
            pid2 = daemon2.pid
            url2 = f"http://127.0.0.1:{port2}"
            _wait_for_health(url2, daemon2, log2)
            if verbose:
                print(f"[3/6] polarisd #2 restarted (pid={pid2}) on same journal.sqlite3")

            with httpx.Client(timeout=15.0, trust_env=False) as client:
                _wait_for_run_status(client, url2, auth_headers, run_id, "paused")

                approvals_resp = client.get(
                    f"{url2}/v1/runs/{run_id}/approvals",
                    params={"pending": "true"},
                    headers=auth_headers,
                )
                approvals_resp.raise_for_status()
                pending_approvals = approvals_resp.json()
                if not isinstance(pending_approvals, list) or len(pending_approvals) != 1:
                    raise AssertionError(
                        f"expected 1 pending approval, got {pending_approvals!r}"
                    )
                approval = pending_approvals[0]
                approval_id = str(approval["id"])
                approval_kind = str(approval["kind"])
                approval_req = approval.get("request", {})
                approval_tool = (
                    str(approval_req.get("tool", "write_file"))
                    if isinstance(approval_req, dict)
                    else "write_file"
                )

                report_path = workspace / "report.md"
                report_existed_before = report_path.exists()
                if report_existed_before:
                    raise AssertionError("fail-closed violation: report.md existed before approval")
                if verbose:
                    print(
                        f"[4/6] Fail-closed gate paused run {run_id}; "
                        f"approval_id={approval_id} ({approval_tool})"
                    )

                # 6. Approve via real POST /v1/approvals/<approval_id> and wait for completion.
                decide_resp = client.post(
                    f"{url2}/v1/approvals/{approval_id}",
                    headers=auth_headers,
                    json={
                        "decision": "approved",
                        "decided_by": "cli",
                        "reason": "Reviewed report.md target inside workspace root",
                    },
                )
                decide_resp.raise_for_status()
                if decide_resp.json().get("status") != "approved":
                    raise AssertionError(f"approval did not commit: {decide_resp.json()!r}")

                _wait_for_run_status(client, url2, auth_headers, run_id, "completed")

                report_existed_after = report_path.exists()
                if not report_existed_after:
                    raise AssertionError("report.md was not written after approval")
                report_bytes = report_path.read_bytes()
                if b"polaris-local-demo" not in report_bytes:
                    raise AssertionError("report.md does not reflect inventory.txt contents")
                report_sha256 = hashlib.sha256(report_bytes).hexdigest()

                if verbose:
                    print(
                        f"[5/6] Approved & completed; report.md written "
                        f"({len(report_bytes)} bytes, sha256={report_sha256[:12]}...)"
                    )

                # 7. Verify zero-execution replay.
                provider_calls_before = stub_state.get_chat_calls()
                tool_steps_before = len(
                    _query_journal_readonly(
                        journal_path,
                        "SELECT id FROM steps WHERE run_id = ? AND kind = 'tool'",
                        (run_id,),
                    )
                )
                replay_resp = client.get(
                    f"{url2}/v1/runs/{run_id}/replay", headers=auth_headers
                )
                replay_resp.raise_for_status()
                replay_data = replay_resp.json()

                provider_calls_after = stub_state.get_chat_calls()
                tool_steps_after = len(
                    _query_journal_readonly(
                        journal_path,
                        "SELECT id FROM steps WHERE run_id = ? AND kind = 'tool'",
                        (run_id,),
                    )
                )

            provider_delta = provider_calls_after - provider_calls_before
            tool_delta = tool_steps_after - tool_steps_before
            if provider_delta != 0 or tool_delta != 0:
                raise AssertionError(
                    f"replay triggered execution: provider_delta={provider_delta}, "
                    f"tool_delta={tool_delta}"
                )

            # Final SQLite invariant verification.
            final_steps = _query_journal_readonly(
                journal_path,
                "SELECT id, kind, name, status, attempt_count "
                "FROM steps WHERE run_id = ? ORDER BY sequence, created_at",
                (run_id,),
            )
            read_steps = [
                row
                for row in final_steps
                if row["kind"] == "tool" and row["name"] == "read_file"
            ]
            fetch_steps = [
                row
                for row in final_steps
                if row["kind"] == "tool" and row["name"] == "http_fetch"
            ]
            write_steps = [
                row
                for row in final_steps
                if row["kind"] == "tool" and row["name"] == "write_file"
            ]
            if len(read_steps) != 1 or int(read_steps[0]["attempt_count"]) != 1:
                raise AssertionError(f"read_file was not reused once: {read_steps!r}")
            if len(fetch_steps) != 1 or int(fetch_steps[0]["attempt_count"]) != 2:
                raise AssertionError(
                    f"http_fetch did not recover cleanly after lease expiry: {fetch_steps!r}"
                )
            if len(write_steps) != 1 or int(write_steps[0]["attempt_count"]) != 1:
                raise AssertionError(f"write_file was not executed once: {write_steps!r}")

            receipts = _query_journal_readonly(
                journal_path,
                "SELECT id, step_id, idempotency_key FROM receipts WHERE run_id = ?",
                (run_id,),
            )
            write_receipt_recorded = any(
                row["step_id"] == write_steps[0]["id"] for row in receipts
            )
            if not write_receipt_recorded:
                raise AssertionError("missing durable receipt for reconcilable write_file step")

            event_types = {
                str(row["type"])
                for row in _query_journal_readonly(
                    journal_path,
                    "SELECT type FROM events WHERE run_id = ?",
                    (run_id,),
                )
            }
            lease_expired_recorded = "step.lease_expired" in event_types
            if not lease_expired_recorded:
                raise AssertionError("step.lease_expired event missing from journal")

            timeline = replay_data.get("timeline", [])
            usage = replay_data.get("provider_usage", {})
            actual_models = tuple(str(m) for m in replay_data.get("actual_models", ()))
            final_output = str(replay_data.get("final_output") or "")
            if not final_output or not timeline or DEMO_MODEL not in actual_models:
                raise AssertionError(f"incomplete replay payload: {replay_data!r}")

            if verbose:
                print(
                    f"[6/6] Replay verified: {len(timeline)} events, "
                    f"provider_delta={provider_delta}, tool_delta={tool_delta}"
                )

            result = DrillResult(
                model=DEMO_MODEL,
                daemon_pid_before=pid1,
                daemon_pid_after=pid2,
                kill_returncode=kill_rc,
                run_id=run_id,
                lease_expires_at=lease_expires_at,
                lease_wait_seconds=round(wait_seconds, 1),
                approval_id=approval_id,
                approval_kind=approval_kind,
                approval_tool=approval_tool,
                read_file_step_count=len(read_steps),
                read_file_attempts=int(read_steps[0]["attempt_count"]),
                http_fetch_step_count=len(fetch_steps),
                http_fetch_attempts=int(fetch_steps[0]["attempt_count"]),
                write_file_step_count=len(write_steps),
                write_file_attempts=int(write_steps[0]["attempt_count"]),
                report_existed_before_approval=report_existed_before,
                report_existed_after_approval=report_existed_after,
                report_size_bytes=len(report_bytes),
                report_sha256=report_sha256,
                write_receipt_recorded=write_receipt_recorded,
                lease_expired_event_recorded=lease_expired_recorded,
                replay_event_count=len(timeline),
                replay_total_tokens=int(usage.get("total_tokens", 0)),
                replay_actual_models=actual_models,
                replay_final_output=final_output,
                replay_provider_calls_delta=provider_delta,
                replay_tool_steps_delta=tool_delta,
            )

            # Defensive secret-leak check: token must never appear in any drill field.
            serialized = json.dumps(asdict(result), default=str)
            if api_token in serialized:
                raise AssertionError("API token leaked into DrillResult")
            return result
        finally:
            stub_state.release_fetch_attempt1.set()
            _stop_daemon(daemon1, daemon1_log)
            _stop_daemon(daemon2, daemon2_log)
            stub_server.shutdown()
            stub_server.server_close()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)] + "..."


def build_demo_scenes(result: DrillResult) -> tuple[DemoScene, ...]:
    """Build 6 crisp terminal scenes totaling 48 frames (24 s at 2 fps)."""
    short_run = f"{result.run_id[:16]}..."
    lease_short = result.lease_expires_at[:19].replace("T", " ") + "Z"
    final_preview = _truncate(result.replay_final_output, 56)
    models_str = json.dumps(list(result.replay_actual_models))

    scenes = (
        DemoScene(
            scene_index=1,
            total_scenes=6,
            badge="1/6 BOOT",
            badge_bg="0x1F6FEB",
            frame_count=7,
            footer="SQLite WAL commits read_file before crash window",
            lines=(
                SceneLine(
                    f"$ polarisd --config data/config.json   # pid={result.daemon_pid_before}",
                    _COLOR_CMD,
                ),
                SceneLine(
                    'GET /health -> 200 {"status":"ok"}  |  provider=ollama (loopback stub)',
                    _COLOR_OK,
                ),
                SceneLine(
                    f"GET /v1/providers/doctor -> ok=true, tools=true, model={result.model}",
                    _COLOR_MUTED,
                ),
                SceneLine("", _COLOR_TEXT),
                SceneLine(
                    '$ POST /v1/runs/single  "Read inventory.txt, check status, write report"',
                    _COLOR_CMD,
                ),
                SceneLine(f"run_id  : {result.run_id}", _COLOR_ACCENT),
                SceneLine("status  : running   |   budget: calls<=8, tokens<=12000", _COLOR_TEXT),
                SceneLine(
                    "step[0] : model  completion-0  -> COMMITTED  (read_file + http_fetch)",
                    _COLOR_OK,
                ),
                SceneLine(
                    "step[1] : tool   read_file     -> COMMITTED  "
                    f"(inventory.txt, attempts={result.read_file_attempts})",
                    _COLOR_OK,
                ),
                SceneLine(
                    "step[2] : tool   http_fetch    -> EXECUTING  (lease active, in-flight)",
                    _COLOR_WARN,
                ),
            ),
        ),
        DemoScene(
            scene_index=2,
            total_scenes=6,
            badge="2/6 KILL -9",
            badge_bg="0xDA3633",
            frame_count=8,
            footer="Hard SIGKILL mid-step: committed steps stay durable on disk",
            lines=(
                SceneLine(
                    f"$ kill -9 {result.daemon_pid_before}   # os.kill(pid, signal.SIGKILL)",
                    _COLOR_DANGER,
                ),
                SceneLine(
                    f"[SIGKILL] polarisd pid={result.daemon_pid_before} killed immediately "
                    f"(exit code = {result.kill_returncode})",
                    _COLOR_DANGER,
                ),
                SceneLine("", _COLOR_TEXT),
                SceneLine("SQLite journal.sqlite3 snapshot right after hard crash:", _COLOR_MUTED),
                SceneLine(f"  run   : {result.run_id}   status=running", _COLOR_TEXT),
                SceneLine(
                    f"  step  : read_file   status=committed   "
                    f"attempts={result.read_file_attempts}   (durable)",
                    _COLOR_OK,
                ),
                SceneLine(
                    "  step  : http_fetch  status=executing   lease_owner=agent-runtime",
                    _COLOR_WARN,
                ),
                SceneLine(
                    f"  lease : expires_at={lease_short}  "
                    f"(waited {result.lease_wait_seconds:.1f}s real lease)",
                    _COLOR_MUTED,
                ),
                SceneLine("", _COLOR_TEXT),
                SceneLine(
                    "[ok] Real 30s lease expired cleanly -- zero manual DB edits",
                    _COLOR_OK,
                ),
            ),
        ),
        DemoScene(
            scene_index=3,
            total_scenes=6,
            badge="3/6 RECOVER",
            badge_bg="0x238636",
            frame_count=8,
            footer="Committed read_file reused; mutating write_file paused fail-closed",
            lines=(
                SceneLine(
                    f"$ polarisd --config data/config.json   # pid={result.daemon_pid_after} "
                    "(restarted)",
                    _COLOR_CMD,
                ),
                SceneLine(
                    "[startup] journal.reclaim_expired_leases() -> step.lease_expired",
                    _COLOR_OK,
                ),
                SceneLine(f"[startup] auto-resumed run {result.run_id}", _COLOR_ACCENT),
                SceneLine("", _COLOR_TEXT),
                SceneLine("Committed-step reuse proof (SQLite steps table):", _COLOR_MUTED),
                SceneLine(
                    f"  read_file(inventory.txt) : steps={result.read_file_step_count}  "
                    f"attempts={result.read_file_attempts}  REUSED (0 re-calls)",
                    _COLOR_OK,
                ),
                SceneLine(
                    f"  http_fetch(/demo/status) : steps={result.http_fetch_step_count}  "
                    f"attempts={result.http_fetch_attempts}  RECLAIMED & COMMITTED",
                    _COLOR_OK,
                ),
                SceneLine(
                    "  completion-1             : COMMITTED  -> calls write_file(report.md)",
                    _COLOR_TEXT,
                ),
                SceneLine("", _COLOR_TEXT),
                SceneLine(
                    "[boundary] write_file(report.md) safety=reconcilable -> RUN PAUSED",
                    _COLOR_WARN,
                ),
            ),
        ),
        DemoScene(
            scene_index=4,
            total_scenes=6,
            badge="4/6 GATE",
            badge_bg="0x9E6A03",
            frame_count=8,
            footer="Fail-closed gate: zero writes execute before explicit approval",
            lines=(
                SceneLine(
                    f"$ GET /v1/runs/{short_run}/approvals?pending=true",
                    _COLOR_CMD,
                ),
                SceneLine(
                    "run.status    : paused   (fail-closed before filesystem mutation)",
                    _COLOR_WARN,
                ),
                SceneLine(f"approval_id   : {result.approval_id}", _COLOR_ACCENT),
                SceneLine(
                    f"tool / safety : {result.approval_tool} (reconcilable) -> path=report.md",
                    _COLOR_TEXT,
                ),
                SceneLine(
                    f"disk check    : report.md exists = {result.report_existed_before_approval}  "
                    "(blocked until decision)",
                    _COLOR_OK,
                ),
                SceneLine("", _COLOR_TEXT),
                SceneLine(
                    "Operator approval parity (same durable SQLite approval record):",
                    _COLOR_MUTED,
                ),
                SceneLine(f"  CLI      : polaris approve {result.approval_id}", _COLOR_CMD),
                SceneLine(f"  Telegram : /approve {result.approval_id}", _COLOR_CMD),
                SceneLine(
                    f"  HTTP API : POST /v1/approvals/{result.approval_id}",
                    _COLOR_MUTED,
                ),
            ),
        ),
        DemoScene(
            scene_index=5,
            total_scenes=6,
            badge="5/6 APPROVE",
            badge_bg="0x238636",
            frame_count=8,
            footer="Approved once, written once, receipt committed in SQLite WAL",
            lines=(
                SceneLine(f"$ POST /v1/approvals/{result.approval_id}", _COLOR_CMD),
                SceneLine('  {"decision": "approved", "decided_by": "cli"}', _COLOR_MUTED),
                SceneLine(
                    "[approved] durable approval recorded -> daemon auto-resumed run",
                    _COLOR_OK,
                ),
                SceneLine(
                    f"step[4] : tool   write_file    -> COMMITTED  "
                    f"(report.md, attempts={result.write_file_attempts})",
                    _COLOR_OK,
                ),
                SceneLine(
                    "receipt : durable idempotency receipt persisted for write_file",
                    _COLOR_MUTED,
                ),
                SceneLine(
                    "step[5] : model  completion-2  -> COMMITTED  (final summary)",
                    _COLOR_OK,
                ),
                SceneLine("", _COLOR_TEXT),
                SceneLine("run.status : completed", _COLOR_OK),
                SceneLine(
                    f"disk check : report.md exists = {result.report_existed_after_approval} "
                    f"({result.report_size_bytes} bytes, sha256={result.report_sha256[:12]}...)",
                    _COLOR_TEXT,
                ),
                SceneLine(
                    f"tool counts: read_file={result.read_file_step_count} (reused) | "
                    f"write_file={result.write_file_step_count} (post-approval only)",
                    _COLOR_ACCENT,
                ),
            ),
        ),
        DemoScene(
            scene_index=6,
            total_scenes=6,
            badge="6/6 REPLAY",
            badge_bg="0x1F6FEB",
            frame_count=9,
            footer="Replay reads committed SQLite journal only -- zero execution",
            lines=(
                SceneLine(f"$ GET /v1/runs/{short_run}/replay", _COLOR_CMD),
                SceneLine(f'final_output : "{final_preview}"', _COLOR_TEXT),
                SceneLine(
                    f"timeline     : {result.replay_event_count} immutable events "
                    "(incl. step.lease_expired)",
                    _COLOR_MUTED,
                ),
                SceneLine(
                    f"usage        : {result.replay_total_tokens} tokens  |  "
                    f"actual_models={models_str}",
                    _COLOR_MUTED,
                ),
                SceneLine(
                    f"replay proof : provider re-calls = {result.replay_provider_calls_delta}   "
                    f"|   tool re-calls = {result.replay_tool_steps_delta}",
                    _COLOR_OK,
                ),
                SceneLine("", _COLOR_TEXT),
                SceneLine("LIVE DRILL VERIFIED:", _COLOR_ACCENT),
                SceneLine(
                    f"  [PASS] Real kill -9 crash (pid {result.daemon_pid_before} -> "
                    f"restarted pid {result.daemon_pid_after})",
                    _COLOR_OK,
                ),
                SceneLine(
                    f"  [PASS] Committed read_file reused (steps={result.read_file_step_count}, "
                    f"attempts={result.read_file_attempts})",
                    _COLOR_OK,
                ),
                SceneLine(
                    f"  [PASS] Fail-closed pause -> approve -> "
                    f"write_file={result.write_file_step_count} -> 0-call replay",
                    _COLOR_OK,
                ),
            ),
        ),
    )

    total_frames = sum(scene.frame_count for scene in scenes)
    if not (MIN_FRAMES <= total_frames <= MAX_FRAMES):
        raise ValueError(
            f"total frame count {total_frames} outside [{MIN_FRAMES}, {MAX_FRAMES}]"
        )
    for scene in scenes:
        for line in scene.lines:
            if len(line.text) > MAX_LINE_CHARS:
                raise ValueError(
                    f"scene {scene.scene_index} line exceeds {MAX_LINE_CHARS} chars: "
                    f"{line.text!r}"
                )
    return scenes


def expand_frame_specs(
    scenes: Sequence[DemoScene], *, fps: int = DEFAULT_FPS
) -> list[FrameSpec]:
    """Expand scenes into individual per-frame render specifications."""
    if fps <= 0:
        raise ValueError("fps must be positive")
    total_frames = sum(scene.frame_count for scene in scenes)
    specs: list[FrameSpec] = []
    frame_index = 0
    for scene in scenes:
        for _ in range(scene.frame_count):
            specs.append(
                FrameSpec(
                    frame_index=frame_index,
                    total_frames=total_frames,
                    elapsed_seconds=round((frame_index + 1) / fps, 1),
                    scene=scene,
                )
            )
            frame_index += 1
    return specs


def parse_gif_metadata(path: Path) -> GifMetadata:
    """Parse GIF87a/GIF89a header, logical dimensions, and exact frame count."""
    data = path.read_bytes()
    size_bytes = len(data)
    if size_bytes < 13:
        raise ValueError("GIF file is truncated (fewer than 13 bytes)")
    header = data[:6]
    if header not in (b"GIF89a", b"GIF87a"):
        raise ValueError(f"invalid GIF header: {header!r}")
    width, height, packed = struct.unpack_from("<HHB", data, 6)
    pos = 13
    if packed & 0x80:
        gct_size = 3 * (1 << ((packed & 0x07) + 1))
        pos += gct_size

    frame_count = 0
    while pos < size_bytes:
        introducer = data[pos]
        pos += 1
        if introducer == 0x3B:  # Trailer
            break
        if introducer == 0x21:  # Extension block
            if pos >= size_bytes:
                raise ValueError("truncated GIF extension")
            pos += 1  # extension label
            while pos < size_bytes:
                sub_len = data[pos]
                pos += 1
                if sub_len == 0:
                    break
                pos += sub_len
        elif introducer == 0x2C:  # Image descriptor
            if pos + 9 > size_bytes:
                raise ValueError("truncated GIF image descriptor")
            img_packed = data[pos + 8]
            pos += 9
            if img_packed & 0x80:
                lct_size = 3 * (1 << ((img_packed & 0x07) + 1))
                pos += lct_size
            if pos >= size_bytes:
                raise ValueError("truncated GIF image LZW minimum code size")
            pos += 1  # LZW minimum code size
            while pos < size_bytes:
                sub_len = data[pos]
                pos += 1
                if sub_len == 0:
                    break
                pos += sub_len
            frame_count += 1
        else:
            raise ValueError(
                f"unexpected GIF block introducer 0x{introducer:02x} at offset {pos - 1}"
            )

    return GifMetadata(
        header=header,
        width=width,
        height=height,
        frame_count=frame_count,
        size_bytes=size_bytes,
    )


def _resolve_ffmpeg(override: Path | None = None) -> Path:
    if override is not None:
        if not override.is_file():
            raise FileNotFoundError(f"ffmpeg binary not found at {override}")
        return override
    discovered = shutil.which("ffmpeg")
    if discovered:
        return Path(discovered)
    homebrew = Path("/opt/homebrew/bin/ffmpeg")
    if homebrew.is_file():
        return homebrew
    raise FileNotFoundError("ffmpeg not found on PATH or at /opt/homebrew/bin/ffmpeg")


def _resolve_font(override: Path | None = None) -> Path:
    if override is not None:
        if not override.is_file():
            raise FileNotFoundError(f"font file not found at {override}")
        return override
    for candidate in _DEFAULT_FONT_CANDIDATES:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "no monospace font found; pass --font /path/to/monospace.ttf"
    )


def _escape_filter_path(path: Path) -> str:
    raw = str(path)
    return raw.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _render_scene_base_png(
    scene: DemoScene,
    output_png: Path,
    text_dir: Path,
    *,
    ffmpeg_bin: Path,
    font_file: Path,
) -> None:
    font_arg = _escape_filter_path(font_file)
    title_file = text_dir / f"scene_{scene.scene_index}_title.txt"
    title_file.write_text(
        "polaris-agent -- live kill -9 recovery & fail-closed approval",
        encoding="utf-8",
    )
    badge_file = text_dir / f"scene_{scene.scene_index}_badge.txt"
    badge_file.write_text(scene.badge, encoding="utf-8")
    footer_file = text_dir / f"scene_{scene.scene_index}_footer.txt"
    footer_file.write_text(scene.footer, encoding="utf-8")

    filters: list[str] = [
        # Terminal card border & interior
        f"drawbox=x=14:y=12:w=692:h=396:color={_BORDER}:t=fill",
        f"drawbox=x=15:y=13:w=690:h=394:color={_BG_CARD}:t=fill",
        # Title bar & bottom divider
        f"drawbox=x=15:y=13:w=690:h=32:color={_BG_BAR}:t=fill",
        f"drawbox=x=15:y=45:w=690:h=1:color={_BORDER}:t=fill",
        # Window controls
        "drawbox=x=28:y=24:w=10:h=10:color=0xFF5F56:t=fill",
        "drawbox=x=44:y=24:w=10:h=10:color=0xFFBD2E:t=fill",
        "drawbox=x=60:y=24:w=10:h=10:color=0x27C93F:t=fill",
        # Title text
        (
            f"drawtext=fontfile='{font_arg}':textfile='{_escape_filter_path(title_file)}'"
            ":fontsize=12:fontcolor=#C9D1D9:x=84:y=23"
        ),
        # Right-aligned phase badge pill
        f"drawbox=x=586:y=18:w=108:h=22:color={scene.badge_bg}:t=fill",
        (
            f"drawtext=fontfile='{font_arg}':textfile='{_escape_filter_path(badge_file)}'"
            ":fontsize=11:fontcolor=#FFFFFF:x=586+(108-tw)/2:y=23"
        ),
        # Footer bar, divider & progress track
        f"drawbox=x=15:y=368:w=690:h=1:color={_BORDER}:t=fill",
        f"drawbox=x=15:y=369:w=690:h=38:color={_BG_BAR}:t=fill",
        (
            f"drawtext=fontfile='{font_arg}':textfile='{_escape_filter_path(footer_file)}'"
            ":fontsize=11:fontcolor=#8B949E:x=28:y=383"
        ),
        f"drawbox=x=520:y=384:w=120:h=8:color={_BORDER}:t=fill",
    ]

    for idx, line in enumerate(scene.lines):
        if not line.text:
            continue
        line_file = text_dir / f"scene_{scene.scene_index}_line_{idx}.txt"
        line_file.write_text(line.text, encoding="utf-8")
        y_pos = 60 + idx * 28
        filters.append(
            f"drawtext=fontfile='{font_arg}':textfile='{_escape_filter_path(line_file)}'"
            f":fontsize=12:fontcolor={line.color}:x=28:y={y_pos}"
        )

    cmd = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={_BG_OUTER}:s={GIF_WIDTH}x{GIF_HEIGHT}:d=1",
        "-vf",
        ",".join(filters),
        "-frames:v",
        "1",
        str(output_png),
    ]
    subprocess.run(cmd, check=True)


def _render_frame_overlay_png(
    base_png: Path,
    frame: FrameSpec,
    output_png: Path,
    text_dir: Path,
    *,
    ffmpeg_bin: Path,
    font_file: Path,
) -> None:
    font_arg = _escape_filter_path(font_file)
    ratio = (frame.frame_index + 1) / frame.total_frames
    fill_width = max(3, min(120, int(round(120 * ratio))))
    timer_file = text_dir / f"timer_{frame.frame_index:03d}.txt"
    timer_file.write_text(f"{frame.elapsed_seconds:4.1f}s", encoding="utf-8")

    vf = (
        f"drawbox=x=520:y=384:w={fill_width}:h=8:color={frame.scene.badge_bg}:t=fill,"
        f"drawtext=fontfile='{font_arg}':textfile='{_escape_filter_path(timer_file)}'"
        ":fontsize=11:fontcolor=#C9D1D9:x=648:y=383"
    )
    cmd = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(base_png),
        "-vf",
        vf,
        "-frames:v",
        "1",
        str(output_png),
    ]
    subprocess.run(cmd, check=True)


def render_gif_from_scenes(
    scenes: Sequence[DemoScene],
    output_path: Path,
    *,
    fps: int = DEFAULT_FPS,
    font_path: Path | None = None,
    ffmpeg_path: Path | None = None,
) -> GifMetadata:
    """Render scenes as PNG frames in a temporary directory and encode directly to GIF."""
    ffmpeg_bin = _resolve_ffmpeg(ffmpeg_path)
    font_file = _resolve_font(font_path)
    frames = expand_frame_specs(scenes, fps=fps)
    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="polaris-gif-") as raw_tmp:
        tmpdir = Path(raw_tmp)
        text_dir = tmpdir / "text"
        text_dir.mkdir()

        scene_pngs: dict[int, Path] = {}
        for scene in scenes:
            base_png = tmpdir / f"scene_{scene.scene_index}.png"
            _render_scene_base_png(
                scene,
                base_png,
                text_dir,
                ffmpeg_bin=ffmpeg_bin,
                font_file=font_file,
            )
            scene_pngs[scene.scene_index] = base_png

        for frame in frames:
            frame_png = tmpdir / f"frame_{frame.frame_index:03d}.png"
            _render_frame_overlay_png(
                scene_pngs[frame.scene.scene_index],
                frame,
                frame_png,
                text_dir,
                ffmpeg_bin=ffmpeg_bin,
                font_file=font_file,
            )

        # Direct PNG -> GIF palettegen/paletteuse encode (no .mp4 ever created).
        encode_cmd = [
            str(ffmpeg_bin),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-framerate",
            str(fps),
            "-i",
            str(tmpdir / "frame_%03d.png"),
            "-filter_complex",
            (
                "[0:v]split[s0][s1];"
                "[s0]palettegen=max_colors=64:stats_mode=diff[p];"
                "[s1][p]paletteuse=dither=none:diff_mode=rectangle"
            ),
            "-loop",
            "0",
            str(output_path),
        ]
        subprocess.run(encode_cmd, check=True)

    meta = parse_gif_metadata(output_path)
    if meta.width > GIF_WIDTH:
        raise RuntimeError(f"GIF width {meta.width} exceeds {GIF_WIDTH}")
    if not (MIN_FRAMES <= meta.frame_count <= MAX_FRAMES):
        raise RuntimeError(
            f"GIF frame count {meta.frame_count} outside [{MIN_FRAMES}, {MAX_FRAMES}]"
        )
    if meta.size_bytes > MAX_GIF_BYTES:
        raise RuntimeError(
            f"GIF size {meta.size_bytes} bytes exceeds {MAX_GIF_BYTES} bytes"
        )
    return meta


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run a live Polaris kill -9 crash-recovery + fail-closed approval drill "
            "and render a compact terminal GIF directly via ffmpeg."
        )
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("docs/assets/crash-recovery-demo.gif"),
        help="Destination GIF path (default: docs/assets/crash-recovery-demo.gif).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help=(
            "Run the live crash-recovery + approval drill and assert invariants "
            "without writing a GIF."
        ),
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=DEFAULT_FPS,
        help=f"GIF playback framerate (default: {DEFAULT_FPS}).",
    )
    parser.add_argument(
        "--font",
        type=Path,
        default=None,
        help="Optional monospace font file path for ffmpeg drawtext.",
    )
    parser.add_argument(
        "--ffmpeg",
        type=Path,
        default=None,
        help="Optional ffmpeg executable path.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    result = run_live_drill(verbose=True)
    scenes = build_demo_scenes(result)

    if args.verify_only:
        total_frames = sum(scene.frame_count for scene in scenes)
        print(
            f"Verified live drill OK (run_id={result.run_id}, "
            f"approval_id={result.approval_id}, scenes={len(scenes)}, "
            f"planned_frames={total_frames})."
        )
        return 0

    meta = render_gif_from_scenes(
        scenes,
        args.output,
        fps=args.fps,
        font_path=args.font,
        ffmpeg_path=args.ffmpeg,
    )
    duration_s = meta.frame_count / args.fps
    print(
        f"Rendered {args.output}: {meta.width}x{meta.height}, "
        f"{meta.frame_count} frames ({duration_s:.1f}s @ {args.fps} fps), "
        f"{meta.size_bytes:,} bytes ({meta.size_bytes / 1024:.1f} KiB)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
