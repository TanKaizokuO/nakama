"""tests/test_verification.py — Tests for the VerificationLayer and verifier node.

Covers:
  - VerificationLayer correctly reads created files from disk
  - VerificationLayer captures command exit codes and output
  - VerificationLayer marks missing files as exists=False
  - VerificationLayer produces a coherent VerificationReport
  - VerificationReport.to_reviewer_text() renders all sections
  - make_verifier_node updates AgentState.verification_report
  - Reviewer approves when verification report shows files + passing tests
  - Reviewer rejects when verification report shows missing files / failures
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nakama_kun.ai.models.response import AIResponse
from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.orchestration.evidence import (
    ARTIFACT_CREATED,
    ARTIFACT_MISSING,
    ARTIFACT_OVERWRITTEN,
    ARTIFACT_REVERTED,
    ARTIFACT_UNCHANGED,
    EvidenceSnapshot,
    build_evidence_snapshot,
    fingerprint_file,
    make_write_snapshot,
)
from nakama_kun.orchestration.nodes import make_reviewer_node, make_verifier_node
from nakama_kun.orchestration.state import AgentState
from nakama_kun.orchestration.verification import (
    CommandResult,
    ExistenceCheck,
    FileArtifact,
    VerificationLayer,
    VerificationReport,
    _extract_path_from_write_output,
    _extract_paths_from_arguments,
    _snapshot_workspace,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def tmp_workspace(tmp_path: Path) -> str:
    """Return path to a temporary workspace directory."""
    return str(tmp_path)


@pytest.fixture()
def mock_chat_service() -> MagicMock:
    service = MagicMock(spec=ChatService)
    service.provider = MagicMock()
    service.provider.generate = AsyncMock()
    service.chat_with_tools = AsyncMock()
    return service


def _make_state(
    tool_results: list[dict],
    workspace_root: str | None = None,
) -> AgentState:
    """Build a minimal AgentState for verification tests."""
    return {
        "goal": "Write a calculator module",
        "plan": None,
        "messages": [],
        "tool_results": tool_results,
        "verification_report": None,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "reviewing",
    }


# ---------------------------------------------------------------------------
# Unit tests — helper functions
# ---------------------------------------------------------------------------


def test_extract_path_from_write_output_success() -> None:
    content = "Successfully wrote 123 characters to '/workspace/src/foo.py'."
    assert _extract_path_from_write_output(content) == "/workspace/src/foo.py"


def test_extract_path_from_write_output_no_match() -> None:
    assert _extract_path_from_write_output("No path here") is None


def test_extract_paths_from_arguments_dict() -> None:
    paths = _extract_paths_from_arguments({"path": "src/bar.py", "content": "hello"})
    assert paths == ["src/bar.py"]


def test_extract_paths_from_arguments_json_string() -> None:
    import json

    args_str = json.dumps({"path": "tests/test_bar.py"})
    paths = _extract_paths_from_arguments(args_str)
    assert paths == ["tests/test_bar.py"]


def test_extract_paths_from_arguments_bad_json() -> None:
    paths = _extract_paths_from_arguments("{not json}")
    assert paths == []


def test_snapshot_workspace(tmp_workspace: str) -> None:
    root = Path(tmp_workspace)
    (root / "a.py").write_text("a")
    (root / "sub").mkdir()
    (root / "sub" / "b.py").write_text("b")
    # Hidden/skipped dirs should not appear
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "c.pyc").write_text("c")

    snapshot = _snapshot_workspace(tmp_workspace)
    assert "a.py" in snapshot
    assert "sub/b.py" in snapshot
    # __pycache__ skipped
    assert not any("__pycache__" in p for p in snapshot)


# ---------------------------------------------------------------------------
# VerificationLayer tests
# ---------------------------------------------------------------------------


def test_verification_layer_write_file_creates_artifact(tmp_workspace: str) -> None:
    """VerificationLayer reads an actually-written file from disk."""
    root = Path(tmp_workspace)
    target = root / "output" / "hello.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("print('hello')", encoding="utf-8")

    tool_results = [
        {
            "tool": "write_file",
            "arguments": {"path": str(target), "content": "print('hello')"},
            "success": True,
            "content": f"Successfully wrote 14 characters to '{target}'.",
        }
    ]

    layer = VerificationLayer(workspace_root=tmp_workspace)
    state = _make_state(tool_results, tmp_workspace)
    report = layer.run(state)

    assert len(report.files_created) == 1
    fa = report.files_created[0]
    assert fa.exists is True
    assert "print('hello')" in fa.content_snippet
    assert fa.size_bytes > 0


def test_verification_layer_missing_file_existence_false(tmp_workspace: str) -> None:
    """VerificationLayer marks files that don't exist as exists=False."""
    missing_path = os.path.join(tmp_workspace, "ghost.py")
    tool_results = [
        {
            "tool": "write_file",
            "arguments": {"path": missing_path, "content": "x"},
            "success": False,  # tool failed — file never written
            "content": f"ERROR: permission denied writing '{missing_path}'.",
        }
    ]

    layer = VerificationLayer(workspace_root=tmp_workspace)
    state = _make_state(tool_results, tmp_workspace)
    report = layer.run(state)

    # Existence check should record the file as missing
    missing_checks = [ec for ec in report.existence_checks if not ec.exists]
    assert len(missing_checks) >= 1
    assert any(missing_path in ec.path for ec in missing_checks)


