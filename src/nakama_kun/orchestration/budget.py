"""One shared task budget enforced at every model call and tool dispatch.

A :class:`TaskBudget` owns one monotonic deadline and the token and tool-call
counters for a single task invocation. ``run_agent_task`` (and the interactive
agent loop) activate it with :func:`task_budget_scope`, which

* publishes it through a context variable that ``ToolRouter.dispatch``,
  ``MCPClient`` and the provider read, so nested specialists and retries share
  the same limits; and
* wraps the chat service's provider in :class:`BudgetedProvider`, the one
  shared path every node and agent uses for model work.

Outcomes are distinct:

* ``budget_exhausted:time|tokens|tools`` — a preflight check refused new work.
  The model call or tool call was never dispatched.
* ``stalled`` — a dependency that *was* dispatched did not answer before the
  deadline (or its per-call timeout) and was cancelled.

Both are raised as :class:`BudgetStop`, a ``BaseException`` so the broad
``except Exception`` handlers in nodes cannot swallow it and carry on with more
calls. Once a budget has stopped, every later check re-raises the same stop.

Token accounting reserves ``prompt estimate + output cap`` before a model call
and reconciles with provider-reported usage afterwards. Missing usage (``None``
or the all-zero ``TokenUsage`` default) is never counted as zero: the full
reservation is charged and the call is counted in ``unknown_usage_calls``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar

from nakama_kun.ai.interfaces import LLMProvider
from nakama_kun.ai.models.message import Message
from nakama_kun.ai.models.response import AIResponse, TokenUsage

T = TypeVar("T")

ExhaustedKind = Literal["time", "tokens", "tools"]

OUTCOME_STALLED = "stalled"

# Documented defaults; override with the environment variables below.
DEFAULT_MAX_SECONDS = 1800.0
DEFAULT_MAX_TOKENS = 2_000_000
DEFAULT_MAX_TOOL_CALLS = 200
DEFAULT_MAX_OUTPUT_TOKENS_PER_CALL = 8192

ENV_MAX_SECONDS = "NAKAMA_TASK_MAX_SECONDS"
ENV_MAX_TOKENS = "NAKAMA_TASK_MAX_TOKENS"
ENV_MAX_TOOL_CALLS = "NAKAMA_TASK_MAX_TOOL_CALLS"


class BudgetStop(BaseException):  # noqa: N818 - control flow, not an error type
    """Terminal stop of a task. ``outcome`` is the reported status."""

    outcome: str

    def __init__(self, outcome: str, detail: str) -> None:
        super().__init__(f"{outcome}: {detail}")
        self.outcome = outcome
        self.detail = detail


class BudgetExhausted(BudgetStop):
    """A preflight check refused new work; nothing was dispatched."""

    def __init__(self, kind: ExhaustedKind, detail: str) -> None:
        super().__init__(f"budget_exhausted:{kind}", detail)
        self.kind = kind


class DependencyStalled(BudgetStop):
    """A dispatched model or tool call did not answer in time and was cancelled."""

    def __init__(self, dependency: str, waited_s: float) -> None:
        super().__init__(
            OUTCOME_STALLED, f"{dependency} did not respond within {waited_s:.1f}s"
        )
        self.dependency = dependency
        self.waited_s = waited_s


@dataclass
class ModelReservation:
    """Tokens set aside for one model call before it is dispatched."""

    prompt_estimate: int
    max_output_tokens: int

    @property
    def total(self) -> int:
        return self.prompt_estimate + self.max_output_tokens


def estimate_prompt_tokens(
    messages: list[Message], tools: list[dict[str, Any]] | None = None
) -> int:
    """Conservative token estimate: one token per three characters plus overhead."""
    chars = 0
    for msg in messages:
        chars += len(msg.content or "")
        if msg.tool_calls:
            chars += len(json.dumps([tc.model_dump() for tc in msg.tool_calls], default=str))
    if tools:
        chars += len(json.dumps(tools, default=str))
    return math.ceil(chars / 3) + 4 * len(messages) + 1


def _usage_is_known(usage: TokenUsage | None) -> bool:
    if usage is None:
        return False
    return not (usage.prompt_tokens == 0 and usage.completion_tokens == 0 and usage.total_tokens == 0)


@dataclass
class TaskBudget:
    """Wall-clock, token and tool-call limits shared by one whole task."""

    max_seconds: float = DEFAULT_MAX_SECONDS
    max_tokens: int = DEFAULT_MAX_TOKENS
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS
    max_output_tokens_per_call: int = DEFAULT_MAX_OUTPUT_TOKENS_PER_CALL
    # Optional per-dependency wait bound; ``None`` means "until the deadline".
    dependency_timeout_s: float | None = None
    clock: Callable[[], float] = time.monotonic

    started_at: float = field(init=False)
    tokens_used: int = field(init=False, default=0)
    tokens_reserved: int = field(init=False, default=0)
    unknown_usage_calls: int = field(init=False, default=0)
    model_calls_attempted: int = field(init=False, default=0)
    model_calls_dispatched: int = field(init=False, default=0)
    tool_calls_attempted: int = field(init=False, default=0)
    tool_calls_dispatched: int = field(init=False, default=0)
    stop: BudgetStop | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.started_at = self.clock()

    @classmethod
    def from_env(cls, **overrides: Any) -> TaskBudget:
        """Build a budget from the documented defaults and environment overrides."""
        values: dict[str, Any] = {}
        for env, key, cast in (
            (ENV_MAX_SECONDS, "max_seconds", float),
            (ENV_MAX_TOKENS, "max_tokens", int),
            (ENV_MAX_TOOL_CALLS, "max_tool_calls", int),
        ):
            raw = os.environ.get(env)
            if raw:
                with contextlib.suppress(ValueError):
                    values[key] = cast(raw)
        values.update(overrides)
        return cls(**values)

    # ── state ────────────────────────────────────────────────────────────
    @property
    def outcome(self) -> str | None:
        return self.stop.outcome if self.stop else None

    def elapsed_seconds(self) -> float:
        return self.clock() - self.started_at

    def remaining_seconds(self) -> float:
        return self.max_seconds - self.elapsed_seconds()

    def _halt(self, stop: BudgetStop) -> BudgetStop:
        if self.stop is None:
            self.stop = stop
        return self.stop

    def _preflight(self) -> None:
        if self.stop is not None:
            raise self.stop
        if self.remaining_seconds() <= 0:
            raise self._halt(
                BudgetExhausted("time", f"wall-clock limit of {self.max_seconds:g}s reached")
            )

    # ── tools ────────────────────────────────────────────────────────────
    def note_tool_attempt(self) -> None:
        """Count a tool call the model asked for, dispatched or not."""
        self.tool_calls_attempted += 1

    def begin_tool_call(self) -> None:
        """Reserve one tool call or raise; called right before dispatch."""
        self._preflight()
        if self.tool_calls_dispatched >= self.max_tool_calls:
            raise self._halt(
                BudgetExhausted("tools", f"tool-call limit of {self.max_tool_calls} reached")
            )
        self.tool_calls_dispatched += 1

    # ── model ────────────────────────────────────────────────────────────
    def reserve_model_call(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> ModelReservation:
        """Reserve tokens for one model call or raise; nothing is dispatched on failure."""
        self.model_calls_attempted += 1
        self._preflight()
        prompt = estimate_prompt_tokens(messages, tools)
        available = self.max_tokens - self.tokens_used - self.tokens_reserved
        output_cap = min(self.max_output_tokens_per_call, available - prompt)
        if output_cap < 1:
            raise self._halt(
                BudgetExhausted(
                    "tokens",
                    f"token limit of {self.max_tokens} cannot fit another call "
                    f"(used {self.tokens_used}, prompt estimate {prompt})",
                )
            )
        reservation = ModelReservation(prompt, output_cap)
        self.tokens_reserved += reservation.total
        self.model_calls_dispatched += 1
        return reservation

    def settle_model_call(
        self, reservation: ModelReservation, usage: TokenUsage | None
    ) -> None:
        """Release a reservation and charge real usage, or the reservation if unknown."""
        self.tokens_reserved -= reservation.total
        if _usage_is_known(usage):
            assert usage is not None
            total = usage.total_tokens or (usage.prompt_tokens + usage.completion_tokens)
            self.tokens_used += total
        else:
            self.tokens_used += reservation.total
            self.unknown_usage_calls += 1

    # ── waiting on a dependency ──────────────────────────────────────────
    def wait_bound(self) -> float:
        remaining = max(self.remaining_seconds(), 0.0)
        if self.dependency_timeout_s is not None:
            return min(remaining, self.dependency_timeout_s)
        return remaining

    async def bounded(self, awaitable: Awaitable[T], dependency: str) -> T:
        """Await a dispatched dependency; cancel it and stop the task if it stalls."""
        limit = self.wait_bound()
        try:
            return await asyncio.wait_for(awaitable, timeout=limit)
        except TimeoutError:
            raise self._halt(DependencyStalled(dependency, limit)) from None

    # ── reporting ────────────────────────────────────────────────────────
    def usage_report(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "detail": self.stop.detail if self.stop else None,
            "limits": {
                "max_seconds": self.max_seconds,
                "max_tokens": self.max_tokens,
                "max_tool_calls": self.max_tool_calls,
            },
            "elapsed_seconds": round(self.elapsed_seconds(), 3),
            "tokens_used": self.tokens_used,
            "tokens_estimated": self.unknown_usage_calls > 0,
            "unknown_usage_calls": self.unknown_usage_calls,
            "model_calls_attempted": self.model_calls_attempted,
            "model_calls_dispatched": self.model_calls_dispatched,
            "tool_calls_attempted": self.tool_calls_attempted,
            "tool_calls_dispatched": self.tool_calls_dispatched,
        }

    def stop_report(self) -> str:
        """Plain final report for a task that ended on a budget stop."""
        if self.stop is None:
            return ""
        if isinstance(self.stop, DependencyStalled):
            head = (
                f"Task stopped: a dependency stalled. {self.stop.detail}; it timed out "
                "and was cancelled, so there is no result from it."
            )
        else:
            head = f"Task stopped: {self.stop.outcome}. {self.stop.detail}."
        tokens = f"{self.tokens_used}" + (
            f" (estimated: {self.unknown_usage_calls} call(s) reported no usage)"
            if self.unknown_usage_calls
            else ""
        )
        return (
            f"{head} No further model or tool calls were dispatched.\n"
            f"Usage: {self.elapsed_seconds():.1f}s elapsed, tokens {tokens}, "
            f"model calls {self.model_calls_dispatched}, "
            f"tool calls {self.tool_calls_dispatched}/{self.tool_calls_attempted} "
            "dispatched/attempted. The task is not complete."
        )


_current_budget: ContextVar[TaskBudget | None] = ContextVar("nakama_task_budget", default=None)
_current_output_cap: ContextVar[int | None] = ContextVar("nakama_output_cap", default=None)


def current_budget() -> TaskBudget | None:
    return _current_budget.get()


def current_output_cap() -> int | None:
    """Max output tokens the active model call may generate, if a budget is active."""
    return _current_output_cap.get()


class _HasProvider(Protocol):
    provider: LLMProvider


class BudgetedProvider(LLMProvider):
    """Wraps a provider so every model call reserves, waits and settles on the budget."""

    def __init__(self, inner: LLMProvider, budget: TaskBudget) -> None:
        self.inner = inner
        self.budget = budget

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any | None = None,
    ) -> AIResponse:
        reservation = self.budget.reserve_model_call(messages, tools)
        token = _current_output_cap.set(reservation.max_output_tokens)
        usage: TokenUsage | None = None
        try:
            response = await self.budget.bounded(
                self.inner.generate(messages, tools=tools, tool_choice=tool_choice),
                "model provider",
            )
            usage = response.usage
            return response
        finally:
            _current_output_cap.reset(token)
            self.budget.settle_model_call(reservation, usage)

    async def generate_stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any | None = None,
    ) -> AsyncIterator[str]:
        reservation = self.budget.reserve_model_call(messages, tools)
        token = _current_output_cap.set(reservation.max_output_tokens)
        stream = self.inner.generate_stream(messages, tools=tools, tool_choice=tool_choice)
        try:
            while True:
                try:
                    chunk = await self.budget.bounded(anext(stream), "model provider stream")
                except StopAsyncIteration:
                    break
                yield chunk
        finally:
            _current_output_cap.reset(token)
            with contextlib.suppress(Exception):
                await stream.aclose()  # type: ignore[attr-defined]
            # Streams carry no usage: charge the reservation, never zero.
            self.budget.settle_model_call(reservation, None)

    async def verify_connectivity(self) -> bool:
        return await self.inner.verify_connectivity()


@contextlib.contextmanager
def task_budget_scope(budget: TaskBudget, chat_service: _HasProvider | None = None) -> Iterator[TaskBudget]:
    """Activate *budget* for this task and route model calls through it."""
    token = _current_budget.set(budget)
    original: LLMProvider | None = None
    if chat_service is not None and not isinstance(chat_service.provider, BudgetedProvider):
        original = chat_service.provider
        chat_service.provider = BudgetedProvider(original, budget)
    try:
        yield budget
    finally:
        if chat_service is not None and original is not None:
            chat_service.provider = original
        _current_budget.reset(token)
