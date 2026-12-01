"""Lightweight JSON-RPC 2.0 newline-delimited stdio protocol helpers for MCP."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, NoReturn

from polaris.tools.registry import JsonValue

PROTOCOL_VERSION = "2024-11-05"
MAX_FRAME_BYTES = 1_048_576

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class McpProtocolError(RuntimeError):
    """Raised on invalid MCP/JSON-RPC framing, protocol violations, or RPC errors."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        data: JsonValue = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


def _reject_json_constant(token: str) -> NoReturn:
    raise McpProtocolError(
        f"non-standard JSON constant is not allowed: {token!r}",
        code=PARSE_ERROR,
    )


def _validate_request_id(request_id: object, *, allow_none: bool = False) -> int | str | None:
    if request_id is None and allow_none:
        return None
    if (
        isinstance(request_id, bool)
        or not isinstance(request_id, (int, str))
        or (isinstance(request_id, str) and not request_id)
    ):
        raise McpProtocolError(
            "JSON-RPC id must be a non-empty string or integer",
            code=INVALID_REQUEST,
        )
    return request_id


def _validate_method(method: object) -> str:
    if not isinstance(method, str) or not method.strip():
        raise McpProtocolError("JSON-RPC method must be a non-empty string", code=INVALID_REQUEST)
    return method


def to_json_value(value: object, label: str = "value") -> JsonValue:
    """Validate and copy an arbitrary structure into plain JSON-compatible values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise McpProtocolError(f"{label} must not contain NaN or Infinity", code=INVALID_PARAMS)
        return value
    if isinstance(value, (list, tuple)):
        return [to_json_value(item, label) for item in value]
    if isinstance(value, Mapping):
        return to_json_object(value, label)
    raise McpProtocolError(
        f"{label} must contain only JSON-serializable values (got {type(value).__name__})",
        code=INVALID_PARAMS,
    )


def to_json_object(value: object, label: str = "value") -> dict[str, JsonValue]:
    """Validate and copy a mapping into a plain JSON object."""
    if not isinstance(value, Mapping):
        raise McpProtocolError(f"{label} must be a JSON object", code=INVALID_PARAMS)
    result: dict[str, JsonValue] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise McpProtocolError(f"{label} keys must be strings", code=INVALID_PARAMS)
        result[key] = to_json_value(item, label)
    return result


def _default_input_schema() -> Mapping[str, JsonValue]:
    return MappingProxyType({"type": "object", "properties": {}})


@dataclass(frozen=True, slots=True)
class McpToolSpec:
    """Normalized MCP tool declaration from tools/list."""

    name: str
    description: str = ""
    input_schema: Mapping[str, JsonValue] = field(default_factory=_default_input_schema)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.name, str)
            or not self.name.strip()
            or self.name != self.name.strip()
        ):
            raise McpProtocolError("McpToolSpec.name must be a trimmed non-empty string")
        if not isinstance(self.description, str):
            raise McpProtocolError("McpToolSpec.description must be a string")
        object.__setattr__(
            self,
            "input_schema",
            MappingProxyType(to_json_object(self.input_schema, "McpToolSpec.input_schema")),
        )

    @classmethod
    def from_mcp(cls, payload: Mapping[str, Any]) -> McpToolSpec:
        """Parse a single tool object returned by MCP tools/list."""
        obj = to_json_object(payload, "MCP tool specification")
        name = obj.get("name")
        if not isinstance(name, str) or not name.strip():
            raise McpProtocolError("MCP tool specification requires a non-empty string name")
        description = obj.get("description") or ""
        if not isinstance(description, str):
            raise McpProtocolError(f"MCP tool {name!r} description must be a string")
        raw_schema = obj.get("inputSchema")
        if raw_schema is None:
            raw_schema = obj.get("input_schema", {"type": "object", "properties": {}})
        return cls(
            name=name,
            description=description,
            input_schema=to_json_object(raw_schema, f"tool {name!r} inputSchema"),
        )

    def to_mcp_dict(self) -> dict[str, JsonValue]:
        """Serialize into an MCP tools/list item."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": to_json_object(self.input_schema, "McpToolSpec.input_schema"),
        }


