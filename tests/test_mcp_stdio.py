"""Configured MCP server lifecycle over a real stdio subprocess (issue #15, H2.8).

Every test starts ``tests/fixtures/mcp_stdio_server.py`` as a real child process
speaking MCP over stdin/stdout through the SDK transport. Nothing is mocked: no
network, no user-installed server, and every server runs in a temp directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from nakama_kun.mcp.abstractions import MCPServerStatus
from nakama_kun.mcp.client import MCPClient
from nakama_kun.mcp.manager import MCPManager
from nakama_kun.orchestration.budget import (
    DependencyStalled,
    TaskBudget,
    task_budget_scope,
)
from nakama_kun.tools.registry import ToolRegistry
from nakama_kun.tools.router import ToolRouter
from nakama_kun.utils.telemetry import TelemetryCollector

FIXTURE = Path(__file__).parent / "fixtures" / "mcp_stdio_server.py"
BUILT_INS = {"read_file", "write_file", "list_files", "search_files", "run_command"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    """True while the process exists and is not a zombie awaiting reaping."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


async def _wait_gone(pid: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not _pid_alive(pid)


async def _read_pid(pid_file: Path, timeout: float = 8.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip():
            return int(pid_file.read_text(encoding="utf-8").strip())
        await asyncio.sleep(0.05)
    raise AssertionError(f"fixture never wrote {pid_file}")


class Servers:
    """Config and pid-file bookkeeping for the fixture servers of one test."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.workspace = root / "ws"
        self.workspace.mkdir(parents=True)
        self.config: dict[str, Any] = {}
        self.pids: dict[str, Path] = {}

    def add(self, name: str, **env: str) -> Path:
        pid_file = self.root / f"{name}.pid"
        self.pids[name] = pid_file
        self.config[name] = {
            "command": sys.executable,
            "args": [str(FIXTURE), "--name", name],
            "env": {"MCP_FIXTURE_PID_FILE": str(pid_file), **env},
        }
        (self.workspace / "mcp_config.json").write_text(
            json.dumps({"mcpServers": self.config}), encoding="utf-8"
        )
        return pid_file

    def client(self, name: str) -> MCPClient:
        cfg = self.config[name]
        return MCPClient(name, cfg["command"], cfg["args"], cfg["env"])

    def manager(self) -> MCPManager:
        return MCPManager(workspace_root=str(self.workspace))

    def live_pids(self) -> list[int]:
        out = []
        for pid_file in self.pids.values():
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip():
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                if _pid_alive(pid):
                    out.append(pid)
        return out


@pytest.fixture
async def servers(tmp_path: Path) -> AsyncIterator[Servers]:
    """Fixture servers for one test; kills any survivor so a failure cannot leak."""
    srv = Servers(tmp_path / "mcp")
    try:
        yield srv
    finally:
        for pid in srv.live_pids():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


async def _expect_stall(tool_name: str, manager: MCPManager, limit: float) -> DependencyStalled:
    tool = manager.registry.find_tool(tool_name)
    assert tool is not None
    budget = TaskBudget(max_seconds=30, dependency_timeout_s=limit)
    with task_budget_scope(budget), pytest.raises(DependencyStalled) as info:
        await tool.execute()
    return info.value


# ---------------------------------------------------------------------------
# Handshake, discovery, a real call
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_handshake_discovery_and_call_over_real_stdio(servers: Servers) -> None:
    pid_file = servers.add("alpha")
    client = servers.client("alpha")
    await client.connect()
    try:
        assert client.session is not None
        init = client.session.get_server_capabilities()
        assert init is not None and init.tools is not None  # MCP initialize completed

        tools = {t.name: t for t in await client.list_tools()}
        assert set(tools) == {"echo", "read_file", "whoami", "stall", "slow"}
        assert tools["echo"].inputSchema["properties"]["text"]["type"] == "string"

        result = await client.call_tool("echo", {"text": "hi"})
        assert not result.isError
        assert result.content[0].text == "alpha:hi"  # type: ignore[union-attr]

        pid = await _read_pid(pid_file)
        assert (await client.call_tool("whoami", {})).content[0].text == str(pid)  # type: ignore[union-attr]
        assert pid != os.getpid()
    finally:
        await client.disconnect()
    assert await _wait_gone(pid)


@pytest.mark.anyio
async def test_manager_discovers_and_calls_through_the_router(servers: Servers) -> None:
    servers.add("alpha")
    manager = servers.manager()
    try:
        await manager.connect_all()
        server = manager.registry.get_server("alpha")
        assert server is not None and server.status == MCPServerStatus.CONNECTED
        assert server.capabilities.get("tools") is not None

        registry = ToolRegistry()
        for tool in manager.registry.list_tools():
            registry.register(tool)
        router = ToolRouter(registry)

        ok = await router.dispatch("echo", {"text": "routed"})
        assert ok.success and ok.output == "alpha:routed"
    finally:
        await manager.disconnect_all()


# ---------------------------------------------------------------------------
# Namespacing across servers
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_tool_names_are_namespaced_across_servers(servers: Servers) -> None:
    servers.add("alpha")
    servers.add("beta")
    manager = servers.manager()
    try:
        await manager.connect_all()
        names = [t.name for t in manager.registry.list_tools()]
        assert len(names) == len(set(names)) == 10

        # Built-in collision: both servers expose read_file, so both are renamed.
        assert not BUILT_INS & set(names)
        assert {"mcp_alpha_read_file", "mcp_beta_read_file"} <= set(names)
        # Cross-server collision: the first server keeps ``echo``, the second is renamed.
        assert "echo" in names and "mcp_beta_echo" in names
        assert manager.conflicts_renamed >= 4

        # Each name routes to the server that owns it.
        echo = manager.registry.find_tool("echo")
        beta_echo = manager.registry.find_tool("mcp_beta_echo")
        assert echo is not None and beta_echo is not None
        assert (await echo.execute(text="x")).output == "alpha:x"
        assert (await beta_echo.execute(text="x")).output == "beta:x"
        assert beta_echo.original_name == "echo"
        renamed = manager.registry.find_tool("mcp_beta_read_file")
        assert renamed is not None
        assert (await renamed.execute(path="p")).output == "beta:inert:p"
    finally:
        await manager.disconnect_all()


# ---------------------------------------------------------------------------
# Per-call timeout
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_stalled_call_times_out_and_is_not_success(servers: Servers) -> None:
    servers.add("alpha")
    manager = servers.manager()
    try:
        await manager.connect_all()
        started = time.monotonic()
        stop = await _expect_stall("stall", manager, limit=0.5)
        assert time.monotonic() - started < 5
        assert stop.outcome == "stalled"
        assert stop.dependency == "mcp 'alpha' tool 'stall'"

        # The cancelled call did not poison the session: a fresh budget still works.
        echo = manager.registry.find_tool("echo")
        assert echo is not None
        with task_budget_scope(TaskBudget(max_seconds=30, dependency_timeout_s=5)):
            assert (await echo.execute(text="after")).output == "alpha:after"
    finally:
        await manager.disconnect_all()


@pytest.mark.anyio
async def test_hung_call_without_a_budget_times_out_and_session_recovers(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_CALL_TIMEOUT_S", "0.5")
    servers.add("alpha")
    manager = servers.manager()
    try:
        await manager.connect_all()
        slow = manager.registry.find_tool("slow")
        echo = manager.registry.find_tool("echo")
        assert slow is not None and echo is not None

        started = time.monotonic()
        # The outer wait_for only keeps a regression from hanging the suite.
        result = await asyncio.wait_for(slow.execute(seconds=3600), timeout=10)
        assert time.monotonic() - started < 5
        assert not result.success
        assert result.error is not None and "did not answer" in result.error
        assert "0.5s" in result.error

        # The run is not crashed and the session still serves the next call.
        assert (await asyncio.wait_for(echo.execute(text="after"), timeout=10)).output == (
            "alpha:after"
        )

        # A call that finishes inside the timeout is unaffected.
        quick = await asyncio.wait_for(slow.execute(seconds=0.05), timeout=10)
        assert quick.success and quick.output == "alpha:slept"
    finally:
        await manager.disconnect_all()
    assert not servers.live_pids()


@pytest.mark.anyio
async def test_stalled_call_does_not_outlive_shutdown(servers: Servers) -> None:
    pid_file = servers.add("alpha")
    manager = servers.manager()
    await manager.connect_all()
    pid = await _read_pid(pid_file)
    await _expect_stall("stall", manager, limit=0.3)
    await manager.disconnect_all()
    assert await _wait_gone(pid)


# ---------------------------------------------------------------------------
# Server dies, then reconnect
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_reconnect_after_the_server_dies(servers: Servers) -> None:
    pid_file = servers.add("alpha")
    manager = servers.manager()
    try:
        await manager.connect_all()
        old_pid = await _read_pid(pid_file)
        before = [t.name for t in manager.registry.list_tools()]
        echo = manager.registry.find_tool("echo")
        assert echo is not None and (await echo.execute(text="1")).success

        os.kill(old_pid, signal.SIGKILL)
        assert await _wait_gone(old_pid)

        # A call to the dead server fails; it must neither hang nor look like success.
        dead = await asyncio.wait_for(echo.execute(text="2"), timeout=10)
        assert not dead.success

        pid_file.unlink()
        assert await manager.reconnect("alpha") is True
        new_pid = await _read_pid(pid_file)
        assert new_pid != old_pid and _pid_alive(new_pid)

        server = manager.registry.get_server("alpha")
        assert server is not None and server.status == MCPServerStatus.CONNECTED
        assert [t.name for t in manager.registry.list_tools()] == before  # no stale duplicates
        fresh = manager.registry.find_tool("echo")
        assert fresh is not None and fresh is not echo
        assert (await fresh.execute(text="3")).output == "alpha:3"
        assert len(manager.clients) == 1
    finally:
        await manager.disconnect_all()
    assert not servers.live_pids()


@pytest.mark.anyio
async def test_reconnect_replaces_a_live_server_without_orphaning_it(servers: Servers) -> None:
    pid_file = servers.add("alpha")
    manager = servers.manager()
    try:
        await manager.connect_all()
        old_pid = await _read_pid(pid_file)
        assert await manager.reconnect("alpha") is True
        assert await _wait_gone(old_pid)  # the replaced process was shut down, not leaked
    finally:
        await manager.disconnect_all()
    assert not servers.live_pids()


@pytest.mark.anyio
async def test_reconnect_counts_once_per_reconnect(servers: Servers) -> None:
    servers.add("alpha")
    manager = servers.manager()
    collector = TelemetryCollector.get_instance()
    try:
        await manager.connect_all()
        assert collector.mcp_reconnect_count == 0  # first connect is not a reconnect

        assert await manager.reconnect("alpha") is True
        assert collector.mcp_reconnect_count == 1  # was 2: manager and collector both added

        assert await manager.reconnect("alpha") is True
        assert collector.mcp_reconnect_count == 2

        # disconnect_all followed by connect_all is also exactly one reconnect.
        await manager.disconnect_all()
        await manager.connect_all()
        assert collector.mcp_reconnect_count == 3
    finally:
        await manager.disconnect_all()


@pytest.mark.anyio
async def test_reconnect_of_unconfigured_or_failing_server_reports_false(
    servers: Servers,
) -> None:
    servers.add("alpha")
    manager = servers.manager()
    try:
        await manager.connect_all()
        assert await manager.reconnect("nope") is False

        servers.config["alpha"]["command"] = sys.executable
        servers.config["alpha"]["args"] = ["-c", "raise SystemExit(3)"]
        (servers.workspace / "mcp_config.json").write_text(
            json.dumps({"mcpServers": servers.config}), encoding="utf-8"
        )
        assert await manager.reconnect("alpha") is False
        server = manager.registry.get_server("alpha")
        assert server is not None and server.status == MCPServerStatus.ERROR
        assert "alpha" not in manager.clients
        assert manager.registry.list_tools() == []
    finally:
        await manager.disconnect_all()


# ---------------------------------------------------------------------------
# Cleanup: shutdown, failure, cancellation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_disconnect_all_leaves_no_subprocess(servers: Servers) -> None:
    servers.add("alpha")
    servers.add("beta")
    manager = servers.manager()
    await manager.connect_all()
    pids = [await _read_pid(p) for p in servers.pids.values()]
    assert all(_pid_alive(p) for p in pids)

    await manager.disconnect_all()
    for pid in pids:
        assert await _wait_gone(pid)
    assert manager.clients == {}
    assert all(s.status == MCPServerStatus.DISCONNECTED for s in manager.registry.list_servers())
    assert manager.registry.list_tools() == []


@pytest.mark.anyio
async def test_failing_test_body_still_cleans_up(servers: Servers) -> None:
    pid_file = servers.add("alpha")
    manager = servers.manager()
    pid = 0
    with pytest.raises(RuntimeError, match="boom"):
        try:
            await manager.connect_all()
            pid = await _read_pid(pid_file)
            raise RuntimeError("boom")
        finally:
            await manager.disconnect_all()
    assert await _wait_gone(pid)


@pytest.mark.anyio
async def test_cancelled_call_does_not_leak_the_server(servers: Servers) -> None:
    pid_file = servers.add("alpha")
    manager = servers.manager()
    await manager.connect_all()
    pid = await _read_pid(pid_file)
    stall = manager.registry.find_tool("stall")
    assert stall is not None

    task = asyncio.ensure_future(stall.execute())
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await manager.disconnect_all()
    assert await _wait_gone(pid)


@pytest.mark.anyio
async def test_cancelled_handshake_does_not_leak_the_server(servers: Servers) -> None:
    # The server sleeps before serving, so initialize never completes in time.
    pid_file = servers.add("alpha", MCP_FIXTURE_STARTUP_DELAY="30")
    client = servers.client("alpha")

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(client.connect(), timeout=1.5)

    assert client.session is None
    pid = await _read_pid(pid_file)
    assert await _wait_gone(pid)


@pytest.mark.anyio
async def test_connect_all_survives_a_server_that_never_answers(servers: Servers) -> None:
    servers.add("alpha", MCP_FIXTURE_STARTUP_DELAY="30")
    servers.add("beta")
    manager = servers.manager()
    manager.connect_timeout_s = 1.0
    try:
        await asyncio.wait_for(manager.connect_all(), timeout=20)
        alpha = manager.registry.get_server("alpha")
        assert alpha is not None and alpha.status == MCPServerStatus.ERROR
        assert "alpha" not in manager.clients
        assert {t.name for t in manager.registry.list_tools()} == {
            "echo",
            "mcp_beta_read_file",
            "whoami",
            "stall",
            "slow",
        }
    finally:
        await manager.disconnect_all()
    assert not servers.live_pids()