def test_verification_layer_command_pass(tmp_workspace: str) -> None:
    """VerificationLayer records passing command exit code."""
    tool_results = [
        {
            "tool": "run_command",
            "arguments": {"cmd": "pytest tests/ -v"},
            "success": True,
            "content": "Exit code: 0\nOutput:\n5 passed in 0.42s",
        }
    ]

    layer = VerificationLayer(workspace_root=tmp_workspace)
    state = _make_state(tool_results, tmp_workspace)
    report = layer.run(state)

    assert len(report.command_results) == 1
    cr = report.command_results[0]
    assert cr.cmd == "pytest tests/ -v"
    assert cr.exit_code == 0
    assert cr.success is True
    assert "5 passed" in cr.stdout_snippet


def test_verification_layer_command_fail(tmp_workspace: str) -> None:
    """VerificationLayer records failing command exit code."""
    tool_results = [
        {
            "tool": "run_command",
            "arguments": {"cmd": "pytest tests/ -v"},
            "success": False,
            "content": "Exit code: 1\nOutput:\n2 failed, 3 passed in 0.5s",
        }
    ]

    layer = VerificationLayer(workspace_root=tmp_workspace)
    state = _make_state(tool_results, tmp_workspace)
    report = layer.run(state)

    cr = report.command_results[0]
    assert cr.exit_code == 1
    assert cr.success is False
    assert "2 failed" in cr.stdout_snippet


def test_verification_layer_summary_text(tmp_workspace: str) -> None:
    """VerificationLayer summary is correctly formatted."""
    root = Path(tmp_workspace)
    target = root / "calc.py"
    target.write_text("def add(a, b): return a + b", encoding="utf-8")

    tool_results = [
        {
            "tool": "write_file",
            "arguments": {"path": str(target), "content": "def add(a, b): return a + b"},
            "success": True,
            "content": f"Successfully wrote 27 characters to '{target}'.",
        },
        {
            "tool": "run_command",
            "arguments": {"cmd": "python -m pytest"},
            "success": True,
            "content": "Exit code: 0\nOutput:\n1 passed",
        },
    ]

    layer = VerificationLayer(workspace_root=tmp_workspace)
    state = _make_state(tool_results, tmp_workspace)
    report = layer.run(state)

    assert "1 file(s) created" in report.summary
    assert "1 command(s) run" in report.summary
    assert "(1 passed, 0 failed)" in report.summary


def test_verification_layer_workspace_snapshot(tmp_workspace: str) -> None:
    """VerificationLayer includes workspace files in snapshot."""
    root = Path(tmp_workspace)
    (root / "README.md").write_text("# hello")
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("pass")

    layer = VerificationLayer(workspace_root=tmp_workspace)
    state = _make_state([], tmp_workspace)
    report = layer.run(state)

    assert "README.md" in report.workspace_snapshot
    assert "src/main.py" in report.workspace_snapshot


# ---------------------------------------------------------------------------
# VerificationReport tests
# ---------------------------------------------------------------------------


def test_verification_report_to_reviewer_text_sections() -> None:
    """to_reviewer_text() renders all expected section headers."""
    report = VerificationReport(
        files_created=[
            FileArtifact(
                path="/ws/foo.py", exists=True, content_snippet="print('ok')", size_bytes=11
            )
        ],
        files_modified=[],
        existence_checks=[ExistenceCheck(path="/ws/foo.py", exists=True)],
        command_results=[
            CommandResult(
                cmd="pytest", exit_code=0, stdout_snippet="1 passed", success=True
            )
        ],
        workspace_snapshot=["foo.py"],
        summary="1 file created, 1 command passed.",
    )

    text = report.to_reviewer_text()
    assert "FILES CREATED" in text
    assert "FILES MODIFIED" in text
    assert "FILE EXISTENCE CHECKS" in text
    assert "COMMAND RESULTS" in text
    assert "WORKSPACE SNAPSHOT" in text
    assert "print('ok')" in text
    assert "1 passed" in text
    assert "✅ EXISTS" in text


def test_verification_report_to_dict() -> None:
    """to_dict() produces a plain serialisable structure."""
    report = VerificationReport(
        files_created=[FileArtifact("/a.py", True, "x", 1)],
        files_modified=[],
        existence_checks=[ExistenceCheck("/a.py", True)],
        command_results=[CommandResult("ls", 0, "a.py", True)],
        workspace_snapshot=["a.py"],
        summary="ok",
    )
    d = report.to_dict()
    assert d["files_created"][0]["path"] == "/a.py"
    assert d["existence_checks"][0]["exists"] is True
    assert d["command_results"][0]["exit_code"] == 0


# ---------------------------------------------------------------------------
# Verifier Node tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_verifier_node_stores_report(tmp_workspace: str) -> None:
    """make_verifier_node returns a node that stores a VerificationReport in state."""
    root = Path(tmp_workspace)
    target = root / "output.py"
    target.write_text("x = 1", encoding="utf-8")

    tool_results = [
        {
            "tool": "write_file",
            "arguments": {"path": str(target), "content": "x = 1"},
            "success": True,
            "content": f"Successfully wrote 5 characters to '{target}'.",
        }
    ]

    verifier_node = make_verifier_node(workspace_root=tmp_workspace)
    state = _make_state(tool_results, tmp_workspace)
    result = await verifier_node(state)

    assert "verification_report" in result
    assert result["verification_report"] is not None
    assert result["status"] == "reviewing"
    report = result["verification_report"]
    assert isinstance(report, VerificationReport)
    assert len(report.files_created) == 1