@dataclass(frozen=True, slots=True)
class McpCallResult:
    """Normalized MCP tools/call response."""

    content: tuple[JsonValue, ...] = ()
    is_error: bool = False
    raw: Mapping[str, JsonValue] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if isinstance(self.content, (str, bytes)) or not isinstance(self.content, Sequence):
            raise McpProtocolError("McpCallResult.content must be a sequence")
        object.__setattr__(
            self,
            "content",
            tuple(to_json_value(item, "McpCallResult.content") for item in self.content),
        )
        if not isinstance(self.is_error, bool):
            raise McpProtocolError("McpCallResult.is_error must be a boolean")
        object.__setattr__(
            self,
            "raw",
            MappingProxyType(to_json_object(self.raw, "McpCallResult.raw")),
        )

    @classmethod
    def from_mcp(cls, payload: Mapping[str, Any]) -> McpCallResult:
        """Parse a tools/call JSON-RPC result object."""
        copied_raw = to_json_object(payload, "MCP tools/call result")
        raw_content = copied_raw.get("content", [])
        if not isinstance(raw_content, list):
            raise McpProtocolError("MCP tools/call result.content must be a list")
        raw_is_error = copied_raw.get("isError", False)
        if not isinstance(raw_is_error, bool):
            raise McpProtocolError("MCP tools/call result.isError must be a boolean")
        return cls(content=tuple(raw_content), is_error=raw_is_error, raw=copied_raw)


def make_request(
    request_id: int | str,
    method: str,
    params: Mapping[str, Any] | None = None,
) -> dict[str, JsonValue]:
    """Construct a validated JSON-RPC 2.0 request envelope."""
    valid_id = _validate_request_id(request_id, allow_none=False)
    assert valid_id is not None
    payload: dict[str, JsonValue] = {
        "jsonrpc": "2.0",
        "id": valid_id,
        "method": _validate_method(method),
    }
    if params is not None:
        payload["params"] = to_json_object(params, "params")
    return payload


def make_response(request_id: int | str | None, result: JsonValue) -> dict[str, JsonValue]:
    """Construct a validated JSON-RPC 2.0 success response envelope."""
    return {
        "jsonrpc": "2.0",
        "id": _validate_request_id(request_id, allow_none=True),
        "result": to_json_value(result, "result"),
    }


def make_error(
    request_id: int | str | None,
    code: int,
    message: str,
    data: JsonValue = None,
) -> dict[str, JsonValue]:
    """Construct a validated JSON-RPC 2.0 error response envelope."""
    if isinstance(code, bool) or not isinstance(code, int):
        raise McpProtocolError("JSON-RPC error code must be an integer", code=INTERNAL_ERROR)
    error_obj: dict[str, JsonValue] = {"code": code, "message": str(message)}
    if data is not None:
        error_obj["data"] = to_json_value(data, "error.data")
    return {
        "jsonrpc": "2.0",
        "id": _validate_request_id(request_id, allow_none=True),
        "error": error_obj,
    }


def make_notification(
    method: str,
    params: Mapping[str, Any] | None = None,
) -> dict[str, JsonValue]:
    """Construct a validated JSON-RPC 2.0 notification envelope."""
    payload: dict[str, JsonValue] = {
        "jsonrpc": "2.0",
        "method": _validate_method(method),
    }
    if params is not None:
        payload["params"] = to_json_object(params, "params")
    return payload


