"""Verified-outcome persistence, workspace scoping, matched retention and the recall metric.

Everything here is offline: embeddings are the deterministic hashing vectorizer
(no model download or load), and all state lives in pytest temporary paths.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import nakama_kun.rag as rag
from nakama_kun.ai.models.plan import Plan
from nakama_kun.ai.models.response import AIResponse
from nakama_kun.config.memory import MemorySettings
from nakama_kun.memory.manager import MemoryManager
from nakama_kun.memory.models import SuccessfulTask
from nakama_kun.memory.recall_eval import (
    LABELED_SET,
    RecallResult,
    measure_cross_session_recall,
)
from nakama_kun.memory.retriever import ExperienceRetriever
from nakama_kun.memory.sqlite_store import SQLiteMemoryStore
from nakama_kun.orchestration.evidence import fingerprint_file, make_write_snapshot
from nakama_kun.orchestration.nodes import (
    make_final_response_node,
    make_planner_agent_node,
)
from nakama_kun.rag.embeddings import BGEM3EmbeddingProvider

GOAL = "Add a retry decorator with exponential backoff to the http client"


@pytest.fixture(autouse=True)
def fake_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic hashing embeddings: no HuggingFace download, no BGE-M3 load."""
    monkeypatch.setattr(rag, "_embedding_provider_cache", BGEM3EmbeddingProvider(use_fallback=True))


@pytest.fixture
def db_path() -> str:
    return MemorySettings().memory_db_path  # the per-test temp path set by conftest