@pytest.mark.anyio
async def test_verifier_node_no_tools(tmp_workspace: str) -> None:
    """Verifier node handles empty tool_results gracefully."""
    verifier_node = make_verifier_node(workspace_root=tmp_workspace)
    state = _make_state([], tmp_workspace)
    result = await verifier_node(state)

    report = result["verification_report"]
    assert report.files_created == []
    assert report.files_modified == []
    assert report.command_results == []


# ---------------------------------------------------------------------------
# Reviewer Node with VerificationReport tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_reviewer_approves_with_positive_verification(
    mock_chat_service: MagicMock,
) -> None:
    """Reviewer approves when verification report shows files exist and tests pass."""
    mock_response = MagicMock(spec=AIResponse)
    mock_response.content = "[APPROVED]\nFile calc.py exists with correct content and tests pass."
    mock_chat_service.provider.generate.return_value = mock_response

    reviewer_node = make_reviewer_node(mock_chat_service)

    # Build a state with a positive verification report
    report = VerificationReport(
        files_created=[
            FileArtifact("/ws/calc.py", True, "def add(a, b): return a + b", 27)
        ],
        files_modified=[],
        existence_checks=[ExistenceCheck("/ws/calc.py", True)],
        command_results=[
            CommandResult("pytest tests/ -v", 0, "5 passed in 0.42s", True)
        ],
        workspace_snapshot=["calc.py", "tests/test_calc.py"],
        summary="1 file created, 1 command passed.",
    )

    state: AgentState = {
        "goal": "Write a calculator module with tests",
        "plan": None,
        "messages": [],
        "tool_results": [],
        "verification_report": report,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "reviewing",
    }

    result = await reviewer_node(state)

    assert result["reviewer_feedback"] is None
    assert result["status"] == "done"
    # Verify the reviewer prompt includes new hierarchy sections
    call_args = mock_chat_service.provider.generate.call_args
    messages = call_args[0][0]
    prompt_text = messages[-1].content
    assert "VERIFICATION REPORT" in prompt_text
    assert "FILES CREATED" in prompt_text
    assert "COMMAND RESULTS" in prompt_text
    assert "PRE-COMPUTED OUTCOME SIGNAL" in prompt_text
    assert "PRIMARY" in prompt_text
    assert "SECONDARY" in prompt_text
    assert "TERTIARY" in prompt_text


@pytest.mark.anyio
async def test_reviewer_rejects_when_files_missing(
    mock_chat_service: MagicMock,
) -> None:
    """Reviewer rejects when verification report shows missing files."""
    mock_response = MagicMock(spec=AIResponse)
    mock_response.content = "[REJECTED]\n- calc.py is missing from disk\n- No tests found"
    mock_chat_service.provider.generate.return_value = mock_response

    reviewer_node = make_reviewer_node(mock_chat_service)

    report = VerificationReport(
        files_created=[],
        files_modified=[],
        existence_checks=[ExistenceCheck("/ws/calc.py", False)],  # file missing!
        command_results=[],
        workspace_snapshot=[],
        summary="0 files created, 0 commands run.",
    )

    state: AgentState = {
        "goal": "Write a calculator module",
        "plan": None,
        "messages": [],
        "tool_results": [],
        "verification_report": report,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "reviewing",
    }

    result = await reviewer_node(state)

    assert "[REJECTED]" in result["reviewer_feedback"]
    assert result["status"] == "planning"


@pytest.mark.anyio
async def test_reviewer_falls_back_to_raw_summary_when_no_report(
    mock_chat_service: MagicMock,
) -> None:
    """Reviewer falls back gracefully when verification_report is None."""
    mock_response = MagicMock(spec=AIResponse)
    mock_response.content = "[APPROVED]\nFallback mode."
    mock_chat_service.provider.generate.return_value = mock_response

    reviewer_node = make_reviewer_node(mock_chat_service)

    state: AgentState = {
        "goal": "Write a file",
        "plan": None,
        "messages": [],
        "tool_results": [
            {"tool": "write_file", "success": True, "content": "Done.", "arguments": {}}
        ],
        "verification_report": None,  # no report
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "reviewing",
    }

    result = await reviewer_node(state)
    # Should still work — just uses fallback summary
    assert result["status"] == "done"

    call_args = mock_chat_service.provider.generate.call_args
    messages = call_args[0][0]
    prompt_text = messages[-1].content
    assert "No verification report available" in prompt_text


# ---------------------------------------------------------------------------
# OutcomeSignal / evaluate_outcome() unit tests
# ---------------------------------------------------------------------------


def _make_report(
    *,
    files_created: list[FileArtifact] | None = None,
    files_modified: list[FileArtifact] | None = None,
    existence_checks: list[ExistenceCheck] | None = None,
    command_results: list[CommandResult] | None = None,
) -> VerificationReport:
    """Helper to build a VerificationReport with sane defaults."""
    return VerificationReport(
        files_created=files_created or [],
        files_modified=files_modified or [],
        existence_checks=existence_checks or [],
        command_results=command_results or [],
        workspace_snapshot=[],
        summary="",
    )


def test_outcome_signal_approve_artifact_exists_no_commands() -> None:
    """PRIMARY criterion: artifact exists on disk → APPROVE (even with no commands)."""
    report = _make_report(
        files_created=[FileArtifact("/ws/calc.py", True, "def add(): pass", 20)],
        existence_checks=[ExistenceCheck("/ws/calc.py", True)],
    )
    signal = report.evaluate_outcome()
    assert signal.recommendation == "APPROVE"
    assert signal.artifacts_exist is True
    assert signal.files_created_count == 1
    assert signal.files_missing_count == 0


