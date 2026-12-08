from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Awaitable
from typing import Any, TypeVar

from loguru import logger
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, InitializeResult, Tool

from nakama_kun.orchestration.budget import current_budget

T = TypeVar("T")

_SHUTDOWN_GRACE_S = 15.0
DEFAULT_CALL_TIMEOUT_S = 120.0


class MCPCallTimeout(Exception):
    """An MCP request got no answer within the per-call timeout.

    Deliberately not a ``TimeoutError``: ``TaskBudget.bounded`` turns that into a
    task-ending stall, while this one is an ordinary tool error and the run goes on.
    """


class MCPClient:
    """Client wrapper managing the stdio lifecycle and session for an MCP server.

    The stdio transport and the session are anyio task groups, which must be
    entered and exited by the same task, innermost first. Servers are connected
    and replaced independently, so each client runs them in its own owner task:
    ``connect`` waits for the handshake, ``disconnect`` asks the owner to leave
    its contexts and waits for the subprocess to be stopped.
    """

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
        call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
    ) -> None:
        self.name = name
        self.call_timeout_s = call_timeout_s
        self.command = command
        self.args = args
        self.env = env
        self.session: ClientSession | None = None
        self.initialize_result: InitializeResult | None = None
        self._owner: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None

    async def connect(self) -> None:
        """Launches the stdio MCP server process and initializes a ClientSession."""
        if self.session is not None:
            return

        # Build merged environment variables
        merged_env = os.environ.copy()
        if self.env:
            merged_env.update(self.env)

        logger.info(f"Connecting to MCP server '{self.name}' via stdio (command: {self.command})")

        server_params = StdioServerParameters(
            command=self.command,
            args=self.args,
            env=merged_env,
        )

        loop = asyncio.get_running_loop()
        ready: asyncio.Future[ClientSession] = loop.create_future()
        self._stop = asyncio.Event()
        self._owner = asyncio.ensure_future(self._own(server_params, ready, self._stop))
        try:
            session = await ready
        except BaseException as e:
            # BaseException on purpose: a cancelled or timed-out handshake must
            # still stop the child process, or it is orphaned.
            logger.error(f"Failed to connect to MCP server '{self.name}': {e!r}")
            if self._owner is not None:
                self._owner.cancel()  # the handshake never finished; do not wait for it
            await self.disconnect()
            raise
        self.session = session
        logger.info(f"Connected to MCP server '{self.name}' successfully.")

    async def _own(
        self,
        params: StdioServerParameters,
        ready: asyncio.Future[ClientSession],
        stop: asyncio.Event,
    ) -> None:
        """Owner task: holds the transport and session open until told to stop."""
        try:
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                self.initialize_result = await session.initialize()
                if not ready.done():
                    ready.set_result(session)
                await stop.wait()
        except BaseException as e:
            if not ready.done():
                ready.set_exception(e)
            elif not isinstance(e, asyncio.CancelledError):
                logger.warning(f"MCP server '{self.name}' transport closed with error: {e!r}")
            if isinstance(e, asyncio.CancelledError):
                raise
        finally:
            self.session = None
            if not ready.done():
                ready.cancel()

    async def disconnect(self) -> None:
        """Gracefully shuts down the connection and stops the server process."""
        owner, stop = self._owner, self._stop
        self._owner = self._stop = None
        self.session = None
        if owner is None:
            return
        logger.info(f"Disconnecting from MCP server '{self.name}'...")
        if stop is not None:
            stop.set()
        try:
            # Shielded so that a cancelled caller still waits for the process to stop.
            await asyncio.shield(self._reap(owner))
        except Exception as e:
            logger.warning(f"Error during disconnect cleanup for '{self.name}': {e}")

    @staticmethod
    async def _reap(owner: asyncio.Task[None]) -> None:
        try:
            await asyncio.wait_for(asyncio.shield(owner), timeout=_SHUTDOWN_GRACE_S)
        except TimeoutError:
            owner.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await owner
        except (asyncio.CancelledError, Exception):
            # The owner task ended by itself (server died or handshake failed).
            if not owner.done():
                owner.cancel()

    async def _request(self, awaitable: Awaitable[T], what: str) -> T:
        """Await one request, bounded by the per-call timeout and any task budget.

        The per-call timeout always applies, so a hung server cannot block a call
        forever when no budget is active. Under a budget the call is also cut at
        the budget's remaining time (``min(call timeout, remaining)``): the
        per-call timeout is the inner bound and surfaces as ``MCPCallTimeout``;
        the budget is the outer bound and ends the task as ``stalled``.
        The session stays open after a timeout; if the server is wedged, the
        next call times out too and ``MCPManager.reconnect`` replaces it.
        """

        async def limited() -> T:
            try:
                return await asyncio.wait_for(awaitable, timeout=self.call_timeout_s)
            except TimeoutError:
                raise MCPCallTimeout(
                    f"MCP server '{self.name}' did not answer {what} within "
                    f"{self.call_timeout_s:g}s; the call was cancelled"
                ) from None

        budget = current_budget()
        if budget is not None:
            return await budget.bounded(limited(), f"mcp '{self.name}' {what}")
        return await limited()

    async def list_tools(self) -> list[Tool]:
        """Lists all tools exposed by the MCP server."""
        if self.session is None:
            raise RuntimeError(f"MCP client '{self.name}' is not connected.")
        try:
            result = await self._request(self.session.list_tools(), "list_tools")
            return list(result.tools)
        except Exception as e:
            logger.error(f"Failed to list tools for MCP server '{self.name}': {e}")
            raise e

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> CallToolResult:
        """Invokes a tool on the MCP server."""
        if self.session is None:
            raise RuntimeError(f"MCP client '{self.name}' is not connected.")
        try:
            # Under a task budget the call is also cancelled at the task deadline
            # and the task ends as ``stalled`` (BudgetStop is not an Exception).
            return await self._request(
                self.session.call_tool(tool_name, arguments), f"tool '{tool_name}'"
            )
        except Exception as e:
            logger.error(f"Failed to call tool '{tool_name}' on MCP server '{self.name}': {e}")
            raise e
