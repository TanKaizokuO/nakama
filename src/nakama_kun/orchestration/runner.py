"""One-shot, UI-free runner for the agent graph.

``AgentMode._agent_loop`` renders a live dashboard around the compiled
graph; this module holds the pieces that do not need a terminal so that the
benchmark (and any future non-interactive entry point) can share one run
contract: build the initial state, compile the graph, stream it to the end,
and return ``status``, ``report``, ``evidence`` and ``metrics``.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nakama_kun.ai.models.message import Message
from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.ai.services.planner_service import PlannerService
from nakama_kun.orchestration.budget import BudgetStop, TaskBudget, task_budget_scope
from nakama_kun.orchestration.nodes import RESEARCH_THRESHOLD
from nakama_kun.orchestration.retry_inputs import workspace_root_of
from nakama_kun.orchestration.workflow import build_agent_graph
from nakama_kun.tools import ToolRegistry, ToolRouter

STATUS_FINISHED = "finished"
STATUS_ERROR = "error"


@dataclass
class AgentRunResult:
    """Structured outcome of one agent run.

    ``status`` says only whether the graph ran to its end node
    (``finished``), raised (``error``), was refused further work by the task
    budget (``budget_exhausted:time|tokens|tools``) or had a dependency stall
    past the deadline (``stalled``). It is not a verdict on the task.
    """

    status: str
    report: str | None
    evidence: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


def build_initial_state(
    goal: str,
    messages: list[Message],
    budget: TaskBudget | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Return the graph's starting state for *goal* with prior *messages*.

    ``task_budget`` is set only when a budget is given, so the state without
    one matches the baseline adapter's (pinned revisions predate budgets);
    ``workspace_root`` likewise. It is the key the nodes read to scope
    evidence collection and memory to the workspace instead of the cwd.
    """
    state: dict[str, Any] = {
        "goal": goal,
        "plan": None,
        "required_artifacts": [],
        "created_artifacts": [],
        "missing_artifacts": [],
        "research_budget_remaining": RESEARCH_THRESHOLD,
        "delivery_mode": False,
        "retry_memory": {
            "completed_actions": [],
            "failed_actions": [],
            "failed_validations": [],
            "reviewer_feedback": [],
            "failed_attempt_signatures": [],
        },
        "messages": list(messages),
        "tool_results": [],
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "planning",
        "goal_satisfied": False,
        "active_agent": "",
        "agent_outputs": {},
        "agent_metrics": {},
        "retrieval_package": None,
        "test_report": None,
        "security_report": None,
        "agent_messages": [],
        "delegations": [],
        "supervisor_telemetry": {
            "agent_utilization": {},
            "task_latency": [],
            "delegation_history": [],
            "failure_rates": {},
        },
    }
    if budget is not None:
        state["task_budget"] = budget
    if workspace_root:
        state["workspace_root"] = str(Path(workspace_root).resolve())
    return state


def compile_agent_graph(
    chat_service: ChatService,
    tool_registry: ToolRegistry,
    tool_router: ToolRouter,
    planner_service: PlannerService | None = None,
    workspace_root: str | Path | None = None,
) -> Any:
    """Build and compile the agent graph for the given services."""
    return build_agent_graph(
        chat_service=chat_service,
        planner_service=planner_service or PlannerService(chat_service),
        tool_registry=tool_registry,
        tool_router=tool_router,
        workspace_root=str(Path(workspace_root).resolve()) if workspace_root else None,
    ).compile()


async def run_agent_task(
    goal: str,
    chat_service: ChatService,
    tool_registry: ToolRegistry,
    tool_router: ToolRouter,
    history: list[Message] | None = None,
    thread_id: str | None = None,
    budget: TaskBudget | None = None,
    workspace_root: str | Path | None = None,
) -> AgentRunResult:
    """Run *goal* through the compiled graph without any UI.

    ``workspace_root`` is the directory the run is scoped to. When omitted it
    is taken from the tool registry (the directory its tools run in), never
    from the process cwd unless the registry has no workspace either.

    One :class:`TaskBudget` (fresh per call unless given) caps the whole run;
    see ``orchestration/budget.py``.
    """
    budget = budget or TaskBudget.from_env()
    root = str(Path(workspace_root).resolve()) if workspace_root else str(workspace_root_of(tool_registry))
    graph = compile_agent_graph(chat_service, tool_registry, tool_router, workspace_root=root)
    state = build_initial_state(goal, history or [], budget, workspace_root=root)
    config = {"configurable": {"thread_id": thread_id or str(uuid.uuid4())}}

    nodes: list[str] = []
    tool_results: list[dict[str, Any]] = []
    report: str | None = None
    error: str | None = None
    started = time.perf_counter()
    stopped: BudgetStop | None = None
    try:
        with task_budget_scope(budget, chat_service):
            async for update in graph.astream(state, config=config, stream_mode="updates"):
                node_name, node_data = next(iter(update.items()))
                nodes.append(node_name)
                if not isinstance(node_data, dict):
                    continue
                if node_name == "final_response" and node_data.get("final_response"):
                    report = node_data["final_response"]
                for result in node_data.get("tool_results") or []:
                    tool_results.append(result)
    except BudgetStop as stop:
        # Budget stops are terminal: never a success, never a model-written report.
        stopped = budget.stop or stop
        report = budget.stop_report()
        error = str(stopped)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    if stopped is not None:
        status = stopped.outcome
    else:
        status = STATUS_ERROR if error else STATUS_FINISHED
    return AgentRunResult(
        status=status,
        report=report,
        evidence={"tool_results": tool_results},
        metrics={
            "nodes": nodes,
            "iterations": len(nodes),
            "wall_seconds": time.perf_counter() - started,
            "budget": budget.usage_report(),
        },
        error=error,
    )