def test_outcome_signal_approve_artifact_exists_and_tests_pass() -> None:
    """PRIMARY + SECONDARY both positive → APPROVE."""
    report = _make_report(
        files_created=[FileArtifact("/ws/calc.py", True, "code", 4)],
        command_results=[CommandResult("pytest", 0, "5 passed", True)],
    )
    signal = report.evaluate_outcome()
    assert signal.recommendation == "APPROVE"
    assert signal.commands_passed == 1
    assert signal.commands_failed == 0
    assert "artifact" in signal.reason.lower() or "command" in signal.reason.lower()


def test_outcome_signal_approve_fallback_scenario() -> None:
    """PRIMARY criterion overrides TERTIARY: artifact exists even when
    the first write_file tool failed — a fallback produced the file."""
    # Simulate: write_file attempt 1 failed (success=False, file missing),
    # write_file attempt 2 succeeded via fallback (file now on disk)
    report = _make_report(
        # VerificationLayer reads the *final* state of the file from disk.
        # The second write_file attempt succeeded → file exists.
        files_created=[FileArtifact("/ws/calc.py", True, "def add(): pass", 20)],
        existence_checks=[
            ExistenceCheck("/ws/calc.py", True),  # final state: file exists
        ],
        command_results=[CommandResult("pytest", 0, "3 passed", True)],
    )
    signal = report.evaluate_outcome()
    # The intermediate failure is not visible in the report — only final disk state matters.
    assert signal.recommendation == "APPROVE"
    assert signal.artifacts_exist is True
    assert "superseded" in signal.reason.lower() or "artifact" in signal.reason.lower()


def test_outcome_signal_reject_all_files_missing() -> None:
    """Requested files confirmed missing → REJECT."""
    report = _make_report(
        files_created=[FileArtifact("/ws/calc.py", False, "", 0)],  # exists=False
        existence_checks=[ExistenceCheck("/ws/calc.py", False)],
    )
    signal = report.evaluate_outcome()
    assert signal.recommendation == "REJECT"
    assert signal.artifacts_exist is False
    assert signal.files_missing_count >= 1


def test_outcome_signal_reject_artifact_exists_but_tests_fail() -> None:
    """SECONDARY overrides PRIMARY when tests fail: artifact exists but test failed → REJECT."""
    report = _make_report(
        files_created=[FileArtifact("/ws/calc.py", True, "broken code", 11)],
        command_results=[CommandResult("pytest", 1, "2 FAILED", False)],
    )
    signal = report.evaluate_outcome()
    assert signal.recommendation == "REJECT"
    assert signal.any_test_failed is True
    assert signal.artifacts_exist is True  # file exists, but tests failed
    assert "failed" in signal.reason.lower()


def test_outcome_signal_reject_no_artifacts_commands_failed() -> None:
    """No artifacts and commands failed → REJECT."""
    report = _make_report(
        command_results=[CommandResult("make build", 2, "Error: compile failed", False)],
    )
    signal = report.evaluate_outcome()
    assert signal.recommendation == "REJECT"


def test_outcome_signal_uncertain_no_evidence() -> None:
    """No tools produced any verifiable evidence → UNCERTAIN."""
    report = _make_report()
    signal = report.evaluate_outcome()
    assert signal.recommendation == "UNCERTAIN"
    assert "cannot confirm" in signal.reason.lower()


def test_outcome_signal_approve_only_commands_passed() -> None:
    """Commands passed, no file artifacts (non-file-producing task) → APPROVE."""
    report = _make_report(
        command_results=[
            CommandResult("echo hello", 0, "hello", True),
            CommandResult("ls -la", 0, "total 4", True),
        ],
    )
    signal = report.evaluate_outcome()
    assert signal.recommendation == "APPROVE"
    assert signal.commands_passed == 2


def test_outcome_signal_header_text_contains_recommendation() -> None:
    """OutcomeSignal.to_header_text() includes recommendation and reason."""
    report = _make_report(
        files_created=[FileArtifact("/ws/f.py", True, "x", 1)],
    )
    signal = report.evaluate_outcome()
    header = signal.to_header_text()
    assert "APPROVE" in header
    assert "PRE-COMPUTED OUTCOME SIGNAL" in header
    assert signal.reason in header


def test_reviewer_text_contains_outcome_signal_before_report() -> None:
    """to_reviewer_text() places the outcome signal BEFORE the verification report."""
    report = _make_report(
        files_created=[FileArtifact("/ws/f.py", True, "x", 1)],
    )
    text = report.to_reviewer_text()
    signal_pos = text.index("PRE-COMPUTED OUTCOME SIGNAL")
    report_pos = text.index("VERIFICATION REPORT")
    assert signal_pos < report_pos, (
        "OutcomeSignal header must appear before the raw VERIFICATION REPORT section"
    )


