from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime

from nakama_kun.memory.models import (
    FailureRecord,
    SuccessfulTask,
    UserPreference,
    record_id,
)


class MemoryStore:
    """Abstract store interface defining experience storage operations."""

    def save_success(self, task: SuccessfulTask) -> None:
        raise NotImplementedError

    def save_failure(self, failure: FailureRecord) -> None:
        raise NotImplementedError

    def save_preference(self, preference: UserPreference) -> None:
        raise NotImplementedError

    def get_successes(self, workspace_id: str | None = None) -> list[SuccessfulTask]:
        raise NotImplementedError

    def get_failures(self, workspace_id: str | None = None) -> list[FailureRecord]:
        raise NotImplementedError

    def delete_successes(self, workspace_id: str, record_ids: set[str]) -> int:
        raise NotImplementedError

    def delete_failures(self, workspace_id: str, record_ids: set[str]) -> int:
        raise NotImplementedError

    def get_preferences(self) -> list[UserPreference]:
        raise NotImplementedError

    def increment_success_frequency(self, goal: str, workspace_id: str | None = None) -> None:
        raise NotImplementedError

    def increment_failure_frequency(self, goal: str, workspace_id: str | None = None) -> None:
        raise NotImplementedError

    def update_preference_confidence(self, key: str, confidence: float) -> None:
        raise NotImplementedError


