"""The resolved workspace reaches the graph, whatever the process cwd is (#9)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.orchestration.evidence import build_evidence_snapshot
from nakama_kun.orchestration.runner import build_initial_state, run_agent_task
from nakama_kun.safety.manager import SafetyManager
from nakama_kun.safety.models import AutoApprovalProvider
from nakama_kun.tools import build_default_registry

CASE = "rec-failing-visible-test"
GOAL = "The tests in tests/ fail. Fix the code so they pass. Check with: python -m pytest -q"


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Any, Any, Any]:
    from bench import canon
    from bench.ledger import Ledger
    from bench.replay import LedgerRouter, ReplayProvider, load_script

    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    shutil.copytree(repo / "bench" / "fixtures" / CASE / "workspace", workspace)
    workspace = workspace.resolve()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # the process cwd is NOT the workspace
    monkeypatch.setenv("MEMORY_ENABLED", "false")
    monkeypatch.setenv("RAG_ENABLED", "false")
    ledger = Ledger(None)
    provider = ReplayProvider(
        load_script(repo / "bench" / "replay" / f"{CASE}.json"),
        str(workspace),
        canon.snapshot(str(workspace)),
        ledger,
    )
    registry = build_default_registry(
        str(workspace),
        safety_manager=SafetyManager(str(workspace)),
        approval_provider=AutoApprovalProvider(True),
    )
    return workspace, ChatService(provider), registry, LedgerRouter(registry, ledger)


def _assert_workspace_relative(report: str, workspace: Path) -> None:
    # Paths are rendered relative to the evidence root. Against the wrong root
    # (the process cwd) they leak out as absolute paths.
    assert report.startswith("## Outcome: completed"), report
    assert "stats.py (overwritten)" in report
    assert str(workspace) not in report.split("### Model commentary")[0], report


def test_initial_state_carries_the_workspace_only_when_given(tmp_path: Path) -> None:
    state = build_initial_state("g", [], workspace_root=str(tmp_path))
    assert state["workspace_root"] == str(tmp_path)
    assert "workspace_root" not in build_initial_state("g", [])


@pytest.mark.anyio
async def test_graph_evidence_uses_the_given_workspace_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, chat, registry, router = _setup(tmp_path, monkeypatch)

    result = await run_agent_task(GOAL, chat, registry, router, workspace_root=str(workspace))

    assert result.status == "finished", result.error
    assert result.report is not None
    _assert_workspace_relative(result.report, workspace)


@pytest.mark.anyio
async def test_runner_resolves_workspace_from_registry_when_not_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, chat, registry, router = _setup(tmp_path, monkeypatch)

    result = await run_agent_task(GOAL, chat, registry, router)

    assert result.report is not None
    _assert_workspace_relative(result.report, workspace)


def test_modifying_task_without_a_workspace_is_not_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "x.py").write_text("print(1)\n")
    state: dict[str, Any] = {
        "goal": "Create x.py",
        "task_type": "code_modification",
        "tool_results": [],
    }
    assert build_evidence_snapshot(state, None).status != "done"


def test_state_workspace_root_is_the_evidence_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    state: dict[str, Any] = {
        "goal": "Create x.py",
        "task_type": "code_modification",
        "tool_results": [],
        "workspace_root": str(tmp_path),
    }
    reasons = build_evidence_snapshot(state, None).reasons
    assert not any("workspace root was not provided" in r for r in reasons)
    del state["workspace_root"]
    reasons = build_evidence_snapshot(state, None).reasons
    assert any("workspace root was not provided" in r for r in reasons)
