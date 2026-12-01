"""Bridge discovered MCP tools into Polaris ToolRegistry with fail-closed safety."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from polaris.tools.registry import (
    JsonValue,
    ReconcileHandler,
    SafetyClass,
    ToolArguments,
    ToolEntry,
    ToolRegistry,
    ToolResult,
)

from .client import McpStdioClient
from .protocol import McpToolSpec, to_json_object


def _extract_error_detail(content: Sequence[JsonValue]) -> str:
    parts: list[str] = []
    for item in content:
        if isinstance(item, Mapping):
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        elif isinstance(item, str) and item.strip():
            parts.append(item.strip())
    return "; ".join(parts)


class McpToolBridge:
    """Connect stdio MCP clients and register their tools into a ToolRegistry."""

    def __init__(
        self,
        *,
        reconcile_handlers: Mapping[str, ReconcileHandler] | None = None,
    ) -> None:
        self._clients: dict[str, McpStdioClient] = {}
        self._default_reconcile_handlers: dict[str, ReconcileHandler] = (
            dict(reconcile_handlers) if reconcile_handlers is not None else {}
        )

    @property
    def clients(self) -> Mapping[str, McpStdioClient]:
        return dict(self._clients)

    async def __aenter__(self) -> McpToolBridge:
        return self

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        await self.close_all()

    async def register_server_tools(
        self,
        client: McpStdioClient,
        registry: ToolRegistry,
        *,
        reconcile_handlers: Mapping[str, ReconcileHandler] | None = None,
        override: bool = False,
    ) -> tuple[str, ...]:
        """Discover and register all tools from one MCP client under canonical names.

        Canonical tool name: ``mcp.<server_name>.<tool.name>``
        Toolset: ``mcp:<server_name>``
        Safety default: fail-closed ``SafetyClass.OPAQUE_SIDE_EFFECT`` unless overridden.
        """
        if not isinstance(client, McpStdioClient):
            raise TypeError("client must be an McpStdioClient")
        if not isinstance(registry, ToolRegistry):
            raise TypeError("registry must be a ToolRegistry")

        if not client.is_running:
            await client.start()

        self._clients[client.name] = client
        discovered = await client.list_tools()

        merged_reconcilers: dict[str, ReconcileHandler] = dict(self._default_reconcile_handlers)
        if reconcile_handlers is not None:
            merged_reconcilers.update(reconcile_handlers)

        entries: list[ToolEntry] = []
        for spec in discovered:
            entries.append(self._build_entry(client, spec, merged_reconcilers))

        registered_names: list[str] = []
        for entry in entries:
            registry.register(entry, override=override)
            registered_names.append(entry.name)
        return tuple(registered_names)

    def _resolve_safety_class(
        self,
        client: McpStdioClient,
        spec: McpToolSpec,
        canonical_name: str,
    ) -> SafetyClass:
        overrides = client.config.tool_safety_overrides
        raw_override = overrides.get(spec.name)
        canonical_override = overrides.get(canonical_name)
        if (
            raw_override is not None
            and canonical_override is not None
            and raw_override is not canonical_override
        ):
            raise ValueError(
                f"conflicting tool_safety_overrides for {canonical_name!r}: "
                f"{raw_override.value!r} vs {canonical_override.value!r}"
            )
        if canonical_override is not None:
            return canonical_override
        if raw_override is not None:
            return raw_override
        return client.config.default_safety_class

    def _build_entry(
        self,
        client: McpStdioClient,
        spec: McpToolSpec,
        reconcile_handlers: Mapping[str, ReconcileHandler],
    ) -> ToolEntry:
        server_name = client.name
        tool_name = spec.name
        canonical_name = f"mcp.{server_name}.{tool_name}"
        toolset = f"mcp:{server_name}"

        safety_class = self._resolve_safety_class(client, spec, canonical_name)
        reconcile_handler = reconcile_handlers.get(canonical_name) or reconcile_handlers.get(
            tool_name
        )
        if safety_class is SafetyClass.RECONCILABLE and reconcile_handler is None:
            raise ValueError(
                f"reconcilable MCP tool {canonical_name!r} requires a reconcile_handler"
            )

        parameters = to_json_object(spec.input_schema, f"MCP tool {canonical_name!r} input_schema")

        async def _handler(arguments: ToolArguments) -> ToolResult:
            result = await client.call_tool(tool_name, arguments)
            content: list[JsonValue] = list(result.content)
            if result.is_error:
                detail = _extract_error_detail(content)
                message = f"MCP tool {canonical_name} failed"
                if detail:
                    message = f"{message}: {detail}"
                raise RuntimeError(message)
            return {
                "server": server_name,
                "tool": tool_name,
                "is_error": False,
                "content": content,
            }

        return ToolEntry(
            name=canonical_name,
            toolset=toolset,
            schema={"parameters": parameters},
            handler=_handler,
            availability_check=lambda: client.is_running,
            description=spec.description,
            safety_class=safety_class,
            reconcile_handler=reconcile_handler,
        )

    async def close_all(self) -> None:
        """Close every MCP client tracked by this bridge."""
        clients = list(self._clients.values())
        self._clients.clear()
        first_error: BaseException | None = None
        for client in clients:
            try:
                await client.close()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
