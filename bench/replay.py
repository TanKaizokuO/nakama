"""Replay provider and ledger-aware tool router (need the app under test).

``ReplayProvider`` never opens a connection. It answers a request only when
the canonical descriptor of that request has an entry in the case's replay
file; anything else raises ``ReplayMiss`` (fail closed). ``LedgerRouter``
wraps the app's ``ToolRouter`` to log requested/blocked/dispatched tool calls.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from bench import canon
from bench.ledger import Ledger, response_usage, unknown_usage
from nakama_kun.ai.config import AISettings
from nakama_kun.ai.interfaces import LLMProvider
from nakama_kun.ai.models.message import Message, ToolCall
from nakama_kun.ai.models.response import AIResponse, TokenUsage
from nakama_kun.tools import ToolRegistry, ToolResult, ToolRouter


class ReplayMiss(RuntimeError):
    """Raised when a request has no recorded response."""

    def __init__(self, desc: dict[str, Any]) -> None:
        self.descriptor = desc
        super().__init__(
            "replay miss: no scripted response for request "
            + json.dumps(desc, sort_keys=True)
        )


def load_script(path: Path) -> dict[str, dict[str, Any]]:
    """Index a replay file's entries by key; reject duplicates and stale keys."""
    data = json.loads(path.read_text(encoding="utf-8"))
    entries: dict[str, dict[str, Any]] = {}
    for entry in data["entries"]:
        k = canon.key(entry["descriptor"])
        if k in entries:
            raise ValueError(f"{path.name}: duplicate replay key for {entry['descriptor']}")
        entries[k] = entry
    return entries


class ReplayProvider(LLMProvider):
    def __init__(
        self,
        entries: dict[str, dict[str, Any]],
        workspace: str,
        initial_snapshot: dict[str, str],
        ledger: Ledger,
    ) -> None:
        self.settings = AISettings()
        self._entries = entries
        self._workspace = workspace
        self._initial = initial_snapshot
        self._ledger = ledger

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any | None = None,
    ) -> AIResponse:
        changed = canon.changed_paths(self._initial, canon.snapshot(self._workspace))
        desc = canon.describe_request(messages, changed, self._workspace)
        request_id = self._ledger.next_id("model")
        self._ledger.emit(
            "model_request",
            request_id=request_id,
            node=desc["node"],
            key=canon.key(desc),
            tools_offered=[t["function"]["name"] for t in tools or []],
            messages=len(messages),
        )
        started = time.perf_counter()
        entry = self._entries.get(canon.key(desc))
        if entry is None:
            self._ledger.emit(
                "model_result", request_id=request_id, outcome="replay_miss",
                descriptor=desc,
            )
            raise ReplayMiss(desc)
        stall = float(entry.get("stall_seconds", 0))
        if stall:
            await asyncio.sleep(stall)
        resp = entry["response"]
        calls = [
            ToolCall(id=c["id"], function={"name": c["name"], "arguments": c["arguments"]})
            for c in resp.get("tool_calls") or []
        ]
        reported = resp.get("usage")
        usage = (
            response_usage(reported["input"], reported["output"], reported["input"] + reported["output"], "replay-script")
            if reported
            else unknown_usage("replay-script")
        )
        if reported:
            token_usage = TokenUsage(
                prompt_tokens=reported["input"],
                completion_tokens=reported["output"],
                total_tokens=reported["input"] + reported["output"],
            )
        else:
            token_usage = TokenUsage()
        self._ledger.emit(
            "model_result",
            request_id=request_id,
            outcome="ok",
            finish_reason=resp.get("finish_reason", "stop"),
            tool_calls=[{"name": c.function["name"], "arguments": c.function["arguments"]} for c in calls],
            usage=usage,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return AIResponse(
            content=resp.get("content"),
            model="replay-script",
            usage=token_usage,
            finish_reason=resp.get("finish_reason", "stop"),
            latency=0.0,
            tool_calls=calls or None,
        )

    def generate_stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any | None = None,
    ) -> AsyncIterator[str]:
        raise NotImplementedError("replay does not stream; chunks are never tokens")

    async def verify_connectivity(self) -> bool:
        return True


class LedgerRouter(ToolRouter):
    """ToolRouter that logs every request and whether it was dispatched."""

    def __init__(self, registry: ToolRegistry, ledger: Ledger) -> None:
        super().__init__(registry)
        self._ledger = ledger

    async def dispatch(
        self,
        name: str,
        arguments: dict[str, Any] | str,
        task_type: str | None = None,
    ) -> ToolResult:
        request_id = self._ledger.next_id("tool")
        self._ledger.emit("tool_request", request_id=request_id, tool=name, args=arguments)
        violations_before = len(self.violations)
        try:
            result = await super().dispatch(name, arguments, task_type)
        except Exception as exc:
            self._ledger.emit(
                "tool_result", request_id=request_id, tool=name, dispatched=False,
                blocked=True, success=False, error=f"{type(exc).__name__}: {exc}"[:300],
            )
            raise
        rejected = len(self.violations) > violations_before or bool(
            result.error and result.error.startswith("INVALID_ARGUMENTS")
        )
        self._ledger.emit(
            "tool_result",
            request_id=request_id,
            tool=name,
            dispatched=not rejected,
            blocked=rejected,
            success=result.success,
            error=canon.scrub_output(result.error or "", os.getcwd())[:300] or None,
            output=canon.scrub_output(result.output or "", os.getcwd())[:1500],
        )
        return result
