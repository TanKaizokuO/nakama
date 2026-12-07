from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from nakama_kun.config.memory import MemorySettings
from nakama_kun.memory.models import (
    FailureRecord,
    SuccessfulTask,
    UserPreference,
    retention_cutoff,
    workspace_id_for,
)
from nakama_kun.memory.sqlite_store import MemoryStore


@dataclass(frozen=True)
class RetentionReport:
    """What one retention pass removed. The ID sets name the same records in both stores."""

    success_ids: frozenset[str] = frozenset()
    failure_ids: frozenset[str] = frozenset()
    sqlite_removed: int = 0
    vector_removed: int = 0


class MemoryManager:
    """Manages long-term experience storage and user preference learning.

    Every record is partitioned by workspace, and one retention policy (maximum
    age and a newest-N cap per kind) is applied to SQLite and the vector store
    together, by the same record IDs.
    """

    def __init__(
        self,
        store: MemoryStore,
        workspace_root: str | Path | None = None,
        retention_days: int | None = None,
        max_records: int | None = None,
    ) -> None:
        self.store = store
        self.workspace_root = Path(workspace_root) if workspace_root else None
        self.workspace_id = workspace_id_for(self.workspace_root)
        settings = MemorySettings()
        self.retention_days = settings.memory_retention_days if retention_days is None else retention_days
        self.max_records = settings.memory_max_records if max_records is None else max_records
        from nakama_kun.memory.feedback import MemoryFeedbackService
        from nakama_kun.memory.indexer import MemoryIndexer
        self.indexer = MemoryIndexer(self.store, workspace_root=self.workspace_root)
        self.feedback_service = MemoryFeedbackService(self.store, workspace_id=self.workspace_id)

    def apply_retention(self, now: datetime | None = None) -> RetentionReport:
        """Delete expired and over-cap records of this workspace from SQLite and the vector store.

        Both stores are driven by the same record IDs, so a record removed from
        one is removed from the other. Other workspaces' records are untouched.
        """
        cutoff = retention_cutoff(self.retention_days, now)
        successes = self.store.get_successes(self.workspace_id)  # newest first
        failures = self.store.get_failures(self.workspace_id)
        expired_s = {
            t.record_id
            for rank, t in enumerate(successes)
            if (cutoff is not None and t.timestamp < cutoff) or (self.max_records and rank >= self.max_records)
        }
        expired_f = {
            f.record_id
            for rank, f in enumerate(failures)
            if (cutoff is not None and f.timestamp < cutoff) or (self.max_records and rank >= self.max_records)
        }
        # A failure's resolution document expires with it. Resolutions of retained
        # failures are kept even if another failure shared their text.
        expired_r = {f.resolution_record_id for f in failures if f.record_id in expired_f and f.resolution}
        expired_r -= {f.resolution_record_id for f in failures if f.record_id not in expired_f and f.resolution}
        if not (expired_s or expired_f or expired_r):
            return RetentionReport()
        sqlite_removed = self.store.delete_successes(self.workspace_id, expired_s) + self.store.delete_failures(
            self.workspace_id, expired_f
        )
        vector_removed = self.indexer.delete_ids(expired_s, expired_f, expired_r)
        from nakama_kun.memory.retriever import ExperienceRetriever

        ExperienceRetriever.clear_cache()
        logger.info(f"MemoryManager: Retention removed {sqlite_removed} SQLite rows and {vector_removed} vectors.")
        return RetentionReport(frozenset(expired_s), frozenset(expired_f), sqlite_removed, vector_removed)

    def save_successful_task(
        self,
        goal: str,
        plan_summary: str,
        files_changed: list[str],
        tools_used: list[str],
        outcome: str,
    ) -> None:
        """Saves a verified task outcome for this workspace, after checking for duplicates.

        Callers must only pass outcomes that evidence verified. A repeat of an
        identical outcome bumps its frequency instead of adding a second row.
        """
        task = SuccessfulTask(
            goal=goal,
            plan_summary=plan_summary,
            files_changed=files_changed,
            tools_used=tools_used,
            outcome=outcome,
            timestamp=datetime.now(UTC),
            workspace_id=self.workspace_id,
        )

        # Deduplicate within this workspace: matching goal + outcome already exists
        try:
            for s in self.store.get_successes(self.workspace_id):
                if s.goal == task.goal and s.outcome == task.outcome:
                    logger.info("MemoryManager: Duplicate successful task detected. Skipping save.")
                    self.feedback_service.record_success_usage(goal)
                    return
        except Exception as e:
            logger.warning(f"MemoryManager: Error checking for duplicate successes: {e}")

        try:
            self.store.save_success(task)
            logger.info("MemoryManager: Saved successful task.")
            self.indexer.index_success(task)
            
            # Trigger feedback loop updates
            from nakama_kun.memory.retriever import ExperienceRetriever
            ExperienceRetriever.clear_cache()
            
            retriever = ExperienceRetriever(self.store, workspace_root=self.workspace_root)
            bundle = retriever.retrieve_experience(goal)
            self.feedback_service.update_from_bundle(goal, bundle)
            # Also record usage of this specific goal itself
            self.feedback_service.record_success_usage(goal)
            self.apply_retention()
        except Exception as e:
            logger.error(f"MemoryManager: Failed to save successful task: {e}")

        # Learn preferences from this successful run
        self.learn_preferences(goal)

    def save_failure_record(
        self,
        goal: str,
        attempted_actions: list[str],
        failure_type: str,
        failure_message: str,
        resolution: str,
    ) -> None:
        """Saves a task failure or rejection experience after checking for duplicates."""
        failure = FailureRecord(
            goal=goal,
            attempted_actions=attempted_actions,
            failure_type=failure_type,
            failure_message=failure_message,
            resolution=resolution,
            timestamp=datetime.now(UTC),
            workspace_id=self.workspace_id,
        )

        # Deduplicate within this workspace: matching goal + failure_message already exists
        try:
            for f in self.store.get_failures(self.workspace_id):
                if f.goal == failure.goal and f.failure_message == failure.failure_message:
                    logger.info("MemoryManager: Duplicate failure record detected. Skipping save.")
                    return
        except Exception as e:
            logger.warning(f"MemoryManager: Error checking for duplicate failures: {e}")

        try:
            self.store.save_failure(failure)
            logger.info("MemoryManager: Saved failure record.")
            self.indexer.index_failure(failure)
            
            # Trigger feedback loop updates
            from nakama_kun.memory.retriever import ExperienceRetriever
            ExperienceRetriever.clear_cache()
            
            retriever = ExperienceRetriever(self.store, workspace_root=self.workspace_root)
            bundle = retriever.retrieve_experience(goal)
            self.feedback_service.update_from_bundle(goal, bundle)
            # Also record usage of this specific failure goal
            self.feedback_service.record_failure_usage(goal)
            self.apply_retention()
        except Exception as e:
            logger.error(f"MemoryManager: Failed to save failure record: {e}")

    def learn_preferences(self, goal: str) -> None:
        """Extracts and merges user preferences from the user goal and workspace dependencies."""
        extracted_prefs: list[tuple[str, str, str]] = []

        # 1. Analyze goal text
        goal_lower = goal.lower()
        if "strict typing" in goal_lower or "strict_typing" in goal_lower:
            extracted_prefs.append(("typing", "strict", "user_goal"))
        if "ruff" in goal_lower:
            extracted_prefs.append(("linter", "ruff", "user_goal"))
        if "pytest" in goal_lower:
            extracted_prefs.append(("testing", "pytest", "user_goal"))
        if "fastapi" in goal_lower:
            extracted_prefs.append(("framework", "fastapi", "user_goal"))
        if "pydantic" in goal_lower:
            extracted_prefs.append(("validation", "pydantic", "user_goal"))

        # 2. Analyze dependencies from workspace_snapshot.json
        dependencies = self._load_dependencies()
        for dep in dependencies:
            dep_lower = dep.lower()
            # We want to match exactly or as a token to avoid prefix mismatches
            # e.g., "ruff", "pytest", "fastapi", "pydantic"
            if "ruff" in dep_lower:
                extracted_prefs.append(("linter", "ruff", "project_dependencies"))
            if "pytest" in dep_lower:
                extracted_prefs.append(("testing", "pytest", "project_dependencies"))
            if "fastapi" in dep_lower:
                extracted_prefs.append(("framework", "fastapi", "project_dependencies"))
            if "pydantic" in dep_lower:
                extracted_prefs.append(("validation", "pydantic", "project_dependencies"))

        if not extracted_prefs:
            return

        # 3. Merge extracted preferences into the store
        try:
            existing_prefs = {p.key: p for p in self.store.get_preferences()}
        except Exception as e:
            logger.warning(f"MemoryManager: Failed to fetch existing preferences for merging: {e}")
            existing_prefs = {}

        for key, value, source in extracted_prefs:
            if key in existing_prefs:
                existing = existing_prefs[key]
                if existing.value == value:
                    new_confidence = min(1.0, existing.confidence + 0.1)
                    updated_pref = UserPreference(
                        key=key,
                        value=value,
                        confidence=new_confidence,
                        source=source,
                        updated_at=datetime.now(UTC),
                    )
                    self.store.save_preference(updated_pref)
                    # Update local dict in case the same key is processed again in the same batch
                    existing_prefs[key] = updated_pref
                else:
                    new_confidence = existing.confidence - 0.2
                    if new_confidence < 0.0:
                        # Overwrite with the new preference
                        updated_pref = UserPreference(
                            key=key,
                            value=value,
                            confidence=0.5,
                            source=source,
                            updated_at=datetime.now(UTC),
                        )
                        self.store.save_preference(updated_pref)
                        existing_prefs[key] = updated_pref
                    else:
                        # Retain existing value, but decrement confidence
                        updated_pref = UserPreference(
                            key=key,
                            value=existing.value,
                            confidence=new_confidence,
                            source=existing.source,
                            updated_at=datetime.now(UTC),
                        )
                        self.store.save_preference(updated_pref)
                        existing_prefs[key] = updated_pref
            else:
                new_pref = UserPreference(
                    key=key,
                    value=value,
                    confidence=0.5,
                    source=source,
                    updated_at=datetime.now(UTC),
                )
                self.store.save_preference(new_pref)
                existing_prefs[key] = new_pref

    def _load_dependencies(self) -> list[str]:
        """Loads dependencies list from .workspace/workspace_snapshot.json if available."""
        if not self.workspace_root:
            return []
        snapshot_path = self.workspace_root / ".workspace" / "workspace_snapshot.json"
        if not snapshot_path.exists():
            return []
        try:
            with open(snapshot_path, encoding="utf-8") as f:
                data = json.load(f)
                dependencies: list[str] = data.get("dependencies", [])
                return dependencies
        except Exception as e:
            logger.warning(f"MemoryManager: Failed to read workspace snapshot: {e}")
            return []
