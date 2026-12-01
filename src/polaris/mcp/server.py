"""Fail-closed stdio JSON-RPC 2.0 MCP server exposing Polaris durable service."""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from polaris.journal import ApprovalRecord, RunRecord, RunStatus
from polaris.tools.registry import JsonValue

if TYPE_CHECKING:
    from polaris.service import AgentService

from .protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    MAX_FRAME_BYTES,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    McpProtocolError,
    McpToolSpec,
    decode_message,
    encode_message,
    make_error,
    make_response,
    read_frame,
    to_json_value,
)

SkillListCallback = Callable[
    [],
    Sequence[Mapping[str, Any]] | Awaitable[Sequence[Mapping[str, Any]]],
]

_DEFAULT_RUN_LIMIT = 20
_MAX_RUN_LIMIT = 200


class _InvalidToolArgumentsError(ValueError):
    """Raised when MCP tools/call arguments fail schema validation."""


def _serialize_approval(record: ApprovalRecord) -> dict[str, JsonValue]:
    return {
        "id": record.id,
        "run_id": record.run_id,
        "step_id": record.step_id,
        "kind": record.kind,
        "status": record.status,
        "decision": record.decision,
        "decided_by": record.decided_by,
        "decision_reason": record.decision_reason,
        "created_at": record.created_at,
        "decided_at": record.decided_at,
        "request": to_json_value(record.request, "approval.request"),
    }


