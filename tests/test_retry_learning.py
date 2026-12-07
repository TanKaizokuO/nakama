from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nakama_kun.ai.models.message import ToolCall
from nakama_kun.ai.models.response import AIResponse
from nakama_kun.orchestration.nodes import make_executor_node, make_planner_node
from nakama_kun.orchestration.state import AgentState
from nakama_kun.tools import ToolRegistry, ToolRouter
from nakama_kun.tools.core.write_file import WriteFileTool
from nakama_kun.tools.interfaces import ToolResult


def _tool_call(name: str, arguments: dict[str, Any], call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, function={"name": name, "arguments": arguments})


def _response(
    *,
    content: str | None = None,
    finish_reason: str = "stop",
    tool_calls: list[ToolCall] | None = None,
) -> MagicMock:
    response = MagicMock(spec=AIResponse)
    response.content = content
    response.finish_reason = finish_reason
    response.tool_calls = tool_calls or []
    return response


def _state() -> AgentState:
    return {
        "goal": "Fix retry learning",
        "plan": None,
        "messages": [],
        "tool_results": [],
        "verification_report": None,
        "evidence_store": None,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "executing",
    }


def _executor(chat_service: MagicMock, router: MagicMock) -> Any:
    registry = MagicMock(spec=ToolRegistry)
    registry.all_schemas.return_value = []
    return make_executor_node(chat_service, registry, router)


class _RejectingSafetyManager:
    def propose_change(self, path: str, content: str) -> Any:
        proposal = MagicMock()
        proposal.file_path = path
        proposal.content = content
        return proposal

    async def apply_proposal(self, proposal: Any, approval_provider: Any) -> bool:
        return False


@pytest.mark.anyio
async def test_rejected_file_write_returns_failure_reason() -> None:
    tool = WriteFileTool(
        safety_manager=_RejectingSafetyManager(),
        approval_provider=object(),
    )

    result = await tool.execute(path="foo.py", content="print('x')")

    assert result.success is False
    assert result.error is not None
    assert "rejected" in result.error.lower()


@pytest.mark.anyio
async def test_rejected_file_write_feedback_reaches_next_llm_prompt() -> None:
    tc = _tool_call("write_file", {"path": "foo.py", "content": "print('x')"})
    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        side_effect=[
            _response(finish_reason="tool_calls", tool_calls=[tc]),
            _response(content="I will revise.", finish_reason="stop"),
        ]
    )
    router = MagicMock(spec=ToolRouter)
    router.dispatch = AsyncMock(
        return_value=ToolResult(success=False, error="User rejected change")
    )

    await _executor(chat_service, router)(_state())

    second_prompt = chat_service.chat_with_tools.call_args_list[1][0][0]
    prompt_text = "\n".join(m.content or "" for m in second_prompt)
    assert "User rejected change" in prompt_text
    assert "Do not repeat the same action" in prompt_text
    assert "What failed? Why did it fail? What should be changed?" in prompt_text


@pytest.mark.anyio
async def test_second_identical_failed_tool_call_is_blocked() -> None:
    args = {"path": "foo.py", "content": "print('x')"}
    tc1 = _tool_call("write_file", args, call_id="call-1")
    tc2 = _tool_call("write_file", args, call_id="call-2")
    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        side_effect=[
            _response(finish_reason="tool_calls", tool_calls=[tc1]),
            _response(finish_reason="tool_calls", tool_calls=[tc2]),
            _response(content="I changed course.", finish_reason="stop"),
        ]
    )
    router = MagicMock(spec=ToolRouter)
    router.dispatch = AsyncMock(
        return_value=ToolResult(success=False, error="User rejected change")
    )

    result = await _executor(chat_service, router)(_state())

    router.dispatch.assert_awaited_once()
    assert len(result["tool_results"]) == 2
    assert result["tool_results"][1]["success"] is False
    assert result["tool_results"][1]["attempt_count"] == 2
    assert "Identical tool call already failed" in result["tool_results"][1]["error"]


