"""Repeatable cross-session retrieval metric for long-term memory.

``python -m nakama_kun.memory.recall_eval [--k 3]`` writes a labeled synthetic
set of verified outcomes in one "session" (one process-local store and vector
database in a throwaway directory), then asks a *fresh* retriever for each
paraphrased query and counts how often the labeled outcome is among the top
``k`` results.

The result is always reported with ``k`` and its denominator, for example
``top-3: 7/8 labeled queries hit``. It is a measurement on this synthetic set
with deterministic hashing embeddings (no model download, no network, no user
data, no home directory or real memory database); it is not a quality target
and not evidence about real user goals.
"""

from __future__ import annotations

import argparse
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

DEFAULT_K = 3


@dataclass(frozen=True)
class LabeledCase:
    stored_goal: str
    query: str  # a paraphrase a later session might ask; its label is ``stored_goal``


# Eight distinct task families plus the queries that should recall them.
LABELED_SET: tuple[LabeledCase, ...] = (
    LabeledCase("Add a retry decorator with exponential backoff to the http client", "retry http client requests with exponential backoff"),
    LabeledCase("Configure ruff linter and formatter in pyproject.toml", "set up ruff formatter linter configuration"),
    LabeledCase("Create a FastAPI endpoint that returns the health status", "add health status endpoint to the FastAPI app"),
    LabeledCase("Write pytest fixtures for the sqlite repository", "pytest fixtures sqlite repository tests"),
    LabeledCase("Migrate the settings loader from dataclasses to pydantic", "convert settings loader to pydantic models"),
    LabeledCase("Fix the off by one error in the pagination helper", "pagination helper off by one bug"),
    LabeledCase("Add structured logging with loguru to the worker module", "structured loguru logging for worker"),
    LabeledCase("Rename the cache module and update all imports", "rename cache module update imports"),
)


@dataclass(frozen=True)
class RecallResult:
    """Observed top-k hits over a labeled set; the denominator is part of the result."""

    k: int
    hits: int
    total: int
    missed_queries: tuple[str, ...] = ()

    def format(self) -> str:
        if self.total == 0:
            return f"top-{self.k}: 0/0 labeled queries (no denominator, no rate)"
        return (
            f"cross-session top-{self.k} retrieval: {self.hits}/{self.total} labeled queries hit "
            f"({self.hits / self.total:.1%} of {self.total}, k={self.k})"
        )


@contextmanager
def _offline_memory_env(root: Path) -> Iterator[None]:
    """Point memory settings and embeddings at throwaway, offline state; restore on exit."""
    from nakama_kun import rag
    from nakama_kun.rag.embeddings import BGEM3EmbeddingProvider

    overrides = {
        "MEMORY_ENABLED": "true",
        "MEMORY_DB_PATH": str(root / "memory.db"),
        "MEMORY_VECTOR_DB_PATH": str(root / "vectors"),
        "MEMORY_RETENTION_DAYS": "0",
        "MEMORY_MAX_RECORDS": "0",
        "HF_HUB_OFFLINE": "1",
    }
    saved = {name: os.environ.get(name) for name in overrides}
    saved_provider = rag._embedding_provider_cache
    os.environ.update(overrides)
    rag._embedding_provider_cache = BGEM3EmbeddingProvider(use_fallback=True)  # deterministic, no model load
    try:
        yield
    finally:
        rag._embedding_provider_cache = saved_provider
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def measure_cross_session_recall(
    k: int = DEFAULT_K, cases: tuple[LabeledCase, ...] = LABELED_SET, root: Path | None = None
) -> RecallResult:
    """Write the labeled outcomes in session one, query them from a fresh session two."""
    if k < 1:
        raise ValueError("k must be at least 1")
    with tempfile.TemporaryDirectory(prefix="nakama-recall-") as tmp:
        base = Path(root) if root else Path(tmp)
        with _offline_memory_env(base):
            from nakama_kun.memory.manager import MemoryManager
            from nakama_kun.memory.retriever import ExperienceRetriever
            from nakama_kun.memory.sqlite_store import SQLiteMemoryStore

            workspace = base / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            db_path = str(base / "memory.db")

            # Session one: persist the verified outcomes.
            writer = MemoryManager(SQLiteMemoryStore(db_path), workspace_root=workspace)
            for case in cases:
                writer.save_successful_task(
                    goal=case.stored_goal,
                    plan_summary="synthetic",
                    files_changed=["src/example.py"],
                    tools_used=["write_file"],
                    outcome="completed; 1 file(s) changed",
                )

            # Session two: nothing carried over in memory; only the files on disk.
            ExperienceRetriever.clear_cache()
            reader = ExperienceRetriever(SQLiteMemoryStore(db_path), workspace_root=workspace)
            hits = 0
            missed: list[str] = []
            for case in cases:
                top = reader.search_successes(case.query, limit=k)
                if any(t.goal == case.stored_goal for t in top):
                    hits += 1
                else:
                    missed.append(case.query)
            ExperienceRetriever.clear_cache()
    return RecallResult(k=k, hits=hits, total=len(cases), missed_queries=tuple(missed))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure cross-session top-k memory retrieval on a synthetic set.")
    parser.add_argument("--k", type=int, default=DEFAULT_K, help="rank cutoff (default: %(default)s)")
    args = parser.parse_args(argv)
    result = measure_cross_session_recall(k=args.k)
    print(result.format())
    for query in result.missed_queries:
        print(f"  miss: {query}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