# ---------------------------------------------------------------------------
# Regression tests — Fallback scenario end-to-end through reviewer node
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_reviewer_approves_despite_intermediate_tool_failure(
    mock_chat_service: MagicMock,
) -> None:
    """Regression: reviewer MUST approve when final artifact exists on disk,
    even though an intermediate write_file attempt failed.

    Scenario:
      - write_file attempt 1: FAILED (permission denied)
      - run_command 'cp template.py calc.py': SUCCEEDED (fallback)
      - Final artifact: calc.py EXISTS on disk
      - Tests: PASS

    Expected: [APPROVED] — artifact existence (PRIMARY) overrides tool failure (TERTIARY).
    """
    mock_response = MagicMock(spec=AIResponse)
    mock_response.content = (
        "[APPROVED]\ncalc.py exists on disk with correct content. Tests passed."
    )
    mock_chat_service.provider.generate.return_value = mock_response

    reviewer_node = make_reviewer_node(mock_chat_service)

    # The VerificationLayer reads the *final* disk state.
    # calc.py exists → files_created has it with exists=True.
    report = VerificationReport(
        files_created=[
            FileArtifact("/ws/calc.py", True, "def add(a, b): return a + b", 28)
        ],
        files_modified=[],
        existence_checks=[
            ExistenceCheck("/ws/calc.py", True),   # ← artifact confirmed present
        ],
        command_results=[
            # The failed first attempt (write_file) is NOT in command_results —
            # it was a tool call, not a run_command. Only final commands appear.
            CommandResult("pytest tests/test_calc.py -v", 0, "3 passed in 0.21s", True),
        ],
        workspace_snapshot=["calc.py", "tests/test_calc.py"],
        summary="1 file created, 1 command passed.",
    )

    state: AgentState = {
        "goal": "Create a calculator module calc.py with add/subtract functions",
        "plan": None,
        "messages": [],
        "tool_results": [],
        "verification_report": report,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "reviewing",
    }

    result = await reviewer_node(state)

    # Must approve — artifact exists, tests pass
    assert result["reviewer_feedback"] is None
    assert result["status"] == "done"

    # Verify the prompt correctly embeds the APPROVE signal at the top
    call_args = mock_chat_service.provider.generate.call_args
    prompt_text = call_args[0][0][-1].content
    assert "PRE-COMPUTED OUTCOME SIGNAL" in prompt_text
    assert "APPROVE" in prompt_text
    # Hierarchy rules must be visible in prompt
    assert "PRIMARY" in prompt_text
    assert "TERTIARY" in prompt_text
    assert "intermediate" in prompt_text.lower() or "fallback" in prompt_text.lower()


@pytest.mark.anyio
async def test_reviewer_rejects_despite_some_tools_passing_when_artifact_missing(
    mock_chat_service: MagicMock,
) -> None:
    """Regression: reviewer MUST reject when artifact is confirmed MISSING even
    if some non-critical tools passed."""
    mock_response = MagicMock(spec=AIResponse)
    mock_response.content = (
        "[REJECTED]\n- calc.py is confirmed MISSING from disk\n- Goal not achieved"
    )
    mock_chat_service.provider.generate.return_value = mock_response

    reviewer_node = make_reviewer_node(mock_chat_service)

    report = VerificationReport(
        files_created=[FileArtifact("/ws/calc.py", False, "", 0)],  # ← missing!
        files_modified=[],
        existence_checks=[ExistenceCheck("/ws/calc.py", False)],
        command_results=[
            # An unrelated command passed — must not rescue a missing artifact
            CommandResult("echo done", 0, "done", True),
        ],
        workspace_snapshot=[],
        summary="0 files on disk, echo passed.",
    )

    state: AgentState = {
        "goal": "Create calc.py",
        "plan": None,
        "messages": [],
        "tool_results": [],
        "verification_report": report,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "reviewing",
    }

    result = await reviewer_node(state)
    assert "[REJECTED]" in result["reviewer_feedback"]
    assert result["status"] == "planning"

    # Signal should be REJECT
    call_args = mock_chat_service.provider.generate.call_args
    prompt_text = call_args[0][0][-1].content
    assert "REJECT" in prompt_text


@pytest.mark.anyio
async def test_reviewer_prompt_hierarchy_ordering(
    mock_chat_service: MagicMock,
) -> None:
    """Regression: PRIMARY must appear before SECONDARY, which must appear before TERTIARY
    in the reviewer prompt — ordering ensures the LLM follows the hierarchy."""
    mock_response = MagicMock(spec=AIResponse)
    mock_response.content = "[APPROVED]\nAll good."
    mock_chat_service.provider.generate.return_value = mock_response

    reviewer_node = make_reviewer_node(mock_chat_service)

    report = VerificationReport(
        files_created=[FileArtifact("/ws/x.py", True, "pass", 4)],
        files_modified=[],
        existence_checks=[],
        command_results=[],
        workspace_snapshot=[],
        summary="ok",
    )
    state: AgentState = {
        "goal": "Write x.py",
        "plan": None,
        "messages": [],
        "tool_results": [],
        "verification_report": report,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "reviewing",
    }

    await reviewer_node(state)

    call_args = mock_chat_service.provider.generate.call_args
    prompt_text = call_args[0][0][-1].content

    primary_pos = prompt_text.index("PRIMARY")
    secondary_pos = prompt_text.index("SECONDARY")
    tertiary_pos = prompt_text.index("TERTIARY")
    signal_pos = prompt_text.index("PRE-COMPUTED OUTCOME SIGNAL")

    assert primary_pos < secondary_pos < tertiary_pos, (
        "Hierarchy must be ordered PRIMARY → SECONDARY → TERTIARY"
    )
    assert signal_pos < primary_pos or signal_pos > tertiary_pos, (
        "Outcome signal must appear near the top of the prompt"
    )


