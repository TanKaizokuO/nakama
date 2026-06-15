from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class RequestStarted:
    request_id: str
    session_id: str | None
    timestamp: float
    query: str


@dataclass
class TaskClassified:
    query: str
    predicted_type: str
    confidence: float
    alternatives: dict[str, float] = field(default_factory=dict)
    fallback_occurred: bool = False


@dataclass
class WorkflowSelected:
    selected: str
    reason: str
    skipped: list[str] = field(default_factory=list)


@dataclass
class RAGCompleted:
    query: str
    embedding_latency_ms: float
    vector_search_latency_ms: float
    retrieved_chunks: int
    reranker_latency_ms: float
    after_rerank_chunks: int
    context_assembly_latency_ms: float
    total_latency_ms: float
    retrieved_files: list[str] = field(default_factory=list)
    retrieved_tokens: int = 0


@dataclass
class LLMCompleted:
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    first_token_latency_s: float | None
    generation_latency_s: float | None
    total_latency_s: float


@dataclass
class ToolCompleted:
    tool: str
    arguments: dict[str, Any]
    status: str  # "success" or "failed"
    latency_ms: float
    error: str | None = None


@dataclass
class PlannerStarted:
    goal: str
    generated_steps: list[str] = field(default_factory=list)
    complexity_score: int = 0
    estimated_files_affected: int = 0
    estimated_tool_calls: int = 0


@dataclass
class PlannerCompleted:
    goal: str
    success: bool


@dataclass
class VerificationStarted:
    checks: list[str] = field(default_factory=list)


@dataclass
class VerificationCompleted:
    passed: int
    failed: int


@dataclass
class MCPRegistrySummary:
    servers_connected: int
    tools_registered: int
    conflicts_renamed: int
    duplicate_registrations_prevented: int
    reconnects: int


@dataclass
class MCPReconnect:
    server: str
    attempt: int
    result: str  # "success" or "failed"


@dataclass
class RequestCompleted:
    request_id: str
    total_latency_s: float
    workflow: str
    success: bool
