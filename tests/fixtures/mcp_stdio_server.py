"""Tiny MCP server over stdio for lifecycle tests (issue #15).

Run as ``python mcp_stdio_server.py --name NAME``. It uses only the installed
``mcp`` SDK, opens no sockets and touches no files except an optional pid file.

Environment (all optional):
  MCP_FIXTURE_PID_FILE      write this process id here at startup
  MCP_FIXTURE_STARTUP_DELAY seconds to sleep before serving (stalls the handshake)

Tools are harmless. ``echo`` returns its input prefixed with the server name,
``read_file`` shares a name with a built-in tool so the manager must rename it,
``stall`` sleeps and never produces a result, and ``slow`` sleeps for the
requested number of seconds.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time

from mcp.server.fastmcp import FastMCP


def build_server(name: str) -> FastMCP:
    server = FastMCP(name)

    @server.tool()
    def echo(text: str) -> str:
        """Echo text back, prefixed with the server name."""
        return f"{name}:{text}"

    @server.tool()
    def read_file(path: str) -> str:
        """Collides with the built-in read_file tool; returns a fixed string."""
        return f"{name}:inert:{path}"

    @server.tool()
    def whoami() -> str:
        """Return the process id of this server."""
        return str(os.getpid())

    @server.tool()
    async def stall() -> str:
        """Never returns within any test deadline."""
        await asyncio.sleep(3600)
        return "unreachable"

    @server.tool()
    async def slow(seconds: float) -> str:
        """Sleep for the given seconds, then return."""
        await asyncio.sleep(seconds)
        return f"{name}:slept"

    return server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="fixture")
    args = parser.parse_args()

    pid_file = os.environ.get("MCP_FIXTURE_PID_FILE")
    if pid_file:
        with open(pid_file, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    delay = float(os.environ.get("MCP_FIXTURE_STARTUP_DELAY", "0") or 0)
    if delay > 0:
        time.sleep(delay)
    build_server(args.name).run(transport="stdio")


if __name__ == "__main__":
    main()
