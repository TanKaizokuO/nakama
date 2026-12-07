from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass
class TelemetryEvent:
    category: str        # "rag" | "llm" | "tool" | "workflow" | "mcp" | "lifecycle" | "planner" | "verifier"
    title: str           # Short human label, e.g. "RAG Retrieval"
    content: str         # Pre-formatted summary string
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
