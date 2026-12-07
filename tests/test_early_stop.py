from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nakama_kun.agents.executor import ExecutorAgent
from nakama_kun.ai.models.message import Message, ToolCall
from nakama_kun.ai.models.response import AIResponse, TokenUsage
from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.orchestration.state import AgentState
from nakama_kun.orchestration.task_classifier import TASK_TYPE_RETRIEVAL
from nakama_kun.orchestration.workflow import (
    build_agent_graph,
    route_after_executor,
    route_from_supervisor,
)
from nakama_kun.tools import ToolRegistry, ToolResult, ToolRouter
from nakama_kun.tools.interfaces import BaseTool


def _make_ai_response(
    content: str | None = None,
    finish_reason: str = "stop",
    tool_calls: list[ToolCall] | None = None,
) -> AIResponse:
    return AIResponse(
        content=content,
        model="test-model",
        usage=TokenUsage(prompt_tokens=10, completion_tokens=20, total_tokens=30),
        finish_reason=finish_reason,
        latency=0.1,
        tool_calls=tool_calls,
    )


def _make_tool_call(name: str, arguments: dict, call_id: str = "call_1") -> ToolCall:
    return ToolCall(
        id=call_id,
        type="function",
        function={"name": name, "arguments": arguments},
    )


class DummyListingTool(BaseTool):
    name = "list_files"
    description = "List files in a directory."
    parameters = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": [],
    }

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(success=True, output="file1.txt\nfile2.txt")


class DummyPDFTool(BaseTool):
    name = "search_vector_store"
    description = "Search vector store."
    parameters = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(success=True, output="extracted text from PDF document")


class DummyRunCommandTool(BaseTool):
    name = "run_command"
    description = "Run command."
    parameters = {
        "type": "object",
        "properties": {"cmd": {"type": "string"}},
        "required": ["cmd"],
    }

    async def execute(self, **kwargs) -> ToolResult:
        cmd = kwargs.get("cmd", "")
        if "ls" in cmd:
            return ToolResult(success=True, output="dir_content_a\ndir_content_b")
        if "pdftotext" in cmd:
            return ToolResult(success=True, output="parsed pdf text content")
        return ToolResult(success=True, output="generic output")


def test_route_after_executor() -> None:
    # 1. Goal satisfied -> Route to final_response
    state_satisfied: AgentState = {"goal_satisfied": True}
    assert route_after_executor(state_satisfied) == "final_response"

    # 2. Goal NOT satisfied -> Route to verifier
    state_not_satisfied: AgentState = {"goal_satisfied": False}
    assert route_after_executor(state_not_satisfied) == "verifier"


@pytest.mark.anyio
async def test_directory_listing_early_termination() -> None:
    # Task: List contents of /home/user/project
    # LLM issues run_command to list files
    tc = _make_tool_call("run_command", {"cmd": "ls /home/user/project"})
    
    # We should stop immediately after this tool runs and not call the next stop message response
    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(return_value=_make_ai_response(finish_reason="tool_calls", tool_calls=[tc]))

    registry = ToolRegistry()
    registry.register(DummyRunCommandTool())
    router = ToolRouter(registry)

    agent = ExecutorAgent(chat_service, registry, router)
    state = {
        "goal": "List contents of /home/user/project",
        "task_type": TASK_TYPE_RETRIEVAL,
        "messages": [],
        "tool_results": [],
        "created_artifacts": [],
        "research_budget_remaining": 15,
        "delivery_mode": False,
        "goal_satisfied": False,
    }

    res = await agent.run(state)

    # Assertions
    # 1. Terminated early with exactly 1 tool call
    assert len(res["tool_results"]) == 1
    assert res["tool_results"][0]["tool"] == "run_command"
    assert res["tool_results"][0]["success"] is True

    # 2. Goal satisfied is True
    assert res["goal_satisfied"] is True

    # 3. Telemetry recorded
    telemetry = res.get("early_stop_telemetry")
    assert telemetry is not None
    assert telemetry["stop_round"] == 1
    assert "list:/home/user/project" in telemetry["stop_reason"]
    assert telemetry["evidence_used"]["tool"] == "run_command"


@pytest.mark.anyio
async def test_untargeted_vector_search_does_not_early_stop() -> None:
    # A vector-store hit is not tied to the named PDF, so it must not end the loop.
    tc = _make_tool_call("search_vector_store", {"query": "project status"})
    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        side_effect=[
            _make_ai_response(finish_reason="tool_calls", tool_calls=[tc]),
            _make_ai_response(content="Done.", finish_reason="stop"),
        ]
    )

    registry = ToolRegistry()
    registry.register(DummyPDFTool())
    router = ToolRouter(registry)

    agent = ExecutorAgent(chat_service, registry, router)
    state = {
        "goal": "Explain content of project_report.pdf",
        "task_type": TASK_TYPE_RETRIEVAL,
        "messages": [],
        "tool_results": [],
        "created_artifacts": [],
        "research_budget_remaining": 15,
        "delivery_mode": False,
        "goal_satisfied": False,
    }

    res = await agent.run(state)

    assert res["goal_satisfied"] is False
    assert res.get("early_stop_telemetry") is None
    assert chat_service.chat_with_tools.await_count == 2