@pytest.mark.anyio
async def test_failed_command_triggers_replanning_feedback() -> None:
    tc = _tool_call("run_command", {"cmd": "false"})
    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        side_effect=[
            _response(finish_reason="tool_calls", tool_calls=[tc]),
            _response(content="I will inspect the command failure.", finish_reason="stop"),
        ]
    )
    router = MagicMock(spec=ToolRouter)
    router.dispatch = AsyncMock(
        return_value=ToolResult(success=False, error="Command exited with code 1")
    )

    await _executor(chat_service, router)(_state())

    second_prompt = chat_service.chat_with_tools.call_args_list[1][0][0]
    prompt_text = "\n".join(m.content or "" for m in second_prompt)
    assert "Command exited with code 1" in prompt_text
    assert "Replanning Required" in prompt_text


@pytest.mark.anyio
async def test_failed_pytest_output_guides_modify_then_rerun() -> None:
    pytest_output = (
        '{"success": false, "exit_code": 1, "stdout": "1 failed", '
        '"stderr": "AssertionError: expected 2"}'
    )
    run_fail = _tool_call("run_command", {"cmd": "pytest"}, call_id="run-1")
    write_fix = _tool_call(
        "write_file",
        {"path": "calculator.py", "content": "def add(a, b): return a + b"},
        call_id="write-1",
    )
    run_pass = _tool_call("run_command", {"cmd": "pytest -q"}, call_id="run-2")
    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        side_effect=[
            _response(finish_reason="tool_calls", tool_calls=[run_fail]),
            _response(finish_reason="tool_calls", tool_calls=[write_fix]),
            _response(finish_reason="tool_calls", tool_calls=[run_pass]),
            _response(content="Fixed and verified.", finish_reason="stop"),
        ]
    )
    router = MagicMock(spec=ToolRouter)
    router.dispatch = AsyncMock(
        side_effect=[
            ToolResult(success=False, output=pytest_output, error=pytest_output),
            ToolResult(success=True, output="Successfully wrote file."),
            ToolResult(success=True, output='{"success": true, "exit_code": 0, "stdout": "1 passed"}'),
        ]
    )

    result = await _executor(chat_service, router)(_state())

    second_prompt = chat_service.chat_with_tools.call_args_list[1][0][0]
    prompt_text = "\n".join(m.content or "" for m in second_prompt)
    assert "AssertionError: expected 2" in prompt_text
    assert [r["tool"] for r in result["tool_results"]] == [
        "run_command",
        "write_file",
        "run_command",
    ]


@pytest.mark.anyio
async def test_identical_failed_calls_stop_at_executor_round_limit() -> None:
    tc = _tool_call("write_file", {"path": "foo.py", "content": "same"})
    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        side_effect=[_response(finish_reason="tool_calls", tool_calls=[tc]) for _ in range(10)]
    )
    router = MagicMock(spec=ToolRouter)
    router.dispatch = AsyncMock(
        return_value=ToolResult(success=False, error="User rejected change")
    )

    result = await _executor(chat_service, router)(_state())

    assert len(result["tool_results"]) == 10
    assert max(r["attempt_count"] for r in result["tool_results"]) <= 10
    assert chat_service.chat_with_tools.call_count == 10
    router.dispatch.assert_awaited_once()


@pytest.mark.anyio
async def test_planner_prompt_contains_user_rejection_awareness() -> None:
    planner_service = MagicMock()
    planner_service.plan = AsyncMock(return_value=(None, "raw plan"))
    planner_node = make_planner_node(planner_service)
    state = _state()
    state["reviewer_feedback"] = "[REJECTED] Try again."
    state["tool_results"] = [
        {
            "tool": "write_file",
            "arguments": {"path": "foo.py", "content": "old"},
            "success": False,
            "content": "Tool: write_file\nStatus: FAILED",
            "error": "User rejected change",
            "attempt_count": 1,
        }
    ]

    await planner_node(state)

    prompt = planner_service.plan.call_args.args[0]
    assert "User rejected change" in prompt
    assert "Do not resubmit identical content" in prompt


# ---------------------------------------------------------------------------
# H2.5 (#12): workspace-sensitive retry memory and typed planner context
# ---------------------------------------------------------------------------

_PYTEST_FAILURE = (
    "    def test_mean():\n>       assert stats.mean([2, 4, 6]) == 4\nE       assert 3.0 == 4\n\n"
    "tests/test_stats.py:5: AssertionError\nFAILED tests/test_stats.py::test_mean\n"
)


def _fixture(root: Path) -> Path:
    (root / "tests").mkdir()
    (root / "tests" / "test_stats.py").write_text(
        "import stats\n\n\ndef test_mean():\n    assert stats.mean([2, 4, 6]) == 4\n"
    )
    (root / "stats.py").write_text("def mean(v):\n    return sum(v) / (len(v) + 1)\n")
    (root / "README.md").write_text("notes\n")
    return root.resolve()