def _serialize_run_summary(record: RunRecord) -> dict[str, JsonValue]:
    return {
        "id": record.id,
        "mode": record.mode,
        "status": record.status.value,
        "parent_run_id": record.parent_run_id,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _require_non_empty_str(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _InvalidToolArgumentsError(f"argument {key!r} must be a non-empty string")
    return value.strip()


def _optional_non_empty_str(arguments: Mapping[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _InvalidToolArgumentsError(f"argument {key!r} must be a non-empty string")
    return value.strip()


def _optional_bool(arguments: Mapping[str, Any], key: str, default: bool) -> bool:
    if key not in arguments or arguments[key] is None:
        return default
    value = arguments[key]
    if not isinstance(value, bool):
        raise _InvalidToolArgumentsError(f"argument {key!r} must be a boolean")
    return value


def _optional_positive_int(
    arguments: Mapping[str, Any],
    key: str,
    default: int,
    *,
    maximum: int,
) -> int:
    if key not in arguments or arguments[key] is None:
        return default
    value: object = arguments[key]
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > maximum:
        raise _InvalidToolArgumentsError(
            f"argument {key!r} must be an integer between 1 and {maximum}"
        )
    return value


class PolarisMcpServer:
    """Expose Polaris AgentService over stdio JSON-RPC 2.0 MCP framing.

    Fail-closed by default:
    - ``polaris_decide_approval`` is omitted and rejected unless ``allow_approvals=True``.
    - ``polaris_submit_run`` executes through ``AgentService`` so Polaris's durable
      approval policy pauses any mutating or opaque side-effect tool step.
    - Never writes stray logs or secrets to stdout.
    """

    def __init__(
        self,
        service: AgentService,
        *,
        allow_approvals: bool = False,
        list_skills: SkillListCallback | None = None,
        server_name: str = "polaris-agent",
        server_version: str = "0.3.0-beta",
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        from polaris.service import AgentService as _AgentService

        if not isinstance(service, _AgentService):
            raise TypeError("service must be an AgentService")
        if not isinstance(allow_approvals, bool):
            raise TypeError("allow_approvals must be a boolean")
        if max_frame_bytes <= 0:
            raise ValueError("max_frame_bytes must be positive")
        self._service = service
        self._allow_approvals = allow_approvals
        self._list_skills = list_skills
        self._server_name = server_name
        self._server_version = server_version
        self._max_frame_bytes = max_frame_bytes
        self._initialized = False

    @property
    def allow_approvals(self) -> bool:
        return self._allow_approvals

    def tool_specs(self) -> tuple[McpToolSpec, ...]:
        """Return the MCP tool specifications currently enabled on this server."""
        specs: list[McpToolSpec] = [
            McpToolSpec(
                name="polaris_list_runs",
                description="List recent durable Polaris runs from the SQLite journal (read-only).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": [status.value for status in RunStatus],
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_RUN_LIMIT,
                            "default": _DEFAULT_RUN_LIMIT,
                        },
                    },
                    "additionalProperties": False,
                },
            ),
            McpToolSpec(
                name="polaris_get_run",
                description=(
                    "Inspect one durable Polaris run: status, event count, and pending approvals "
                    "(read-only)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "minLength": 1},
                    },
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
            ),
            McpToolSpec(
                name="polaris_list_approvals",
                description=(
                    "List pending Polaris approvals for a specific run or globally (read-only)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "minLength": 1},
                    },
                    "additionalProperties": False,
                },
            ),
            McpToolSpec(
                name="polaris_submit_run",
                description=(
                    "Create and execute a durable Polaris run through AgentService. "
                    "Mutating or opaque tools pause at Polaris's approval boundary."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string", "minLength": 1},
                        "provider": {"type": "string", "minLength": 1},
                        "profile_id": {"type": "string", "minLength": 1},
                        "subject_key": {"type": "string", "minLength": 1},
                        "external_key": {"type": "string", "minLength": 1},
                        "wait": {"type": "boolean", "default": True},
                    },
                    "required": ["prompt"],
                    "additionalProperties": False,
                },
            ),
        ]
        if self._allow_approvals:
            specs.append(
                McpToolSpec(
                    name="polaris_decide_approval",
                    description=(
                        "Approve or reject a pending Polaris approval and resume the run "
                        "(opt-in only)."
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "approval_id": {"type": "string", "minLength": 1},
                            "approved": {"type": "boolean"},
                            "decided_by": {"type": "string", "minLength": 1},
                            "reason": {"type": "string"},
                            "wait": {"type": "boolean", "default": True},
                        },
                        "required": ["approval_id", "approved"],
                        "additionalProperties": False,
                    },
                )
            )
        if self._list_skills is not None:
            specs.append(
                McpToolSpec(
                    name="polaris_list_skills",
                    description="List registered Polaris skills (read-only).",
                    input_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                )
            )
        return tuple(specs)

    async def handle_message(self, message: Mapping[str, Any]) -> dict[str, JsonValue] | None:
        """Process one decoded JSON-RPC 2.0 message and return a response or None."""
        if not isinstance(message, Mapping):
            return make_error(None, INVALID_REQUEST, "JSON-RPC message must be a JSON object")

        raw_id = message.get("id")
        has_id = "id" in message
        request_id: int | str | None = None
        if has_id:
            if isinstance(raw_id, bool) or (
                raw_id is not None and not isinstance(raw_id, (int, str))
            ):
                return make_error(None, INVALID_REQUEST, "JSON-RPC id must be a string or integer")
            request_id = raw_id

        if message.get("jsonrpc") != "2.0":
            return make_error(request_id, INVALID_REQUEST, "jsonrpc must be '2.0'")

        method = message.get("method")
        if not isinstance(method, str) or not method.strip():
            return make_error(request_id, INVALID_REQUEST, "method must be a non-empty string")

        params = message.get("params")
        if params is not None and not isinstance(params, Mapping):
            if not has_id:
                return None
            return make_error(request_id, INVALID_PARAMS, "params must be a JSON object")

        if method == "notifications/initialized":
            self._initialized = True
            return None if not has_id else make_response(request_id, {})

        if not has_id:
            # Per JSON-RPC 2.0, notifications without an id never receive a response.
            return None

        if method == "initialize":
            return make_response(
                request_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": self._server_name,
                        "version": self._server_version,
                    },
                },
            )

        if method == "ping":
            return make_response(request_id, {})

        if method == "tools/list":
            return make_response(
                request_id,
                {"tools": [spec.to_mcp_dict() for spec in self.tool_specs()]},
            )

        if method == "tools/call":
            return await self._handle_tools_call(request_id, params or {})

        return make_error(request_id, METHOD_NOT_FOUND, f"unknown method: {method!r}")

    async def _handle_tools_call(
        self,
        request_id: int | str | None,
        params: Mapping[str, Any],
    ) -> dict[str, JsonValue]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return make_error(request_id, INVALID_PARAMS, "tools/call requires non-empty 'name'")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, Mapping):
            return make_error(
                request_id,
                INVALID_PARAMS,
                "tools/call 'arguments' must be a JSON object",
            )

        handlers: dict[str, Callable[[Mapping[str, Any]], Awaitable[dict[str, JsonValue]]]] = {
            "polaris_list_runs": self._tool_list_runs,
            "polaris_get_run": self._tool_get_run,
            "polaris_list_approvals": self._tool_list_approvals,
            "polaris_submit_run": self._tool_submit_run,
        }
        if self._allow_approvals:
            handlers["polaris_decide_approval"] = self._tool_decide_approval
        if self._list_skills is not None:
            handlers["polaris_list_skills"] = self._tool_list_skills

        handler = handlers.get(tool_name)
        if handler is None:
            return make_error(request_id, INVALID_PARAMS, f"unknown tool: {tool_name!r}")

        try:
            payload = await handler(arguments)
        except _InvalidToolArgumentsError as exc:
            return make_error(request_id, INVALID_PARAMS, str(exc))
        except Exception as exc:
            error_payload: dict[str, JsonValue] = {
                "error": type(exc).__name__,
                "message": str(exc),
            }
            return make_response(
                request_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                error_payload,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                        }
                    ],
                    "isError": True,
                },
            )

        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return make_response(
            request_id,
            {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            },
        )

    async def _tool_list_runs(self, arguments: Mapping[str, Any]) -> dict[str, JsonValue]:
        status = _optional_non_empty_str(arguments, "status")
        limit = _optional_positive_int(
            arguments,
            "limit",
            _DEFAULT_RUN_LIMIT,
            maximum=_MAX_RUN_LIMIT,
        )
        runs = self._service.list_runs(status=status)
        recent = list(reversed(runs))[:limit]
        return {
            "runs": [_serialize_run_summary(run) for run in recent],
            "total": len(runs),
        }

    def _attach_final_output(self, run: RunRecord, payload: dict[str, JsonValue]) -> None:
        if run.status is RunStatus.COMPLETED and run.mode == "single":
            replay = self._service.replay(run.id)
            final_output = getattr(replay, "final_output", None)
            if isinstance(final_output, str):
                payload["final_output"] = final_output

    async def _tool_get_run(self, arguments: Mapping[str, Any]) -> dict[str, JsonValue]:
        run_id = _require_non_empty_str(arguments, "run_id")
        run = self._service.get(run_id)
        events = self._service.timeline(run_id)
        pending = self._service.approvals(run_id, pending_only=True)
        result: dict[str, JsonValue] = {
            **_serialize_run_summary(run),
            "events_count": len(events),
            "pending_approvals": [_serialize_approval(item) for item in pending],
        }
        self._attach_final_output(run, result)
        return result

    async def _tool_list_approvals(self, arguments: Mapping[str, Any]) -> dict[str, JsonValue]:
        run_id = _optional_non_empty_str(arguments, "run_id")
        if run_id is not None:
            approvals = self._service.approvals(run_id, pending_only=True)
        else:
            approvals = self._service.journal.list_pending_approvals(None)
        return {
            "approvals": [_serialize_approval(item) for item in approvals],
            "count": len(approvals),
        }

    async def _tool_submit_run(self, arguments: Mapping[str, Any]) -> dict[str, JsonValue]:
        prompt = _require_non_empty_str(arguments, "prompt")
        provider = _optional_non_empty_str(arguments, "provider")
        profile_id = _optional_non_empty_str(arguments, "profile_id")
        subject_key = _optional_non_empty_str(arguments, "subject_key")
        external_key = _optional_non_empty_str(arguments, "external_key")
        wait = _optional_bool(arguments, "wait", True)

        run = await self._service.submit_single(
            prompt,
            provider=provider,
            schedule=True,
            profile_id=profile_id,
            subject_key=subject_key,
            external_key=external_key,
        )
        if wait:
            await self._await_run_task(run.id)

        current = self._service.get(run.id)
        events = self._service.timeline(run.id)
        pending = self._service.approvals(run.id, pending_only=True)
        result: dict[str, JsonValue] = {
            "run_id": current.id,
            "status": current.status.value,
            "events_count": len(events),
            "pending_approvals": [_serialize_approval(item) for item in pending],
        }
        self._attach_final_output(current, result)
        return result

    async def _tool_decide_approval(self, arguments: Mapping[str, Any]) -> dict[str, JsonValue]:
        if not self._allow_approvals:
            raise _InvalidToolArgumentsError("approvals are disabled on this MCP server")
        approval_id = _require_non_empty_str(arguments, "approval_id")
        approved = arguments.get("approved")
        if not isinstance(approved, bool):
            raise _InvalidToolArgumentsError("argument 'approved' must be a boolean")
        decided_by = _optional_non_empty_str(arguments, "decided_by") or "mcp-operator"
        reason_val = arguments.get("reason")
        if reason_val is not None and not isinstance(reason_val, str):
            raise _InvalidToolArgumentsError("argument 'reason' must be a string")
        wait = _optional_bool(arguments, "wait", True)

        approval = await self._service.decide_approval(
            approval_id,
            approved,
            decided_by=decided_by,
            reason=reason_val,
            schedule=True,
        )
        if wait:
            await self._await_run_task(approval.run_id)

        run = self._service.get(approval.run_id)
        return {
            "approval": _serialize_approval(approval),
            "run_id": run.id,
            "run_status": run.status.value,
        }

    async def _tool_list_skills(self, arguments: Mapping[str, Any]) -> dict[str, JsonValue]:
        if arguments:
            raise _InvalidToolArgumentsError("polaris_list_skills takes no arguments")
        assert self._list_skills is not None
        raw = self._list_skills()
        items = await raw if inspect.isawaitable(raw) else raw
        skills = [to_json_value(item, "skill") for item in items]
        return {"skills": skills, "count": len(skills)}

    async def _await_run_task(self, run_id: str) -> None:
        tasks = getattr(self._service, "_tasks", None)
        if not isinstance(tasks, Mapping):
            return
        task = tasks.get(run_id)
        if not isinstance(task, asyncio.Task):
            return
        try:
            await task
        except asyncio.CancelledError:
            raise
        except Exception:
            # Failure state is already durably recorded in the journal by AgentService.
            return

    async def serve_streams(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Serve newline-delimited JSON-RPC 2.0 MCP frames over async streams."""
        while True:
            try:
                raw_frame = await read_frame(reader, max_bytes=self._max_frame_bytes)
            except McpProtocolError as exc:
                error_response = make_error(None, exc.code or INVALID_REQUEST, str(exc))
                writer.write(encode_message(error_response, max_bytes=self._max_frame_bytes))
                await writer.drain()
                continue

            if raw_frame is None:
                break
            if not raw_frame.strip():
                continue

            try:
                message = decode_message(raw_frame, max_bytes=self._max_frame_bytes)
            except McpProtocolError as exc:
                error_response = make_error(None, exc.code or PARSE_ERROR, str(exc))
                writer.write(encode_message(error_response, max_bytes=self._max_frame_bytes))
                await writer.drain()
                continue

            try:
                response = await self.handle_message(message)
            except Exception as exc:
                raw_id = message.get("id")
                resp_id: int | str | None = (
                    raw_id
                    if isinstance(raw_id, (int, str)) and not isinstance(raw_id, bool)
                    else None
                )
                response = make_error(resp_id, INTERNAL_ERROR, f"internal server error: {exc}")

            if response is not None:
                writer.write(encode_message(response, max_bytes=self._max_frame_bytes))
                await writer.drain()

    async def serve_stdio(self) -> None:
        """Serve MCP over process stdin/stdout pipes (exclusively JSON-RPC frames)."""
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=max(self._max_frame_bytes + 1, 65536))
        read_protocol = asyncio.StreamReaderProtocol(reader)
        read_transport, _ = await loop.connect_read_pipe(
            lambda: read_protocol,
            sys.stdin.buffer,
        )
        write_protocol = asyncio.StreamReaderProtocol(asyncio.StreamReader())
        write_transport, _ = await loop.connect_write_pipe(
            lambda: write_protocol,
            sys.stdout.buffer,
        )
        writer = asyncio.StreamWriter(write_transport, write_protocol, None, loop)
        try:
            await self.serve_streams(reader, writer)
        finally:
            write_transport.close()
            read_transport.close()