# ---------------------------------------------------------------------------
# Compiled-graph early stop (issue #10): the proven-retrieval edge
# ---------------------------------------------------------------------------


def _workspace_tools(root: Path) -> ToolRegistry:
    class _Read(BaseTool):
        name = "read_file"
        description = "Read a file."
        parameters = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}

        async def execute(self, **kwargs: Any) -> ToolResult:
            p = root / kwargs["path"]
            if not p.is_file():
                return ToolResult(success=False, error=f"{kwargs['path']} does not exist")
            return ToolResult(success=True, output=p.read_text(encoding="utf-8"))

    class _Write(BaseTool):
        name = "write_file"
        description = "Write a file."
        parameters = {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        }

        async def execute(self, **kwargs: Any) -> ToolResult:
            (root / kwargs["path"]).write_text(kwargs["content"], encoding="utf-8")
            return ToolResult(success=True, output=f"Wrote {kwargs['path']}")

    registry = ToolRegistry()
    registry.register(_Read())
    registry.register(_Write())
    return registry


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "conf").mkdir(parents=True)
    (root / "conf" / "db_primary.conf").write_text("host = db1.internal.example\n", encoding="utf-8")
    (root / "conf" / "db_replica.conf").write_text("host = db2.internal.example\n", encoding="utf-8")
    (root / "settings.py").write_text("TIMEOUT = 5\n", encoding="utf-8")
    (root / "settings_prod.py").write_text("TIMEOUT = 90\n", encoding="utf-8")
    return root


def _tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def _decision(agents: list[str], status: str = "executing") -> AIResponse:
    body = {"rationale": "scripted", "next_agents": agents, "delegations": [], "status": status}
    return _make_ai_response(content=json.dumps(body))


async def _run_graph(
    root: Path,
    goal: str,
    calls: list[tuple[str, dict[str, Any]]],
    supervisor: list[AIResponse],
) -> tuple[dict[str, Any], MagicMock]:
    """Run the compiled graph with a scripted Coder and Supervisor.

    The Supervisor answers from *supervisor* in order and then keeps asking for
    another CoderAgent round, so a missing early-stop edge shows up as a second
    Coder run (which exhausts the scripted Coder).
    """
    chat_service = MagicMock(spec=ChatService)
    chat_service.provider = MagicMock()
    coder_script = [
        _make_ai_response(finish_reason="tool_calls", tool_calls=[_make_tool_call(n, a, f"call_{i}")])
        for i, (n, a) in enumerate(calls)
    ] + [_make_ai_response(content="Done.", finish_reason="stop")]
    chat_service.chat_with_tools = AsyncMock(side_effect=coder_script)
    pending = list(supervisor)

    async def generate(messages: list[Message], *args: Any, **kwargs: Any) -> AIResponse:
        if "reporting task results" in (messages[0].content or ""):
            return _make_ai_response(content="Answer from the recorded evidence.")
        return pending.pop(0) if pending else _decision(["CoderAgent"])

    chat_service.provider.generate = AsyncMock(side_effect=generate)
    registry = _workspace_tools(root)
    graph = build_agent_graph(
        chat_service=chat_service,
        planner_service=MagicMock(),
        tool_registry=registry,
        tool_router=ToolRouter(registry),
        workspace_root=str(root),
    ).compile()
    result = await graph.ainvoke(
        {
            "goal": goal,
            "task_type": TASK_TYPE_RETRIEVAL,
            "plan": None,
            "messages": [],
            "tool_results": [],
            "required_artifacts": [],
            "created_artifacts": [],
            "missing_artifacts": [],
            "research_budget_remaining": 15,
            "delivery_mode": False,
            "goal_satisfied": False,
            "reviewer_feedback": None,
            "retry_count": 0,
            "agent_history": [],
            "status": "planning",
        }
    )
    return result, chat_service


def _coder_runs(result: dict[str, Any]) -> int:
    return sum(1 for h in result.get("agent_history") or [] if h.get("agent") == "CoderAgent")


