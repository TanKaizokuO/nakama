"""Run adapter for revisions that predate ``orchestration/runner.py``.

It follows the same run contract as ``nakama_kun.orchestration.runner``
(status, report, evidence, metrics) but only touches APIs that exist in the
pinned baseline, so the baseline source is run unchanged. ``tests/test_benchmark.py``
checks that both adapters build the same initial state.
"""

from __future__ import annotations

import inspect
import os
import time
import uuid
from typing import Any

from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.ai.services.planner_service import PlannerService
from nakama_kun.orchestration.nodes import RESEARCH_THRESHOLD
from nakama_kun.orchestration.workflow import build_agent_graph
from nakama_kun.tools import ToolRegistry, ToolRouter


def build_initial_state(goal: str) -> dict[str, Any]:
    return {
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
        "messages": [],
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


async def run_agent_task(
    goal: str,
    chat_service: ChatService,
    tool_registry: ToolRegistry,
    tool_router: ToolRouter,
    workspace_root: str | None = None,
) -> dict[str, Any]:
    graph_kwargs: dict[str, Any] = {}
    # The workspace is passed to the graph factory where the revision accepts it
    # (the process cwd is the workspace in the worker); the initial state stays
    # byte-identical to the baseline's.
    if "workspace_root" in inspect.signature(build_agent_graph).parameters:
        graph_kwargs["workspace_root"] = os.path.realpath(workspace_root or os.getcwd())
    graph = build_agent_graph(
        chat_service=chat_service,
        planner_service=PlannerService(chat_service),
        tool_registry=tool_registry,
        tool_router=tool_router,
        **graph_kwargs,
    ).compile()
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    nodes: list[str] = []
    tool_results: list[dict[str, Any]] = []
    report: str | None = None
    error: str | None = None
    started = time.perf_counter()
    try:
        async for update in graph.astream(
            build_initial_state(goal), config=config, stream_mode="updates"
        ):
            node_name, node_data = next(iter(update.items()))
            nodes.append(node_name)
            if not isinstance(node_data, dict):
                continue
            if node_name == "final_response" and node_data.get("final_response"):
                report = node_data["final_response"]
            tool_results.extend(node_data.get("tool_results") or [])
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    return {
        "status": "error" if error else "finished",
        "report": report,
        "evidence": {"tool_results": tool_results},
        "metrics": {
            "nodes": nodes,
            "iterations": len(nodes),
            "wall_seconds": time.perf_counter() - started,
        },
        "error": error,
    }
