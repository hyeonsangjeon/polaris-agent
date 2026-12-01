"""Fail-closed lightweight stdio MCP client."""

from __future__ import annotations

import asyncio
import math
import os
import re
import signal
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from polaris.tools.registry import JsonValue, SafetyClass

from .protocol import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    McpCallResult,
    McpProtocolError,
    McpToolSpec,
    decode_message,
    encode_message,
    make_notification,
    make_request,
    read_frame,
    to_json_object,
)

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_DEFAULT_MINIMAL_POSIX_PATH = "/usr/local/bin:/usr/bin:/bin"
_STDERR_BUFFER_LIMIT = 4096
_MAX_TOOL_LIST_PAGES = 100
_TERMINATE_GRACE_SECONDS = 1.0


def _minimal_path() -> str:
    return _DEFAULT_MINIMAL_POSIX_PATH if os.name == "posix" else os.defpath


def build_scrubbed_env(
    env_allowlist: Sequence[str],
    *,
    parent_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a scrubbed child environment with minimal PATH plus allowlisted parent vars."""
    source = os.environ if parent_env is None else parent_env
    env: dict[str, str] = {"PATH": _minimal_path()}
    for name in env_allowlist:
        if name in source:
            env[name] = source[name]
    return env


@dataclass(frozen=True, slots=True)
class McpStdioClientConfig:
    """Configuration for a stdio-spawned MCP server subprocess."""

    name: str
    command: tuple[str, ...]
    env_allowlist: tuple[str, ...] = ()
    cwd: Path | None = None
    timeout_seconds: float = 30.0
    default_safety_class: SafetyClass = SafetyClass.OPAQUE_SIDE_EFFECT
    tool_safety_overrides: Mapping[str, SafetyClass] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _SERVER_NAME_RE.fullmatch(self.name):
            raise ValueError(
                "McpStdioClientConfig.name must start with an alphanumeric character and "
                "contain only ASCII letters, digits, '_', or '-'"
            )
        if isinstance(self.command, (str, bytes)) or not isinstance(self.command, Sequence):
            raise TypeError("McpStdioClientConfig.command must be a non-empty tuple of strings")
        normalized_command = tuple(self.command)
        if not normalized_command or any(
            not isinstance(part, str) or not part or "\x00" in part for part in normalized_command
        ):
            raise ValueError(
                "McpStdioClientConfig.command must contain non-empty strings without NUL"
            )
        object.__setattr__(self, "command", normalized_command)

        if isinstance(self.env_allowlist, (str, bytes)) or not isinstance(
            self.env_allowlist, Sequence
        ):
            raise TypeError("McpStdioClientConfig.env_allowlist must be a tuple of env var names")
        normalized_allowlist = tuple(self.env_allowlist)
        for env_name in normalized_allowlist:
            if (
                not isinstance(env_name, str)
                or not env_name
                or "=" in env_name
                or "\x00" in env_name
                or env_name.strip() != env_name
            ):
                raise ValueError(
                    "McpStdioClientConfig.env_allowlist must contain only env var names "
                    "(never inline KEY=VALUE secrets)"
                )
        object.__setattr__(self, "env_allowlist", normalized_allowlist)

        if self.cwd is not None and not isinstance(self.cwd, Path):
            raise TypeError("McpStdioClientConfig.cwd must be a Path or None")

        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(float(self.timeout_seconds))
            or float(self.timeout_seconds) <= 0
        ):
            raise ValueError(
                "McpStdioClientConfig.timeout_seconds must be a positive finite number"
            )
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))

        if not isinstance(self.default_safety_class, SafetyClass):
            raise TypeError("McpStdioClientConfig.default_safety_class must be a SafetyClass")

        if not isinstance(self.tool_safety_overrides, Mapping):
            raise TypeError("McpStdioClientConfig.tool_safety_overrides must be a mapping")
        copied_overrides: dict[str, SafetyClass] = {}
        for tool_name, safety in self.tool_safety_overrides.items():
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise ValueError("tool_safety_overrides keys must be non-empty strings")
            if not isinstance(safety, SafetyClass):
                raise TypeError("tool_safety_overrides values must be SafetyClass")
            copied_overrides[tool_name] = safety
        object.__setattr__(self, "tool_safety_overrides", MappingProxyType(copied_overrides))


class McpStdioClient:
    """Async newline-delimited JSON-RPC 2.0 client over stdio subprocess pipes."""

    def __init__(
        self,
        config: McpStdioClientConfig,
        *,
        parent_env: Mapping[str, str] | None = None,
        client_name: str = "polaris-agent",
        client_version: str = "0.3.0-beta",
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        if not isinstance(config, McpStdioClientConfig):
            raise TypeError("config must be an McpStdioClientConfig")
        if max_frame_bytes <= 0:
            raise ValueError("max_frame_bytes must be positive")
        self._config = config
        self._parent_env = dict(parent_env) if parent_env is not None else None
        self._client_name = client_name
        self._client_version = client_version
        self._max_frame_bytes = max_frame_bytes
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._next_id = 0
        self._initialized = False
        self._server_info: Mapping[str, JsonValue] = MappingProxyType({})
        self._server_capabilities: Mapping[str, JsonValue] = MappingProxyType({})

    @property
    def config(self) -> McpStdioClientConfig:
        return self._config

    @property
    def name(self) -> str:
        return self._config.name

    @property
    def pid(self) -> int | None:
        return None if self._process is None else self._process.pid

    @property
    def is_running(self) -> bool:
        return (
            self._process is not None
            and self._process.returncode is None
            and self._initialized
        )

    @property
    def server_info(self) -> Mapping[str, JsonValue]:
        return self._server_info

    @property
    def server_capabilities(self) -> Mapping[str, JsonValue]:
        return self._server_capabilities

    async def __aenter__(self) -> McpStdioClient:
        await self.start()
        return self

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        await self.close()

    async def start(self) -> None:
        """Spawn the stdio subprocess and complete the MCP initialize handshake."""
        async with self._lock:
            if self.is_running:
                return
            await self._cleanup_locked()
            env = build_scrubbed_env(
                self._config.env_allowlist,
                parent_env=self._parent_env,
            )
            try:
                process = await asyncio.create_subprocess_exec(
                    *self._config.command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=self._config.cwd,
                    env=env,
                    start_new_session=(os.name == "posix"),
                    limit=max(self._max_frame_bytes + 1, 65536),
                )
            except OSError as exc:
                raise McpProtocolError(
                    f"failed to start MCP server {self.name!r}: {exc}"
                ) from exc

            self._process = process
            self._stderr_tail.clear()
            if process.stderr is not None:
                self._stderr_task = asyncio.create_task(
                    self._drain_stderr(process.stderr),
                    name=f"mcp-stderr-{self.name}",
                )

            try:
                result = await self._request_locked(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {
                            "name": self._client_name,
                            "version": self._client_version,
                        },
                    },
                )
                if not isinstance(result, Mapping):
                    raise McpProtocolError(
                        f"MCP server {self.name!r} returned non-object initialize result"
                    )
                raw_info = result.get("serverInfo")
                raw_caps = result.get("capabilities")
                self._server_info = (
                    MappingProxyType(dict(raw_info))
                    if isinstance(raw_info, Mapping)
                    else MappingProxyType({})
                )
                self._server_capabilities = (
                    MappingProxyType(dict(raw_caps))
                    if isinstance(raw_caps, Mapping)
                    else MappingProxyType({})
                )
                await self._send_notification_locked("notifications/initialized", None)
                self._initialized = True
            except BaseException:
                await self._cleanup_locked()
                raise

    async def close(self) -> None:
        """Terminate the MCP subprocess group cleanly and release all resources."""
        async with self._lock:
            await self._cleanup_locked()

    async def ping(self) -> None:
        """Verify liveness of the connected MCP server."""
        async with self._lock:
            self._require_ready_locked()
            await self._request_locked("ping", None)

    async def list_tools(self) -> tuple[McpToolSpec, ...]:
        """Discover all tools advertised by the MCP server."""
        async with self._lock:
            self._require_ready_locked()
            specs: list[McpToolSpec] = []
            seen_names: set[str] = set()
            cursor: str | None = None
            for _ in range(_MAX_TOOL_LIST_PAGES):
                params = None if cursor is None else {"cursor": cursor}
                result = await self._request_locked("tools/list", params)
                if not isinstance(result, Mapping):
                    raise McpProtocolError(
                        f"MCP server {self.name!r} tools/list returned non-object result"
                    )
                raw_tools = result.get("tools")
                if not isinstance(raw_tools, list):
                    raise McpProtocolError(
                        f"MCP server {self.name!r} tools/list missing 'tools' array"
                    )
                for raw_tool in raw_tools:
                    if not isinstance(raw_tool, Mapping):
                        raise McpProtocolError(
                            f"MCP server {self.name!r} tools/list item must be an object"
                        )
                    spec = McpToolSpec.from_mcp(raw_tool)
                    if spec.name in seen_names:
                        raise McpProtocolError(
                            f"MCP server {self.name!r} advertised duplicate tool {spec.name!r}"
                        )
                    seen_names.add(spec.name)
                    specs.append(spec)
                next_cursor = result.get("nextCursor")
                if next_cursor is None or next_cursor == "":
                    return tuple(specs)
                if not isinstance(next_cursor, str):
                    raise McpProtocolError(
                        f"MCP server {self.name!r} tools/list nextCursor must be a string"
                    )
                cursor = next_cursor
            raise McpProtocolError(
                f"MCP server {self.name!r} exceeded maximum tools/list pagination depth"
            )

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> McpCallResult:
        """Invoke a remote MCP tool and return its normalized result."""
        if not isinstance(name, str) or not name.strip():
            raise McpProtocolError("tool name must be a non-empty string")
        normalized_args = (
            {} if arguments is None else to_json_object(arguments, "tool arguments")
        )
        async with self._lock:
            self._require_ready_locked()
            result = await self._request_locked(
                "tools/call",
                {"name": name, "arguments": normalized_args},
            )
            if not isinstance(result, Mapping):
                raise McpProtocolError(
                    f"MCP server {self.name!r} tools/call returned non-object result"
                )
            return McpCallResult.from_mcp(result)

    def _require_ready_locked(self) -> None:
        if not self.is_running:
            raise McpProtocolError(f"MCP client {self.name!r} is not running")

    def _next_request_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _send_frame_locked(self, frame: bytes, deadline: float) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise McpProtocolError(f"MCP server {self.name!r} stdin is closed")
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError("MCP write deadline exceeded")
        try:
            process.stdin.write(frame)
            await asyncio.wait_for(process.stdin.drain(), timeout=remaining)
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            await self._cleanup_locked()
            raise McpProtocolError(
                f"MCP server {self.name!r} pipe write failed: {exc}"
            ) from exc

    async def _send_notification_locked(
        self,
        method: str,
        params: Mapping[str, Any] | None,
    ) -> None:
        frame = encode_message(
            make_notification(method, params),
            max_bytes=self._max_frame_bytes,
        )
        deadline = asyncio.get_running_loop().time() + self._config.timeout_seconds
        try:
            await self._send_frame_locked(frame, deadline)
        except TimeoutError as exc:
            await self._cleanup_locked()
            raise McpProtocolError(
                f"MCP notification {method!r} to {self.name!r} timed out"
            ) from exc

    async def _request_locked(
        self,
        method: str,
        params: Mapping[str, Any] | None,
    ) -> JsonValue:
        process = self._process
        if process is None or process.stdout is None or process.stdin is None:
            raise McpProtocolError(f"MCP server {self.name!r} process is not attached")

        request_id = self._next_request_id()
        frame = encode_message(
            make_request(request_id, method, params),
            max_bytes=self._max_frame_bytes,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.timeout_seconds

        try:
            await self._send_frame_locked(frame, deadline)
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError("MCP request deadline exceeded")
                raw_line = await asyncio.wait_for(
                    read_frame(process.stdout, max_bytes=self._max_frame_bytes),
                    timeout=remaining,
                )
                if raw_line is None:
                    await self._cleanup_locked()
                    raise McpProtocolError(
                        f"MCP server {self.name!r} closed stdout unexpectedly during {method!r}"
                    )
                if not raw_line.strip():
                    continue
                message = decode_message(raw_line, max_bytes=self._max_frame_bytes)
                # Ignore server-initiated notifications while awaiting our response.
                if "method" in message and "id" not in message:
                    continue
                if message.get("id") != request_id:
                    await self._cleanup_locked()
                    raise McpProtocolError(
                        f"MCP server {self.name!r} returned mismatched id "
                        f"{message.get('id')!r} (expected {request_id!r})"
                    )
                if "error" in message:
                    err = message["error"]
                    assert isinstance(err, dict)
                    err_code = err["code"]
                    err_msg = err["message"]
                    err_data = err.get("data")
                    assert isinstance(err_code, int)
                    assert isinstance(err_msg, str)
                    raise McpProtocolError(
                        f"MCP server {self.name!r} RPC error ({err_code}): {err_msg}",
                        code=err_code,
                        data=err_data,
                    )
                if "result" in message:
                    return message["result"]
                await self._cleanup_locked()
                raise McpProtocolError(
                    f"MCP server {self.name!r} returned invalid response without result or error"
                )
        except asyncio.CancelledError:
            # Fail closed on cancellation: tear down the subprocess so an in-flight
            # response cannot desynchronize future JSON-RPC turns on a reused pipe.
            with suppress(Exception):
                await asyncio.shield(self._cleanup_locked())
            raise
        except TimeoutError as exc:
            # Fail closed on timeout: terminate the wedged process so late responses
            # cannot desynchronize future calls or leak orphan child processes.
            await self._cleanup_locked()
            raise McpProtocolError(
                f"MCP request {method!r} to {self.name!r} timed out after "
                f"{self._config.timeout_seconds:g}s"
            ) from exc

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        while True:
            chunk = await stream.read(1024)
            if not chunk:
                return
            self._stderr_tail.extend(chunk)
            if len(self._stderr_tail) > _STDERR_BUFFER_LIMIT:
                del self._stderr_tail[: len(self._stderr_tail) - _STDERR_BUFFER_LIMIT]

    async def _cleanup_locked(self) -> None:
        self._initialized = False
        self._server_info = MappingProxyType({})
        self._server_capabilities = MappingProxyType({})
        process = self._process
        self._process = None
        stderr_task = self._stderr_task
        self._stderr_task = None

        if process is not None:
            if process.stdin is not None and not process.stdin.is_closing():
                with suppress(OSError):
                    process.stdin.close()
            await self._terminate_process_group(process)

        if stderr_task is not None:
            stderr_task.cancel()
            with suppress(asyncio.CancelledError):
                await stderr_task

    @staticmethod
    async def _terminate_process_group(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        with suppress(ProcessLookupError, OSError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=_TERMINATE_GRACE_SECONDS)
            return
        except TimeoutError:
            pass
        with suppress(ProcessLookupError, OSError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        await process.wait()
