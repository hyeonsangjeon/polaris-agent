"""Fail-closed lightweight stdio MCP client, tool bridge, and server."""

from .bridge import McpToolBridge
from .client import McpStdioClient, McpStdioClientConfig, build_scrubbed_env
from .protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    MAX_FRAME_BYTES,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    McpCallResult,
    McpProtocolError,
    McpToolSpec,
    decode_message,
    encode_message,
    make_error,
    make_notification,
    make_request,
    make_response,
    read_frame,
)
from .server import PolarisMcpServer, SkillListCallback

__all__ = [
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "MAX_FRAME_BYTES",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PROTOCOL_VERSION",
    "McpCallResult",
    "McpProtocolError",
    "McpStdioClient",
    "McpStdioClientConfig",
    "McpToolBridge",
    "McpToolSpec",
    "PolarisMcpServer",
    "SkillListCallback",
    "build_scrubbed_env",
    "decode_message",
    "encode_message",
    "make_error",
    "make_notification",
    "make_request",
    "make_response",
    "read_frame",
]
