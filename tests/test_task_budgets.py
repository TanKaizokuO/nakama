"""One task budget enforced at model and tool boundaries (issue #11, H2.4).

Offline only: every provider here is a fake, and every tool is inert. The
clock is injected where exact limits matter; stall tests use tiny real waits.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from nakama_kun.ai.config import AISettings
from nakama_kun.ai.interfaces import LLMProvider
from nakama_kun.ai.models.message import Message, ToolCall
from nakama_kun.ai.models.response import AIResponse, TokenUsage
from nakama_kun.ai.providers.openrouter_provider import OpenRouterProvider
from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.mcp.client import MCPClient
from nakama_kun.orchestration.budget import (
    OUTCOME_STALLED,
    BudgetedProvider,
    BudgetExhausted,
    BudgetStop,
    DependencyStalled,
    TaskBudget,
    current_budget,
    task_budget_scope,
)
from nakama_kun.orchestration.runner import build_initial_state, run_agent_task
from nakama_kun.tools.interfaces import BaseTool, ToolResult
from nakama_kun.tools.registry import ToolRegistry
from nakama_kun.tools.router import ToolRouter


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeProvider(LLMProvider):
    """Bounded fake: counts dispatches, optionally stalls or reports usage."""

    def __init__(
        self,
        usage: TokenUsage | None = None,
        stall: bool = False,
        tool_call: str | None = None,
    ) -> None:
        self.settings = AISettings(_env_file=None, openrouter_api_key=None)
        self.calls = 0
        self.usage = usage
        self.stall = stall
        self.tool_call = tool_call
        self.cancelled = False

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any | None = None,
    ) -> AIResponse:
        self.calls += 1
        if self.stall:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if tools and self.tool_call:
            return AIResponse(
                content=None,
                model="fake",
                finish_reason="tool_calls",
                usage=self.usage or TokenUsage(),
                tool_calls=[
                    ToolCall(
                        id=f"call-{self.calls}",
                        type="function",
                        function={"name": self.tool_call, "arguments": {}},
                    )
                ],
            )
        return AIResponse(content="ok", model="fake", usage=self.usage or TokenUsage())

    async def generate_stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any | None = None,
    ) -> AsyncIterator[str]:
        self.calls += 1
        yield "a"
        if self.stall:
            await asyncio.sleep(3600)
        yield "b"

    async def verify_connectivity(self) -> bool:
        return True


class CountingTool(BaseTool):
    name = "dummy"
    description = "inert tool"
    parameters: dict[str, Any] = {"type": "object", "properties": {}, "required": []}

    def __init__(self, stall: bool = False) -> None:
        self.executions = 0
        self.stall = stall
        self.cancelled = False

    async def execute(self, **kwargs: Any) -> ToolResult:
        self.executions += 1
        if self.stall:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return ToolResult(success=True, output="done")


def _router(tool: CountingTool) -> ToolRouter:
    registry = ToolRegistry()
    registry.register(tool)
    return ToolRouter(registry)


MSGS = [Message(role="user", content="hi")]


# ── tool-call limit ──────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_tool_limit_is_exact_and_the_next_call_is_never_dispatched() -> None:
    tool = CountingTool()
    router = _router(tool)
    budget = TaskBudget(max_tool_calls=2)
    with task_budget_scope(budget):
        assert (await router.dispatch("dummy", {})).success
        assert (await router.dispatch("dummy", {})).success
        with pytest.raises(BudgetExhausted) as info:
            await router.dispatch("dummy", {})
    assert info.value.outcome == "budget_exhausted:tools"
    assert tool.executions == 2
    assert budget.tool_calls_dispatched == 2
    assert budget.tool_calls_attempted == 3


# ── wall clock ───────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_expired_deadline_blocks_tools_and_models_before_dispatch() -> None:
    clock = FakeClock()
    budget = TaskBudget(max_seconds=10, clock=clock)
    tool = CountingTool()
    provider = FakeProvider()
    wrapped = BudgetedProvider(provider, budget)
    clock.now += 10  # exactly at the limit
    with task_budget_scope(budget):
        with pytest.raises(BudgetExhausted) as info:
            await _router(tool).dispatch("dummy", {})
        with pytest.raises(BudgetExhausted):
            await wrapped.generate(MSGS)
    assert info.value.outcome == "budget_exhausted:time"
    assert tool.executions == 0
    assert provider.calls == 0


# ── tokens ───────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_token_limit_blocks_model_call_before_dispatch() -> None:
    budget = TaskBudget(max_tokens=5)  # less than any prompt estimate
    provider = FakeProvider()
    with pytest.raises(BudgetExhausted) as info:
        await BudgetedProvider(provider, budget).generate(MSGS)
    assert info.value.outcome == "budget_exhausted:tokens"
    assert provider.calls == 0
    assert budget.model_calls_attempted == 1
    assert budget.model_calls_dispatched == 0


@pytest.mark.anyio
async def test_reported_usage_is_reconciled_exactly() -> None:
    budget = TaskBudget(max_tokens=10_000)
    provider = FakeProvider(usage=TokenUsage(prompt_tokens=30, completion_tokens=12, total_tokens=42))
    await BudgetedProvider(provider, budget).generate(MSGS)
    assert budget.tokens_used == 42
    assert budget.tokens_reserved == 0
    assert budget.unknown_usage_calls == 0


@pytest.mark.anyio
async def test_unknown_usage_is_charged_as_the_reservation_never_zero() -> None:
    budget = TaskBudget(max_tokens=10_000, max_output_tokens_per_call=100)
    provider = FakeProvider(usage=None)  # AIResponse falls back to all-zero TokenUsage
    await BudgetedProvider(provider, budget).generate(MSGS)
    assert budget.tokens_used > 100
    assert budget.unknown_usage_calls == 1
    report = budget.usage_report()
    assert report["tokens_estimated"] is True


@pytest.mark.anyio
async def test_token_budget_runs_out_after_repeated_calls() -> None:
    usage = TokenUsage(prompt_tokens=50, completion_tokens=50, total_tokens=100)
    # Two calls use 200; the 5 left cannot fit the prompt estimate (6 for "hi").
    budget = TaskBudget(max_tokens=205, max_output_tokens_per_call=10)
    provider = FakeProvider(usage=usage)
    wrapped = BudgetedProvider(provider, budget)
    await wrapped.generate(MSGS)
    await wrapped.generate(MSGS)
    with pytest.raises(BudgetExhausted):
        await wrapped.generate(MSGS)
    assert provider.calls == 2
    assert budget.tokens_used == 200


def test_output_cap_shrinks_to_the_remaining_allowance() -> None:
    budget = TaskBudget(max_tokens=20, max_output_tokens_per_call=1000)
    reservation = budget.reserve_model_call(MSGS)
    assert reservation.prompt_estimate == 6
    assert reservation.max_output_tokens == 14


@pytest.mark.anyio
async def test_openrouter_generation_is_capped_to_the_reservation() -> None:
    captured: list[dict[str, Any]] = []

    class _Completions:
        async def create(self, **kwargs: Any) -> Any:
            captured.append(kwargs)
            raise RuntimeError("offline")

    class _Client:
        class chat:  # noqa: N801
            completions = _Completions()

    provider = OpenRouterProvider(AISettings(_env_file=None, openrouter_api_key="x"))
    provider._client = _Client()  # type: ignore[assignment]
    budget = TaskBudget(max_output_tokens_per_call=77)
    with pytest.raises(Exception, match="offline"):
        await BudgetedProvider(provider, budget).generate(MSGS)
    with pytest.raises(Exception, match="offline"):
        await provider.generate(MSGS)  # no budget active: no cap added
    assert captured[0]["max_tokens"] == 77
    assert "max_tokens" not in captured[1]
    # The failed call reported nothing: charged, not zero.
    assert budget.tokens_used > 0


# ── stalls ───────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_stalled_tool_is_cancelled_promptly_with_a_distinct_outcome() -> None:
    tool = CountingTool(stall=True)
    router = _router(tool)
    budget = TaskBudget(dependency_timeout_s=0.05)
    started = time.perf_counter()
    with task_budget_scope(budget), pytest.raises(DependencyStalled) as info:
        await router.dispatch("dummy", {})
    assert time.perf_counter() - started < 2
    assert info.value.outcome == OUTCOME_STALLED
    assert tool.cancelled
    # A stopped task dispatches nothing more.
    with task_budget_scope(budget), pytest.raises(DependencyStalled):
        await router.dispatch("dummy", {})
    assert tool.executions == 1


@pytest.mark.anyio
async def test_stalled_provider_is_cancelled_and_reported_as_stalled() -> None:
    provider = FakeProvider(stall=True)
    budget = TaskBudget(dependency_timeout_s=0.05)
    wrapped = BudgetedProvider(provider, budget)
    with pytest.raises(DependencyStalled):
        await wrapped.generate(MSGS)
    assert provider.cancelled
    assert budget.outcome == "stalled"
    with pytest.raises(DependencyStalled):
        await wrapped.generate(MSGS)
    assert provider.calls == 1


@pytest.mark.anyio
async def test_stalled_stream_is_cut_off() -> None:
    budget = TaskBudget(dependency_timeout_s=0.05)
    chunks: list[str] = []
    with pytest.raises(DependencyStalled):
        async for chunk in BudgetedProvider(FakeProvider(stall=True), budget).generate_stream(MSGS):
            chunks.append(chunk)
    assert chunks == ["a"]
    assert budget.unknown_usage_calls == 1


@pytest.mark.anyio
async def test_stream_within_budget_yields_everything() -> None:
    budget = TaskBudget()
    out = [c async for c in BudgetedProvider(FakeProvider(), budget).generate_stream(MSGS)]
    assert out == ["a", "b"]
    assert budget.tokens_used > 0


@pytest.mark.anyio
async def test_stalled_mcp_call_is_bounded() -> None:
    class _Session:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            await asyncio.sleep(3600)

        async def list_tools(self) -> Any:
            await asyncio.sleep(3600)

    client = MCPClient("fake", "true", [])
    client.session = _Session()  # type: ignore[assignment]
    budget = TaskBudget(dependency_timeout_s=0.05)
    with task_budget_scope(budget), pytest.raises(DependencyStalled) as info:
        await client.call_tool("x", {})
    assert "mcp 'fake'" in info.value.detail
    with task_budget_scope(TaskBudget(dependency_timeout_s=0.05)), pytest.raises(DependencyStalled):
        await client.list_tools()


def test_budget_stop_is_not_swallowed_by_broad_exception_handlers() -> None:
    assert not issubclass(BudgetStop, Exception)


# ── whole task through the compiled graph ────────────────────────────────


def _services(provider: FakeProvider, tool: CountingTool) -> tuple[ChatService, ToolRegistry, ToolRouter]:
    registry = ToolRegistry()
    registry.register(tool)
    return ChatService(provider), registry, ToolRouter(registry)


@pytest.mark.anyio
async def test_runaway_task_ends_budget_exhausted_and_stops_dispatching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider(tool_call="dummy")
    tool = CountingTool()
    chat, registry, router = _services(provider, tool)
    budget = TaskBudget(max_tool_calls=2)

    result = await run_agent_task("Fix the bug in app.py", chat, registry, router, budget=budget)

    assert result.status == "budget_exhausted:tools"
    assert tool.executions == 2
    assert result.report is not None and "budget_exhausted:tools" in result.report
    assert result.metrics["budget"]["tool_calls_dispatched"] == 2
    calls_at_stop = provider.calls
    assert budget.model_calls_dispatched == calls_at_stop
    # The provider is restored and the budget is no longer active.
    assert chat.provider is provider
    assert current_budget() is None


@pytest.mark.anyio
async def test_stalled_provider_ends_the_task_as_stalled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider(stall=True)
    tool = CountingTool()
    chat, registry, router = _services(provider, tool)
    budget = TaskBudget(dependency_timeout_s=0.05)

    result = await run_agent_task("Fix the bug in app.py", chat, registry, router, budget=budget)

    assert result.status == "stalled"
    assert provider.calls == 1
    assert tool.executions == 0
    assert result.report is not None and "timed out" in result.report


@pytest.mark.anyio
async def test_each_task_gets_a_fresh_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NAKAMA_TASK_MAX_TOOL_CALLS", "1")
    first_tool, second_tool = CountingTool(), CountingTool()
    for tool in (first_tool, second_tool):
        chat, registry, router = _services(FakeProvider(tool_call="dummy"), tool)
        result = await run_agent_task("Fix the bug in app.py", chat, registry, router)
        assert result.status == "budget_exhausted:tools"
        assert result.metrics["budget"]["limits"]["max_tool_calls"] == 1
    assert first_tool.executions == second_tool.executions == 1


def test_initial_state_carries_the_budget_only_when_given() -> None:
    budget = TaskBudget()
    assert build_initial_state("g", [], budget)["task_budget"] is budget
    assert "task_budget" not in build_initial_state("g", [])


def test_env_overrides_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NAKAMA_TASK_MAX_SECONDS", "12.5")
    monkeypatch.setenv("NAKAMA_TASK_MAX_TOKENS", "not-a-number")
    budget = TaskBudget.from_env()
    assert budget.max_seconds == 12.5
    assert budget.max_tokens == TaskBudget().max_tokens