@pytest.mark.anyio
async def test_graph_multi_target_exact_evidence_stops_without_another_round(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    before = _tree_hash(root)
    result, chat = await _run_graph(
        root,
        "Which hosts do conf/db_primary.conf and conf/db_replica.conf point at?",
        [("read_file", {"path": "conf/db_primary.conf"}), ("read_file", {"path": "conf/db_replica.conf"})],
        [_decision(["CoderAgent"])],
    )
    # Both targets proven: the Coder stops after the second read and the graph
    # takes the final edge although the Supervisor asked for another Coder round.
    assert _coder_runs(result) == 1
    assert chat.chat_with_tools.await_count == 2
    assert result["status"] == "done"
    assert result["evidence_snapshot"].outcome == "completed"
    assert result["final_response"].startswith("## Outcome: completed")
    assert [r["content"] for r in result["tool_results"]] == [
        "host = db1.internal.example\n",
        "host = db2.internal.example\n",
    ]
    assert _tree_hash(root) == before


@pytest.mark.anyio
async def test_graph_partial_multi_target_does_not_stop_or_succeed(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    result, chat = await _run_graph(
        root,
        "Which hosts do conf/db_primary.conf and conf/db_replica.conf point at?",
        [("read_file", {"path": "conf/db_primary.conf"})],
        [_decision(["CoderAgent"]), _decision(["final_response"], status="done")],
    )
    # One of two targets read: no early stop, and no success even though the
    # Supervisor claimed done.
    assert chat.chat_with_tools.await_count == 2
    assert result["status"] != "done"
    assert any("conf/db_replica.conf" in r for r in result["evidence_snapshot"].reasons)


@pytest.mark.anyio
async def test_graph_wrong_target_does_not_stop_or_succeed(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    result, chat = await _run_graph(
        root,
        "What request timeout does settings_prod.py configure?",
        [("read_file", {"path": "settings.py"})],
        [_decision(["CoderAgent"]), _decision(["final_response"], status="done")],
    )
    assert chat.chat_with_tools.await_count == 2
    assert result["status"] != "done"
    assert any("settings_prod.py" in r for r in result["evidence_snapshot"].reasons)


@pytest.mark.anyio
async def test_graph_absent_target_does_not_succeed(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    result, _ = await _run_graph(
        root,
        "What does conf/missing.conf configure?",
        [("read_file", {"path": "conf/missing.conf"})],
        [_decision(["CoderAgent"]), _decision(["final_response"], status="done")],
    )
    assert result["status"] != "done"


@pytest.mark.anyio
async def test_graph_retrieval_cannot_mutate_workspace(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    before = _tree_hash(root)
    result, _ = await _run_graph(
        root,
        "What request timeout does settings_prod.py configure?",
        [
            ("write_file", {"path": "settings_prod.py", "content": "TIMEOUT = 1\n"}),
            ("read_file", {"path": "settings_prod.py"}),
        ],
        [_decision(["CoderAgent"])],
    )
    # The classifier's lowercase task type still enables the retrieval write guard.
    assert _tree_hash(root) == before
    assert result["tool_results"][0]["success"] is False
    assert result["status"] == "done"


def _routing_state(goal: str, task_type: str, read_path: str) -> AgentState:
    return {
        "goal": goal,
        "task_type": task_type,
        "goal_satisfied": True,
        "tool_results": [
            {"tool": "read_file", "arguments": {"path": read_path}, "success": True, "content": "x"}
        ],
        "agent_history": [{"agent": "SupervisorAgent", "handoff": {"next_agents": ["CoderAgent"]}}],
    }


def test_route_from_supervisor_never_early_stops_a_modification() -> None:
    state = _routing_state("Fix the bug in calc.py", "code_modification", "calc.py")
    assert route_from_supervisor(state) == "coder_agent_node"


def test_route_from_supervisor_ignores_bare_flag_for_retrieval() -> None:
    state = _routing_state("What does settings_prod.py set?", TASK_TYPE_RETRIEVAL, "settings.py")
    assert route_from_supervisor(state) == "coder_agent_node"


def test_early_stop_switch_disables_proven_edge(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _routing_state("What does settings_prod.py set?", TASK_TYPE_RETRIEVAL, "settings_prod.py")
    assert route_from_supervisor(state) == "final_response"
    monkeypatch.setenv("NAKAMA_EARLY_STOP", "0")
    assert route_from_supervisor(state) == "coder_agent_node"


@pytest.mark.anyio
async def test_coder_does_not_skip_modification_on_stale_flag() -> None:
    from nakama_kun.agents.coder import CoderAgent

    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        return_value=_make_ai_response(content="Done.", finish_reason="stop")
    )
    registry = ToolRegistry()
    agent = CoderAgent(chat_service, registry, ToolRouter(registry))
    res = await agent.run(
        {
            "goal": "Fix the bug in calc.py",
            "task_type": "code_modification",
            "goal_satisfied": True,
            "messages": [],
            "tool_results": [],
            "created_artifacts": [],
            "agent_history": [],
        }
    )
    assert chat_service.chat_with_tools.await_count == 1
    assert res["goal_satisfied"] is False
