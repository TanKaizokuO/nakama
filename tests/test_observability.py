"""
tests/test_observability.py — Verifies the production-grade observability layer.

Tests cover:
  - Request tracing with [REQ:xxxxxx] prefix injection
  - request_context() lifecycle (start/complete events)
  - Structured JSONL log emission
  - Event-specific telemetry (RAGCompleted, LLMCompleted, ToolCompleted, etc.)
  - Metrics aggregation (RPM, latencies, rates)
  - Timeline tracking
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from nakama_kun.utils.telemetry import (
    TelemetryCollector,
    patch_record,
    request_context,
    request_id_ctx,
)
from nakama_kun.utils.telemetry_events import (
    LLMCompleted,
    MCPReconnect,
    MCPRegistrySummary,
    PlannerCompleted,
    PlannerStarted,
    RAGCompleted,
    RequestCompleted,
    RequestStarted,
    TaskClassified,
    ToolCompleted,
    VerificationCompleted,
    VerificationStarted,
    WorkflowSelected,
)


# ============================================================
# Helpers
# ============================================================

def fresh_collector() -> TelemetryCollector:
    """Return the singleton collector reset to a clean state."""
    collector = TelemetryCollector.get_instance()
    collector.reset(thread_id="test-obs", workspace_root=os.environ["WORKSPACE_ROOT"])
    return collector


# ============================================================
# 1. Context Variable & Log Patcher
# ============================================================

class TestRequestIdPatcher:
    def test_no_prefix_without_context(self):
        """Without a request context, message must NOT be prefixed."""
        record = {"message": "Hello world"}
        token = request_id_ctx.set(None)
        try:
            patch_record(record)
            assert record["message"] == "Hello world"
        finally:
            request_id_ctx.reset(token)

    def test_prefix_injected_with_context(self):
        """With a request context set, all messages must be prefixed [REQ:xxxxxx]."""
        record = {"message": "Processing started"}
        token = request_id_ctx.set("abc123")
        try:
            patch_record(record)
            assert record["message"].startswith("[REQ:abc123]")
            assert "Processing started" in record["message"]
        finally:
            request_id_ctx.reset(token)

    def test_prefix_not_doubled(self):
        """If message already has the prefix, it should NOT be added again."""
        record = {"message": "[REQ:abc123] Already prefixed"}
        token = request_id_ctx.set("abc123")
        try:
            patch_record(record)
            assert record["message"].count("[REQ:abc123]") == 1
        finally:
            request_id_ctx.reset(token)


# ============================================================
# 2. request_context() Lifecycle
# ============================================================

class TestRequestContext:
    def test_request_id_is_set_during_context(self):
        """request_id_ctx must be populated inside the context manager."""
        seen_ids = []

        with request_context("What is Python?", session_id="sess-1", workflow="rag_chat"):
            rid = request_id_ctx.get()
            seen_ids.append(rid)

        assert len(seen_ids) == 1
        assert seen_ids[0] is not None
        assert len(seen_ids[0]) == 6  # hex[:6]

    def test_request_id_cleared_after_context(self):
        """After the context manager exits, request_id_ctx must be cleared."""
        with request_context("Hello", session_id="s1", workflow="general"):
            pass
        assert request_id_ctx.get() is None

    def test_request_id_cleared_on_exception(self):
        """Even on exception, request_id_ctx must be cleaned up."""
        try:
            with request_context("Failing request", session_id="s1", workflow="general"):
                raise RuntimeError("Simulated failure")
        except RuntimeError:
            pass
        assert request_id_ctx.get() is None

    def test_nested_contexts_are_independent(self):
        """Each nested context should have its own unique request ID."""
        outer_id = None
        inner_id = None

        with request_context("Outer", session_id="sess_outer", workflow="general"):
            outer_id = request_id_ctx.get()
            with request_context("Inner", session_id="sess_inner", workflow="rag_chat"):
                inner_id = request_id_ctx.get()

        assert outer_id != inner_id
        assert outer_id is not None
        assert inner_id is not None


# ============================================================
# 3. Event Emission
# ============================================================

class TestEventEmission:
    def setup_method(self):
        self.collector = fresh_collector()

    def test_emit_request_started(self):
        event = RequestStarted(
            request_id="req001",
            session_id="sess001",
            timestamp=time.time(),
            query="What is Python?",
        )
        # Should not raise
        self.collector.emit(event)

    def test_emit_task_classified(self):
        event = TaskClassified(
            query="Implement a REST API",
            predicted_type="IMPLEMENTATION",
            confidence=0.95,
            alternatives={"RETRIEVAL": 0.05},
        )
        self.collector.emit(event)

    def test_emit_workflow_selected(self):
        event = WorkflowSelected(
            selected="agent_execution",
            reason="High confidence implementation task",
            skipped=["rag_chat", "planner_workflow"],
        )
        self.collector.emit(event)

    def test_emit_rag_completed(self):
        event = RAGCompleted(
            query="How does the embeddings module work?",
            embedding_latency_ms=12.5,
            vector_search_latency_ms=8.3,
            retrieved_chunks=30,
            reranker_latency_ms=45.2,
            after_rerank_chunks=5,
            context_assembly_latency_ms=5.1,
            total_latency_ms=71.1,
            retrieved_files=["rag/embeddings.py"],
            retrieved_tokens=1200,
        )
        self.collector.emit(event)
        assert len(self.collector.rag_latencies) > 0
        assert self.collector.rag_latencies[-1] == pytest.approx(71.1, abs=0.1)

    def test_emit_llm_completed(self):
        event = LLMCompleted(
            provider="openrouter",
            model="google/gemini-2.5-flash",
            input_tokens=500,
            output_tokens=250,
            first_token_latency_s=0.2,
            generation_latency_s=1.5,
            total_latency_s=1.7,
        )
        self.collector.emit(event)

    def test_emit_tool_completed(self):
        event = ToolCompleted(
            tool="read_file",
            arguments={"path": "src/main.py"},
            status="success",
            latency_ms=22.0,
        )
        self.collector.emit(event)
        assert len(self.collector.tool_latencies) > 0
        assert self.collector.tool_latencies[-1] == pytest.approx(22.0, abs=0.1)
        assert len(self.collector.tool_runs) > 0
        assert self.collector.tool_runs[-1] is True

    def test_emit_tool_completed_failure(self):
        event = ToolCompleted(
            tool="write_file",
            arguments={"path": "/etc/passwd"},
            status="failed",
            latency_ms=1.0,
            error="Permission denied",
        )
        self.collector.emit(event)
        assert self.collector.tool_runs[-1] is False

    def test_emit_planner_started_and_completed(self):
        start_event = PlannerStarted(
            goal="Build a web API",
            generated_steps=["Design schema", "Implement routes", "Add tests"],
            complexity_score=5,
            estimated_files_affected=3,
            estimated_tool_calls=6,
        )
        self.collector.emit(start_event)

        done_event = PlannerCompleted(goal="Build a web API", success=True)
        self.collector.emit(done_event)

    def test_emit_verification_started_and_completed(self):
        start_event = VerificationStarted(checks=["Check file exists", "Run tests"])
        self.collector.emit(start_event)

        done_event = VerificationCompleted(passed=2, failed=0)
        self.collector.emit(done_event)
        assert self.collector.verification_runs[-1] is True

    def test_emit_mcp_reconnect(self):
        event = MCPReconnect(server="filesystem", attempt=1, result="success")
        self.collector.emit(event)

    def test_emit_mcp_registry_summary(self):
        event = MCPRegistrySummary(
            servers_connected=2,
            tools_registered=14,
            conflicts_renamed=1,
            duplicate_registrations_prevented=2,
            reconnects=0,
        )
        self.collector.emit(event)

    def test_emit_request_completed_tracks_latency(self):
        self.collector.request_start_time = time.time() - 1.5  # Simulate 1.5s request
        event = RequestCompleted(
            request_id="req001",
            total_latency_s=1.5,
            workflow="rag_chat",
            success=True,
        )
        self.collector.emit(event)
        assert len(self.collector.request_latencies) > 0
        assert len(self.collector.request_timestamps) > 0


# ============================================================
# 4. Structured JSON Logging
# ============================================================

class TestStructuredJsonLogging:
    def test_jsonl_file_written(self, tmp_path):
        """Emitting an event should append a valid JSON line to the JSONL file."""
        collector = fresh_collector()
        collector.workspace_root = str(tmp_path)

        token = request_id_ctx.set("test99")
        try:
            event = ToolCompleted(
                tool="run_command",
                arguments={"cmd": "echo hello"},
                status="success",
                latency_ms=50.0,
            )
            collector.emit(event)
        finally:
            request_id_ctx.reset(token)

        log_path = tmp_path / "nakama_telemetry.jsonl"
        assert log_path.exists(), "JSONL log file should be created"

        lines = log_path.read_text().strip().splitlines()
        assert len(lines) >= 1

        data = json.loads(lines[-1])
        assert data["event"] == "tool_execution"
        assert data["request_id"] == "test99"
        assert data["component"] == "tool"
        assert data["tool"] == "run_command"

    def test_jsonl_contains_rag_event(self, tmp_path):
        """RAGCompleted events should produce correct JSONL records."""
        collector = fresh_collector()
        collector.workspace_root = str(tmp_path)

        token = request_id_ctx.set("rag001")
        try:
            event = RAGCompleted(
                query="Find all classes",
                embedding_latency_ms=10.0,
                vector_search_latency_ms=20.0,
                retrieved_chunks=10,
                reranker_latency_ms=30.0,
                after_rerank_chunks=5,
                context_assembly_latency_ms=5.0,
                total_latency_ms=65.0,
            )
            collector.emit(event)
        finally:
            request_id_ctx.reset(token)

        log_path = tmp_path / "nakama_telemetry.jsonl"
        lines = log_path.read_text().strip().splitlines()
        data = json.loads(lines[-1])
        assert data["event"] == "retrieval_complete"
        assert data["component"] == "rag"
        assert data["request_id"] == "rag001"


# ============================================================
# 5. Metrics Aggregation
# ============================================================

class TestMetricsAggregation:
    def setup_method(self):
        self.collector = fresh_collector()

    def _emit_request(self, latency_s: float = 1.0, success: bool = True):
        """Helper: emit a complete request lifecycle."""
        self.collector.request_start_time = time.time() - latency_s
        self.collector.request_timestamps.append(time.time())
        self.collector.request_latencies.append(latency_s * 1000)
        self.collector.goal_satisfaction_runs.append(success)

    def test_rpm_calculation(self):
        self.collector.request_timestamps.clear()
        for _ in range(3):
            self._emit_request()
        metrics = self.collector.get_aggregated_metrics()
        assert metrics["requests_per_minute"] == 3

    def test_average_latency(self):
        self.collector.request_latencies = [100.0, 200.0, 300.0]
        metrics = self.collector.get_aggregated_metrics()
        assert metrics["average_latency_ms"] == pytest.approx(200.0, abs=0.1)

    def test_average_rag_latency(self):
        self.collector.rag_latencies = [50.0, 100.0]
        metrics = self.collector.get_aggregated_metrics()
        assert metrics["average_rag_latency_ms"] == pytest.approx(75.0, abs=0.1)

    def test_verification_success_rate(self):
        self.collector.verification_runs = [True, True, False, True]  # 75% success
        metrics = self.collector.get_aggregated_metrics()
        assert metrics["verification_success_rate_pct"] == pytest.approx(75.0, abs=0.1)

    def test_goal_satisfaction_rate(self):
        self.collector.goal_satisfaction_runs = [True, False]  # 50%
        metrics = self.collector.get_aggregated_metrics()
        assert metrics["goal_satisfaction_rate_pct"] == pytest.approx(50.0, abs=0.1)

    def test_tool_failure_rate(self):
        self.collector.tool_runs = [True, True, False]  # 33.3% failure
        metrics = self.collector.get_aggregated_metrics()
        assert metrics["tool_failure_rate_pct"] == pytest.approx(33.33, abs=0.1)

    def test_mcp_reconnect_count(self):
        self.collector.mcp_reconnect_count = 5
        metrics = self.collector.get_aggregated_metrics()
        assert metrics["mcp_reconnect_count"] == 5


# ============================================================
# 6. Timeline Tracking
# ============================================================

class TestTimelineTracking:
    def setup_method(self):
        self.collector = fresh_collector()
        self.collector.request_start_time = time.time()

    def test_timeline_event_added(self):
        self.collector.add_timeline_event("RequestStarted")
        assert len(self.collector.timeline_data) == 1
        elapsed, name = self.collector.timeline_data[0]
        assert name == "RequestStarted"
        assert elapsed >= 0

    def test_timeline_no_duplicate_events(self):
        self.collector.add_timeline_event("TaskClassified")
        self.collector.add_timeline_event("TaskClassified")  # duplicate
        assert len(self.collector.timeline_data) == 1

    def test_timeline_in_metrics(self):
        self.collector.add_timeline_event("RequestStarted")
        self.collector.add_timeline_event("LLMCompleted")
        metrics = self.collector.get_aggregated_metrics()
        timeline = metrics["timeline"]
        assert len(timeline) == 2
        names = [t["event"] for t in timeline]
        assert "RequestStarted" in names
        assert "LLMCompleted" in names

    def test_timeline_formatted_as_mm_ss(self):
        self.collector.request_start_time = time.time() - 65  # 1 min 5 sec ago
        self.collector.add_timeline_event("SomeLongRunningStep")
        metrics = self.collector.get_aggregated_metrics()
        timeline_entry = metrics["timeline"][0]
        # Should be formatted as MM:SS
        assert ":" in timeline_entry["time"]


# ============================================================
# 7. Integration: Full request_context lifecycle
# ============================================================

class TestRequestContextIntegration:
    def test_full_request_lifecycle_emits_events(self, tmp_path):
        """Running a complete request_context should produce JSONL entries."""
        collector = fresh_collector()
        collector.workspace_root = str(tmp_path)

        with request_context("Explain decorators in Python", session_id="integration-test", workflow="rag_chat"):
            req_id = request_id_ctx.get()
            assert req_id is not None and len(req_id) == 6

            # Manually emit a tool event inside the context
            collector.emit(ToolCompleted(
                tool="read_file",
                arguments={"path": "utils.py"},
                status="success",
                latency_ms=15.0,
            ))

        log_path = tmp_path / "nakama_telemetry.jsonl"
        assert log_path.exists()

        lines = log_path.read_text().strip().splitlines()
        events = [json.loads(l)["event"] for l in lines]
        assert "request_start" in events
        assert "tool_execution" in events
        assert "request_complete" in events

    def test_request_context_on_failure_emits_completed(self, tmp_path):
        """Even when an exception occurs, RequestCompleted should be emitted."""
        collector = fresh_collector()
        collector.workspace_root = str(tmp_path)

        try:
            with request_context("Failing task", session_id="s1", workflow="general"):
                raise ValueError("Test error")
        except ValueError:
            pass

        log_path = tmp_path / "nakama_telemetry.jsonl"
        lines = log_path.read_text().strip().splitlines()
        events = [json.loads(l)["event"] for l in lines]
        assert "request_complete" in events

        # The completed event should mark success=False
        completed = [json.loads(l) for l in lines if json.loads(l).get("event") == "request_complete"]
        assert len(completed) >= 1
        assert completed[-1].get("success") is False
