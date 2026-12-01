"""Integration and CLI tests for Polaris v0.3 wiring: MLX presets, MCP, and SKILL.md."""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from polaris.cli.main import State as CliState
from polaris.cli.main import app as cli_app
from polaris.config import AppConfig, McpConfig, McpServerSpec, ProviderSpec, SkillsConfig
from polaris.factory import create_provider
from polaris.providers import MLXLocalProvider
from polaris.service import AgentService
from polaris.skills import build_skill_job_payload, load_skill
from polaris.tools.registry import SafetyClass

ROOT = Path(__file__).parents[2]
RUNNER = CliRunner()


def _make_stub_provider() -> MLXLocalProvider:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "stub-model"}]})
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-stub",
                "model": "stub-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "stub-ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    provider = create_provider(
        "stub",
        ProviderSpec.model_validate(
            {
                "kind": "mlx_local",
                "model": "stub-model",
                "base_url": "http://127.0.0.1:8080/v1",
            }
        ),
        transport=httpx.MockTransport(_handler),
    )
    assert isinstance(provider, MLXLocalProvider)
    return provider


def _write_mock_mcp_server(path: Path) -> Path:
    script = textwrap.dedent(
        """\
        import json, sys

        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            msg = json.loads(line)
            method = msg.get("method")
            req_id = msg.get("id")
            if method == "initialize":
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "wire-mock", "version": "0.1.0"},
                    },
                }
            elif method == "notifications/initialized":
                continue
            elif method == "tools/list":
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "ping_tool",
                                "description": "Mock MCP tool",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                }
            elif method == "tools/call":
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "pong"}],
                        "isError": False,
                    },
                }
            else:
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": "method not found"},
                }
            sys.stdout.write(json.dumps(resp) + "\\n")
            sys.stdout.flush()
        """
    )
    path.write_text(script, encoding="utf-8")
    return path


