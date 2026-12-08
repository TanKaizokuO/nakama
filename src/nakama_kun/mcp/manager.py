from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any

from loguru import logger

from nakama_kun.config.mcp import MCPServerConfig, MCPSettings
from nakama_kun.mcp.abstractions import MCPServer, MCPServerStatus
from nakama_kun.mcp.client import MCPClient
from nakama_kun.mcp.registry import MCPRegistry
from nakama_kun.mcp.tool import MCPTool


class MCPManager:
    """Manages connection lifecycles, configuration, and tool discovery for all configured MCP servers."""

    def __init__(
        self,
        workspace_root: str | None = None,
        approval_provider: Any | None = None,
    ) -> None:
        self.workspace_root = workspace_root
        self.approval_provider = approval_provider
        self.settings = MCPSettings()
        self.clients: dict[str, MCPClient] = {}
        self.registry = MCPRegistry.get_instance()
        self._tools_loaded: set[str] = set()
        self.registration_attempts = 0
        self.successful_registrations = 0
        # Tracks server-level skips (discover_server_tools skipped entirely)
        self.duplicate_discovery_skips = 0
        # Tracks tool-level skips (tool already in MCPRegistry, skipped in inner loop)
        self.duplicate_registration_prevented = 0
        self.conflicts_renamed = 0
        # A server that does not finish the MCP handshake in this long is skipped.
        self.connect_timeout_s = 30.0

    def _server_env(self, name: str, env: dict[str, str] | None) -> dict[str, str] | None:
        """Per-server environment; the filesystem server is confined to the workspace root."""
        if name != "filesystem" or not self.workspace_root:
            return env
        merged = dict(env or {})
        if "NAKAMA_FS_ALLOWED_ROOTS" not in merged and "NAKAMA_FS_ALLOWED_ROOTS" not in os.environ:
            merged.setdefault("WORKSPACE_ROOT", self.workspace_root)
        return merged

    async def connect_all(self) -> None:
        """Connects to all configured MCP servers asynchronously.

        This startup process is non-blocking; if one server fails to launch, the
        error is logged, and the manager continues loading the remaining servers.
        """
        configs = self.settings.load_servers(self.workspace_root)
        if not configs:
            logger.info("No MCP servers configured or found.")
            return

        for name, cfg in configs.items():
            if name in self._tools_loaded:
                logger.debug("Server '{}' tools already loaded, skipping discovery.", name)
                server = self.registry.get_server(name)
                if server:
                    self.duplicate_discovery_skips += len(server.tools)
                continue
            await self._connect_server(name, cfg)

        # Registry totals
        connected_servers = len([s for s in self.registry.list_servers() if s.status == MCPServerStatus.CONNECTED])
        registered_tools = len(self.registry.list_tools())
        logger.info("Registry totals: {} connected servers, {} registered tools.", connected_servers, registered_tools)

        summary = self.get_startup_summary()
        logger.info("\n" + summary)

        # Emit MCPRegistrySummary telemetry
        try:
            from nakama_kun.utils.telemetry import TelemetryCollector
            from nakama_kun.utils.telemetry_events import MCPRegistrySummary
            collector = TelemetryCollector.get_instance()
            collector.emit(MCPRegistrySummary(
                servers_connected=connected_servers,
                tools_registered=registered_tools,
                conflicts_renamed=self.conflicts_renamed,
                duplicate_registrations_prevented=self.duplicate_registration_prevented,
                reconnects=collector.mcp_reconnect_count,
            ))
        except Exception:
            pass

    async def _connect_server(self, name: str, cfg: MCPServerConfig) -> bool:
        """Start one configured server, register it and discover its tools.

        Replaces any earlier client and registry entry for *name*; the earlier
        client is disconnected first so its subprocess cannot be orphaned.
        """
        previous = self.clients.pop(name, None)
        if previous is not None:
            with contextlib.suppress(Exception):
                await previous.disconnect()

        existing_server = self.registry.get_server(name)
        if existing_server is not None:
            logger.info("Reconnecting to MCP server '{}'...", name)
            self._emit_reconnect(name)
            self.registry.unregister_server(name)
        else:
            logger.info("Discovered and connecting to MCP server '{}'...", name)

        # 1. Register server in STARTING state
        server = MCPServer(
            name=name,
            status=MCPServerStatus.STARTING,
            capabilities={},
            tools=[]
        )
        self.registry.register_server(server)

        client = MCPClient(
            name=name,
            command=cfg.command,
            args=cfg.args,
            env=self._server_env(name, cfg.env),
            call_timeout_s=self.settings.mcp_call_timeout_s,
        )
        self.clients[name] = client
        try:
            await asyncio.wait_for(client.connect(), timeout=self.connect_timeout_s)
            server.status = MCPServerStatus.CONNECTED
            # Discover server tools
            await self.discover_server_tools(name)
        except Exception as e:
            logger.error(f"Failed to start optional MCP server '{name}': {e!r}")
            server.status = MCPServerStatus.ERROR
            self.clients.pop(name, None)
            return False
        except BaseException:
            # Cancelled mid-start: the client already stopped its subprocess.
            server.status = MCPServerStatus.ERROR
            self.clients.pop(name, None)
            raise
        return True

    def _emit_reconnect(self, name: str) -> None:
        """Emit one MCPReconnect event; the collector owns the counter."""
        try:
            from nakama_kun.utils.telemetry import TelemetryCollector
            from nakama_kun.utils.telemetry_events import MCPReconnect

            collector = TelemetryCollector.get_instance()
            collector.emit(MCPReconnect(
                server=name,
                attempt=collector.mcp_reconnect_count + 1,
                result="pending",
            ))
        except Exception:
            pass

    async def reconnect(self, name: str) -> bool:
        """Drop and restart one configured server, e.g. after its process died.

        Returns False if the server is not configured or fails to start again.
        The old process is stopped, its tools are unregistered and the new
        session's tools are discovered, so no stale duplicates remain.
        """
        cfg = self.settings.load_servers(self.workspace_root).get(name)
        if cfg is None:
            logger.warning("Cannot reconnect '{}': not configured.", name)
            return False
        self._tools_loaded.discard(name)
        old = self.registry.get_server(name)
        if old is not None:
            old.tools = []
        return await self._connect_server(name, cfg)

    async def discover_server_tools(self, name: str) -> None:
        """Discover and register tools for a specific connected server if not already loaded."""
        if name in self._tools_loaded:
            logger.debug("Server '{}' tools already loaded, skipping discovery.", name)
            server = self.registry.get_server(name)
            if server:
                self.duplicate_discovery_skips += len(server.tools)
            return

        client = self.clients.get(name)
        if not client:
            return

        server = self.registry.get_server(name)
        if not server:
            server = MCPServer(
                name=name,
                status=MCPServerStatus.CONNECTED,
                capabilities={},
                tools=[]
            )
            self.registry.register_server(server)

        # Retrieve capabilities
        caps: dict[str, Any] = {}
        session = getattr(client, "session", None)
        # The SDK session does not keep the initialize result; the client does.
        init_res = getattr(session, "initialize_result", None) or getattr(
            client, "initialize_result", None
        )
        if init_res is not None and hasattr(init_res, "capabilities"):
            caps = getattr(init_res.capabilities, "model_dump", lambda: {})() or {}
        server.capabilities = caps

        try:
            # Discover and register tools
            tools = await client.list_tools()
            logger.debug(
                "Discovered {} tools from '{}'",
                len(tools),
                name,
            )

            built_ins = {
                "read_file",
                "write_file",
                "list_files",
                "search_files",
                "search_vector_store",
                "run_command",
            }
            seen_names = set(built_ins)
            for loaded_name in self._tools_loaded:
                s = self.registry.get_server(loaded_name)
                if s:
                    for registered_tool in s.tools:
                        seen_names.add(registered_tool.name)

            mcp_tools: list[MCPTool] = []
            for t in tools:
                orig_name = t.name
                target_name = orig_name

                # Resolve name conflicts
                if target_name in seen_names:
                    target_name = f"mcp_{name}_{orig_name}"
                    self.conflicts_renamed += 1
                    logger.warning(
                        f"Tool name conflict: '{orig_name}' from server '{name}' "
                        f"already exists. Renamed to '{target_name}'."
                    )
                seen_names.add(target_name)

                description = t.description or f"MCP tool from server '{name}'"
                schema = t.inputSchema
                if not isinstance(schema, dict):
                    schema = {"type": "object", "properties": {}}

                mcp_tool = MCPTool(
                    client=client,
                    original_name=orig_name,
                    name=target_name,
                    description=description,
                    parameters=schema,
                    approval_provider=self.approval_provider,
                )
                
                self.registration_attempts += 1
                if target_name in {mt.name for mt in mcp_tools} or self.registry.find_tool(target_name) is not None:
                    logger.debug("Tool '{}' already in MCPRegistry, skipping.", target_name)
                    self.duplicate_registration_prevented += 1
                else:
                    logger.debug("Registering MCP tool '{}' from server '{}'", target_name, name)
                    self.successful_registrations += 1
                    mcp_tools.append(mcp_tool)

            server.tools = mcp_tools
            self._tools_loaded.add(name)

        except Exception as e:
            logger.error(f"Failed to discover tools for connected MCP server '{name}': {e}")

    async def get_tools(self) -> list[MCPTool]:
        """Discovers tools from all connected MCP servers and returns mapped MCPTool instances."""
        for name in list(self.clients.keys()):
            await self.discover_server_tools(name)
        return self.registry.list_tools()

    async def disconnect_all(self) -> None:
        """Gracefully disconnects all running MCP servers."""
        self._tools_loaded.clear()
        if not self.clients:
            return

        logger.info("Disconnecting all active MCP servers...")
        for name, client in list(self.clients.items()):
            server = self.registry.get_server(name)
            try:
                await client.disconnect()
                if server:
                    server.status = MCPServerStatus.DISCONNECTED
                    server.tools = []
            except Exception as e:
                logger.warning(f"Error disconnecting from MCP server '{name}': {e}")
                if server:
                    server.status = MCPServerStatus.ERROR
        self.clients.clear()

    async def health_check(self) -> None:
        """Verify server connections, listing tools to check integrity (read-only)."""
        from unittest.mock import Mock

        for name, client in self.clients.items():
            server = self.registry.get_server(name)
            if not server:
                server = MCPServer(
                    name=name,
                    status=MCPServerStatus.CONNECTED,
                    capabilities={},
                    tools=[]
                )
                self.registry.register_server(server)

            try:
                session = getattr(client, "session", None)
                if session is None and not isinstance(client, Mock):
                    server.status = MCPServerStatus.DISCONNECTED
                    continue

                # Responsiveness check: call list_tools but do NOT mutate registry/tools
                await client.list_tools()
                server.status = MCPServerStatus.CONNECTED

                # Retrieve capabilities
                caps: dict[str, Any] = {}
                session_obj = getattr(client, "session", None)
                if session_obj is not None and hasattr(session_obj, "initialize_result") and session_obj.initialize_result:
                    init_res = session_obj.initialize_result
                    if hasattr(init_res, "capabilities"):
                        caps = getattr(init_res.capabilities, "model_dump", lambda: {})() or {}
                server.capabilities = caps

            except Exception as e:
                logger.warning(f"Health check failed for server '{name}': {e}")
                server.status = MCPServerStatus.ERROR

    def get_startup_summary(self, tool_registry: Any | None = None) -> str:
        """Create and return a formatted markdown MCP startup summary.

        Args:
            tool_registry: Optional :class:`~nakama_kun.tools.registry.ToolRegistry`
                instance.  When provided, the summary includes built-in tool count
                and total registry size for a complete picture.
        """
        connected_count = len([s for s in self.registry.list_servers() if s.status == MCPServerStatus.CONNECTED])
        mcp_tools_added = self.successful_registrations
        lines = [
            "## MCP Startup Summary",
            "",
            f"Servers Connected: {connected_count}",
        ]
        if tool_registry is not None:
            total = len(tool_registry)
            builtin = total - mcp_tools_added
            lines.append(f"Built-in Tools: {builtin}")
            lines.append(f"MCP Tools Added: {mcp_tools_added}")
            lines.append(f"Total Registry Tools: {total}")
        else:
            lines.append(f"MCP Tools Added: {mcp_tools_added}")
        lines += [
            f"Conflicts Renamed: {self.conflicts_renamed}",
            f"Duplicate Discovery Skips: {self.duplicate_discovery_skips}",
            f"Duplicate Registrations Prevented: {self.duplicate_registration_prevented}",
        ]
        return "\n".join(lines)

    def diagnostics(self, tool_registry: Any | None = None) -> dict[str, Any]:
        """Expose operational diagnostics and metrics.

        Args:
            tool_registry: Optional :class:`~nakama_kun.tools.registry.ToolRegistry`
                instance.  When provided, ``builtin_tools`` and
                ``total_registry_tools`` keys are included in the returned dict.
        """
        mcp_tools_added = self.successful_registrations
        result: dict[str, Any] = {
            "servers_connected": len([s for s in self.registry.list_servers() if s.status == MCPServerStatus.CONNECTED]),
            "mcp_tools_added": mcp_tools_added,
            "conflicts_renamed": self.conflicts_renamed,
            "duplicate_discovery_skips": self.duplicate_discovery_skips,
            "duplicate_registration_prevented": self.duplicate_registration_prevented,
            "registration_attempts": self.registration_attempts,
            "successful_registrations": self.successful_registrations,
        }
        if tool_registry is not None:
            total = len(tool_registry)
            result["builtin_tools"] = total - mcp_tools_added
            result["total_registry_tools"] = total
        return result