def _workspace(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


def _write(root: Path, name: str, content: str) -> dict[str, Any]:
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


def _pytest_run(exit_code: int) -> dict[str, Any]:
    stdout = "=== 3 passed in 0.1s ===" if exit_code == 0 else "=== 2 passed, 1 failed in 0.1s ==="
    return {
        "tool": "run_command",
        "success": exit_code == 0,
        "arguments": {"cmd": "pytest"},
        "content": json.dumps({"success": exit_code == 0, "exit_code": exit_code, "stdout": stdout, "stderr": ""}),
    }


def _plan() -> Plan:
    return Plan(
        goal_summary="Add retry helper",
        targets=[],
        assumptions=[],
        ordered_steps=["Write it"],
        risks=[],
        validation_checklist=[],
    )


def _service(text: str = "Commentary mentioning SECRET-TOKEN-123.") -> MagicMock:
    service = MagicMock()
    response = MagicMock(spec=AIResponse)
    response.content = text
    service.provider.generate = AsyncMock(return_value=response)
    return service


def _state(goal: str, tool_results: list[dict[str, Any]]) -> Any:
    return {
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


async def _run_final(root: Path, goal: str, tool_results: list[dict[str, Any]]) -> dict[str, Any]:
    node = make_final_response_node(_service(), str(root))
    return await node(_state(goal, tool_results))  # type: ignore[no-any-return]


def _seed(manager: MemoryManager, goal: str, age_days: float) -> SuccessfulTask:
    """Insert an older record into both stores, as an earlier session would have."""
    task = SuccessfulTask(
        goal=goal,
        plan_summary="seeded",
        files_changed=["a.py"],
        tools_used=["write_file"],
        outcome="completed; 1 file(s) changed",
        timestamp=datetime.now(UTC) - timedelta(days=age_days),
        workspace_id=manager.workspace_id,
    )
    manager.store.save_success(task)
    manager.indexer.index_success(task)
    return task


# ---------------------------------------------------------------------------
# One verified outcome per run, from the evidence snapshot
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_done_run_persists_exactly_one_outcome_from_the_snapshot(tmp_path: Path, db_path: str) -> None:
    root = _workspace(tmp_path, "ws")
    result = await _run_final(root, GOAL, [_write(root, "retry.py", "x = 1"), _pytest_run(0)])

    assert result["status"] == "done"
    rows = SQLiteMemoryStore(db_path).get_successes()
    assert len(rows) == 1
    row = rows[0]
    assert row.goal == GOAL
    assert row.files_changed == list(result["evidence_snapshot"].changed_paths) == ["retry.py"]
    assert row.tools_used == ["write_file", "run_command"]
    assert row.outcome == "completed; 1 file(s) changed; latest validation passed (exit 0)"
    # Minimum facts only: no model prose and no file contents are stored.
    assert "SECRET-TOKEN-123" not in json.dumps(row.model_dump(mode="json"))
    assert "x = 1" not in json.dumps(row.model_dump(mode="json"))
    # The vector store holds the same record under the same ID.
    indexer = MemoryManager(SQLiteMemoryStore(db_path), workspace_root=root).indexer
    assert indexer.indexed_ids()["successes"] == {row.record_id}


@pytest.mark.anyio
async def test_repeating_an_identical_verified_run_does_not_add_a_second_row(tmp_path: Path, db_path: str) -> None:
    root = _workspace(tmp_path, "ws")
    await _run_final(root, GOAL, [_write(root, "retry.py", "x = 1"), _pytest_run(0)])
    (root / "retry.py").unlink()
    await _run_final(root, GOAL, [_write(root, "retry.py", "x = 1"), _pytest_run(0)])

    rows = SQLiteMemoryStore(db_path).get_successes()
    assert len(rows) == 1
    assert rows[0].success_frequency >= 1


@pytest.mark.anyio
async def test_failed_and_incomplete_runs_never_become_successes(tmp_path: Path, db_path: str) -> None:
    root = _workspace(tmp_path, "ws")
    failed = await _run_final(root, GOAL, [_write(root, "retry.py", "x = 1"), _pytest_run(1)])
    incomplete = await _run_final(root, GOAL, [])

    assert failed["status"] == "failed"
    assert incomplete["status"] == "incomplete"
    assert SQLiteMemoryStore(db_path).get_successes() == []


@pytest.mark.anyio
async def test_disabled_memory_writes_nothing(
    tmp_path: Path, db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMORY_ENABLED", "false")
    root = _workspace(tmp_path, "ws")
    result = await _run_final(root, GOAL, [_write(root, "retry.py", "x = 1"), _pytest_run(0)])

    assert result["status"] == "done"
    assert not Path(db_path).exists()
    assert not Path(MemorySettings().memory_vector_db_path).exists()


@pytest.mark.anyio
async def test_a_memory_failure_never_fails_the_run(tmp_path: Path) -> None:
    root = _workspace(tmp_path, "ws")
    with patch("nakama_kun.memory.manager.MemoryManager.save_successful_task", side_effect=RuntimeError("disk full")):
        result = await _run_final(root, GOAL, [_write(root, "retry.py", "x = 1"), _pytest_run(0)])
    assert result["status"] == "done"


@pytest.mark.anyio
async def test_reviewer_approval_alone_is_not_verification(
    tmp_path: Path, db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legacy reviewer factory no longer writes successes; only the evidence-gated terminal path does."""
    from nakama_kun.orchestration.nodes import make_reviewer_node

    chat = MagicMock()
    chat.__class__.__name__ = "Mock"
    chat.provider.generate = AsyncMock(return_value=MagicMock(content="[APPROVED]\nLooks fine."))
    node = make_reviewer_node(chat, workspace_root=str(tmp_path))
    state: Any = {
        **_state(GOAL, []),
        "required_artifacts": [],
        "created_artifacts": [],
        "missing_artifacts": [],
        "research_budget_remaining": 3,
        "delivery_mode": False,
        "retry_memory": {
            "completed_actions": [],
            "failed_actions": [],
            "failed_validations": [],
            "reviewer_feedback": [],
            "failed_attempt_signatures": [],
        },
        "task_type": "MODIFICATION",
    }
    res = await node(state)
    assert res["status"] == "done"
    assert SQLiteMemoryStore(db_path).get_successes() == []


# ---------------------------------------------------------------------------
# A fresh Planner session sees same-workspace outcomes only
# ---------------------------------------------------------------------------


async def _planner_prompt(root: Path, goal: str) -> str:
    service = _service('{"goal_summary": "g", "ordered_steps": ["s"]}')
    node = make_planner_agent_node(service, MagicMock(), str(root))
    with patch("nakama_kun.agents.planner.get_retriever", return_value=None):
        await node({"goal": goal, "reviewer_feedback": None, "retry_count": 0, "agent_history": []})  # type: ignore[typeddict-item]
    return str(service.provider.generate.call_args[0][0][0].content)


@pytest.mark.anyio
async def test_verified_run_informs_a_fresh_same_workspace_planner_but_not_another_workspace(
    tmp_path: Path,
) -> None:
    ws_a = _workspace(tmp_path, "ws_a")
    ws_b = _workspace(tmp_path, "ws_b")
    await _run_final(ws_a, GOAL, [_write(ws_a, "retry.py", "x = 1"), _pytest_run(0)])

    ExperienceRetriever.clear_cache()  # a new session starts with an empty in-process cache
    same = await _planner_prompt(ws_a, "retry http client requests with exponential backoff")
    other = await _planner_prompt(ws_b, "retry http client requests with exponential backoff")

    assert "### Past Experiences" in same
    assert GOAL in same
    assert GOAL not in other
    assert "retry.py" not in other


@pytest.mark.anyio
async def test_disabled_memory_leaves_the_planner_prompt_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path, "ws")
    await _run_final(ws, GOAL, [_write(ws, "retry.py", "x = 1"), _pytest_run(0)])
    monkeypatch.setenv("MEMORY_ENABLED", "false")
    assert "### Past Experiences" not in await _planner_prompt(ws, GOAL)


# ---------------------------------------------------------------------------
# Workspace scoping
# ---------------------------------------------------------------------------


def test_no_cross_workspace_leakage_in_sqlite_vectors_or_cache(tmp_path: Path, db_path: str) -> None:
    ws_a, ws_b = _workspace(tmp_path, "ws_a"), _workspace(tmp_path, "ws_b")
    store = SQLiteMemoryStore(db_path)
    mgr_a = MemoryManager(store, workspace_root=ws_a)
    mgr_b = MemoryManager(store, workspace_root=ws_b)
    assert mgr_a.workspace_id != mgr_b.workspace_id

    mgr_a.save_successful_task(GOAL, "plan", ["retry.py"], ["write_file"], "completed; 1 file(s) changed")

    # Same SQLite file, same vector directory (absolute path from the settings): still partitioned.
    assert len(store.get_successes(mgr_a.workspace_id)) == 1
    assert store.get_successes(mgr_b.workspace_id) == []
    reader_a = ExperienceRetriever(store, workspace_root=ws_a)
    reader_b = ExperienceRetriever(store, workspace_root=ws_b)
    assert [t.goal for t in reader_a.search_successes(GOAL)] == [GOAL]
    assert reader_b.search_successes(GOAL) == []

    # The in-process cache is partitioned too: A's cached bundle is not served to B.
    assert reader_a.retrieve_experience(GOAL).similar_successes
    assert reader_b.retrieve_experience(GOAL).similar_successes == []

    # Rebuilding B's index never backfills A's records into B.
    mgr_b.indexer.rebuild_index()
    assert reader_b.search_successes(GOAL) == []


def test_legacy_unscoped_rows_are_not_served_to_any_workspace(tmp_path: Path, db_path: str) -> None:
    ws = _workspace(tmp_path, "ws")
    store = SQLiteMemoryStore(db_path)
    store.save_success(
        SuccessfulTask(goal=GOAL, plan_summary="p", outcome="o", timestamp=datetime.now(UTC))  # workspace_id == ""
    )
    mgr = MemoryManager(store, workspace_root=ws)
    mgr.indexer.rebuild_index()
    assert store.get_successes(mgr.workspace_id) == []
    assert ExperienceRetriever(store, workspace_root=ws).search_successes(GOAL) == []


def test_retrieval_cache_is_bounded(tmp_path: Path, db_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_CACHE_MAX_ENTRIES", "3")
    ExperienceRetriever.clear_cache()
    reader = ExperienceRetriever(SQLiteMemoryStore(db_path), workspace_root=_workspace(tmp_path, "ws"))
    for i in range(10):
        reader.retrieve_experience(f"goal number {i}")
    assert len(ExperienceRetriever._cache) == 3
    assert (reader.workspace_id, "goal number 9") in ExperienceRetriever._cache
    assert (reader.workspace_id, "goal number 0") not in ExperienceRetriever._cache


# ---------------------------------------------------------------------------
# One retention policy for SQLite and the vector store
# ---------------------------------------------------------------------------


def _ids(manager: MemoryManager) -> tuple[set[str], set[str]]:
    sqlite_ids = {t.record_id for t in manager.store.get_successes(manager.workspace_id)}
    return sqlite_ids, manager.indexer.indexed_ids()["successes"]


def test_expired_records_disappear_from_both_stores_by_the_same_ids(tmp_path: Path, db_path: str) -> None:
    ws_a, ws_b = _workspace(tmp_path, "ws_a"), _workspace(tmp_path, "ws_b")
    store = SQLiteMemoryStore(db_path)
    mgr = MemoryManager(store, workspace_root=ws_a, retention_days=30, max_records=0)
    other = MemoryManager(store, workspace_root=ws_b, retention_days=30, max_records=0)
    old = _seed(mgr, "ancient goal about rotating logs", age_days=100)
    fresh = _seed(mgr, "recent goal about http retries", age_days=2)
    foreign_old = _seed(other, "ancient goal in another workspace", age_days=100)
    assert _ids(mgr)[0] == _ids(mgr)[1] == {old.record_id, fresh.record_id}

    report = mgr.apply_retention()

    assert report.success_ids == {old.record_id}
    assert report.sqlite_removed == report.vector_removed == 1
    sqlite_ids, vector_ids = _ids(mgr)
    assert sqlite_ids == vector_ids == {fresh.record_id}
    # Another workspace's records are never touched by this workspace's pass.
    assert _ids(other)[0] == _ids(other)[1] == {foreign_old.record_id}


def test_expired_failures_and_their_resolutions_leave_both_stores(tmp_path: Path, db_path: str) -> None:
    from nakama_kun.memory.models import FailureRecord

    mgr = MemoryManager(SQLiteMemoryStore(db_path), workspace_root=_workspace(tmp_path, "ws"), retention_days=30)
    failure = FailureRecord(
        goal="old failing goal",
        attempted_actions=["pytest"],
        failure_type="TEST_FAILURE",
        failure_message="boom",
        resolution="pin the dependency",
        timestamp=datetime.now(UTC) - timedelta(days=90),
        workspace_id=mgr.workspace_id,
    )
    mgr.store.save_failure(failure)
    mgr.indexer.index_failure(failure)
    assert mgr.indexer.indexed_ids()["failures"] == {failure.record_id}
    assert mgr.indexer.indexed_ids()["resolutions"] == {failure.resolution_record_id}

    mgr.apply_retention()

    assert mgr.store.get_failures(mgr.workspace_id) == []
    assert mgr.indexer.indexed_ids() == {"successes": set(), "failures": set(), "resolutions": set()}


def test_record_cap_keeps_the_newest_in_both_stores(tmp_path: Path, db_path: str) -> None:
    mgr = MemoryManager(
        SQLiteMemoryStore(db_path), workspace_root=_workspace(tmp_path, "ws"), retention_days=0, max_records=2
    )
    tasks = [_seed(mgr, f"goal {i} unique words{i}", age_days=10 - i) for i in range(5)]  # goal 4 is newest

    mgr.apply_retention()

    newest = {tasks[4].record_id, tasks[3].record_id}
    assert _ids(mgr)[0] == _ids(mgr)[1] == newest


def test_saving_a_new_outcome_applies_retention_to_old_records(tmp_path: Path, db_path: str) -> None:
    mgr = MemoryManager(SQLiteMemoryStore(db_path), workspace_root=_workspace(tmp_path, "ws"), retention_days=30)
    old = _seed(mgr, "ancient goal about rotating logs", age_days=100)

    mgr.save_successful_task(GOAL, "plan", ["retry.py"], ["write_file"], "completed; 1 file(s) changed")

    sqlite_ids, vector_ids = _ids(mgr)
    assert sqlite_ids == vector_ids
    assert old.record_id not in sqlite_ids
    assert len(sqlite_ids) == 1


def test_retrieval_ignores_an_expired_record_even_before_a_purge(
    tmp_path: Path, db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path, "ws")
    mgr = MemoryManager(SQLiteMemoryStore(db_path), workspace_root=ws, retention_days=0)
    _seed(mgr, GOAL, age_days=100)

    monkeypatch.setenv("MEMORY_RETENTION_DAYS", "365")
    assert [t.goal for t in ExperienceRetriever(mgr.store, workspace_root=ws).search_successes(GOAL)] == [GOAL]
    monkeypatch.setenv("MEMORY_RETENTION_DAYS", "30")
    assert ExperienceRetriever(mgr.store, workspace_root=ws).search_successes(GOAL) == []


# ---------------------------------------------------------------------------
# The cross-session top-k metric
# ---------------------------------------------------------------------------


def test_recall_metric_reports_k_and_denominator_never_a_bare_percentage() -> None:
    result = measure_cross_session_recall(k=3)

    assert result.k == 3
    assert result.total == len(LABELED_SET)
    assert 0 <= result.hits <= result.total
    text = result.format()
    assert "top-3" in text
    assert f"{result.hits}/{result.total}" in text
    assert "k=3" in text


def test_recall_metric_is_repeatable_and_monotone_in_k() -> None:
    first = measure_cross_session_recall(k=1)
    again = measure_cross_session_recall(k=1)
    wider = measure_cross_session_recall(k=3)
    assert (first.hits, first.total) == (again.hits, again.total)
    assert wider.hits >= first.hits


def test_recall_result_with_no_denominator_has_no_rate() -> None:
    text = RecallResult(k=3, hits=0, total=0).format()
    assert "0/0" in text
    assert "%" not in text


def test_recall_metric_uses_only_throwaway_state(tmp_path: Path, db_path: str) -> None:
    measure_cross_session_recall(k=3)
    assert not Path(db_path).exists()
    assert not Path(MemorySettings().memory_vector_db_path).exists()