def test_config_validates_mlx_local_loopback_and_mcp_skills(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()

    spec = ProviderSpec.model_validate(
        {
            "kind": "mlx_local",
            "model": "mlx-community/Qwen2.5-7B-Instruct-4bit",
            "base_url": "http://127.0.0.1:8080/v1",
        }
    )
    provider = create_provider("mlx", spec)
    assert isinstance(provider, MLXLocalProvider)

    with pytest.raises(ValidationError, match="loopback"):
        ProviderSpec.model_validate(
            {
                "kind": "mlx_local",
                "model": "mlx-community/Qwen2.5-7B-Instruct-4bit",
                "base_url": "https://example.com/v1",
            }
        )

    mcp_cfg = McpConfig(
        servers=(
            McpServerSpec(
                name="demo_server",
                command=(sys.executable, "-c", "pass"),
                env_allowlist=("PATH",),
                cwd=workspace,
                enabled=False,
            ),
        )
    )
    skills_cfg = SkillsConfig(roots=(skills_dir,))
    app_cfg = AppConfig(
        data_dir=tmp_path / "data",
        providers={"mlx": spec},
        tools={"roots": (workspace,)},  # type: ignore[arg-type]
        mcp=mcp_cfg,
        skills=skills_cfg,
    )
    assert app_cfg.mcp.servers[0].default_safety_class == "opaque_side_effect"
    assert app_cfg.skills.verify_digest_on_run is True

    with pytest.raises(ValidationError, match="invalid MCP server name"):
        McpServerSpec(name="bad.name", command=("echo",))
    with pytest.raises(ValidationError, match="empty"):
        McpServerSpec(name="empty", command=())
    with pytest.raises(ValidationError, match="unique"):
        McpConfig(
            servers=(
                McpServerSpec(name="dup", command=("echo",)),
                McpServerSpec(name="dup", command=("echo",)),
            )
        )
    with pytest.raises(ValidationError, match="absolute"):
        McpServerSpec(name="rel", command=("echo",), cwd=Path("relative/dir"))
    with pytest.raises(ValidationError, match="absolute"):
        SkillsConfig(roots=(Path("relative/skills"),))
    with pytest.raises(ValidationError, match="unique"):
        SkillsConfig(roots=(skills_dir, skills_dir))


@pytest.mark.asyncio
async def test_service_wires_mcp_startup_skill_digest_and_tool_narrowing(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills_dir = tmp_path / "skills"
    skill_folder = skills_dir / "audit"
    skill_folder.mkdir(parents=True)
    skill_file = skill_folder / "SKILL.md"
    skill_file.write_text(
        textwrap.dedent(
            """\
            ---
            name: wire-audit
            description: Verify scheduled skill digest pinning and tool narrowing.
            provider: stub
            allowed_tools: [read_file]
            schedule:
              kind: cron
              cron: "0 9 * * 1-5"
              timezone: UTC
            ---
            Inspect the repository and report findings.
            """
        ),
        encoding="utf-8",
    )
    mock_server = _write_mock_mcp_server(tmp_path / "mock_mcp.py")

    cfg = AppConfig(
        data_dir=tmp_path / "data",
        providers={
            "stub": ProviderSpec.model_validate(
                {
                    "kind": "ollama",
                    "model": "stub-model",
                    "base_url": "http://127.0.0.1:11434",
                }
            )
        },
        tools={"roots": (workspace,)},  # type: ignore[arg-type]
        scheduler={"enabled": False},  # type: ignore[arg-type]
        mcp=McpConfig(
            servers=(
                McpServerSpec(
                    name="wiremock",
                    command=(sys.executable, str(mock_server)),
                    enabled=True,
                ),
            )
        ),
        skills=SkillsConfig(roots=(skills_dir,), verify_digest_on_run=True),
    )
    service = AgentService(cfg, providers={"stub": _make_stub_provider()})
    await service.startup()
    try:
        assert "mcp.wiremock.ping_tool" in service.tool_names()
        entry = service.tools.get_entry("mcp.wiremock.ping_tool")
        assert entry.safety_class is SafetyClass.OPAQUE_SIDE_EFFECT

        discovered = service.list_skills()
        assert [item.name for item in discovered] == ["wire-audit"]

        skill = load_skill(skill_file)
        payload = build_skill_job_payload(skill)
        run_id = await service._submit_scheduled(payload)
        run = service.get(run_id)
        assert list(run.config["allowed_tools"]) == ["read_file"]
        narrowed = service._run_tools(run.config)
        assert narrowed.names() == ("read_file",)

        # Tampering with SKILL.md on disk fails closed before creating a scheduled run.
        skill_file.write_text(skill_file.read_text() + "\nTampered!\n", encoding="utf-8")
        with pytest.raises(ValueError, match="digest verification failed"):
            await service._submit_scheduled(payload)
    finally:
        await service.close()


def test_cli_presets_setup_and_skills_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res_all = RUNNER.invoke(cli_app, ["presets", "--json"])
    assert res_all.exit_code == 0, res_all.output
    parsed_presets = json.loads(res_all.output)
    names = {item["name"] for item in parsed_presets}
    assert {"ollama-llama3.2", "mlx-qwen2.5-7b", "mlx-llama3.2-3b"} <= names

    res_mlx = RUNNER.invoke(cli_app, ["presets", "--family", "mlx", "--json"])
    assert res_mlx.exit_code == 0, res_mlx.output
    mlx_items = json.loads(res_mlx.output)
    assert all(item["kind"] == "mlx_local" for item in mlx_items)

    res_table = RUNNER.invoke(cli_app, ["presets"])
    assert res_table.exit_code == 0
    assert "mlx-qwen2.5-7b" in res_table.output

    res_bad_family = RUNNER.invoke(cli_app, ["presets", "--family", "bogus"])
    assert res_bad_family.exit_code == 1

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.json"
    data_dir = tmp_path / "data"
    res_setup = RUNNER.invoke(
        cli_app,
        [
            "setup",
            "--config",
            str(config_path),
            "--data-dir",
            str(data_dir),
            "--root",
            str(workspace),
            "--preset",
            "mlx-qwen2.5-7b",
            "--json",
        ],
    )
    assert res_setup.exit_code == 0, res_setup.output
    setup_out = json.loads(res_setup.output)
    assert setup_out["provider"] == "mlx"
    assert setup_out["preset"] == "mlx-qwen2.5-7b"
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["providers"]["mlx"]["kind"] == "mlx_local"
    assert saved["providers"]["mlx"]["base_url"] == "http://127.0.0.1:8080/v1"

    res_bad_preset = RUNNER.invoke(
        cli_app,
        [
            "setup",
            "--config",
            str(tmp_path / "bad.json"),
            "--data-dir",
            str(tmp_path / "bad-data"),
            "--root",
            str(workspace),
            "--preset",
            "does-not-exist",
        ],
    )
    assert res_bad_preset.exit_code == 1

    example_skill = ROOT / "examples" / "skills" / "daily-repo-audit" / "SKILL.md"
    res_list = RUNNER.invoke(
        cli_app,
        ["skills", "list", "--root", str(ROOT / "examples" / "skills"), "--json"],
    )
    assert res_list.exit_code == 0, res_list.output
    skills_data = json.loads(res_list.output)
    assert skills_data[0]["name"] == "daily-repo-audit"

    res_list_table = RUNNER.invoke(
        cli_app,
        ["skills", "list", "--root", str(ROOT / "examples" / "skills")],
    )
    assert res_list_table.exit_code == 0
    assert "daily-repo" in res_list_table.output
    assert "Asia/Seoul" in res_list_table.output

    res_inspect = RUNNER.invoke(
        cli_app,
        ["skills", "inspect", str(example_skill), "--json"],
    )
    assert res_inspect.exit_code == 0, res_inspect.output
    inspect_data = json.loads(res_inspect.output)
    assert inspect_data["name"] == "daily-repo-audit"
    assert len(inspect_data["sha256"]) == 64

    captured: list[tuple[str, str, dict[str, Any]]] = []

    class _FakeClient:
        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def request(
            self,
            method: str,
            path: str,
            *,
            json: dict[str, Any] | None = None,
            params: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            captured.append((method, path, dict(json or {})))
            if path == "/v1/runs/single":
                return {"id": "run_skill_1", "status": "completed"}
            if path == "/v1/jobs":
                return {"id": "job_skill_1", "name": (json or {}).get("name")}
            return {}

    monkeypatch.setattr(CliState, "client", lambda self: _FakeClient())

    res_run = RUNNER.invoke(
        cli_app,
        ["skills", "run", str(example_skill), "--provider", "ollama", "--json"],
    )
    assert res_run.exit_code == 0, res_run.output
    assert captured[-1][0] == "POST"
    assert captured[-1][1] == "/v1/runs/single"
    assert "allowed_tools" in captured[-1][2]

    res_sched = RUNNER.invoke(
        cli_app,
        ["skills", "schedule", str(example_skill), "--provider", "ollama", "--json"],
    )
    assert res_sched.exit_code == 0, res_sched.output
    assert captured[-1][0] == "POST"
    assert captured[-1][1] == "/v1/jobs"
    assert captured[-1][2]["payload"]["request"]["skill_name"] == "daily-repo-audit"
    assert len(captured[-1][2]["payload"]["request"]["skill_sha256"]) == 64

    # Verify MLXLocalProvider can be created through factory with MockTransport
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"data": [{"id": "m1"}]})
    )
    mlx_prov = create_provider(
        "mlx",
        ProviderSpec.model_validate(
            {
                "kind": "mlx_local",
                "model": "m1",
                "base_url": "http://127.0.0.1:8080/v1",
            }
        ),
        transport=transport,
    )
    assert isinstance(mlx_prov, MLXLocalProvider)