def encode_message(
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_FRAME_BYTES,
) -> bytes:
    """Encode a JSON-RPC 2.0 envelope as a single newline-delimited UTF-8 frame."""
    if not isinstance(payload, Mapping) or payload.get("jsonrpc") != "2.0":
        raise McpProtocolError("JSON-RPC envelope requires jsonrpc == '2.0'", code=INVALID_REQUEST)
    normalized = to_json_object(payload, "JSON-RPC payload")
    serialized = json.dumps(
        normalized,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    frame = f"{serialized}\n".encode()
    if len(frame) > max_bytes:
        raise McpProtocolError(
            f"JSON-RPC frame exceeds MAX_FRAME_BYTES ({len(frame)} > {max_bytes})",
            code=INVALID_REQUEST,
        )
    return frame


def decode_message(
    line: bytes | str,
    *,
    max_bytes: int = MAX_FRAME_BYTES,
) -> dict[str, JsonValue]:
    """Decode and strictly validate a single newline-delimited JSON-RPC 2.0 frame."""
    raw_bytes = line.encode("utf-8") if isinstance(line, str) else bytes(line)
    if len(raw_bytes) > max_bytes:
        raise McpProtocolError(
            f"JSON-RPC frame exceeds MAX_FRAME_BYTES ({len(raw_bytes)} > {max_bytes})",
            code=INVALID_REQUEST,
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise McpProtocolError(f"invalid UTF-8 in JSON-RPC frame: {exc}", code=PARSE_ERROR) from exc

    stripped = text.rstrip("\r\n")
    if not stripped.strip() or "\n" in stripped or "\r" in stripped:
        raise McpProtocolError("JSON-RPC frame must be a single non-empty line", code=PARSE_ERROR)
    try:
        parsed: object = json.loads(stripped, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise McpProtocolError(f"invalid JSON in frame: {exc}", code=PARSE_ERROR) from exc

    if not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0":
        raise McpProtocolError(
            "JSON-RPC envelope must be an object with jsonrpc == '2.0'",
            code=INVALID_REQUEST,
        )

    if "id" in parsed:
        _validate_request_id(parsed["id"], allow_none=True)

    has_method = "method" in parsed
    has_result = "result" in parsed
    has_error = "error" in parsed

    if has_method:
        if has_result or has_error:
            raise McpProtocolError(
                "JSON-RPC request/notification cannot include result or error",
                code=INVALID_REQUEST,
            )
        _validate_method(parsed["method"])
        if parsed.get("params") is not None and not isinstance(parsed["params"], dict):
            raise McpProtocolError("JSON-RPC params must be a JSON object", code=INVALID_PARAMS)
    elif has_result or has_error:
        if has_result and has_error:
            raise McpProtocolError(
                "JSON-RPC response cannot include both result and error",
                code=INVALID_REQUEST,
            )
        if has_error:
            err = parsed["error"]
            if (
                not isinstance(err, dict)
                or isinstance(err.get("code"), bool)
                or not isinstance(err.get("code"), int)
                or not isinstance(err.get("message"), str)
            ):
                raise McpProtocolError(
                    "JSON-RPC error must contain integer code and string message",
                    code=INVALID_REQUEST,
                )
    else:
        raise McpProtocolError(
            "JSON-RPC envelope must contain method, result, or error",
            code=INVALID_REQUEST,
        )

    return to_json_object(parsed, "JSON-RPC envelope")


async def read_frame(
    reader: asyncio.StreamReader,
    *,
    max_bytes: int = MAX_FRAME_BYTES,
) -> bytes | None:
    """Read one newline-delimited frame from an async stream with a strict byte ceiling."""
    buffer = bytearray()
    while True:
        try:
            chunk = await reader.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:
            buffer.extend(exc.partial)
            if not buffer:
                return None
            if len(buffer) > max_bytes:
                raise McpProtocolError(
                    f"JSON-RPC frame exceeds MAX_FRAME_BYTES ({len(buffer)} > {max_bytes})",
                    code=INVALID_REQUEST,
                ) from None
            return bytes(buffer)
        except asyncio.LimitOverrunError as exc:
            if len(buffer) + exc.consumed > max_bytes:
                await _discard_until_newline(reader, exc.consumed)
                raise McpProtocolError(
                    f"JSON-RPC frame exceeds MAX_FRAME_BYTES (> {max_bytes})",
                    code=INVALID_REQUEST,
                ) from None
            buffer.extend(await reader.readexactly(exc.consumed))
            continue
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise McpProtocolError(
                f"JSON-RPC frame exceeds MAX_FRAME_BYTES ({len(buffer)} > {max_bytes})",
                code=INVALID_REQUEST,
            )
        return bytes(buffer)


async def _discard_until_newline(reader: asyncio.StreamReader, initial_discard: int) -> None:
    """Drain remaining bytes of an oversized frame so subsequent framing stays aligned."""
    try:
        if initial_discard > 0:
            await reader.readexactly(initial_discard)
        while True:
            try:
                await reader.readuntil(b"\n")
                return
            except asyncio.LimitOverrunError as exc:
                await reader.readexactly(exc.consumed)
    except asyncio.IncompleteReadError:
        return