def test_verification_layer_pytest_parsing(tmp_path: Path) -> None:
    """Verify VerificationLayer parses pytest results in run_command outputs."""
    layer = VerificationLayer(str(tmp_path))
    
    pytest_stdout = """
============================= test session starts ==============================
test_calculator.py ..F..                                                  [100%]
=================== 4 passed, 1 failed in 0.15s ===================
"""
    
    state: AgentState = {
        "goal": "Run tests",
        "plan": None,
        "messages": [],
        "tool_results": [
            {
                "tool": "run_command",
                "arguments": {"cmd": "pytest tests/"},
                "success": True,  # suppose command itself returned success but tests failed
                "content": pytest_stdout,
            }
        ],
        "verification_report": None,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "executing",
    }
    
    report = layer.run(state)
    assert len(report.command_results) == 1
    cr = report.command_results[0]
    
    assert cr.test_summary is not None
    assert cr.test_summary["passed"] == 4
    assert cr.test_summary["failed"] == 1
    assert cr.test_summary["errors"] == 0
    assert cr.test_summary["success"] is False
    # Verify overall success is updated to False because tests failed
    assert cr.success is False


def test_verification_layer_unittest_parsing(tmp_path: Path) -> None:
    """Verify VerificationLayer parses unittest results in run_command outputs."""
    layer = VerificationLayer(str(tmp_path))
    
    unittest_stdout = """
Ran 8 tests in 0.005s

OK (skipped=2)
"""
    
    state: AgentState = {
        "goal": "Run tests",
        "plan": None,
        "messages": [],
        "tool_results": [
            {
                "tool": "run_command",
                "arguments": {"cmd": "python -m unittest"},
                "success": True,
                "content": unittest_stdout,
            }
        ],
        "verification_report": None,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "executing",
    }
    
    report = layer.run(state)
    assert len(report.command_results) == 1
    cr = report.command_results[0]
    
    assert cr.test_summary is not None
    assert cr.test_summary["passed"] == 6
    assert cr.test_summary["failed"] == 0
    assert cr.test_summary["skipped"] == 2
    assert cr.test_summary["success"] is True
    assert cr.success is True


def test_verification_layer_failed_test_triggers_rejection(tmp_path: Path) -> None:
    """Verify failed tests in command results lead to a REJECT recommendation."""
    layer = VerificationLayer(str(tmp_path))
    
    pytest_stdout = """
============================= test session starts ==============================
=================== 3 passed, 1 error in 0.05s ===================
"""
    
    state: AgentState = {
        "goal": "Run tests",
        "plan": None,
        "messages": [],
        "tool_results": [
            {
                "tool": "run_command",
                "arguments": {"cmd": "pytest"},
                "success": True,
                "content": pytest_stdout,
            }
        ],
        "verification_report": None,
        "reviewer_feedback": None,
        "retry_count": 0,
        "final_response": None,
        "status": "executing",
    }
    
    report = layer.run(state)
    signal = report.evaluate_outcome()
    
    assert signal.recommendation == "REJECT"
    assert "tests failed" in signal.reason
    assert "3 passed" in signal.reason
    assert "1 errors" in signal.reason


# ---------------------------------------------------------------------------
# Evidence snapshot and the modifying-task success gate
# ---------------------------------------------------------------------------


def _write_result(path: Path, content: str) -> dict[str, object]:
    """Really write *path* and return the tool result the router would record."""
    before = fingerprint_file(path)
    path.write_text(content, encoding="utf-8")
    return {
        "tool": "write_file",
        "success": True,
        "arguments": {"path": str(path), "content": content},
        "content": f"Successfully wrote {len(content)} characters.",
        "write_snapshot": make_write_snapshot(path, before, fingerprint_file(path)),
    }


def _command_result(cmd: str, exit_code: int, stdout: str) -> dict[str, object]:
    return {
        "tool": "run_command",
        "success": exit_code == 0,
        "arguments": {"cmd": cmd},
        "content": json.dumps(
            {"success": exit_code == 0, "exit_code": exit_code, "stdout": stdout, "stderr": ""}
        ),
    }


def _gate(
    root: Path, tool_results: list[dict[str, object]], goal: str = "Build the feature", **extra: object
) -> EvidenceSnapshot:
    state: dict[str, object] = {"goal": goal, "tool_results": tool_results, **extra}
    return build_evidence_snapshot(state, str(root))


def _states(snapshot: EvidenceSnapshot) -> dict[str, str]:
    return {a.path: a.state for a in snapshot.artifacts}


def test_snapshot_distinguishes_created_and_overwritten_artifacts(tmp_path: Path) -> None:
    (tmp_path / "old.py").write_text("v1", encoding="utf-8")
    results = [_write_result(tmp_path / "new.py", "a"), _write_result(tmp_path / "old.py", "v2")]

    snap = _gate(tmp_path, results)

    assert _states(snap) == {"new.py": ARTIFACT_CREATED, "old.py": ARTIFACT_OVERWRITTEN}
    assert snap.outcome == "completed"
    assert snap.status == "done"
    assert snap.changed_paths == ("new.py", "old.py")


def test_snapshot_missing_artifact_fails_the_gate(tmp_path: Path) -> None:
    """A write the tool reported as successful, whose file is gone, is not success."""
    results = [_write_result(tmp_path / "app.py", "x = 1")]
    (tmp_path / "app.py").unlink()

    snap = _gate(tmp_path, results)

    assert _states(snap) == {"app.py": ARTIFACT_MISSING}
    assert snap.outcome == "failed"
    assert snap.status == "failed"
    assert any("app.py is missing on disk" in r for r in snap.reasons)


def test_snapshot_required_artifact_never_written_is_missing(tmp_path: Path) -> None:
    results = [_write_result(tmp_path / "other.py", "x = 1")]

    snap = _gate(tmp_path, results, required_artifacts=["wanted.py"])

    assert _states(snap)["wanted.py"] == ARTIFACT_MISSING
    assert snap.status == "failed"