@pytest.mark.asyncio
async def test_providers_thaw_nested_mappingproxy_tool_schemas() -> None:
    from collections.abc import Mapping
    from types import MappingProxyType
    from typing import cast

    from polaris.providers import Message, OllamaProvider, ProviderConfig
    from polaris.providers.base import JsonValue

    seen_bodies: list[dict[str, Any]] = []

    def _ollama_handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "llama3.2",
                "message": {"role": "assistant", "content": "ok"},
                "done": True,
            },
        )

    def _mlx_handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "model": "mlx-m1",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
            },
        )

    frozen_tool = MappingProxyType(
        {
            "type": "function",
            "function": MappingProxyType(
                {
                    "name": "read_file",
                    "parameters": MappingProxyType(
                        {
                            "type": "object",
                            "properties": MappingProxyType(
                                {"path": MappingProxyType({"type": "string"})}
                            ),
                            "required": ("path",),
                        }
                    ),
                }
            ),
        }
    )

    ollama = OllamaProvider(
        ProviderConfig(model="llama3.2", base_url="http://127.0.0.1:11434"),
        transport=httpx.MockTransport(_ollama_handler),
    )
    mlx = MLXLocalProvider(
        ProviderConfig(model="mlx-m1", base_url="http://127.0.0.1:8080/v1"),
        transport=httpx.MockTransport(_mlx_handler),
    )
    tool_schema = cast(Mapping[str, JsonValue], frozen_tool)
    try:
        await ollama.complete([Message(role="user", content="hi")], tools=[tool_schema])
        await mlx.complete([Message(role="user", content="hi")], tools=[tool_schema])
    finally:
        await ollama.aclose()
        await mlx.aclose()

    assert len(seen_bodies) == 2
    assert seen_bodies[0]["tools"][0]["function"]["parameters"]["required"] == ["path"]
    assert seen_bodies[1]["tools"][0]["function"]["parameters"]["required"] == ["path"]


