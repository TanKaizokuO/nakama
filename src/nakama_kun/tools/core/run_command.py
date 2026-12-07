"""tools/core/run_command.py — RunCommandTool implementation.

Lifecycle of one call:

1. :func:`~nakama_kun.tools.command_policy.classify_command` decides allow /
   approval-required / deny *before* any process exists.  Approval-required
   commands run only if an interactive :class:`CommandApprover` says yes;
   without one (Telegram, web, benchmark) they are refused.
2. The command starts with asyncio in its own session (process group), with
   an allow-listed environment so API keys and tokens are not inherited.
3. stdout and stderr are drained concurrently under one combined byte cap;
   bytes past the cap are read and discarded so the child never blocks.
4. On timeout or cancellation the whole process group is terminated, then
   killed, and the leader is reaped.  After a normal exit any leftover
   members of the group are killed too.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
from collections.abc import Iterable, Mapping
from typing import Any

from loguru import logger

from nakama_kun.tools.command_policy import (
    CommandApprover,
    Verdict,
    classify_command,
    redact_command,
)
from nakama_kun.tools.exceptions import CommandTimeoutError
from nakama_kun.tools.interfaces import BaseTool, ToolResult

_DEFAULT_TIMEOUT: int = 30  # seconds
_MAX_TIMEOUT: int = 600  # seconds
_MAX_OUTPUT_BYTES: int = 8_000  # combined stdout + stderr bytes kept
_READ_CHUNK: int = 4_096
_TERM_GRACE_S: float = 1.0
_POLL_S: float = 0.02

# Environment variables a child may inherit.  Everything else is dropped.
_ENV_ALLOW: frozenset[str] = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ",
        "TMPDIR", "TMP", "TEMP", "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHASHSEED",
        "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONUNBUFFERED",
        "NO_COLOR", "FORCE_COLOR", "CI", "COLUMNS", "LINES", "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)
_ENV_ALLOW_PREFIXES: tuple[str, ...] = ("LC_",)
# Extra names to pass through, comma-separated (never secret-looking names).
ENV_PASSTHROUGH_VAR = "NAKAMA_COMMAND_ENV_ALLOW"
_SECRET_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASSW|PWD|CREDENTIAL|AUTH|COOKIE|SESSION|PRIVATE|CERT_PASS",
    re.IGNORECASE,
)


def build_child_env(
    source: Mapping[str, str] | None = None,
    extra_allow: Iterable[str] = (),
) -> dict[str, str]:
    """Return an allow-listed copy of *source* (default ``os.environ``)."""
    src = os.environ if source is None else source
    extra = {n.strip() for n in src.get(ENV_PASSTHROUGH_VAR, "").split(",") if n.strip()}
    extra |= set(extra_allow)
    env: dict[str, str] = {}
    for name, value in src.items():
        allowed = name in _ENV_ALLOW or name.startswith(_ENV_ALLOW_PREFIXES) or name in extra
        if allowed and not _SECRET_NAME.search(name):
            env[name] = value
    return env


class _BoundedCapture:
    """Keeps at most *limit* bytes across both streams."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0
        self.data: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        self.truncated: dict[str, bool] = {"stdout": False, "stderr": False}

    def add(self, which: str, chunk: bytes) -> None:
        room = self.limit - self.used
        if len(chunk) > room:
            self.truncated[which] = True
            chunk = chunk[: max(room, 0)]
        self.data[which] += chunk
        self.used += len(chunk)

    def text(self, which: str) -> str:
        out = self.data[which].decode("utf-8", errors="replace")
        if self.truncated[which]:
            out += f"\n...[{which} truncated]"
        return out


async def _drain(stream: asyncio.StreamReader | None, which: str, cap: _BoundedCapture) -> None:
    if stream is None:
        return
    while True:
        chunk = await stream.read(_READ_CHUNK)
        if not chunk:
            return
        cap.add(which, chunk)


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


async def _leader_exit(proc: asyncio.subprocess.Process) -> int:
    """Wait for the leader to exit.

    ``Process.wait()`` also waits for the pipes to close, which a surviving
    descendant can hold open indefinitely; the child watcher sets
    ``returncode`` as soon as the leader itself is reaped.
    """
    while proc.returncode is None:
        await asyncio.sleep(_POLL_S)
    return proc.returncode


async def _terminate_group(proc: asyncio.subprocess.Process) -> None:
    """SIGTERM the process group, SIGKILL after a grace period, reap the leader."""
    _signal_group(proc.pid, signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(_leader_exit(proc), _TERM_GRACE_S)
    _signal_group(proc.pid, signal.SIGKILL)
    await _leader_exit(proc)


async def _settle(
    proc: asyncio.subprocess.Process, readers: asyncio.Future[Any]
) -> None:
    """Finish draining and close the transport, bounded by a grace period.

    A descendant that escaped the group (``setsid``) could keep a pipe open;
    it is not waited on beyond the grace period.
    """
    await asyncio.wait({readers}, timeout=_TERM_GRACE_S)
    if not readers.done():
        readers.cancel()
        return
    if not readers.cancelled():
        readers.exception()  # mark retrieved; drain errors only lose output
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), _TERM_GRACE_S)


