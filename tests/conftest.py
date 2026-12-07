"""Isolate runtime state without changing pytest's working directory."""

from __future__ import annotations

import contextlib
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from loguru import logger

# Credentials and mode switches a developer shell may export; tests start without them.
_HOST_ENV_NAMES = (
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "RAG_EMBEDDING_API_KEY",
    "HF_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_PAT",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_CHAT_IDS",
    "TELEGRAM_ALLOWED_USER_IDS",
    "ELEVENLABS_API_KEY",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_SQLITE_PATH",
    "MCP_READ_ONLY",
    "MCP_REQUIRE_APPROVAL_ALL",
    "GITHUB_MOCK",
    "POSTGRES_MOCK",
    "BROWSER_MOCK",
    "OFFLINE",
)


@dataclass(frozen=True)
class RuntimePaths:
    """Locations that nakama_kun's runtime defaults resolve to during one test."""

    home: Path
    workspace: Path
    memory_db: Path
    memory_vectors: Path
    rag_db: Path
    env_file: Path


def pytest_configure(config: pytest.Config) -> None:
    # Settings classes capture the dotenv path at import, before fixtures run.
    session_dir = tempfile.TemporaryDirectory(prefix="nakama-pytest-")
    config.add_cleanup(session_dir.cleanup)
    root = Path(session_dir.name)
    env = pytest.MonkeyPatch()
    config.add_cleanup(env.undo)
    for name in _HOST_ENV_NAMES:
        env.delenv(name, raising=False)
    home = root / "home"
    home.mkdir()
    env.setenv("HOME", str(home))
    env.setenv("USERPROFILE", str(home))
    env.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    env.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    env.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    env.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    env.setenv("NAKAMA_ENV_FILE", str(root / "no-dotenv.env"))
    env.setenv("NAKAMA_LOG_DIR", str(root / "logs"))
    env.setenv("HF_HOME", str(root / "hf"))
    env.setenv("HF_HUB_CACHE", str(root / "hf" / "hub"))
    env.setenv("HF_HUB_OFFLINE", "1")
    env.setenv("TRANSFORMERS_OFFLINE", "1")
    env.setenv("ANONYMIZED_TELEMETRY", "False")

    def close_session_log() -> None:
        ai = sys.modules.get("nakama_kun.ai")
        sink_id = getattr(ai, "_log_sink_id", None)
        if sink_id is not None:
            with contextlib.suppress(ValueError):
                logger.remove(sink_id)

    config.add_cleanup(close_session_log)


def _reset_runtime_caches() -> None:
    rag = sys.modules.get("nakama_kun.rag")
    if rag is not None:
        rag.reset_rag_caches()
    memory = sys.modules.get("nakama_kun.memory.retriever")
    if memory is not None:
        memory.ExperienceRetriever.clear_cache()


@pytest.fixture(autouse=True)
def isolated_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[RuntimePaths]:
    """Point every runtime default at this test's temporary directory and clear singletons."""
    from nakama_kun.mcp.registry import MCPRegistry
    from nakama_kun.mcp.safety import MCPSafetyControls
    from nakama_kun.mcp.telemetry import MCPTelemetry
    from nakama_kun.utils.telemetry import TelemetryCollector

    runtime = tmp_path / "runtime"
    paths = RuntimePaths(
        home=runtime / "home",
        workspace=runtime / "workspace",
        memory_db=runtime / "data" / "nakama_memory.db",
        memory_vectors=runtime / "data" / "memory_vectors",
        rag_db=runtime / "data" / "rag",
        env_file=runtime / "no-dotenv.env",
    )
    for directory in (paths.home, paths.workspace, paths.memory_db.parent, runtime / "tmp"):
        directory.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(paths.home))
    monkeypatch.setenv("USERPROFILE", str(paths.home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(paths.home / ".cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(paths.home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(paths.home / ".local" / "share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(paths.home / ".local" / "state"))
    monkeypatch.setenv("TMPDIR", str(runtime / "tmp"))
    monkeypatch.setenv("NAKAMA_ENV_FILE", str(paths.env_file))
    monkeypatch.setenv("NAKAMA_LOG_DIR", str(runtime / "logs"))
    monkeypatch.setenv("MEMORY_DB_PATH", str(paths.memory_db))
    monkeypatch.setenv("MEMORY_VECTOR_DB_PATH", str(paths.memory_vectors))
    monkeypatch.setenv("RAG_DB_PATH", str(paths.rag_db))
    monkeypatch.setenv("WORKSPACE_ROOT", str(paths.workspace))

    monkeypatch.setattr(MCPRegistry, "_instance", None)
    monkeypatch.setattr(MCPSafetyControls, "_instance", None)
    monkeypatch.setattr(MCPTelemetry, "_instance", None)
    monkeypatch.setattr(TelemetryCollector, "_instance", None)
    _reset_runtime_caches()

    try:
        yield paths
    finally:
        _reset_runtime_caches()


@pytest.fixture
def isolated_planner_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the memory store off for planner tests; the autouse fixture already pins paths to temp."""
    monkeypatch.setenv("MEMORY_ENABLED", "false")
