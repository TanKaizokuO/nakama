from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, Field


def workspace_id_for(root: str | Path | None) -> str:
    """Opaque, stable partition key for a workspace (a hash; the path itself is never stored)."""
    resolved = Path(root).resolve() if root else Path.cwd().resolve()
    return hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]


def retention_cutoff(retention_days: int, now: datetime | None = None) -> datetime | None:
    """Oldest timestamp still retained, or None when retention is unlimited (0 days)."""
    if retention_days <= 0:
        return None
    return (now or datetime.now(UTC)) - timedelta(days=retention_days)


def record_id(kind: str, workspace_id: str, text: str, timestamp: datetime) -> str:
    """Deterministic ID shared by SQLite rows and vector documents, so one retention pass can name both."""
    digest = hashlib.sha256(f"{workspace_id}|{text}|{timestamp.isoformat()}".encode()).hexdigest()
    return f"{kind}_{digest[:32]}"


class SuccessfulTask(BaseModel):
    """Represents a successfully completed task experience."""

    goal: str = Field(description="The original user goal.")
    plan_summary: str = Field(description="Summary of the execution plan.")
    files_changed: list[str] = Field(default_factory=list, description="Files created or modified.")
    tools_used: list[str] = Field(default_factory=list, description="List of tools invoked.")
    outcome: str = Field(description="Outcome explanation or final response snippet.")
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC), description="Time of completion.")
    success_frequency: int = Field(default=0, description="The cumulative number of times this success was referenced.")
    workspace_id: str = Field(default="", description="Opaque workspace partition key; empty only for legacy rows.")

    @property
    def record_id(self) -> str:
        return record_id("success", self.workspace_id, self.goal, self.timestamp)


class FailureRecord(BaseModel):
    """Represents a task failure or intermediate QA rejection."""

    goal: str = Field(description="The user goal when failure occurred.")
    attempted_actions: list[str] = Field(default_factory=list, description="Actions executed before failure.")
    failure_type: str = Field(description="Category of failure (e.g. QA_REJECTION, TEST_FAILURE, MISSING_ARTIFACTS).")
    failure_message: str = Field(description="Rejection feedback or compile/test error message.")
    resolution: str = Field(description="Determined route or planned correction.")
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC), description="Time of failure.")
    failure_frequency: int = Field(default=0, description="The cumulative number of times this failure occurred/was referenced.")
    workspace_id: str = Field(default="", description="Opaque workspace partition key; empty only for legacy rows.")

    @property
    def record_id(self) -> str:
        return record_id("failure", self.workspace_id, self.goal, self.timestamp)

    @property
    def resolution_record_id(self) -> str:
        return record_id("resolution", self.workspace_id, self.resolution, self.timestamp)


class UserPreference(BaseModel):
    """Represents a learned user preference or environment choices (linter, frameworks, validations)."""

    key: str = Field(description="Preference key.")
    value: str = Field(description="Preference value.")
    confidence: float = Field(description="Calculated confidence level [0.0, 1.0].")
    source: str = Field(description="Source of the preference extraction (user_goal or project_dependencies).")
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC), description="Time of last update.")
