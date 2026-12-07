from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any

from loguru import logger
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, InitializeResult, Tool

from nakama_kun.orchestration.budget import current_budget

_SHUTDOWN_GRACE_S = 15.0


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
    ) -> None:
        self.name = name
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

    async def list_tools(self) -> list[Tool]:
        """Lists all tools exposed by the MCP server."""
        if self.session is None:
            raise RuntimeError(f"MCP client '{self.name}' is not connected.")
        try:
            budget = current_budget()
            if budget is not None:
                result = await budget.bounded(
                    self.session.list_tools(), f"mcp '{self.name}' list_tools"
                )
            else:
                result = await self.session.list_tools()
            return list(result.tools)
        except Exception as e:
            logger.error(f"Failed to list tools for MCP server '{self.name}': {e}")
            raise e

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> CallToolResult:
        """Invokes a tool on the MCP server."""
        if self.session is None:
            raise RuntimeError(f"MCP client '{self.name}' is not connected.")
        try:
            # Under a task budget the call is cancelled at the task deadline and
            # the task ends as ``stalled`` (BudgetStop is not an Exception).
            budget = current_budget()
            if budget is not None:
                return await budget.bounded(
                    self.session.call_tool(tool_name, arguments),
                    f"mcp '{self.name}' tool '{tool_name}'",
                )
            return await self.session.call_tool(tool_name, arguments)
        except Exception as e:
            logger.error(f"Failed to call tool '{tool_name}' on MCP server '{self.name}': {e}")
            raise e
