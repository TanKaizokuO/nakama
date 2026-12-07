import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
import pytest
from nakama_kun.telemetry.event_bus import TelemetryEventBus
from nakama_kun.telemetry.events import TelemetryEvent
from nakama_kun.utils.telemetry import TelemetryCollector


@pytest.fixture
def collector(tmp_path: Path) -> TelemetryCollector:
    """Collector singleton bound to an empty temporary workspace, never the process cwd."""
    instance = TelemetryCollector.get_instance()
    instance.reset(thread_id="test-thread-123", workspace_root=str(tmp_path))
    return instance


def test_telemetry_collector_initialization(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "util.py").write_text("", encoding="utf-8")
    collector = TelemetryCollector.get_instance()
    collector.reset(thread_id="test-thread-123", workspace_root=str(tmp_path))
    
    assert collector.thread_id == "test-thread-123"
    assert collector.active_node == "N/A"
    assert collector.local_process == "Idle"
    assert collector.workspace_root == str(tmp_path)
    assert collector.total_files == 2
    assert len(collector.files_touched) == 0
    assert len(collector.files_targeted) == 0
    assert len(collector.files_modified) == 0


def test_node_lifecycle_and_unicode_track(collector: TelemetryCollector) -> None:
    collector.mark_node_running("supervisor_agent_node")
    assert collector.active_node == "supervisor_agent_node"
    assert collector.dag_states["supervisor_agent_node"] == "RUNNING"
    
    collector.set_pending_nodes(["retriever_agent_node", "verifier_agent_node"])
    assert collector.pending_nodes == ["retriever_agent_node", "verifier_agent_node"]
    
    # Check intermediate track
    track = collector.build_execution_track()
    assert "[⟳] supervisor_agent_node" in track
    assert "[○] retriever_agent_node" in track
    assert "[○] verifier_agent_node" in track
    
    collector.mark_node_completed("supervisor_agent_node")
    assert collector.dag_states["supervisor_agent_node"] == "COMPLETED"
    
    collector.mark_node_running("retriever_agent_node")
    track2 = collector.build_execution_track()
    assert "[✓] supervisor_agent_node" in track2
    assert "[⟳] retriever_agent_node" in track2
    assert "[○] verifier_agent_node" in track2


def test_loguru_parsing_llm_metrics(collector: TelemetryCollector) -> None:
    log_line = "Chat request successful. Model: openrouter/google/gemini-2.5-flash | Latency: 1.45s | Tokens: 850 (Prompt: 600, Completion: 250)"
    collector.parse_log(log_line)
    
    assert collector.delta_latency == 1450.0  # converted to ms
    assert collector.prompt_tokens == 600
    assert collector.completion_tokens == 250
    assert collector.total_tokens == 850


def test_loguru_parsing_rag_metrics(collector: TelemetryCollector) -> None:
    log_line = "RAG Retrieval Turn Stats: query='how does workflow work?', latency=245.50ms, raw_matches=30, final_matches=8"
    collector.parse_log(log_line)
    
    assert collector.vector_queries == 1
    assert collector.rag_raw_matches == 30
    assert collector.rag_final_matches == 8
    assert collector.delta_latency == 245.50
    assert round(collector.rag_compression_ratio, 1) == 26.7


def test_filesystem_tool_aggregation(collector: TelemetryCollector) -> None:
    # Simulate a sequence of filesystem operations
    collector.record_tool_call(name="read_file", args={"path": "src/main.py"}, path="src/main.py", success=True)
    collector.record_tool_call(name="view_file", args={"path": "src/utils.py"}, path="src/utils.py", success=True)
    collector.record_tool_call(name="write_file", args={"path": "src/test.py"}, path="src/test.py", success=True)
    
    # Verify file targets and modifications are tracked
    assert "src/main.py" in collector.files_targeted
    assert "src/utils.py" in collector.files_targeted
    assert "src/test.py" in collector.files_modified
    assert len(collector.files_touched) == 3
    
    # Buffer has 3 events
    assert len(collector._fs_op_buffer) == 3
    
    # Record a non-filesystem tool call which should trigger flush/aggregation
    collector.record_tool_call(name="run_command", args={"cmd": "pytest"}, path="N/A", success=True)
    
    # Buffer is flushed
    assert len(collector._fs_op_buffer) == 0
    assert len(collector.fs_aggregated_events) == 1
    assert collector.fs_aggregated_events[0]["count"] == 3
    assert "Aggregated Local Context Ingestion (3 IO operations compiled)" in collector.fs_aggregated_events[0]["description"]


def test_telemetry_event_bus():
    bus = TelemetryEventBus()

    events_received = []

    def subscriber(event):
        events_received.append(event)

    bus.subscribe(subscriber)

    test_event = TelemetryEvent(
        category="rag",
        title="RAG Retrieval",
        content="Retrieval completed",
        metadata={"total_latency_ms": 100},
        timestamp=datetime.now(UTC)
    )

    bus.publish(test_event)

    assert len(events_received) == 1
    assert events_received[0].category == "rag"
    assert events_received[0].title == "RAG Retrieval"
    assert events_received[0].metadata["total_latency_ms"] == 100


@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_telemetry_event_timestamp_defaults_to_aware_utc() -> None:
    before = datetime.now(UTC)
    event = TelemetryEvent(category="rag", title="RAG Retrieval", content="Retrieval completed")
    after = datetime.now(UTC)

    assert event.timestamp.utcoffset() == timedelta(0)
    assert before <= event.timestamp <= after