class SQLiteMemoryStore(MemoryStore):
    """SQLite-backed structured store implementation for local persistence."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._initialize_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _initialize_db(self) -> None:
        """Create necessary tables and perform schema migrations if necessary."""
        with self._connect() as conn:
            # 1. Migrate user_preferences if it exists with old key, value schema
            try:
                cursor = conn.execute("PRAGMA table_info(user_preferences);")
                columns = [row["name"] for row in cursor.fetchall()]
                if columns and "confidence" not in columns:
                    # Old schema detected, drop it to recreate with new columns
                    conn.execute("DROP TABLE user_preferences;")
            except Exception:
                pass

            # 2. Create tables
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS successful_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal TEXT NOT NULL,
                    plan_summary TEXT NOT NULL,
                    files_changed TEXT NOT NULL,
                    tools_used TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    success_frequency INTEGER DEFAULT 0,
                    workspace_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS failure_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal TEXT NOT NULL,
                    attempted_actions TEXT NOT NULL,
                    failure_type TEXT NOT NULL,
                    failure_message TEXT NOT NULL,
                    resolution TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    failure_frequency INTEGER DEFAULT 0,
                    workspace_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_preferences (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    source TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

            # Alter existing tables if columns don't exist
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("ALTER TABLE successful_tasks ADD COLUMN success_frequency INTEGER DEFAULT 0;")

            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("ALTER TABLE failure_records ADD COLUMN failure_frequency INTEGER DEFAULT 0;")

            # Legacy rows keep workspace_id '' and are never returned for a real workspace.
            for table in ("successful_tasks", "failure_records"):
                with contextlib.suppress(sqlite3.OperationalError):
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN workspace_id TEXT NOT NULL DEFAULT '';")

            conn.commit()

    # --- Success Tasks persistence ---

    def save_success(self, task: SuccessfulTask) -> None:
        files_json = json.dumps(task.files_changed)
        tools_json = json.dumps(task.tools_used)
        timestamp_str = task.timestamp.isoformat()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO successful_tasks (goal, plan_summary, files_changed, tools_used, outcome, timestamp, success_frequency, workspace_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.goal,
                    task.plan_summary,
                    files_json,
                    tools_json,
                    task.outcome,
                    timestamp_str,
                    task.success_frequency,
                    task.workspace_id,
                ),
            )
            conn.commit()

    def get_successes(self, workspace_id: str | None = None) -> list[SuccessfulTask]:
        query = (
            "SELECT goal, plan_summary, files_changed, tools_used, outcome, timestamp, success_frequency, workspace_id "
            "FROM successful_tasks"
        )
        params: tuple[str, ...] = ()
        if workspace_id is not None:
            query += " WHERE workspace_id = ?"
            params = (workspace_id,)
        with self._connect() as conn:
            rows = conn.execute(query + " ORDER BY timestamp DESC", params).fetchall()

        successes = []
        for r in rows:
            freq = r["success_frequency"] if "success_frequency" in r.keys() else 0  # noqa: SIM118 - sqlite3.Row: `in` checks values, not keys
            successes.append(
                SuccessfulTask(
                    goal=r["goal"],
                    plan_summary=r["plan_summary"],
                    files_changed=json.loads(r["files_changed"]),
                    tools_used=json.loads(r["tools_used"]),
                    outcome=r["outcome"],
                    timestamp=datetime.fromisoformat(r["timestamp"]),
                    success_frequency=freq,
                    workspace_id=r["workspace_id"],
                )
            )
        return successes

    def increment_success_frequency(self, goal: str, workspace_id: str | None = None) -> None:
        sql = "UPDATE successful_tasks SET success_frequency = success_frequency + 1 WHERE LOWER(TRIM(goal)) = LOWER(TRIM(?))"
        params: tuple[str, ...] = (goal,)
        if workspace_id is not None:
            sql += " AND workspace_id = ?"
            params = (goal, workspace_id)
        with self._connect() as conn:
            conn.execute(sql, params)
            conn.commit()

    def delete_successes(self, workspace_id: str, record_ids: set[str]) -> int:
        return self._delete_by_record_id("successful_tasks", "success", workspace_id, record_ids)

    def delete_failures(self, workspace_id: str, record_ids: set[str]) -> int:
        return self._delete_by_record_id("failure_records", "failure", workspace_id, record_ids)

    def _delete_by_record_id(self, table: str, kind: str, workspace_id: str, record_ids: set[str]) -> int:
        """Delete rows of one workspace whose derived record ID is listed (the same IDs the vector store uses)."""
        if not record_ids:
            return 0
        removed = 0
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, goal, timestamp FROM {table} WHERE workspace_id = ?",  # noqa: S608 - fixed table names
                (workspace_id,),
            ).fetchall()
            for r in rows:
                rid = record_id(kind, workspace_id, r["goal"], datetime.fromisoformat(r["timestamp"]))
                if rid in record_ids:
                    conn.execute(f"DELETE FROM {table} WHERE id = ?", (r["id"],))  # noqa: S608
                    removed += 1
            conn.commit()
        return removed

    # --- Failure Records persistence ---

    def save_failure(self, failure: FailureRecord) -> None:
        actions_json = json.dumps(failure.attempted_actions)
        timestamp_str = failure.timestamp.isoformat()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO failure_records (goal, attempted_actions, failure_type, failure_message, resolution, timestamp, failure_frequency, workspace_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    failure.goal,
                    actions_json,
                    failure.failure_type,
                    failure.failure_message,
                    failure.resolution,
                    timestamp_str,
                    failure.failure_frequency,
                    failure.workspace_id,
                ),
            )
            conn.commit()

    def get_failures(self, workspace_id: str | None = None) -> list[FailureRecord]:
        query = (
            "SELECT goal, attempted_actions, failure_type, failure_message, resolution, timestamp, failure_frequency, workspace_id "
            "FROM failure_records"
        )
        params: tuple[str, ...] = ()
        if workspace_id is not None:
            query += " WHERE workspace_id = ?"
            params = (workspace_id,)
        with self._connect() as conn:
            rows = conn.execute(query + " ORDER BY timestamp DESC", params).fetchall()

        failures = []
        for r in rows:
            freq = r["failure_frequency"] if "failure_frequency" in r.keys() else 0  # noqa: SIM118 - sqlite3.Row: `in` checks values, not keys
            failures.append(
                FailureRecord(
                    goal=r["goal"],
                    attempted_actions=json.loads(r["attempted_actions"]),
                    failure_type=r["failure_type"],
                    failure_message=r["failure_message"],
                    resolution=r["resolution"],
                    timestamp=datetime.fromisoformat(r["timestamp"]),
                    failure_frequency=freq,
                    workspace_id=r["workspace_id"],
                )
            )
        return failures

    def increment_failure_frequency(self, goal: str, workspace_id: str | None = None) -> None:
        sql = "UPDATE failure_records SET failure_frequency = failure_frequency + 1 WHERE LOWER(TRIM(goal)) = LOWER(TRIM(?))"
        params: tuple[str, ...] = (goal,)
        if workspace_id is not None:
            sql += " AND workspace_id = ?"
            params = (goal, workspace_id)
        with self._connect() as conn:
            conn.execute(sql, params)
            conn.commit()

    # --- User Preferences persistence ---

    def save_preference(self, preference: UserPreference) -> None:
        timestamp_str = preference.updated_at.isoformat()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_preferences (key, value, confidence, source, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    confidence=excluded.confidence,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (
                    preference.key,
                    preference.value,
                    preference.confidence,
                    preference.source,
                    timestamp_str,
                ),
            )
            conn.commit()

    def get_preferences(self) -> list[UserPreference]:
        with self._connect() as conn:
            cursor = conn.execute(
                "SELECT key, value, confidence, source, updated_at FROM user_preferences"
            )
            rows = cursor.fetchall()

        preferences = []
        for r in rows:
            preferences.append(
                UserPreference(
                    key=r["key"],
                    value=r["value"],
                    confidence=r["confidence"],
                    source=r["source"],
                    updated_at=datetime.fromisoformat(r["updated_at"]),
                )
            )
        return preferences

    def update_preference_confidence(self, key: str, confidence: float) -> None:
        timestamp_str = datetime.now().isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE user_preferences SET confidence = ?, updated_at = ? WHERE key = ?",
                (confidence, timestamp_str, key),
            )
            conn.commit()
