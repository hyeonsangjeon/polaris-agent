"""Integration tests for fail-closed stdio MCP client, tool bridge, and Polaris MCP server."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from polaris.artifacts import ArtifactStore
from polaris.config import AppConfig, ProviderSpec, ToolConfig
from polaris.journal import Journal, RunStatus, StepStatus
from polaris.mcp import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    MAX_FRAME_BYTES,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    McpProtocolError,
    McpStdioClient,
    McpStdioClientConfig,
    McpToolBridge,
    PolarisMcpServer,
    decode_message,
    encode_message,
    make_notification,
    make_request,
    read_frame,
)
from polaris.providers import (
    CompletionResult,
    Message,
    Provider,
    ProviderConfig,
    ToolCall,
)
from polaris.runtime import AgentRuntime, RuntimeConfig
from polaris.service import AgentService
from polaris.tools import SafetyClass, ToolEntry, ToolRegistry
from polaris.tools.registry import JsonValue

MOCK_MCP_SERVER_SCRIPT = """
from __future__ import annotations

import json
import os
import sys
import time


def emit(payload: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\\n")
    sys.stdout.flush()


def main() -> None:
    notes_path = sys.argv[1]
    tools = [
        {
            "name": "echo",
            "description": "Echo input text back.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "notify": {"type": "boolean"},
                },
                "required": ["text"],
            },
        },
        {
            "name": "write_note",
            "description": "Append a durable note to disk.",
            "inputSchema": {
                "type": "object",
                "properties": {"note": {"type": "string"}},
                "required": ["note"],
            },
        },
        {
            "name": "inspect_env",
            "description": "Return visible environment keys and requested values.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "keys": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        {
            "name": "fail_tool",
            "description": "Return an MCP tool error.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "slow_op",
            "description": "Sleep for testing timeouts.",
            "inputSchema": {
                "type": "object",
                "properties": {"delay": {"type": "number"}},
            },
        },
    ]

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "notifications/initialized":
            continue

        if method == "initialize":
            emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "mock-demo-mcp", "version": "1.0.0"},
                    },
                }
            )
            continue

        if method == "ping":
            emit({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue

        if method == "tools/list":
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}})
            continue

        if method == "tools/call":
            tool_name = params.get("name")
            args = params.get("arguments") or {}

            if tool_name == "echo":
                if args.get("notify"):
                    emit(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/message",
                            "params": {"level": "info", "data": "interleaved"},
                        }
                    )
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": str(args.get("text", ""))}],
                            "isError": False,
                        },
                    }
                )
                continue

            if tool_name == "write_note":
                note = str(args.get("note", ""))
                with open(notes_path, "a", encoding="utf-8") as handle:
                    handle.write(note + "\\n")
                    handle.flush()
                with open(notes_path, "r", encoding="utf-8") as handle:
                    count = len(handle.readlines())
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps({"written": note, "count": count}),
                                }
                            ],
                            "isError": False,
                        },
                    }
                )
                continue

            if tool_name == "inspect_env":
                requested = args.get("keys") or []
                values = {key: os.environ.get(key) for key in requested}
                payload = {
                    "keys": sorted(os.environ.keys()),
                    "values": values,
                    "path": os.environ.get("PATH"),
                }
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(payload)}],
                            "isError": False,
                        },
                    }
                )
                continue

            if tool_name == "fail_tool":
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "remote tool exploded"}],
                            "isError": True,
                        },
                    }
                )
                continue

            if tool_name == "slow_op":
                delay = float(args.get("delay", 5.0))
                time.sleep(delay)
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "finished"}],
                            "isError": False,
                        },
                    }
                )
                continue

            if tool_name == "crash_eof":
                sys.stderr.write("crashing before response\\n")
                sys.stderr.flush()
                sys.exit(2)

            emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"unknown tool: {tool_name}"},
                }
            )
            continue

        if req_id is not None:
            emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"unknown method: {method}"},
                }
            )


if __name__ == "__main__":
    main()
