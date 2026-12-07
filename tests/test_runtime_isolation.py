"""Per-test runtime isolation reaches the real entrypoints and child processes (see conftest.py)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from nakama_kun.config import find_env_file
from nakama_kun.config.memory import MemorySettings
from nakama_kun.config.rag import RAGSettings
from nakama_kun.utils.telemetry import TelemetryCollector
from nakama_kun.workspace.context import WorkspaceContextBuilder

# Child probe: resolves the default runtime paths and creates the real memory store in them.
_CHILD_PROBE = """
import json
import os
from pathlib import Path

from nakama_kun.config import find_env_file
from nakama_kun.config.memory import MemorySettings
from nakama_kun.config.rag import RAGSettings
from nakama_kun.memory.sqlite_store import SQLiteMemoryStore
from nakama_kun.utils.telemetry import request_context
from nakama_kun.workspace.context import WorkspaceContextBuilder

memory = MemorySettings()
SQLiteMemoryStore(memory.memory_db_path)
with request_context("isolated child"):
    pass
home = Path.home()
print(json.dumps({
    "cwd": os.getcwd(),
    "home": str(home),
    "loaded_checkout_dotenv": os.getenv("NAKAMA_CHILD_DOTENV_SENTINEL"),
    "env_file": find_env_file(),
    "memory_db": memory.memory_db_path,
    "memory_vectors": memory.memory_vector_db_path,
    "rag_db": RAGSettings().rag_db_path,
    "workspace": str(WorkspaceContextBuilder().workspace_root),
}))
"""


def test_default_runtime_paths_resolve_into_temp(isolated_runtime) -> None:
    assert find_env_file() == str(isolated_runtime.env_file)
    assert Path.home() == isolated_runtime.home
    memory = MemorySettings()
    assert memory.memory_db_path == str(isolated_runtime.memory_db)
    assert memory.memory_vector_db_path == str(isolated_runtime.memory_vectors)
    assert RAGSettings().rag_db_path == str(isolated_runtime.rag_db)
    assert TelemetryCollector.get_instance().workspace_root == str(isolated_runtime.workspace)
    assert WorkspaceContextBuilder().workspace_root == isolated_runtime.workspace


def test_explicit_override_wins_over_isolated_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "elsewhere" / "memory.db"
    monkeypatch.setenv("MEMORY_DB_PATH", str(other))
    assert MemorySettings().memory_db_path == str(other)


def test_find_env_file_honors_explicit_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pinned = tmp_path / "pinned.env"
    monkeypatch.setenv("NAKAMA_ENV_FILE", str(pinned))
    assert find_env_file() == str(pinned)


def test_child_process_defaults_resolve_into_temp(isolated_runtime, tmp_path: Path) -> None:
    child_cwd = tmp_path / "child-cwd"
    child_cwd.mkdir()
    (child_cwd / ".env").write_text("NAKAMA_CHILD_DOTENV_SENTINEL=unexpected\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-B", "-c", _CHILD_PROBE],
        cwd=child_cwd,
        capture_output=True,
        text=True,
        timeout=50,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.splitlines()[-1])

    assert Path(report["cwd"]).resolve() == child_cwd.resolve()
    assert report["home"] == str(isolated_runtime.home)
    assert report["loaded_checkout_dotenv"] is None
    assert report["env_file"] == str(isolated_runtime.env_file)
    assert report["memory_db"] == str(isolated_runtime.memory_db)
    assert report["memory_vectors"] == str(isolated_runtime.memory_vectors)
    assert report["rag_db"] == str(isolated_runtime.rag_db)
    assert report["workspace"] == str(isolated_runtime.workspace)
    assert isolated_runtime.memory_db.is_file()
    telemetry = isolated_runtime.workspace / "nakama_telemetry.jsonl"
    events = [json.loads(line)["event"] for line in telemetry.read_text(encoding="utf-8").splitlines()]
    assert events[0] == "request_start"
    assert events[-1] == "request_complete"
    assert sorted(p.name for p in child_cwd.iterdir()) == [".env"]