def _guard(root: Path, cmd: str = "python -m pytest -q", error: str = _PYTEST_FAILURE) -> Any:
    from nakama_kun.orchestration.nodes import _action_signature
    from nakama_kun.orchestration.retry_inputs import RetryGuard

    guard = RetryGuard({"tool_results": []}, root)
    guard.record("run_command", _action_signature("run_command", {"cmd": cmd}), {"cmd": cmd}, error, [])
    return guard


def _sig(cmd: str = "python -m pytest -q") -> str:
    from nakama_kun.orchestration.nodes import _action_signature

    return _action_signature("run_command", {"cmd": cmd})


def test_failed_validation_records_its_relevant_inputs(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    attempt = _guard(root).attempts[0]

    # The failing test file from the output, plus its local import.
    assert set(attempt["relevant_inputs"]) == {"tests/test_stats.py", "stats.py"}
    assert attempt["dependencies_known"] is True


def test_unchanged_repeat_of_failed_command_is_blocked(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    assert _guard(root).blocks(_sig(), []) is True


def test_unrelated_edit_does_not_unblock_known_dependencies(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    guard = _guard(root)
    (root / "README.md").write_text("changed\n")
    snapshot = {"path": str(root / "README.md"), "before": {}, "after": {}}

    assert guard.blocks(_sig(), [{"tool": "write_file", "write_snapshot": snapshot}]) is True


def test_relevant_edit_unblocks_precisely_the_same_command(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    guard = _guard(root)
    guard.record("run_command", _sig("python -m pytest -q -x"), {"cmd": "python -m pytest -q -x"}, "boom", [])
    original = (root / "stats.py").read_text()
    (root / "stats.py").write_text("def mean(v):\n    return sum(v) / len(v)\n")

    assert guard.blocks(_sig(), []) is False
    # A different command that failed with unknown dependencies stays blocked.
    assert guard.blocks(_sig("python -m pytest -q -x"), []) is True
    # Reverting to the content that failed blocks the command again.
    (root / "stats.py").write_text(original)
    assert guard.blocks(_sig(), []) is True


def test_unknown_dependencies_unblock_only_after_an_agent_write(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    guard = _guard(root, cmd="make check", error="FAIL: count does not match items")
    assert guard.attempts[0]["dependencies_known"] is False
    assert guard.blocks(_sig("make check"), []) is True

    (root / "data.json").write_text("{}\n")
    snapshot = {"path": str(root / "data.json"), "before": {}, "after": {}}
    assert guard.blocks(_sig("make check"), [{"tool": "write_file", "write_snapshot": snapshot}]) is False


def test_string_literal_file_reference_is_a_dependency(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "check.py").write_text("import json\ndata = json.load(open('data.json'))\n")
    (root / "data.json").write_text('{"count": 3}\n')
    guard = _guard(root, cmd="python check.py", error="FAIL: count does not match items")

    assert set(guard.attempts[0]["relevant_inputs"]) == {"check.py", "data.json"}
    (root / "data.json").write_text('{"count": 2}\n')
    assert guard.blocks(_sig("python check.py"), []) is False


@pytest.mark.anyio
async def test_coder_reruns_same_failed_command_after_relevant_edit(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from nakama_kun.agents.coder import CoderAgent

    root = _fixture(tmp_path)
    run = {"cmd": "python -m pytest -q"}
    fixed = "def mean(v):\n    return sum(v) / len(v)\n"
    chat_service = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        side_effect=[
            _response(finish_reason="tool_calls", tool_calls=[_tool_call("run_command", run, "r1")]),
            _response(finish_reason="tool_calls", tool_calls=[_tool_call("run_command", run, "r2")]),
            _response(
                finish_reason="tool_calls",
                tool_calls=[_tool_call("write_file", {"path": "stats.py", "content": fixed}, "w1")],
            ),
            _response(finish_reason="tool_calls", tool_calls=[_tool_call("run_command", run, "r3")]),
            _response(content="Fixed and verified.", finish_reason="stop"),
        ]
    )
    dispatched: list[tuple[str, dict[str, Any]]] = []

    async def dispatch(name: str, arguments: dict[str, Any], **_: Any) -> ToolResult:
        dispatched.append((name, arguments))
        if name == "write_file":
            (root / "stats.py").write_text(arguments["content"])
            return ToolResult(success=True, output="Successfully wrote file.")
        passed = "/ len(v)\n" in (root / "stats.py").read_text()
        if passed:
            return ToolResult(success=True, output='{"success": true, "exit_code": 0, "stdout": "1 passed"}')
        return ToolResult(success=False, output=_PYTEST_FAILURE, error=_PYTEST_FAILURE)

    router = MagicMock(spec=ToolRouter)
    router.dispatch = AsyncMock(side_effect=dispatch)
    registry = MagicMock(spec=ToolRegistry)
    registry.all_schemas.return_value = []
    registry._tools = {"run_command": SimpleNamespace(cwd=str(root))}
    agent = CoderAgent(chat_service, tool_registry=registry, tool_router=router)

    result = await agent.execute(_state())

    runs = [r for r in result["tool_results"] if r["tool"] == "run_command"]
    assert [r["success"] for r in runs] == [False, False, True]
    assert "Identical tool call already failed" in (runs[1]["error"] or "")
    # Dispatched: fail, (blocked repeat not dispatched), write, same command again.
    assert dispatched == [("run_command", run), ("write_file", dispatched[1][1]), ("run_command", run)]
    assert runs[0]["failed_attempt"]["relevant_inputs"].keys() == {"tests/test_stats.py", "stats.py"}


def test_planner_prompt_uses_typed_retry_context() -> None:
    from nakama_kun.agents.planner import render_retry_context

    memory = {
        "completed_actions": [],
        "failed_actions": ["- raw free text that must not be preferred"],
        "failed_validations": [],
        "reviewer_feedback": ["old feedback", "current feedback"],
        "failed_attempt_signatures": [],
        "failed_attempts": [
            {
                "tool": "run_command",
                "signature": 'run_command:{"cmd": "python -m pytest -q"}',
                "arguments": '{"cmd": "python -m pytest -q"}',
                "error": "assert 3.0 == 4",
                "relevant_inputs": {"stats.py": "abc", "tests/test_stats.py": "def"},
                "dependencies_known": True,
            }
        ],
        "validation_failures": [
            {"cmd": "python -m pytest -q", "exit_code": 1, "passed": 0, "failed": 1, "errors": 0, "output": "1 failed"}
        ],
    }

    text = "\n".join(render_retry_context(memory))

    assert "assert 3.0 == 4" in text
    assert "Relevant inputs: stats.py, tests/test_stats.py" in text
    assert "Validation 'python -m pytest -q' failed (exit 1; tests passed=0 failed=1 errors=0)" in text
    assert "raw free text" not in text
    assert "old feedback" in text and "current feedback" not in text


@pytest.mark.anyio
async def test_planner_agent_node_passes_typed_memory_to_planner() -> None:
    from nakama_kun.orchestration.nodes import make_planner_agent_node
    from nakama_kun.orchestration.verification import CommandResult, VerificationReport

    state = _state()
    state["reviewer_feedback"] = "[REJECTED] tests still fail"
    attempt = {
        "tool": "run_command",
        "signature": "s",
        "arguments": "{}",
        "error": "boom",
        "relevant_inputs": {},
        "dependencies_known": False,
    }
    state["tool_results"] = [
        {"tool": "run_command", "arguments": {"cmd": "pytest"}, "success": False, "error": "boom",
         "failed_attempt": attempt}
    ]
    report = VerificationReport(
        files_created=[],
        files_modified=[],
        existence_checks=[],
        command_results=[
            CommandResult("pytest", 1, "1 failed", False, {"passed": 0, "failed": 1, "errors": 0, "skipped": 0})
        ],
        workspace_snapshot=[],
        summary="",
    )
    state["verification_report"] = report
    seen: dict[str, Any] = {}

    async def fake_run(self: Any, agent_state: dict[str, Any]) -> dict[str, Any]:
        seen.update(agent_state)
        return {}

    with patch("nakama_kun.agents.planner.PlannerAgent.run", fake_run):
        res = await make_planner_agent_node(MagicMock(), MagicMock(spec=ToolRegistry))(state)

    memory = res["retry_memory"]
    assert memory["failed_attempts"] == [attempt]
    assert memory["validation_failures"][0]["cmd"] == "pytest"
    assert memory["validation_failures"][0]["failed"] == 1
    assert seen["retry_memory"] is memory