"""


def write_mock_server(tmp_path: Path) -> tuple[Path, Path]:
    script_path = tmp_path / "mock_mcp_server.py"
    notes_path = tmp_path / "notes.log"
    script_path.write_text(MOCK_MCP_SERVER_SCRIPT, encoding="utf-8")
    return script_path, notes_path


class SingleToolCallProvider(Provider):
    """Deterministic fake provider that calls one MCP tool once, then finishes."""

    def __init__(
        self,
        tool_name: str,
        arguments: Mapping[str, JsonValue],
        final_text: str = "note saved",
    ) -> None:
        self.config = ProviderConfig(model="fake-mcp-model", base_url="http://127.0.0.1:1")
        self.tool_name = tool_name
        self.arguments = dict(arguments)
        self.final_text = final_text
        self.calls = 0

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[Mapping[str, JsonValue]] | None = None,
        response_schema: Mapping[str, JsonValue] | None = None,
    ) -> CompletionResult:
        self.calls += 1
        has_tool_result = any(msg.role == "tool" for msg in messages)
        if not has_tool_result:
            return CompletionResult(
                Message(
                    "assistant",
                    "",
                    tool_calls=(ToolCall("call-1", self.tool_name, self.arguments),),
                ),
                self.config.model,
            )
        return CompletionResult(Message("assistant", self.final_text), self.config.model)

    async def list_models(self) -> tuple[str, ...]:
        return (self.config.model,)

    async def doctor(self) -> Mapping[str, JsonValue]:
        return {"ok": True}

    async def aclose(self) -> None:
        return None


def make_service(
    root: Path,
    *,
    provider: Provider,
    tools: ToolRegistry,
    journal: Journal | None = None,
) -> AgentService:
    spec = ProviderSpec.model_validate(
        {
            "kind": "ollama",
            "model": provider.config.model,
            "base_url": provider.config.base_url,
        }
    )
    config = AppConfig(
        data_dir=root,
        providers={"fake": spec},
        tools=ToolConfig(roots=(root,)),
    )
    return AgentService(
        config,
        journal=journal or Journal(root / "service.sqlite3"),
        artifact_store=ArtifactStore(root / "artifacts"),
        providers={"fake": provider},
        tools=tools,
    )


def _decode_tool_text(response: Mapping[str, JsonValue]) -> dict[str, Any]:
    result = response["result"]
    assert isinstance(result, dict)
    assert result["isError"] is False
    content = result["content"]
    assert isinstance(content, list) and content
    first = content[0]
    assert isinstance(first, dict)
    text = first["text"]
    assert isinstance(text, str)
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def test_protocol_strict_validation() -> None:
    req = make_request(1, "ping")
    frame = encode_message(req)
    assert frame.endswith(b"\n")
    assert decode_message(frame) == req

    oversized = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":"' + (
        b"a" * MAX_FRAME_BYTES
    ) + b'"}}\n'
    with pytest.raises(McpProtocolError) as oversized_exc:
        decode_message(oversized)
    assert oversized_exc.value.code == INVALID_REQUEST

    with pytest.raises(McpProtocolError) as bad_json_exc:
        decode_message(b"{not valid json}\n")
    assert bad_json_exc.value.code == PARSE_ERROR

    with pytest.raises(McpProtocolError) as non_dict_exc:
        decode_message(b'["jsonrpc"]\n')
    assert non_dict_exc.value.code == INVALID_REQUEST

    with pytest.raises(McpProtocolError) as missing_version_exc:
        decode_message(b'{"id":1,"method":"ping"}\n')
    assert missing_version_exc.value.code == INVALID_REQUEST

    with pytest.raises(McpProtocolError) as nan_exc:
        decode_message(b'{"jsonrpc":"2.0","id":1,"result":{"v":NaN}}\n')
    assert nan_exc.value.code == PARSE_ERROR


@pytest.mark.asyncio
async def test_stdio_client_lifecycle_env_scrubbing_and_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_path, notes_path = write_mock_server(tmp_path)

    # Inline secrets in env_allowlist must be rejected at config validation time.
    with pytest.raises(ValueError, match="never inline KEY=VALUE"):
        McpStdioClientConfig(
            name="demo",
            command=(sys.executable, str(script_path), str(notes_path)),
            env_allowlist=("POLARIS_SECRET=should-never-work",),
        )

    monkeypatch.setenv("POLARIS_TEST_SECRET", "super-secret-value")
    monkeypatch.setenv("POLARIS_TEST_ALLOWED", "allowed-value")

    config = McpStdioClientConfig(
        name="demo",
        command=(sys.executable, str(script_path), str(notes_path)),
        env_allowlist=("POLARIS_TEST_ALLOWED",),
        cwd=tmp_path,
        timeout_seconds=5.0,
    )

    async with McpStdioClient(config) as client:
        assert client.is_running
        assert client.server_info.get("name") == "mock-demo-mcp"
        await client.ping()

        tools = await client.list_tools()
        tool_names = [tool.name for tool in tools]
        assert "echo" in tool_names
        assert "write_note" in tool_names

        echo_result = await client.call_tool("echo", {"text": "hello mcp", "notify": True})
        assert echo_result.is_error is False
        assert echo_result.content == ({"type": "text", "text": "hello mcp"},)

        env_result = await client.call_tool(
            "inspect_env",
            {"keys": ["POLARIS_TEST_SECRET", "POLARIS_TEST_ALLOWED"]},
        )
        assert env_result.is_error is False
        env_item = env_result.content[0]
        assert isinstance(env_item, dict)
        env_payload = json.loads(str(env_item["text"]))
        assert env_payload["values"]["POLARIS_TEST_ALLOWED"] == "allowed-value"
        assert env_payload["values"]["POLARIS_TEST_SECRET"] is None
        assert "POLARIS_TEST_SECRET" not in env_payload["keys"]
        assert "PATH" in env_payload["keys"]

        # RPC error should raise McpProtocolError with server error code while keeping server alive.
        with pytest.raises(McpProtocolError) as rpc_exc:
            await client.call_tool("does_not_exist", {})
        assert rpc_exc.value.code == INVALID_PARAMS
        await client.ping()

    assert not client.is_running

    # Timeout must raise McpProtocolError and cleanly terminate the subprocess group.
    timeout_config = McpStdioClientConfig(
        name="slow",
        command=(sys.executable, str(script_path), str(notes_path)),
        timeout_seconds=0.3,
    )
    slow_client = McpStdioClient(timeout_config)
    await slow_client.start()
    child_pid = slow_client.pid
    assert child_pid is not None
    try:
        with pytest.raises(McpProtocolError, match="timed out"):
            await slow_client.call_tool("slow_op", {"delay": 10.0})
        assert not slow_client.is_running
        if os.name == "posix":
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
    finally:
        await slow_client.close()


@pytest.mark.asyncio
async def test_mcp_tool_bridge_fail_closed_approval_and_once_execution(tmp_path: Path) -> None:
    script_path, notes_path = write_mock_server(tmp_path)
    config = McpStdioClientConfig(
        name="demo",
        command=(sys.executable, str(script_path), str(notes_path)),
        timeout_seconds=5.0,
    )
    registry = ToolRegistry()
    journal = Journal(tmp_path / "bridge.sqlite3")

    try:
        async with McpToolBridge() as bridge:
            client = McpStdioClient(config)
            registered = await bridge.register_server_tools(client, registry)
            assert "mcp.demo.echo" in registered
            assert "mcp.demo.write_note" in registered
            assert "mcp.demo.fail_tool" in registered

            # Fail-closed safety default: every discovered MCP tool is OPAQUE_SIDE_EFFECT.
            echo_entry = registry.get_entry("mcp.demo.echo")
            write_entry = registry.get_entry("mcp.demo.write_note")
            assert echo_entry.toolset == "mcp:demo"
            assert echo_entry.safety_class is SafetyClass.OPAQUE_SIDE_EFFECT
            assert write_entry.toolset == "mcp:demo"
            assert write_entry.safety_class is SafetyClass.OPAQUE_SIDE_EFFECT

            # Direct echo call returns JSON-safe structured dict; isError raises RuntimeError.
            echo_out = await registry.execute("mcp.demo.echo", {"text": "ping"})
            assert echo_out == {
                "server": "demo",
                "tool": "echo",
                "is_error": False,
                "content": [{"type": "text", "text": "ping"}],
            }
            with pytest.raises(RuntimeError, match="remote tool exploded"):
                await registry.execute("mcp.demo.fail_tool", {})

            # Running through real AgentRuntime + SQLite Journal MUST pause for approval.
            provider = SingleToolCallProvider(
                "mcp.demo.write_note",
                {"note": "durable-once"},
                final_text="note saved",
            )
            runtime = AgentRuntime(
                journal,
                provider,
                "fake",
                registry,
                RuntimeConfig(lease_seconds=2.0),
            )
            run = runtime.create_run("write a note")
            paused = await runtime.execute(run.id)

            assert paused.status is RunStatus.PAUSED
            pending = journal.list_pending_approvals(run.id)
            assert len(pending) == 1
            assert pending[0].kind == "tool_execution"
            assert pending[0].request["tool"] == "mcp.demo.write_note"
            assert pending[0].request["safety"] == "opaque_side_effect"
            assert not notes_path.exists()

            # Approve once, resume, execute ONCE, commit durably, and complete.
            journal.decide_approval(pending[0].id, True, "operator")
            completed = await runtime.execute(run.id)
            assert completed.status is RunStatus.COMPLETED
            assert completed.final_text == "note saved"
            assert notes_path.read_text(encoding="utf-8").splitlines() == ["durable-once"]

            tool_steps = [step for step in journal.list_steps(run.id) if step.kind == "tool"]
            assert len(tool_steps) == 1
            assert tool_steps[0].status is StepStatus.COMMITTED
            assert any(
                event.type == "step.committed" and event.step_id == tool_steps[0].id
                for event in journal.list_events(run.id)
            )
            # Re-executing completed run / replaying must NOT re-invoke MCP tool.
            replay = runtime.replay(run.id)
            assert replay.final_output == "note saved"
            assert notes_path.read_text(encoding="utf-8").splitlines() == ["durable-once"]
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_mcp_tool_bridge_reconcilable_override_validation_and_receipt(
    tmp_path: Path,
) -> None:
    script_path, notes_path = write_mock_server(tmp_path)
    reconcilable_config = McpStdioClientConfig(
        name="demo",
        command=(sys.executable, str(script_path), str(notes_path)),
        tool_safety_overrides={"write_note": SafetyClass.RECONCILABLE},
        timeout_seconds=5.0,
    )

    # Without a reconcile handler, RECONCILABLE override MUST fail closed.
    bad_registry = ToolRegistry()
    async with McpToolBridge() as bridge:
        bad_client = McpStdioClient(reconcilable_config)
        with pytest.raises(ValueError, match="requires a reconcile_handler"):
            await bridge.register_server_tools(bad_client, bad_registry)
        assert bad_registry.names() == ()

    # With a reconcile handler supplied, registration succeeds and commits a durable receipt.
    good_registry = ToolRegistry()
    journal = Journal(tmp_path / "reconcilable.sqlite3")

    async def reconcile_write(arguments: Mapping[str, JsonValue]) -> JsonValue:
        expected = str(arguments.get("note", ""))
        lines = notes_path.read_text(encoding="utf-8").splitlines() if notes_path.exists() else []
        return {"found": expected in lines, "result": {"note": expected}}

    try:
        async with McpToolBridge() as bridge:
            good_client = McpStdioClient(reconcilable_config)
            await bridge.register_server_tools(
                good_client,
                good_registry,
                reconcile_handlers={"mcp.demo.write_note": reconcile_write},
            )
            assert good_registry.get_entry("mcp.demo.write_note").safety_class is (
                SafetyClass.RECONCILABLE
            )

            provider = SingleToolCallProvider(
                "mcp.demo.write_note",
                {"note": "with-receipt"},
                final_text="receipt recorded",
            )
            runtime = AgentRuntime(journal, provider, "fake", good_registry)
            run = runtime.create_run("write with receipt")
            paused = await runtime.execute(run.id)
            assert paused.status is RunStatus.PAUSED
            pending = journal.list_pending_approvals(run.id)
            journal.decide_approval(pending[0].id, True, "operator")

            done = await runtime.execute(run.id)
            assert done.status is RunStatus.COMPLETED
            tool_step = next(step for step in journal.list_steps(run.id) if step.kind == "tool")
            receipt = journal.find_receipt(f"tool:{tool_step.id}")
            assert receipt is not None
            assert receipt.step_id == tool_step.id
            assert notes_path.read_text(encoding="utf-8").splitlines() == ["with-receipt"]
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_interrupted_opaque_mcp_step_pauses_as_uncertain_without_blind_retry(
    tmp_path: Path,
) -> None:
    script_path, notes_path = write_mock_server(tmp_path)
    config = McpStdioClientConfig(
        name="demo",
        command=(sys.executable, str(script_path), str(notes_path)),
        timeout_seconds=5.0,
    )
    registry = ToolRegistry()
    journal = Journal(tmp_path / "uncertain.sqlite3")

    try:
        async with McpToolBridge() as bridge:
            client = McpStdioClient(config)
            await bridge.register_server_tools(client, registry)

            # Wrap the registered OPAQUE_SIDE_EFFECT handler so the 1st execution performs
            # the remote MCP side effect and then simulates a hard worker crash before commit.
            original_entry = registry.get_entry("mcp.demo.write_note")
            attempts = 0

            async def crashing_once_handler(arguments: Mapping[str, JsonValue]) -> JsonValue:
                nonlocal attempts
                attempts += 1
                result = await original_entry.handler(arguments)
                if attempts == 1:
                    raise SystemExit("simulated worker crash after remote MCP side effect")
                return result

            registry.register(
                ToolEntry(
                    name=original_entry.name,
                    toolset=original_entry.toolset,
                    schema=original_entry.schema,
                    handler=crashing_once_handler,
                    availability_check=original_entry.availability_check,
                    description=original_entry.description,
                    safety_class=original_entry.safety_class,
                ),
                override=True,
            )

            provider = SingleToolCallProvider(
                "mcp.demo.write_note",
                {"note": "may-have-happened"},
                final_text="done after decision",
            )
            runtime = AgentRuntime(
                journal,
                provider,
                "fake",
                registry,
                RuntimeConfig(lease_seconds=0.3),
            )
            run = runtime.create_run("crash test")

            # Step 1: initial approval pause.
            paused = await runtime.execute(run.id)
            assert paused.status is RunStatus.PAUSED
            first_approval = journal.list_pending_approvals(run.id)[0]
            journal.decide_approval(first_approval.id, True, "operator")

            # Step 2: worker crashes right after invoking remote MCP tool, before commit.
            with pytest.raises(SystemExit, match="simulated worker crash"):
                await runtime.execute(run.id)
            assert notes_path.read_text(encoding="utf-8").splitlines() == ["may-have-happened"]

            # Wait for lease expiration so recovery reclaims the executing OPAQUE step.
            await asyncio.sleep(0.45)

            # Step 3: recovery MUST transition to UNCERTAIN + PAUSED (no blind retry!).
            recovered = await runtime.execute(run.id)
            assert recovered.status is RunStatus.PAUSED
            tool_step = next(step for step in journal.list_steps(run.id) if step.kind == "tool")
            assert tool_step.status is StepStatus.UNCERTAIN
            uncertain_approvals = journal.list_pending_approvals(run.id)
            assert len(uncertain_approvals) == 1
            assert uncertain_approvals[0].kind == "uncertain_outcome"
            assert attempts == 1
            assert notes_path.read_text(encoding="utf-8").splitlines() == ["may-have-happened"]

            # Step 4: operator explicitly approves retry -> executes cleanly and completes.
            journal.decide_approval(uncertain_approvals[0].id, True, "operator")
            completed = await runtime.execute(run.id)
            assert completed.status is RunStatus.COMPLETED
            assert completed.final_text == "done after decision"
            assert attempts == 2
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_polaris_mcp_server_round_trip_and_fail_closed_approvals(tmp_path: Path) -> None:
    script_path, notes_path = write_mock_server(tmp_path)
    mcp_config = McpStdioClientConfig(
        name="demo",
        command=(sys.executable, str(script_path), str(notes_path)),
        timeout_seconds=5.0,
    )
    registry = ToolRegistry()
    provider = SingleToolCallProvider(
        "mcp.demo.write_note",
        {"note": "via-polaris-mcp-server"},
        final_text="server note saved",
    )

    async with McpToolBridge() as bridge:
        client = McpStdioClient(mcp_config)
        await bridge.register_server_tools(client, registry)
        service = make_service(tmp_path, provider=provider, tools=registry)
        try:
            # 1) Default fail-closed server (allow_approvals=False) tested over real async streams.
            server = PolarisMcpServer(service)
            client_sock, server_sock = socket.socketpair()
            client_reader, client_writer = await asyncio.open_connection(sock=client_sock)
            server_reader, server_writer = await asyncio.open_connection(sock=server_sock)
            serve_task = asyncio.create_task(server.serve_streams(server_reader, server_writer))

            async def rpc(
                req_id: int,
                method: str,
                params: Mapping[str, Any] | None = None,
            ) -> dict[str, JsonValue]:
                client_writer.write(encode_message(make_request(req_id, method, params)))
                await client_writer.drain()
                raw = await read_frame(client_reader)
                assert raw is not None
                return decode_message(raw)

            try:
                init_resp = await rpc(1, "initialize", {"protocolVersion": PROTOCOL_VERSION})
                init_result = init_resp["result"]
                assert isinstance(init_result, dict)
                assert init_result["protocolVersion"] == PROTOCOL_VERSION

                # Notification produces no response frame.
                client_writer.write(encode_message(make_notification("notifications/initialized")))
                await client_writer.drain()

                ping_resp = await rpc(2, "ping")
                assert ping_resp["result"] == {}

                # tools/list MUST omit polaris_decide_approval by default (fail-closed).
                list_resp = await rpc(3, "tools/list")
                list_result = list_resp["result"]
                assert isinstance(list_result, dict)
                listed_tools = list_result["tools"]
                assert isinstance(listed_tools, list)
                listed_names = {
                    tool["name"] for tool in listed_tools if isinstance(tool, dict)
                }
                assert listed_names == {
                    "polaris_list_runs",
                    "polaris_get_run",
                    "polaris_list_approvals",
                    "polaris_submit_run",
                }
                assert "polaris_decide_approval" not in listed_names

                # Calling polaris_decide_approval while disabled fails closed with INVALID_PARAMS.
                denied_resp = await rpc(
                    4,
                    "tools/call",
                    {
                        "name": "polaris_decide_approval",
                        "arguments": {"approval_id": "approval_fake", "approved": True},
                    },
                )
                assert "error" in denied_resp
                assert isinstance(denied_resp["error"], dict)
                assert denied_resp["error"]["code"] == INVALID_PARAMS

                # Unknown method and unknown tool return standard JSON-RPC error codes.
                bad_method = await rpc(5, "polaris/nonexistent")
                assert isinstance(bad_method["error"], dict)
                assert bad_method["error"]["code"] == METHOD_NOT_FOUND

                bad_tool = await rpc(
                    6,
                    "tools/call",
                    {"name": "polaris_unknown_tool", "arguments": {}},
                )
                assert isinstance(bad_tool["error"], dict)
                assert bad_tool["error"]["code"] == INVALID_PARAMS

                # Malformed JSON frame returns PARSE_ERROR without crashing the server loop.
                client_writer.write(b"{broken json\n")
                await client_writer.drain()
                parse_err_raw = await read_frame(client_reader)
                assert parse_err_raw is not None
                parse_err = decode_message(parse_err_raw)
                assert isinstance(parse_err["error"], dict)
                assert parse_err["error"]["code"] == PARSE_ERROR

                # Submit durable run: must pause at OPAQUE_SIDE_EFFECT approval boundary!
                submit_resp = await rpc(
                    7,
                    "tools/call",
                    {
                        "name": "polaris_submit_run",
                        "arguments": {"prompt": "save note via mcp"},
                    },
                )
                submitted = _decode_tool_text(submit_resp)
                run_id = submitted["run_id"]
                assert submitted["status"] == "paused"
                assert len(submitted["pending_approvals"]) == 1
                approval_id = submitted["pending_approvals"][0]["id"]
                assert not notes_path.exists()

                # List runs & inspect run & list approvals (both global and scoped).
                runs_resp = await rpc(
                    8,
                    "tools/call",
                    {"name": "polaris_list_runs", "arguments": {"limit": 10}},
                )
                runs_data = _decode_tool_text(runs_resp)
                assert runs_data["total"] == 1
                assert runs_data["runs"][0]["id"] == run_id
                assert runs_data["runs"][0]["status"] == "paused"

                get_resp = await rpc(
                    9,
                    "tools/call",
                    {"name": "polaris_get_run", "arguments": {"run_id": run_id}},
                )
                get_data = _decode_tool_text(get_resp)
                assert get_data["status"] == "paused"
                assert get_data["events_count"] >= 1
                assert len(get_data["pending_approvals"]) == 1

                approvals_global = _decode_tool_text(
                    await rpc(
                        10,
                        "tools/call",
                        {"name": "polaris_list_approvals", "arguments": {}},
                    )
                )
                assert approvals_global["count"] == 1
                assert approvals_global["approvals"][0]["id"] == approval_id

                approvals_scoped = _decode_tool_text(
                    await rpc(
                        11,
                        "tools/call",
                        {"name": "polaris_list_approvals", "arguments": {"run_id": run_id}},
                    )
                )
                assert approvals_scoped["count"] == 1
                assert approvals_scoped["approvals"][0]["run_id"] == run_id
            finally:
                client_writer.close()
                await client_writer.wait_closed()
                await serve_task
                server_writer.close()
                await server_writer.wait_closed()

            # 2) Opt-in allow_approvals=True + optional skill list callback via handle_message.
            opt_in_server = PolarisMcpServer(
                service,
                allow_approvals=True,
                list_skills=lambda: [{"name": "demo-skill", "description": "Demo"}],
            )
            opt_in_list = await opt_in_server.handle_message(make_request(20, "tools/list"))
            assert opt_in_list is not None
            opt_in_result = opt_in_list["result"]
            assert isinstance(opt_in_result, dict)
            opt_in_tools = opt_in_result["tools"]
            assert isinstance(opt_in_tools, list)
            opt_in_names = {
                tool["name"]
                for tool in opt_in_tools
                if isinstance(tool, dict)
            }
            assert "polaris_decide_approval" in opt_in_names
            assert "polaris_list_skills" in opt_in_names

            skills_resp = await opt_in_server.handle_message(
                make_request(
                    21,
                    "tools/call",
                    {"name": "polaris_list_skills", "arguments": {}},
                )
            )
            assert skills_resp is not None
            skills_data = _decode_tool_text(skills_resp)
            assert skills_data == {
                "skills": [{"name": "demo-skill", "description": "Demo"}],
                "count": 1,
            }

            decide_resp = await opt_in_server.handle_message(
                make_request(
                    22,
                    "tools/call",
                    {
                        "name": "polaris_decide_approval",
                        "arguments": {
                            "approval_id": approval_id,
                            "approved": True,
                            "decided_by": "test-operator",
                        },
                    },
                )
            )
            assert decide_resp is not None
            decided = _decode_tool_text(decide_resp)
            assert decided["approval"]["status"] == "approved"
            assert decided["run_id"] == run_id
            assert decided["run_status"] == "completed"
            assert notes_path.read_text(encoding="utf-8").splitlines() == [
                "via-polaris-mcp-server"
            ]

            final_get_resp = await opt_in_server.handle_message(
                make_request(
                    23,
                    "tools/call",
                    {"name": "polaris_get_run", "arguments": {"run_id": run_id}},
                )
            )
            assert final_get_resp is not None
            final_get = _decode_tool_text(final_get_resp)
            assert final_get["status"] == "completed"
            assert final_get["pending_approvals"] == []
            assert final_get["final_output"] == "server note saved"
        finally:
            await service.close()


@pytest.mark.asyncio
async def test_protocol_read_frame_limits_and_edge_cases() -> None:
    # Oversized frame on a StreamReader with a small internal limit must fail closed
    # and drain the oversized line so subsequent valid frames stay aligned.
    reader = asyncio.StreamReader(limit=64)
    reader.feed_data(b"x" * 200 + b"\n")
    reader.feed_data(encode_message(make_request(9, "ping")))
    reader.feed_eof()

    with pytest.raises(McpProtocolError) as exc_info:
        await read_frame(reader, max_bytes=128)
    assert exc_info.value.code == INVALID_REQUEST

    next_frame = await read_frame(reader, max_bytes=128)
    assert next_frame is not None
    assert decode_message(next_frame) == make_request(9, "ping")
    assert await read_frame(reader, max_bytes=128) is None

    # Valid frame larger than StreamReader internal limit but within max_bytes succeeds.
    reader2 = asyncio.StreamReader(limit=32)
    big_valid = encode_message(make_request(10, "ping", {"pad": "a" * 80}))
    reader2.feed_data(big_valid)
    reader2.feed_eof()
    loaded = await read_frame(reader2, max_bytes=512)
    assert loaded == big_valid

    # Additional envelope validation guards.
    with pytest.raises(McpProtocolError):
        decode_message(b'{"jsonrpc":"2.0"}\n')
    with pytest.raises(McpProtocolError):
        decode_message(b'{"jsonrpc":"2.0","id":true,"method":"ping"}\n')
    with pytest.raises(McpProtocolError):
        decode_message(b'{"jsonrpc":"2.0","id":1,"result":{},"error":{"code":-1,"message":"x"}}\n')
    with pytest.raises(McpProtocolError):
        decode_message(b'{"jsonrpc":"2.0","id":1,"method":"ping","result":{}}\n')
    with pytest.raises(McpProtocolError):
        encode_message({"id": 1, "method": "ping"})


@pytest.mark.asyncio
async def test_client_eof_and_bridge_tool_error_recorded_in_journal(tmp_path: Path) -> None:
    script_path, notes_path = write_mock_server(tmp_path)

    # Abrupt child EOF mid-request must raise McpProtocolError and clean up process state.
    eof_client = McpStdioClient(
        McpStdioClientConfig(
            name="eof-demo",
            command=(sys.executable, str(script_path), str(notes_path)),
            timeout_seconds=5.0,
        )
    )
    async with eof_client:
        with pytest.raises(McpProtocolError, match="closed stdout unexpectedly"):
            await eof_client.call_tool("crash_eof", {})
        assert not eof_client.is_running

    # Conflicting raw vs canonical safety overrides must fail closed.
    conflict_cfg = McpStdioClientConfig(
        name="demo",
        command=(sys.executable, str(script_path), str(notes_path)),
        tool_safety_overrides={
            "echo": SafetyClass.READ_ONLY,
            "mcp.demo.echo": SafetyClass.OPAQUE_SIDE_EFFECT,
        },
        timeout_seconds=5.0,
    )
    async with McpToolBridge() as bridge:
        with pytest.raises(ValueError, match="conflicting tool_safety_overrides"):
            await bridge.register_server_tools(McpStdioClient(conflict_cfg), ToolRegistry())

    # Remote MCP tool returning isError=True must fail the step in SQLite Journal.
    journal = Journal(tmp_path / "fail_tool.sqlite3")
    registry = ToolRegistry()
    try:
        async with McpToolBridge() as bridge:
            client = McpStdioClient(
                McpStdioClientConfig(
                    name="demo",
                    command=(sys.executable, str(script_path), str(notes_path)),
                    timeout_seconds=5.0,
                )
            )
            await bridge.register_server_tools(client, registry)
            assert "demo" in bridge.clients

            provider = SingleToolCallProvider("mcp.demo.fail_tool", {})
            runtime = AgentRuntime(journal, provider, "fake", registry)
            run = runtime.create_run("trigger remote error")
            paused = await runtime.execute(run.id)
            assert paused.status is RunStatus.PAUSED
            approval = journal.list_pending_approvals(run.id)[0]
            journal.decide_approval(approval.id, True, "operator")

            failed = await runtime.execute(run.id)
            assert failed.status is RunStatus.FAILED
            tool_step = next(step for step in journal.list_steps(run.id) if step.kind == "tool")
            assert tool_step.status is StepStatus.FAILED
            assert any(event.type == "tool.failed" for event in journal.list_events(run.id))
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_polaris_mcp_server_error_handling_and_oversized_frames(tmp_path: Path) -> None:
    provider = SingleToolCallProvider("mcp.demo.echo", {"text": "hi"})
    service = make_service(tmp_path, provider=provider, tools=ToolRegistry())
    try:
        server = PolarisMcpServer(service, max_frame_bytes=512)

        # Invalid envelopes via handle_message return INVALID_REQUEST.
        bad_ver = await server.handle_message({"jsonrpc": "1.0", "id": 1, "method": "ping"})
        assert bad_ver is not None and isinstance(bad_ver["error"], dict)
        assert bad_ver["error"]["code"] == INVALID_REQUEST

        bad_id = await server.handle_message({"jsonrpc": "2.0", "id": True, "method": "ping"})
        assert bad_id is not None and isinstance(bad_id["error"], dict)
        assert bad_id["error"]["code"] == INVALID_REQUEST

        # Invalid tool arguments return INVALID_PARAMS.
        missing_prompt = await server.handle_message(
            make_request(2, "tools/call", {"name": "polaris_submit_run", "arguments": {}})
        )
        assert missing_prompt is not None and isinstance(missing_prompt["error"], dict)
        assert missing_prompt["error"]["code"] == INVALID_PARAMS

        bad_limit = await server.handle_message(
            make_request(3, "tools/call", {"name": "polaris_list_runs", "arguments": {"limit": 0}})
        )
        assert bad_limit is not None and isinstance(bad_limit["error"], dict)
        assert bad_limit["error"]["code"] == INVALID_PARAMS

        # Runtime/journal errors return structured MCP tool error (isError=True), not RPC crash.
        missing_run = await server.handle_message(
            make_request(
                4,
                "tools/call",
                {"name": "polaris_get_run", "arguments": {"run_id": "run_does_not_exist"}},
            )
        )
        assert missing_run is not None and isinstance(missing_run["result"], dict)
        assert missing_run["result"]["isError"] is True

        # Oversized frame over streams returns INVALID_REQUEST and preserves subsequent framing.
        client_sock, server_sock = socket.socketpair()
        client_reader, client_writer = await asyncio.open_connection(sock=client_sock)
        server_reader, server_writer = await asyncio.open_connection(sock=server_sock)
        serve_task = asyncio.create_task(server.serve_streams(server_reader, server_writer))
        try:
            oversized_line = (
                b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":"'
                + b"z" * 600
                + b'"}}\n'
            )
            client_writer.write(oversized_line)
            client_writer.write(encode_message(make_request(5, "ping")))
            await client_writer.drain()

            err_frame = await read_frame(client_reader)
            assert err_frame is not None
            err_msg = decode_message(err_frame)
            assert isinstance(err_msg["error"], dict)
            assert err_msg["error"]["code"] == INVALID_REQUEST

            ok_frame = await read_frame(client_reader)
            assert ok_frame is not None
            ok_msg = decode_message(ok_frame)
            assert ok_msg["id"] == 5
            assert ok_msg["result"] == {}
        finally:
            client_writer.close()
            await client_writer.wait_closed()
            await serve_task
            server_writer.close()
            await server_writer.wait_closed()
    finally:
        await service.close()