class RunCommandTool(BaseTool):
    """Execute a policy-checked command and capture bounded output."""

    name = "run_command"
    description = (
        "Execute a command in the workspace and return its stdout, stderr, and exit code. "
        f"Commands time out after {_DEFAULT_TIMEOUT} seconds by default. "
        "A command policy runs first: destructive commands, privilege elevation, "
        "command substitution, subshells, background jobs and piping into a shell "
        "are refused; installs, network tools and unknown programs need approval, "
        "which is unavailable in non-interactive modes. "
        "Prefer file tools for reading/writing."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "cmd": {
                "type": "string",
                "description": "The command to execute (single line).",
            },
            "timeout": {
                "type": "integer",
                "description": (
                    f"Maximum seconds to wait before killing the process "
                    f"(default {_DEFAULT_TIMEOUT}, max {_MAX_TIMEOUT})."
                ),
            },
        },
        "required": ["cmd"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        cwd: str | None = None,
        approver: CommandApprover | None = None,
        max_output_bytes: int = _MAX_OUTPUT_BYTES,
        env_allow: Iterable[str] = (),
    ) -> None:
        self._cwd = cwd  # None → inherited from the calling process
        self._approver = approver  # None → non-interactive: approval means denial
        self._max_output_bytes = max_output_bytes
        self._env_allow = tuple(env_allow)

    async def execute(self, **kwargs: Any) -> ToolResult:  # noqa: ANN401
        cmd: str = kwargs.get("cmd", "")
        try:
            timeout = int(kwargs.get("timeout", _DEFAULT_TIMEOUT))
        except (TypeError, ValueError):
            timeout = _DEFAULT_TIMEOUT
        if timeout <= 0:
            timeout = _DEFAULT_TIMEOUT
        timeout = min(timeout, _MAX_TIMEOUT)

        if not cmd:
            return ToolResult(success=False, error="'cmd' argument is required.")

        root = self._cwd or os.getcwd()
        decision = classify_command(cmd, root)
        safe_cmd = redact_command(cmd)
        if decision.verdict is Verdict.DENY:
            logger.warning(f"run_command denied by policy ({decision.reason}): {safe_cmd}")
            return ToolResult(
                success=False,
                error=f"POLICY_DENIED: {decision.reason}. The command was not run.",
            )
        if decision.verdict is Verdict.APPROVAL_REQUIRED:
            approved = False
            if self._approver is not None:
                try:
                    approved = await self._approver.approve_command(cmd, decision.reason)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"run_command approval failed: {exc}")
                    approved = False
            if not approved:
                why = (
                    "approval was rejected"
                    if self._approver is not None
                    else "no interactive approver is available in this mode"
                )
                logger.warning(
                    f"run_command needs approval ({decision.reason}); {why}: {safe_cmd}"
                )
                return ToolResult(
                    success=False,
                    error=(
                        f"APPROVAL_REQUIRED: {decision.reason}; {why}. The command was not run."
                    ),
                )

        return await self._spawn(cmd, decision.argv, timeout, safe_cmd)

    async def _spawn(
        self, cmd: str, argv: tuple[str, ...] | None, timeout: int, safe_cmd: str
    ) -> ToolResult:
        env = build_child_env(extra_allow=self._env_allow)
        common: dict[str, Any] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": self._cwd,
            "env": env,
            "start_new_session": True,  # own process group for cleanup
        }
        try:
            if argv is not None:
                proc = await asyncio.create_subprocess_exec(*argv, **common)
            else:
                proc = await asyncio.create_subprocess_shell(cmd, **common)
        except FileNotFoundError as exc:
            return self._result(127, "", f"command not found: {exc.filename or argv}")
        except Exception as exc:  # noqa: BLE001
            return ToolResult(success=False, error=f"Failed to run command: {exc}")

        cap = _BoundedCapture(self._max_output_bytes)
        readers = asyncio.gather(
            _drain(proc.stdout, "stdout", cap), _drain(proc.stderr, "stderr", cap)
        )
        try:
            async with asyncio.timeout(timeout):
                await _leader_exit(proc)
                # Leader is done: remove any descendants still in its group so
                # they cannot hold the pipes open or outlive the call.
                _signal_group(proc.pid, signal.SIGKILL)
                await _settle(proc, readers)
        except TimeoutError as err:
            await _terminate_group(proc)
            await _settle(proc, readers)
            raise CommandTimeoutError(
                f"Command timed out after {timeout}s: {safe_cmd!r}"
            ) from err
        except asyncio.CancelledError:
            await asyncio.shield(_terminate_group(proc))
            await asyncio.shield(_settle(proc, readers))
            raise

        code = proc.returncode if proc.returncode is not None else -1
        return self._result(code, cap.text("stdout"), cap.text("stderr"))

    @staticmethod
    def _result(code: int, stdout: str, stderr: str) -> ToolResult:
        success = code == 0
        json_str = json.dumps(
            {"success": success, "exit_code": code, "stdout": stdout, "stderr": stderr}
        )
        if success:
            return ToolResult(success=True, output=json_str)
        return ToolResult(success=False, output=json_str, error=json_str)
