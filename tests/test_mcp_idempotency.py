"""
tests/test_mcp_idempotency.py — Tests for idempotent MCP tool registration.

Covers the four scenarios required by the task specification:

  Test 1 — Double discover_server_tools() produces no additional registrations.
  Test 2 — Double connect_all() leaves ToolRegistry size unchanged with no duplicates.
  Test 3 — Re-running MCP synchronization skips existing tools and increments counters.
  Test 4 — Startup summary metrics correctness: builtin + mcp == total.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import Tool

from nakama_kun.mcp.client import MCPClient
from nakama_kun.mcp.manager import MCPManager
from nakama_kun.mcp.registry import MCPRegistry
from nakama_kun.tools.interfaces import BaseTool
from nakama_kun.tools.registry import ToolRegistry


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class DummyTool(BaseTool):
    """Minimal BaseTool implementation for tests."""

    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:  # type: ignore[override]
        return self._name

    @property
    def description(self) -> str:  # type: ignore[override]
        return f"Dummy tool: {self._name}"

    @property
    def parameters(self) -> dict[str, Any]:  # type: ignore[override]
        return {}

    async def execute(self, **kwargs: Any) -> None:  # type: ignore[override]
        return None


def _make_mock_client(name: str, tools: list[Tool]) -> MagicMock:
    """Create a fully-configured mock MCPClient."""
    mock_ir = MagicMock()
    mock_ir.capabilities = MagicMock()
    mock_ir.capabilities.model_dump.return_value = {}

    client = MagicMock(spec=MCPClient)
    client.name = name
    client.connect = AsyncMock()
    client.disconnect = AsyncMock()
    client.session = MagicMock()
    client.session.initialize_result = mock_ir
    client.list_tools = AsyncMock(return_value=tools)
    return client


def _write_config(workspace: Path, servers: dict) -> None:
    config = workspace / "mcp_config.json"
    config.write_text(
        json.dumps({"mcpServers": servers}),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def clean_registry() -> None:
    """Reset MCPRegistry singleton before each test."""
    MCPRegistry._instance = None


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


# ---------------------------------------------------------------------------
# Test 1 — Double discover_server_tools() produces no additional registrations
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_double_discover_no_extra_registrations(workspace: Path) -> None:
    """Calling discover_server_tools() twice must not grow MCPRegistry tools or counters."""
    _write_config(workspace, {"alpha": {"command": "node", "args": []}})

    manager = MCPManager(workspace_root=str(workspace))
    tools_raw = [
        Tool(name="alpha_read", description="Read", inputSchema={}),
        Tool(name="alpha_write", description="Write", inputSchema={}),
    ]
    client = _make_mock_client("alpha", tools_raw)

    with patch("nakama_kun.mcp.manager.MCPClient", return_value=client):
        await manager.connect_all()

    initial_count = len(manager.registry.list_tools())
    initial_successful = manager.successful_registrations

    assert initial_count == 2, "Expected 2 tools after first discovery"

    # Second discover — server is already in _tools_loaded, should be a no-op
    await manager.discover_server_tools("alpha")

    assert len(manager.registry.list_tools()) == initial_count, (
        "MCPRegistry tool count must not change on second discover"
    )
    assert manager.successful_registrations == initial_successful, (
        "successful_registrations must not increment on second discover"
    )
    # discovery skip counter should have incremented by the number of server tools
    assert manager.duplicate_discovery_skips == 2, (
        "duplicate_discovery_skips should be 2 (one skip per tool in server)"
    )


# ---------------------------------------------------------------------------
# Test 2 — Double connect_all() leaves ToolRegistry size unchanged
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_double_connect_all_stable_registry(workspace: Path) -> None:
    """Calling connect_all() twice must leave ToolRegistry size and tool list unchanged."""
    _write_config(workspace, {"beta": {"command": "node", "args": []}})

    manager = MCPManager(workspace_root=str(workspace))
    tool_registry = ToolRegistry()
    tools_raw = [Tool(name="beta_query", description="Query", inputSchema={})]
    client = _make_mock_client("beta", tools_raw)

    # First connect + register
    with patch("nakama_kun.mcp.manager.MCPClient", return_value=client):
        await manager.connect_all()

    mcp_tools_1 = await manager.get_tools()
    new_tools = [t for t in mcp_tools_1 if not tool_registry.has(t.name)]
    for t in new_tools:
        tool_registry.register(t)

    size_after_first = len(tool_registry)
    names_after_first = set(tool_registry.names())
    assert size_after_first == 1

    # Second connect + register (simulating repeated startup)
    with patch("nakama_kun.mcp.manager.MCPClient", return_value=client):
        await manager.connect_all()

    mcp_tools_2 = await manager.get_tools()
    new_tools_2 = [t for t in mcp_tools_2 if not tool_registry.has(t.name)]
    for t in new_tools_2:
        tool_registry.register(t)

    assert new_tools_2 == [], (
        "No genuinely new tools should surface on second connect_all()"
    )
    assert len(tool_registry) == size_after_first, (
        "ToolRegistry size must be stable after second connect_all()"
    )
    assert set(tool_registry.names()) == names_after_first, (
        "Tool name set must be identical after second connect_all()"
    )

    # Confirm no duplicate MCPTool adapters exist in MCPRegistry
    mcp_tool_names = [t.name for t in manager.registry.list_tools()]
    assert len(mcp_tool_names) == len(set(mcp_tool_names)), (
        "MCPRegistry must not contain duplicate tool entries"
    )


# ---------------------------------------------------------------------------
# Test 3 — Re-running MCP synchronization skips existing, increments counters
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_resync_skips_existing_and_increments_counters(workspace: Path) -> None:
    """After initial registration, re-registering the same tools must:
    - Leave ToolRegistry unchanged.
    - NOT call register() for already-present tools (has() guard prevents it).
    - Increment duplicate_discovery_skips on the manager.
    """
    _write_config(workspace, {"gamma": {"command": "node", "args": []}})

    manager = MCPManager(workspace_root=str(workspace))
    tool_registry = ToolRegistry()

    # Register 3 native built-in tools
    for n in ("read_file", "write_file", "run_command"):
        tool_registry.register(DummyTool(n))

    tools_raw = [
        Tool(name="gamma_a", description="A", inputSchema={}),
        Tool(name="gamma_b", description="B", inputSchema={}),
    ]
    client = _make_mock_client("gamma", tools_raw)

    with patch("nakama_kun.mcp.manager.MCPClient", return_value=client):
        await manager.connect_all()

    mcp_tools = await manager.get_tools()
    new_tools = [t for t in mcp_tools if not tool_registry.has(t.name)]
    for t in new_tools:
        tool_registry.register(t)

    size_after_first = len(tool_registry)  # 3 built-ins + 2 MCP = 5
    assert size_after_first == 5

    # Simulate a re-sync (e.g. periodic health pass calls get_tools again)
    mcp_tools_resync = await manager.get_tools()

    # Pre-flight has() check means register() is never called for existing tools
    new_on_resync = [t for t in mcp_tools_resync if not tool_registry.has(t.name)]
    assert new_on_resync == [], "No new tools should be returned during resync"

    # ToolRegistry must remain unchanged
    assert len(tool_registry) == size_after_first

    # Call connect_all() again to trigger duplicate_discovery_skips
    with patch("nakama_kun.mcp.manager.MCPClient", return_value=client):
        await manager.connect_all()

    assert manager.duplicate_discovery_skips > 0, (
        "duplicate_discovery_skips must be non-zero after second connect_all()"
    )
    # duplicate_registration_prevented should still be 0 because the
    # MCPRegistry inner loop never sees duplicates (tools were not re-discovered)
    assert manager.duplicate_registration_prevented == 0


# ---------------------------------------------------------------------------
# Test 4 — Startup summary metrics correctness: builtin + mcp == total
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_startup_summary_metrics_correctness(workspace: Path) -> None:
    """get_startup_summary() with a ToolRegistry must satisfy:
        builtin_tools + mcp_tools_added == total_registry_tools
    and all duplicate counters must reflect actual skips.
    """
    _write_config(workspace, {
        "server_a": {"command": "node", "args": []},
        "server_b": {"command": "node", "args": []},
    })

    manager = MCPManager(workspace_root=str(workspace))
    tool_registry = ToolRegistry()

    builtin_names = ["read_file", "write_file", "list_files", "run_command"]
    for n in builtin_names:
        tool_registry.register(DummyTool(n))

    mcp_tools_per_server = {
        "server_a": [
            Tool(name="sa_tool_1", description="T1", inputSchema={}),
            Tool(name="sa_tool_2", description="T2", inputSchema={}),
        ],
        "server_b": [
            Tool(name="sb_tool_1", description="T3", inputSchema={}),
        ],
    }
    clients = {
        name: _make_mock_client(name, tools)
        for name, tools in mcp_tools_per_server.items()
    }

    def _get_client(name: str, *args: Any, **kwargs: Any) -> MagicMock:
        return clients[name]

    with patch("nakama_kun.mcp.manager.MCPClient", side_effect=_get_client):
        await manager.connect_all()

    mcp_tools = await manager.get_tools()
    new_tools = [t for t in mcp_tools if not tool_registry.has(t.name)]
    for t in new_tools:
        tool_registry.register(t)

    # --- Core metric invariant ---
    diag = manager.diagnostics(tool_registry=tool_registry)
    assert "builtin_tools" in diag, "diagnostics() must include builtin_tools when tool_registry provided"
    assert "total_registry_tools" in diag, "diagnostics() must include total_registry_tools"

    assert diag["builtin_tools"] + diag["mcp_tools_added"] == diag["total_registry_tools"], (
        f"builtin_tools({diag['builtin_tools']}) + mcp_tools_added({diag['mcp_tools_added']}) "
        f"must == total_registry_tools({diag['total_registry_tools']})"
    )

    # Specific expected values
    assert diag["mcp_tools_added"] == 3  # sa_tool_1, sa_tool_2, sb_tool_1
    assert diag["builtin_tools"] == 4    # read_file, write_file, list_files, run_command
    assert diag["total_registry_tools"] == 7

    # --- Summary string format ---
    summary = manager.get_startup_summary(tool_registry=tool_registry)
    assert "Servers Connected: 2" in summary
    assert "Built-in Tools: 4" in summary
    assert "MCP Tools Added: 3" in summary
    assert "Total Registry Tools: 7" in summary
    assert "Duplicate Discovery Skips:" in summary
    assert "Duplicate Registrations Prevented:" in summary

    # --- Second connect_all() — duplicate_discovery_skips accumulates ---
    with patch("nakama_kun.mcp.manager.MCPClient", side_effect=_get_client):
        await manager.connect_all()

    diag2 = manager.diagnostics(tool_registry=tool_registry)
    assert diag2["duplicate_discovery_skips"] > 0, (
        "Repeated connect_all() must register skips in duplicate_discovery_skips"
    )
    # ToolRegistry must be stable
    assert len(tool_registry) == 7

    summary2 = manager.get_startup_summary(tool_registry=tool_registry)
    assert f"Duplicate Discovery Skips: {diag2['duplicate_discovery_skips']}" in summary2