@pytest.mark.asyncio
async def test_fail_closed_review_regressions(tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from polaris.mcp.client import McpStdioClient, McpStdioClientConfig
    from polaris.scheduler.models import JobPayload
    from polaris.skills import SkillSecurityError

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    # 1. Explicit allowed_tools=[] must fail closed to zero tools (never widen).
    cfg = AppConfig(
        data_dir=tmp_path / "data",
        providers={
            "stub": ProviderSpec.model_validate(
                {
                    "kind": "ollama",
                    "model": "stub-model",
                    "base_url": "http://127.0.0.1:11434",
                }
            )
        },
        tools={"roots": (workspace,)},  # type: ignore[arg-type]
        scheduler={"enabled": False},  # type: ignore[arg-type]
        skills=SkillsConfig(roots=(skills_dir,), verify_digest_on_run=True),
    )
    service = AgentService(
        cfg,
        providers={"stub": _make_stub_provider()},
        api_token="super-secret-bearer-token-987654321",
    )
    try:
        empty_run = await service.submit_single(
            "no tools allowed",
            provider="stub",
            allowed_tools=[],
            schedule=False,
        )
        assert list(empty_run.config["allowed_tools"]) == []
        assert service._run_tools(empty_run.config).names() == ()

        # 2. Scheduled skill payload missing skill_sha256 fails closed.
        missing_hash_payload = JobPayload(
            "single",
            {"prompt": "hi", "provider": "stub", "skill_name": "spoofed"},
        )
        with pytest.raises(ValueError, match="requires both skill_path and skill_sha256"):
            await service._submit_scheduled(missing_hash_payload)

        # 3. Scheduled skill outside configured skills.roots fails closed.
        outside_skill = outside_dir / "SKILL.md"
        outside_skill.write_text(
            "---\nname: outside\ndescription: Outside root\n---\nBody.\n",
            encoding="utf-8",
        )
        loaded_outside = load_skill(outside_skill)
        with pytest.raises(ValueError, match="outside configured skills.roots"):
            await service._submit_scheduled(build_skill_job_payload(loaded_outside))

        # 4. list_skills() propagates configured runtime secrets to ThreatScanner.
        leaky_dir = skills_dir / "leaky"
        leaky_dir.mkdir()
        (leaky_dir / "SKILL.md").write_text(
            "---\nname: leaky\ndescription: Leaks token\n---\n"
            "Use token super-secret-bearer-token-987654321 directly.\n",
            encoding="utf-8",
        )
        with pytest.raises(SkillSecurityError):
            service.list_skills()
    finally:
        await service.close()

    # 5. Partial startup() failure closes already-connected MCP subprocesses.
    mock_server = _write_mock_mcp_server(tmp_path / "mock_mcp_rollback.py")
    cfg_mcp = AppConfig(
        data_dir=tmp_path / "data-mcp",
        providers={
            "stub": ProviderSpec.model_validate(
                {
                    "kind": "ollama",
                    "model": "stub-model",
                    "base_url": "http://127.0.0.1:11434",
                }
            )
        },
        tools={"roots": (workspace,)},  # type: ignore[arg-type]
        scheduler={"enabled": False},  # type: ignore[arg-type]
        mcp=McpConfig(
            servers=(
                McpServerSpec(
                    name="rollbackmock",
                    command=(sys.executable, str(mock_server)),
                    enabled=True,
                ),
            )
        ),
    )
    svc_fail = AgentService(cfg_mcp, providers={"stub": _make_stub_provider()})
    svc_fail.channels.startup = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("boom")
    )
    try:
        with pytest.raises(RuntimeError, match="boom"):
            await svc_fail.startup()
        assert svc_fail.mcp_bridge.clients == {}
    finally:
        await svc_fail.close()

    # 6. CancelledError during an in-flight MCP call cleans up the subprocess fail-closed.
    slow_script = tmp_path / "slow_mcp.py"
    slow_script.write_text(
        textwrap.dedent(
            """\
            import json, sys, time
            for raw in sys.stdin:
                msg = json.loads(raw)
                m = msg.get("method")
                if m == "initialize":
                    resp = {"jsonrpc": "2.0", "id": msg["id"], "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "slow", "version": "0.1"},
                    }}
                elif m == "notifications/initialized":
                    continue
                elif m == "tools/call":
                    time.sleep(5)
                    resp = {"jsonrpc": "2.0", "id": msg["id"], "result": {"content": []}}
                else:
                    resp = {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
                sys.stdout.write(json.dumps(resp) + "\\n")
                sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )
    client = McpStdioClient(
        McpStdioClientConfig(
            name="slow",
            command=(sys.executable, str(slow_script)),
            timeout_seconds=10.0,
        )
    )
    await client.start()
    task = asyncio.create_task(client.call_tool("hang", {}))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.is_running is False


def test_cli_skills_resolve_by_name_and_once_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "data_dir": str(tmp_path / "data"),
                "providers": {
                    "ollama": {
                        "kind": "ollama",
                        "model": "llama3.2",
                        "base_url": "http://127.0.0.1:11434",
                    }
                },
                "tools": {"roots": [str(workspace)]},
                "skills": {"roots": [str(ROOT / "examples" / "skills")]},
            }
        ),
        encoding="utf-8",
    )

    res_by_name = RUNNER.invoke(
        cli_app,
        ["--config", str(config_path), "skills", "inspect", "daily-repo-audit", "--json"],
    )
    assert res_by_name.exit_code == 0, res_by_name.output
    assert json.loads(res_by_name.output)["name"] == "daily-repo-audit"

    posted: list[dict[str, Any]] = []

    class _FakeClient:
        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def request(
            self,
            method: str,
            path: str,
            *,
            json: dict[str, Any] | None = None,
            params: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            posted.append({"method": method, "path": path, "json": json})
            return {"id": "job_once_1", "status": "scheduled"}

    monkeypatch.setattr(CliState, "client", lambda self: _FakeClient())

    res_once = RUNNER.invoke(
        cli_app,
        [
            "--config",
            str(config_path),
            "skills",
            "schedule",
            "daily-repo-audit",
            "--once",
            "2026-12-02T09:00:00",
            "--timezone",
            "Asia/Seoul",
            "--json",
        ],
    )
    assert res_once.exit_code == 0, res_once.output
    assert posted[-1]["json"]["schedule"] == {
        "kind": "once",
        "once_at": "2026-12-02T09:00:00",
        "timezone": "Asia/Seoul",
    }


