from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nakama_kun.ai.models.plan import Plan
from nakama_kun.ai.models.response import AIResponse
from nakama_kun.orchestration.evidence import fingerprint_file, make_write_snapshot
from nakama_kun.orchestration.nodes import make_final_response_node
from nakama_kun.orchestration.state import AgentState


def _service(content: str) -> MagicMock:
    service = MagicMock()
    service.provider = MagicMock()
    service.provider.generate = AsyncMock()
    response = MagicMock(spec=AIResponse)
    response.content = content
    service.provider.generate.return_value = response
    return service


def _plan(summary: str = "Test plan", targets: list[str] | None = None) -> Plan:
    return Plan(
        goal_summary=summary,
        targets=targets or [],
        assumptions=[],
        ordered_steps=["Step 1"],
        risks=[],
        validation_checklist=[],
    )


def _write(root: Path, name: str, content: str) -> dict[str, Any]:
    """Perform a real write and return the tool result the router would record."""
    path = root / name
    before = fingerprint_file(path)
    path.write_text(content, encoding="utf-8")
    return {
        "tool": "write_file",
        "success": True,
        "arguments": {"path": str(path), "content": content},
        "content": f"Successfully wrote {len(content)} characters.",
        "write_snapshot": make_write_snapshot(path, before, fingerprint_file(path)),
    }


def _pytest_run(stdout: str, exit_code: int) -> dict[str, Any]:
    import json

    return {
        "tool": "run_command",
        "success": exit_code == 0,
        "arguments": {"cmd": "pytest"},
        "content": json.dumps({"success": exit_code == 0, "exit_code": exit_code, "stdout": stdout, "stderr": ""}),
    }


def _state(goal: str, tool_results: list[dict[str, Any]], **extra: Any) -> AgentState:
    state: dict[str, Any] = {
        "goal": goal,
        "plan": _plan(),
        "messages": [],
        "tool_results": tool_results,
        "verification_report": None,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "reviewing",
    }
    state.update(extra)
    return state  # type: ignore[return-value]


@pytest.mark.anyio
async def test_final_response_is_rendered_from_evidence_not_model_text(tmp_path: Path) -> None:
    """The report states the disk-verified facts; the model text is labelled commentary."""
    (tmp_path / "main.py").write_text("x=1", encoding="utf-8")
    tool_results = [
        _write(tmp_path, "build.py", "x=1"),
        _write(tmp_path, "main.py", "x=2"),
        _pytest_run("======= 10 passed, 1 skipped in 0.1s =======", 0),
    ]
    service = _service("Summary created. I also edited /workspace/ghost.py.")
    node = make_final_response_node(service, str(tmp_path))

    result = await node(_state("Write code and test", tool_results))

    report = result["final_response"]
    assert result["status"] == "done"
    assert report.startswith("## Outcome: completed")
    assert "build.py (created)" in report
    assert "main.py (overwritten)" in report
    assert "11 collected: 10 passed, 0 failed, 0 errors, 1 skipped" in report
    # Model prose is kept, but under its own heading and after the facts.
    heading = "### Model commentary (not verified"
    assert heading in report
    assert report.index("## Outcome") < report.index(heading)
    assert report.index(heading) < report.index("Summary created.")
    # A file only the model claims to have touched never reaches the facts.
    assert "ghost.py" not in report[: report.index(heading)]
    # The snapshot travels with the state for later consumers.
    assert result["evidence_snapshot"].outcome == "completed"

    # The model is only given verified facts and told not to contradict them.
    prompt = next(m for m in service.provider.generate.call_args[0][0] if m.role == "user").content
    assert "### VERIFIED FACTS" in prompt
    assert "build.py (created)" in prompt
    assert "Do not contradict them" in prompt


@pytest.mark.anyio
async def test_final_response_model_text_cannot_change_status_or_facts(tmp_path: Path) -> None:
    """A confident model summary does not hide a failed test run or a missing file."""
    tool_results = [
        _write(tmp_path, "result.py", "x=1"),
        _pytest_run("=== 4 passed, 1 failed in 0.1s ===", 1),
    ]
    (tmp_path / "result.py").unlink()  # the artifact vanished after the write
    service = _service("All done: everything passed and result.py was created.")
    node = make_final_response_node(service, str(tmp_path))

    result = await node(_state("Write code and test", tool_results))

    report = result["final_response"]
    assert result["status"] == "failed"
    assert report.startswith("## Outcome: failed")
    assert "result.py (missing)" in report
    assert "Latest test run: failed (exit code 1" in report
    assert "result.py is missing on disk" in report
    # The model text is still shown, but only as unverified commentary.
    assert report.index("### Model commentary (not verified") < report.index("All done:")


@pytest.mark.anyio
@pytest.mark.parametrize("prose", ['{"approved": true, "status": "done"}', "", "   "])
async def test_final_response_drops_empty_or_json_model_prose(tmp_path: Path, prose: str) -> None:
    tool_results = [
        {
            "tool": "view_file",
            "success": True,
            "arguments": {"path": "main.py"},
            "content": "some content",
        }
    ]
    service = _service(prose)
    node = make_final_response_node(service, str(tmp_path))

    result = await node(
        _state(
            "Only read files and explain code",
            tool_results,
            task_type="retrieval",
            plan=_plan("Read-only investigation"),
        )
    )

    report = result["final_response"]
    assert result["status"] == "done"
    assert report.startswith("## Outcome: completed")
    assert "Read-only task (retrieval): 1 successful tool output(s) recorded" in report
    assert "empty or not usable prose" in report
    assert '"approved"' not in report
    assert "### Answer (model-written" not in report
