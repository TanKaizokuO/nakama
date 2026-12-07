from __future__ import annotations

import contextlib
import json
from pathlib import Path

import chromadb
from chromadb.api.types import Where
from loguru import logger

from nakama_kun.config.memory import MemorySettings
from nakama_kun.config.rag import RAGSettings
from nakama_kun.memory.models import FailureRecord, SuccessfulTask, workspace_id_for
from nakama_kun.memory.sqlite_store import MemoryStore
from nakama_kun.rag import get_embedding_provider
from nakama_kun.rag.vector_store import ChromaEmbeddingWrapper


class MemoryIndexer:
    """Indexes memory events into the local vector database collections."""

    def __init__(self, store: MemoryStore, workspace_root: str | Path | None = None) -> None:
        self.store = store
        self.workspace_root = Path(workspace_root) if workspace_root else Path.cwd()
        self.workspace_id = workspace_id_for(self.workspace_root)

        mem_settings = MemorySettings()
        vector_db_path = Path(mem_settings.memory_vector_db_path)
        if not vector_db_path.is_absolute():
            vector_db_path = self.workspace_root / vector_db_path

        rag_settings = RAGSettings()
        provider = get_embedding_provider(rag_settings)
        self.embedding_function = ChromaEmbeddingWrapper(provider)

        self.client = chromadb.PersistentClient(path=str(vector_db_path))
        self.collection_successes = self.client.get_or_create_collection(
            "nakama_memory_successes", embedding_function=self.embedding_function  # type: ignore
        )
        self.collection_failures = self.client.get_or_create_collection(
            "nakama_memory_failures", embedding_function=self.embedding_function  # type: ignore
        )
        self.collection_resolutions = self.client.get_or_create_collection(
            "nakama_memory_resolutions", embedding_function=self.embedding_function  # type: ignore
        )

    def index_success(self, task: SuccessfulTask) -> None:
        """Embeds and indexes a successful task goal and metadata."""
        try:
            task = task.model_copy(update={"workspace_id": task.workspace_id or self.workspace_id})
            doc_id = task.record_id  # same ID the SQLite retention pass derives
            self.collection_successes.upsert(
                ids=[doc_id],
                documents=[task.goal],
                metadatas=[{
                    "goal": task.goal,
                    "plan_summary": task.plan_summary,
                    "outcome": task.outcome,
                    "files_changed": json.dumps(task.files_changed),
                    "tools_used": json.dumps(task.tools_used),
                    "timestamp": task.timestamp.isoformat(),
                    "workspace_id": task.workspace_id,
                }]
            )
            logger.debug(f"MemoryIndexer: Indexed successful task: {task.goal[:40]}...")
        except Exception as e:
            logger.error(f"MemoryIndexer: Failed to index successful task: {e}")

    def index_failure(self, failure: FailureRecord) -> None:
        """Embeds and indexes a failure goal and resolution."""
        try:
            failure = failure.model_copy(update={"workspace_id": failure.workspace_id or self.workspace_id})
            fail_id = failure.record_id
            self.collection_failures.upsert(
                ids=[fail_id],
                documents=[failure.goal],
                metadatas=[{
                    "goal": failure.goal,
                    "attempted_actions": json.dumps(failure.attempted_actions),
                    "failure_type": failure.failure_type,
                    "failure_message": failure.failure_message,
                    "resolution": failure.resolution,
                    "timestamp": failure.timestamp.isoformat(),
                    "workspace_id": failure.workspace_id,
                }]
            )

            # Embed failure resolution
            if failure.resolution:
                res_id = failure.resolution_record_id
                self.collection_resolutions.upsert(
                    ids=[res_id],
                    documents=[failure.resolution],
                    metadatas=[{
                        "resolution": failure.resolution,
                        "goal": failure.goal,
                        "failure_message": failure.failure_message,
                        "timestamp": failure.timestamp.isoformat(),
                        "workspace_id": failure.workspace_id,
                    }]
                )

            logger.debug(f"MemoryIndexer: Indexed failure record: {failure.goal[:40]}...")
        except Exception as e:
            logger.error(f"MemoryIndexer: Failed to index failure record: {e}")

    @property
    def _scope(self) -> Where:
        return {"workspace_id": self.workspace_id}

    def indexed_ids(self) -> dict[str, set[str]]:
        """IDs currently held in the vector store for this workspace, per collection."""
        collections = {
            "successes": self.collection_successes,
            "failures": self.collection_failures,
            "resolutions": self.collection_resolutions,
        }
        return {
            name: set(col.get(where=self._scope, include=[])["ids"])
            for name, col in collections.items()
        }

    def delete_ids(self, success_ids: set[str], failure_ids: set[str], resolution_ids: set[str]) -> int:
        """Remove documents by ID from the vector store; returns how many were actually present."""
        present = self.indexed_ids()
        removed = 0
        for name, col, wanted in (
            ("successes", self.collection_successes, success_ids),
            ("failures", self.collection_failures, failure_ids),
            ("resolutions", self.collection_resolutions, resolution_ids),
        ):
            hit = sorted(wanted & present[name])
            if hit:
                col.delete(ids=hit)
                removed += len(hit)
        return removed

    def rebuild_index(self) -> None:
        """Wipes this workspace's vector documents and re-indexes its records from SQLite.

        Other workspaces sharing the same vector directory are left alone.
        """
        logger.info("MemoryIndexer: Rebuilding memory vectors for this workspace from SQLite database...")

        for col in (self.collection_successes, self.collection_failures, self.collection_resolutions):
            with contextlib.suppress(Exception):
                col.delete(where=self._scope)

        try:
            # Re-index successes
            # Only this workspace's rows: no cross-workspace (or legacy unscoped) backfill.
            successes = self.store.get_successes(self.workspace_id)
            for task in successes:
                self.index_success(task)

            # Re-index failures
            failures = self.store.get_failures(self.workspace_id)
            for failure in failures:
                self.index_failure(failure)

            logger.info(f"MemoryIndexer: Rebuild complete. Indexed {len(successes)} successes and {len(failures)} failures.")
        except Exception as e:
            logger.error(f"MemoryIndexer: Error during index rebuild: {e}")