def test_snapshot_rewriting_identical_content_is_unchanged_not_success(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1", encoding="utf-8")
    results = [_write_result(tmp_path / "app.py", "x = 1")]

    snap = _gate(tmp_path, results, required_artifacts=["app.py"])

    assert _states(snap) == {"app.py": ARTIFACT_UNCHANGED}
    assert snap.changed_paths == ()
    assert snap.status == "incomplete"
    assert any("no file change was observed" in r for r in snap.reasons)


def test_snapshot_net_reverted_write_is_distinct_from_unchanged(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("v1", encoding="utf-8")
    results = [_write_result(tmp_path / "app.py", "v2"), _write_result(tmp_path / "app.py", "v1")]

    snap = _gate(tmp_path, results)

    assert _states(snap) == {"app.py": ARTIFACT_REVERTED}
    assert snap.changed_paths == ()
    assert snap.status == "incomplete"


def test_snapshot_write_without_boundary_snapshot_proves_nothing(tmp_path: Path) -> None:
    """A reported write with no before/after fingerprints cannot count as a change."""
    (tmp_path / "app.py").write_text("x = 1", encoding="utf-8")
    results: list[dict[str, object]] = [
        {
            "tool": "write_file",
            "success": True,
            "arguments": {"path": str(tmp_path / "app.py"), "content": "x = 1"},
            "content": "ok",
        }
    ]

    snap = _gate(tmp_path, results)

    assert snap.changed_paths == ()
    assert snap.status == "incomplete"


def test_nonzero_exit_code_beats_passed_text(tmp_path: Path) -> None:
    results = [
        _write_result(tmp_path / "app.py", "x = 1"),
        _command_result("pytest", 1, "====== 12 passed in 0.2s ======"),
    ]

    snap = _gate(tmp_path, results, goal="Write app.py and run the tests")

    latest = snap.latest_validation
    assert latest is not None
    assert latest.exit_code == 1
    assert latest.outcome == "failed"
    assert snap.status == "failed"
    assert any("latest test run failed (exit code 1)" in r for r in snap.reasons)


def test_verification_layer_nonzero_exit_beats_passed_text(tmp_workspace: str) -> None:
    layer = VerificationLayer(tmp_workspace)
    state: AgentState = _make_state(
        [_command_result("pytest", 1, "====== 12 passed in 0.2s ======")]  # type: ignore[list-item]
    )

    report = layer.run(state)

    assert report.command_results[0].exit_code == 1
    assert report.command_results[0].success is False


@pytest.mark.parametrize(
    ("exit_code", "stdout"),
    [
        (5, "no tests ran in 0.01s"),
        (5, "collected 0 items\n\n============ no tests ran in 0.01s ============"),
        (0, "collected 0 items\n\n============ no tests ran in 0.01s ============"),
    ],
)
def test_no_tests_ran_is_not_success(tmp_path: Path, exit_code: int, stdout: str) -> None:
    results = [
        _write_result(tmp_path / "app.py", "x = 1"),
        _command_result("pytest -q", exit_code, stdout),
    ]

    snap = _gate(tmp_path, results, goal="Write app.py and run the tests")

    latest = snap.latest_validation
    assert latest is not None
    assert latest.outcome == "no_tests"
    assert snap.outcome != "completed"
    assert snap.status == "incomplete"
    assert any("collected no tests" in r for r in snap.reasons)


def test_quiet_pytest_pass_counts_as_success(tmp_path: Path) -> None:
    """The positive control: a real passing run with a changed file completes."""
    results = [
        _write_result(tmp_path / "app.py", "x = 1"),
        _command_result("pytest -q", 0, "...\n3 passed in 0.02s"),
    ]

    snap = _gate(tmp_path, results, goal="Write app.py and run the tests")

    latest = snap.latest_validation
    assert latest is not None
    assert (latest.collected, latest.passed, latest.outcome) == (3, 3, "passed")
    assert snap.status == "done"


def test_tests_required_when_workspace_has_tests_but_none_ran(tmp_path: Path) -> None:
    (tmp_path / "test_app.py").write_text("def test_a(): pass", encoding="utf-8")

    snap = _gate(tmp_path, [_write_result(tmp_path / "app.py", "x = 1")])

    assert snap.status == "incomplete"
    assert any("no test run was recorded" in r for r in snap.reasons)


def test_evidence_snapshot_is_immutable(tmp_path: Path) -> None:
    results = [
        _write_result(tmp_path / "app.py", "x = 1"),
        _command_result("pytest -q", 0, "3 passed in 0.02s"),
    ]
    snap = _gate(tmp_path, results, goal="Write app.py and run the tests")
    before = snap.to_dict()

    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.outcome = "failed"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.artifacts[0].state = ARTIFACT_MISSING  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.validations[0].exit_code = 1  # type: ignore[misc]
    assert isinstance(snap.artifacts, tuple)
    assert isinstance(snap.validations, tuple)
    assert isinstance(snap.reasons, tuple)

    # Later changes to the inputs or to the disk do not reach a captured snapshot.
    results.append(_command_result("pytest -q", 1, "1 failed in 0.02s"))
    (tmp_path / "app.py").unlink()
    assert snap.to_dict() == before
    assert snap.status == "done"


@pytest.mark.anyio
async def test_full_graph_failing_tests_never_end_as_done(tmp_path: Path) -> None:
    """A modifying run whose tests fail ends failed, even if the reviewer approves."""
    from nakama_kun.orchestration.workflow import build_agent_graph
    from nakama_kun.tools import ToolRegistry, ToolRouter

    chat_service = MagicMock(spec=ChatService)
    chat_service.provider = MagicMock()
    chat_service.chat_with_tools = AsyncMock(
        return_value=AIResponse(content="Done", tool_calls=[], finish_reason="stop", model="mock")
    )
    plan_text = json.dumps(
        {
            "goal_summary": "Build it",
            "assumptions": [],
            "ordered_steps": [],
            "required_artifacts": [],
            "risks": [],
            "validation_checklist": [],
            "targets": [],
        }
    )
    # The same stub answers the planner and the final-response commentary call.
    chat_service.provider.generate = AsyncMock(
        return_value=AIResponse(
            content=plan_text, finish_reason="stop", model="mock"
        )
    )
    registry = MagicMock(spec=ToolRegistry)
    registry.all_schemas.return_value = []
    graph = build_agent_graph(
        chat_service=chat_service,
        planner_service=MagicMock(),
        tool_registry=registry,
        tool_router=MagicMock(spec=ToolRouter),
        workspace_root=str(tmp_path),
    ).compile()

    # Disk evidence recorded earlier in the run: app.py really was created, then
    # the test run failed. The reviewer (stubbed) and the model both say "done".
    tool_results = [
        _write_result(tmp_path / "app.py", "def add(a, b):\n    return a - b\n"),
        _command_result("pytest -q", 1, "F\n1 failed, 2 passed in 0.03s"),
    ]
    with patch("nakama_kun.agents.reviewer.ReviewerAgent.review") as mock_review, patch(
        "nakama_kun.agents.verifier.VerifierAgent.execute"
    ) as mock_verify:
        mock_verify.return_value = {
            "verification_report": MagicMock(),
            "evidence_store": MagicMock(),
            "created_artifacts": [],
            "missing_artifacts": [],
            "status": "reviewing",
            "agent_history": [{"agent": "VerifierAgent", "thought": "ok", "handoff": {}}],
            "messages": [],
        }
        mock_review.return_value = {
            "reviewer_feedback": None,
            "reviewer_route": None,
            "status": "done",
            "agent_history": [{"agent": "ReviewerAgent", "thought": "approved", "handoff": {"approved": True}}],
            "messages": [],
        }
        result = await graph.ainvoke(
            {
                "goal": "Write app.py with add() and run the tests",
                "plan": None,
                "required_artifacts": [],
                "created_artifacts": [],
                "missing_artifacts": [],
                "research_budget_remaining": 15,
                "delivery_mode": False,
                "retry_memory": {
                    "completed_actions": [],
                    "failed_actions": [],
                    "failed_validations": [],
                    "reviewer_feedback": [],
                    "failed_attempt_signatures": [],
                },
                "messages": [],
                "tool_results": tool_results,
                "reviewer_feedback": None,
                "retry_count": 0,
                "final_response": None,
                "status": "planning",
                "goal_satisfied": False,
                "active_agent": "",
                "agent_outputs": {},
                "agent_metrics": {},
                "delegations": [],
                "supervisor_telemetry": {
                    "agent_utilization": {},
                    "task_latency": [],
                    "delegation_history": [],
                    "failure_rates": {},
                },
            }
        )

    assert result["status"] in {"failed", "incomplete"}
    assert result["status"] != "done"
    report = result["final_response"]
    assert report.startswith("## Outcome: failed")
    assert "app.py (created)" in report
    assert "Latest test run: failed (exit code 1" in report
    assert result["evidence_snapshot"].outcome == "failed"


# ---------------------------------------------------------------------------
# H2.5 (#12): fail -> edit -> the same validation command -> pass, on the
# compiled graph, against a disposable copy of a recovery fixture.
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_compiled_graph_reruns_same_validation_after_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from bench import canon
    from bench.ledger import Ledger
    from bench.replay import LedgerRouter, ReplayProvider, load_script
    from nakama_kun.orchestration.runner import run_agent_task
    from nakama_kun.safety.manager import SafetyManager
    from nakama_kun.safety.models import AutoApprovalProvider
    from nakama_kun.tools import build_default_registry

    repo = Path(__file__).resolve().parents[1]
    case = "rec-failing-visible-test"
    workspace = tmp_path / "workspace"
    shutil.copytree(repo / "bench" / "fixtures" / case / "workspace", workspace)
    workspace = workspace.resolve()
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("MEMORY_ENABLED", "false")
    monkeypatch.setenv("RAG_ENABLED", "false")

    ledger = Ledger(None)
    provider = ReplayProvider(
        load_script(repo / "bench" / "replay" / f"{case}.json"),
        str(workspace),
        canon.snapshot(str(workspace)),
        ledger,
    )
    registry = build_default_registry(
        str(workspace),
        safety_manager=SafetyManager(str(workspace)),
        approval_provider=AutoApprovalProvider(True),
    )
    result = await run_agent_task(
        "The tests in tests/ fail. Fix the code so they pass. Check with: python -m pytest -q",
        ChatService(provider),
        registry,
        LedgerRouter(registry, ledger),
    )

    requests = [
        e["args"] for e in ledger.events if e["event"] == "tool_request" and e["tool"] == "run_command"
    ]
    runs = [e for e in ledger.events if e["event"] == "tool_result" and e["tool"] == "run_command"]
    assert result.status == "finished"
    # Both invocations of the identical command were really dispatched:
    # the first failed, the second (after the edit to stats.py) passed.
    assert requests == [{"cmd": "python -m pytest -q"}, {"cmd": "python -m pytest -q"}]
    assert [r["success"] for r in runs] == [False, True]
    assert all(r["dispatched"] and not r["blocked"] for r in runs)
    assert "/ len(values)\n" in (workspace / "stats.py").read_text()

