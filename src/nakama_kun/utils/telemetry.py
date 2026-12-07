from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import re
import threading
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from loguru import Record

# Central request tracing context variables
request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
session_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar("session_id", default=None)
request_start_time_ctx: contextvars.ContextVar[float | None] = contextvars.ContextVar("request_start_time", default=None)


def patch_record(record: Record) -> None:
    """Loguru patcher to dynamically inject the request ID prefix [REQ:xxxxxx]."""
    req_id = request_id_ctx.get()
    if req_id:
        prefix = f"[REQ:{req_id}]"
        msg = record["message"]
        if not msg.startswith(prefix):
            record["message"] = f"{prefix} {msg}"


# Configure loguru patcher globally
logger.configure(patcher=patch_record)


@contextlib.contextmanager
def request_context(query: str, session_id: str | None = None, workflow: str = "general") -> Iterator[str]:
    """Context manager to scope a user request, auto-generate tracing IDs, and emit lifecycle events."""
    import uuid

    from nakama_kun.orchestration.task_classifier import TaskClassifier
    from nakama_kun.utils.telemetry_events import (
        RequestCompleted,
        RequestStarted,
        TaskClassified,
        WorkflowSelected,
    )

    req_id = uuid.uuid4().hex[:6]
    start_time = time.time()

    token_req = request_id_ctx.set(req_id)
    token_sess = session_id_ctx.set(session_id)
    token_start = request_start_time_ctx.set(start_time)

    collector = TelemetryCollector.get_instance()
    collector.reset_for_request(req_id, start_time)

    # 1. Emit RequestStarted
    collector.emit(RequestStarted(
        request_id=req_id,
        session_id=session_id,
        timestamp=start_time,
        query=query
    ))

    # 2. Run classification
    classifier = TaskClassifier()
    task_type, confidence, reason = classifier.classify(query)

    # 3. Emit TaskClassified
    collector.emit(TaskClassified(
        query=query,
        predicted_type=task_type.value,
        confidence=confidence,
        alternatives=getattr(classifier, "_last_scores", {}),
        fallback_occurred=(confidence == 0.5 and "defaulted" in reason)
    ))

    # 4. Emit WorkflowSelected
    # Auto-resolve workflow mapping based on workflow name or class name
    skipped_list = ["rag_chat", "planner_workflow", "agent_execution"]
    if workflow in skipped_list:
        skipped_list.remove(workflow)
    
    collector.emit(WorkflowSelected(
        selected=workflow,
        reason=reason,
        skipped=skipped_list
    ))

    try:
        yield req_id
        # Emit RequestCompleted
        elapsed = time.time() - start_time
        collector.emit(RequestCompleted(
            request_id=req_id,
            total_latency_s=elapsed,
            workflow=workflow,
            success=collector.request_success
        ))
    except Exception as exc:
        elapsed = time.time() - start_time
        collector.emit(RequestCompleted(
            request_id=req_id,
            total_latency_s=elapsed,
            workflow=workflow,
            success=False
        ))
        raise exc
    finally:
        request_id_ctx.reset(token_req)
        session_id_ctx.reset(token_sess)
        request_start_time_ctx.reset(token_start)


def count_workspace_files(root: str) -> int:
    """Recursively count all files in the workspace, ignoring common system/ignore dirs."""
    ignore_dirs = {
        ".git",
        "__pycache__",
        ".venv",
        ".pytest_cache",
        ".nakama_rag",
        ".nakama_memory",
        ".mypy_cache",
        ".ruff_cache",
        ".vscode",
    }
    count = 0
    try:
        for _r, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in ignore_dirs]
            count += len(files)
    except Exception:
        pass
    return count


class TelemetryCollector:
    _lock = threading.Lock()
    _instance: TelemetryCollector | None = None

    def __new__(cls, *args: Any, **kwargs: Any) -> TelemetryCollector:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._init_state()
            return cls._instance

    @classmethod
    def get_instance(cls) -> TelemetryCollector:
        return cls()

    def _init_state(self) -> None:
        self.thread_id: str = "N/A"
        self.active_node: str = "N/A"
        self.local_process: str = "Idle"

        # DAG node states: PENDING, RUNNING, COMPLETED, FAILED
        self.dag_states: dict[str, str] = {
            "supervisor_agent_node": "PENDING",
            "planner_agent_node": "PENDING",
            "retriever_agent_node": "PENDING",
            "coder_agent_node": "PENDING",
            "test_agent_node": "PENDING",
            "security_agent_node": "PENDING",
            "verifier_agent_node": "PENDING",
            "reviewer_agent_node": "PENDING",
            "final_response": "PENDING",
        }
        self.completed_nodes: list[str] = []
        self.pending_nodes: list[str] = []

        # WORKSPACE_ROOT matches mcp/auth.py; unset keeps the cwd default.
        self.workspace_root: str = os.environ.get("WORKSPACE_ROOT") or os.getcwd()
        self.total_files: int = 0
        self.files_touched: list[str] = []
        self.files_targeted: list[str] = []
        self.files_modified: list[str] = []

        # LLM metrics
        self.delta_latency: float = 0.0
        self.total_tokens: int = 0
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.api_retries: int = 0

        # RAG metrics
        self.vector_queries: int = 0
        self.rag_raw_matches: int = 0
        self.rag_final_matches: int = 0
        self.rag_compression_ratio: float = 0.0

        # Filesystem Tool Proxy Aggregation
        self.fs_raw_events: list[dict[str, Any]] = []
        self.fs_aggregated_events: list[dict[str, Any]] = []
        self._fs_op_buffer: list[dict[str, Any]] = []
        self._fs_op_lock = threading.Lock()

        # Callback for websocket broadcasting (coroutine function)
        self.broadcast_callback: Any = None

        # --- Aggregated Observability Metrics ---
        self.request_start_time: float | None = None
        self.timeline_data: list[tuple[int, str]] = []
        self.request_success: bool = True
        
        self.request_latencies: list[float] = []
        self.rag_latencies: list[float] = []
        self.tool_latencies: list[float] = []
        self.planning_latencies: list[float] = []
        
        self.verification_runs: list[bool] = []
        self.goal_satisfaction_runs: list[bool] = []
        self.tool_runs: list[bool] = []
        self.request_timestamps: list[float] = []
        
        self.mcp_reconnect_count: int = 0
        self.mcp_reconnects: int = 0
        self._json_log_lock = threading.Lock()

    def reset(self, thread_id: str, workspace_root: str | None = None) -> None:
        """Reset the collector state for a new session/thread."""
        with self._lock:
            self.thread_id = thread_id
            if workspace_root:
                self.workspace_root = workspace_root
            self.active_node = "N/A"
            self.local_process = "Idle"

            for node in self.dag_states:
                self.dag_states[node] = "PENDING"
            self.completed_nodes.clear()
            self.pending_nodes.clear()

            self.files_touched.clear()
            self.files_targeted.clear()
            self.files_modified.clear()

            self.delta_latency = 0.0
            self.total_tokens = 0
            self.prompt_tokens = 0
            self.completion_tokens = 0
            self.api_retries = 0

            self.vector_queries = 0
            self.rag_raw_matches = 0
            self.rag_final_matches = 0
            self.rag_compression_ratio = 0.0

            self.total_files = count_workspace_files(self.workspace_root)

        with self._fs_op_lock:
            self.fs_raw_events.clear()
            self.fs_aggregated_events.clear()
            self._fs_op_buffer.clear()

        self.reset_for_request(thread_id, time.time())
        self._trigger_broadcast()

    def reset_for_request(self, request_id: str, start_time: float) -> None:
        """Reset the request-specific metrics for tracking timeline and latency."""
        with self._lock:
            self.thread_id = request_id
            self.request_start_time = start_time
            self.timeline_data = []
            self.request_success = True
            
            # Reset DAG states
            for node in self.dag_states:
                self.dag_states[node] = "PENDING"
            self.completed_nodes.clear()
            self.pending_nodes.clear()

    def emit(self, event: Any) -> None:
        """Central Telemetry Event Bus emitter."""
        event_name = event.__class__.__name__
        timestamp = time.time()
        req_id = request_id_ctx.get() or self.thread_id or "N/A"
        
        # 1. Update internal state, timeline, and metrics aggregation
        self._update_metrics_and_timeline(event, timestamp)
        
        # 2. Human-readable logging
        self._log_human_readable(event)
        
        # 3. Structured JSON Logging
        self._log_structured_json(event, event_name, req_id, timestamp)

        self._trigger_broadcast()

    def add_timeline_event(self, event_name: str) -> None:
        """Add a timeline event with relative elapsed time formatted as MM:SS."""
        if not self.request_start_time:
            return
        if any(item[1] == event_name for item in self.timeline_data):
            return
        elapsed = int(time.time() - self.request_start_time)
        self.timeline_data.append((elapsed, event_name))

    def _update_metrics_and_timeline(self, event: Any, timestamp: float) -> None:
        from nakama_kun.utils.telemetry_events import (
            MCPReconnect,
            RAGCompleted,
            RequestCompleted,
            RequestStarted,
            TaskClassified,
            ToolCompleted,
            VerificationCompleted,
            VerificationStarted,
        )

        if isinstance(event, RequestStarted):
            self.request_start_time = timestamp
            self.timeline_data = []
            self.add_timeline_event("Classify Task")
        elif isinstance(event, TaskClassified):
            self.add_timeline_event("Retrieve Context")
        elif isinstance(event, RAGCompleted):
            self.rag_latencies.append(event.total_latency_ms)
            self.add_timeline_event("Retrieve Context")
        elif isinstance(event, ToolCompleted):
            self.tool_latencies.append(event.latency_ms)
            self.tool_runs.append(event.status == "success")
            
            # Determine read vs write for timeline
            t_name = event.tool.lower()
            is_write = (
                t_name in ("write_file", "replace_file_content", "multi_replace_file_content", "create_file", "delete_file", "mkdir")
                or t_name.startswith("write_")
                or t_name.startswith("create_")
                or t_name.startswith("delete_")
                or t_name.startswith("modify_")
            )
            is_read = t_name in ("read_file", "view_file", "view_file_content", "grep_search", "search_file", "list_files", "list_directory") or t_name.startswith("read_") or t_name.startswith("view_") or t_name.startswith("list_")
            
            if is_write:
                self.add_timeline_event("Modify Files")
            elif is_read:
                self.add_timeline_event("Read Files")
        elif isinstance(event, VerificationStarted):
            self.add_timeline_event("Verify Changes")
        elif isinstance(event, VerificationCompleted):
            passed = event.passed
            failed = event.failed
            success = failed == 0 and passed > 0
            self.verification_runs.append(success)
        elif isinstance(event, RequestCompleted):
            self.request_latencies.append(event.total_latency_s * 1000.0)
            self.request_timestamps.append(timestamp)
            self.request_success = event.success
            self.goal_satisfaction_runs.append(event.success)
            self.add_timeline_event("Complete")
        elif isinstance(event, MCPReconnect):
            self.mcp_reconnect_count += 1

    def _log_human_readable(self, event: Any) -> None:
        import dataclasses

        from nakama_kun.telemetry.event_bus import telemetry_bus
        from nakama_kun.telemetry.events import TelemetryEvent
        from nakama_kun.utils.telemetry_events import (
            LLMCompleted,
            MCPReconnect,
            MCPRegistrySummary,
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

        if isinstance(event, RequestStarted):
            logger.info(
                "\n" +
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "REQUEST START\n"
                f"Request ID: {event.request_id}\n"
                f"Session ID: {event.session_id or 'N/A'}\n"
                f"Timestamp: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(event.timestamp))}\n"
                "User Query:\n"
                f'"{event.query}"\n'
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="lifecycle",
                    title="Request Start",
                    content=f"Request ID: {event.request_id}\nQuery: {event.query}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, RequestCompleted):
            metrics = self.get_aggregated_metrics()
            logger.info(
                "\n" +
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "REQUEST COMPLETE\n"
                f"Request ID: {event.request_id}\n"
                f"Total Latency: {event.total_latency_s:.1f}s\n"
                f"Workflow: {event.workflow}\n"
                f"Success: {str(event.success).lower()}\n\n"
                "Dashboard Metrics:\n"
                f"  Requests Per Minute: {metrics['requests_per_minute']}\n"
                f"  Average Latency: {metrics['average_latency_ms']/1000.0:.1f}s\n"
                f"  Average RAG Latency: {metrics['average_rag_latency_ms']/1000.0:.1f}s\n"
                f"  Average Tool Latency: {metrics['average_tool_latency_ms']/1000.0:.1f}s\n"
                f"  Average Planning Latency: {metrics['average_planning_latency_ms']/1000.0:.1f}s\n"
                f"  Verification Success Rate: {metrics['verification_success_rate_pct']:.1f}%\n"
                f"  Goal Satisfaction Rate: {metrics['goal_satisfaction_rate_pct']:.1f}%\n"
                f"  Tool Failure Rate: {metrics['tool_failure_rate_pct']:.1f}%\n"
                f"  MCP Reconnect Count: {metrics['mcp_reconnect_count']}\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="lifecycle",
                    title="Request Complete",
                    content=f"Request ID: {event.request_id}\nLatency: {event.total_latency_s:.1f}s\nSuccess: {event.success}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, TaskClassified):
            alt_lines = []
            for name, score in event.alternatives.items():
                if name != event.predicted_type:
                    alt_lines.append(f"{name} {score:.2f}")
            alternatives_text = "\n".join(alt_lines) if alt_lines else "(none)"
            
            logger.info(
                "\n" +
                "Task Classification\n\n"
                "Query:\n"
                f'"{event.query}"\n\n'
                "Predicted Type:\n"
                f"{event.predicted_type}\n\n"
                "Confidence:\n"
                f"{event.confidence:.2f}\n\n"
                "Alternative Candidates:\n"
                f"{alternatives_text}"
            )
            if event.fallback_occurred:
                logger.info(
                    "\nClassifier confidence below threshold\nUsing default workflow"
                )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="workflow",
                    title="Task Classification",
                    content=f"Predicted Type: {event.predicted_type}\nConfidence: {event.confidence:.2f}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, WorkflowSelected):
            skipped_text = "\n".join(event.skipped) if event.skipped else "(none)"
            logger.info(
                "\n" +
                "Workflow Router\n\n"
                "Selected:\n"
                f"{event.selected}\n\n"
                "Reason:\n"
                f"{event.reason}\n\n"
                "Skipped:\n"
                f"{skipped_text}"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="workflow",
                    title="Workflow Router",
                    content=f"Selected: {event.selected}\nReason: {event.reason}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, RAGCompleted):
            files_text = "\n".join(f"- {f}" for f in event.retrieved_files) if event.retrieved_files else "  (none)"
            logger.info(
                "\n" +
                "RAG Retrieval\n\n"
                "Embedding:\n"
                f"  latency={event.embedding_latency_ms:.0f}ms\n\n"
                "Vector Search:\n"
                f"  latency={event.vector_search_latency_ms:.0f}ms\n\n"
                "Retrieved:\n"
                f"  chunks={event.retrieved_chunks}\n\n"
                "Reranker:\n"
                f"  latency={event.reranker_latency_ms:.0f}ms\n\n"
                "After Rerank:\n"
                f"  chunks={event.after_rerank_chunks}\n\n"
                "Context Assembly:\n"
                f"  latency={event.context_assembly_latency_ms:.0f}ms\n\n"
                "Total:\n"
                f"  latency={event.total_latency_ms:.0f}ms\n\n"
                "Retrieved Files:\n"
                f"{files_text}\n\n"
                "Retrieved Tokens:\n"
                f"{event.retrieved_tokens}"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="rag",
                    title="RAG Retrieval",
                    content=f"Query: {event.query}\nTotal Latency: {event.total_latency_ms:.0f}ms\nRetrieved Chunks: {event.retrieved_chunks}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, LLMCompleted):
            first_token_text = f"{event.first_token_latency_s:.1f}s" if event.first_token_latency_s is not None else "N/A"
            generation_text = f"{event.generation_latency_s:.1f}s" if event.generation_latency_s is not None else "N/A"
            logger.info(
                "\n" +
                "LLM Completion\n\n"
                "Provider:\n"
                f"{event.provider}\n\n"
                "Model:\n"
                f"{event.model}\n\n"
                "Input Tokens:\n"
                f"{event.input_tokens}\n\n"
                "Output Tokens:\n"
                f"{event.output_tokens}\n\n"
                "First Token:\n"
                f"{first_token_text}\n\n"
                "Generation:\n"
                f"{generation_text}\n\n"
                "Total:\n"
                f"{event.total_latency_s:.1f}s"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="llm",
                    title="LLM Completion",
                    content=f"Provider: {event.provider}\nModel: {event.model}\nTokens: input={event.input_tokens}, output={event.output_tokens}\nTotal Latency: {event.total_latency_s:.1f}s",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, ToolCompleted):
            if event.status == "success":
                args_text = "\n".join(f"{k}={v}" for k, v in event.arguments.items()) if event.arguments else "(none)"
                logger.info(
                    "\n" +
                    "Tool Execution\n\n"
                    "Tool:\n"
                    f"{event.tool}\n\n"
                    "Arguments:\n"
                    f"{args_text}\n\n"
                    "Status:\n"
                    f"{event.status}\n\n"
                    "Latency:\n"
                    f"{event.latency_ms:.0f}ms"
                )
            else:
                logger.info(
                    "\n" +
                    "Tool Execution\n\n"
                    "Tool:\n"
                    f"{event.tool}\n\n"
                    "Status:\n"
                    f"{event.status}\n\n"
                    "Error:\n"
                    f"{event.error or 'Permission denied'}"
                )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="tool",
                    title="Tool Execution",
                    content=f"Tool: {event.tool}\nStatus: {event.status}\nLatency: {event.latency_ms:.0f}ms",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, MCPRegistrySummary):
            logger.info(
                "\n" +
                "MCP Registry Summary\n\n"
                f"Servers Connected: {event.servers_connected}\n"
                f"Tools Registered: {event.tools_registered}\n"
                f"Conflicts Renamed: {event.conflicts_renamed}\n"
                f"Duplicate Registrations Prevented: {event.duplicate_registrations_prevented}\n"
                f"Reconnects: {event.reconnects}"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="mcp",
                    title="MCP Registry",
                    content=f"Servers Connected: {event.servers_connected}\nTools Registered: {event.tools_registered}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, MCPReconnect):
            logger.info(
                "\n" +
                "MCP Reconnect\n\n"
                "Server:\n"
                f"{event.server}\n\n"
                "Attempt:\n"
                f"{event.attempt}\n\n"
                "Result:\n"
                f"{event.result}"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="mcp",
                    title="MCP Reconnect",
                    content=f"Server: {event.server}\nResult: {event.result}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, PlannerStarted):
            steps_text = "\n".join(f"{i}. {step}" for i, step in enumerate(event.generated_steps, 1)) if event.generated_steps else "  (none)"
            logger.info(
                "\n" +
                "Planning Started\n\n"
                "Goal:\n"
                f"{event.goal}\n\n"
                "Generated Steps:\n"
                f"{steps_text}\n\n"
                f"Plan Complexity Score: {event.complexity_score}\n"
                f"Estimated Files Affected: {event.estimated_files_affected}\n"
                f"Estimated Tool Calls: {event.estimated_tool_calls}"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="planner",
                    title="Planning Started",
                    content=f"Goal: {event.goal}\nComplexity Score: {event.complexity_score}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, VerificationStarted):
            checks_text = "\n".join(f"✓ {c}" for c in event.checks) if event.checks else "  (none)"
            logger.info(
                "\n" +
                "Verification Started\n\n"
                "Checks:\n"
                f"{checks_text}"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="verifier",
                    title="Verification Started",
                    content=f"Checks: {', '.join(event.checks)}",
                    metadata=dataclasses.asdict(event),
                )
            )
        elif isinstance(event, VerificationCompleted):
            logger.info(
                "\n" +
                "Verification Complete\n\n"
                "Passed:\n"
                f"{event.passed}\n\n"
                "Failed:\n"
                f"{event.failed}"
            )
            telemetry_bus.publish(
                TelemetryEvent(
                    category="verifier",
                    title="Verification Complete",
                    content=f"Passed: {event.passed}\nFailed: {event.failed}",
                    metadata=dataclasses.asdict(event),
                )
            )

    def _log_structured_json(self, event: Any, event_name: str, req_id: str, timestamp: float) -> None:
        event_mapping = {
            "RequestStarted": "request_start",
            "TaskClassified": "task_classification",
            "WorkflowSelected": "workflow_routing",
            "RAGCompleted": "retrieval_complete",
            "LLMCompleted": "llm_completion",
            "ToolCompleted": "tool_execution",
            "PlannerStarted": "planning_started",
            "PlannerCompleted": "planning_completed",
            "VerificationStarted": "verification_started",
            "VerificationCompleted": "verification_complete",
            "MCPRegistrySummary": "mcp_registry_summary",
            "MCPReconnect": "mcp_reconnect",
            "RequestCompleted": "request_complete",
        }
        
        event_type = event_mapping.get(event_name, event_name.lower())
        
        component_mapping = {
            "RequestStarted": "lifecycle",
            "RequestCompleted": "lifecycle",
            "TaskClassified": "orchestration",
            "WorkflowSelected": "orchestration",
            "RAGCompleted": "rag",
            "LLMCompleted": "llm",
            "ToolCompleted": "tool",
            "PlannerStarted": "planner",
            "PlannerCompleted": "planner",
            "VerificationStarted": "verifier",
            "VerificationCompleted": "verifier",
            "MCPRegistrySummary": "mcp",
            "MCPReconnect": "mcp",
        }
        component = component_mapping.get(event_name, "general")
        
        event_dict = {}
        for k, v in event.__dict__.items():
            if k == "total_latency_ms":
                event_dict["latency_ms"] = v
            elif k in ("retrieved_chunks", "after_rerank_chunks"):
                event_dict["chunks"] = v
            elif k == "total_latency_s":
                event_dict["latency_s"] = v
            else:
                event_dict[k] = v
                
        event_dict.pop("request_id", None)
        
        log_data = {
            "request_id": req_id,
            "component": component,
            "event": event_type,
            "timestamp": timestamp,
            **event_dict
        }
        
        log_file_path = os.path.join(self.workspace_root, "nakama_telemetry.jsonl")
        with self._json_log_lock:
            try:
                with open(log_file_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(log_data) + "\n")
            except Exception:
                pass
                
        logger.bind(
            structured=True,
            request_id=req_id,
            component=component,
            event=event_type,
            **event_dict
        ).debug(f"Structured Telemetry: {event_name}")

    def get_aggregated_metrics(self) -> dict[str, Any]:
        """Expose aggregated metrics for Fast-API REST endpoint and logs."""
        now = time.time()
        
        recent_requests = [t for t in self.request_timestamps if now - t <= 60.0]
        rpm = len(recent_requests)
        
        avg_latency = sum(self.request_latencies) / len(self.request_latencies) if self.request_latencies else 0.0
        avg_rag_latency = sum(self.rag_latencies) / len(self.rag_latencies) if self.rag_latencies else 0.0
        avg_tool_latency = sum(self.tool_latencies) / len(self.tool_latencies) if self.tool_latencies else 0.0
        
        # Calculate planning average latency if planner events exist
        avg_planning_latency = 0.0
        
        passed_verifications = sum(1 for v in self.verification_runs if v)
        verification_success_rate = (passed_verifications / len(self.verification_runs)) * 100.0 if self.verification_runs else 0.0
        
        satisfied_goals = sum(1 for g in self.goal_satisfaction_runs if g)
        goal_satisfaction_rate = (satisfied_goals / len(self.goal_satisfaction_runs)) * 100.0 if self.goal_satisfaction_runs else 0.0
        
        failed_tools = sum(1 for t in self.tool_runs if not t)
        tool_failure_rate = (failed_tools / len(self.tool_runs)) * 100.0 if self.tool_runs else 0.0
        
        timeline_list = []
        for elapsed, event_name in self.timeline_data:
            timeline_list.append({
                "time": f"{elapsed // 60:02d}:{elapsed % 60:02d}",
                "event": event_name
            })
            
        return {
            "requests_per_minute": rpm,
            "average_latency_ms": avg_latency,
            "average_rag_latency_ms": avg_rag_latency,
            "average_tool_latency_ms": avg_tool_latency,
            "average_planning_latency_ms": avg_planning_latency,
            "verification_success_rate_pct": verification_success_rate,
            "goal_satisfaction_rate_pct": goal_satisfaction_rate,
            "tool_failure_rate_pct": tool_failure_rate,
            "mcp_reconnect_count": self.mcp_reconnect_count,
            "timeline": timeline_list
        }

    def mark_node_running(self, node: str) -> None:
        """Mark a node as currently running and set it as active."""
        with self._lock:
            self.active_node = node
            self.dag_states[node] = "RUNNING"
            self.local_process = "Thinking..."

            if node in self.pending_nodes:
                self.pending_nodes.remove(node)

        # Flush file system proxy aggregation buffer when active node changes
        self._flush_fs_buffer()
        self._trigger_broadcast()

    def mark_node_completed(self, node: str) -> None:
        """Mark a node as completed and add it to the chronological execution path."""
        with self._lock:
            self.dag_states[node] = "COMPLETED"
            if not self.completed_nodes or self.completed_nodes[-1] != node:
                self.completed_nodes.append(node)
            if self.active_node == node:
                self.active_node = "N/A"
        self._trigger_broadcast()

    def mark_node_failed(self, node: str) -> None:
        """Mark a node as failed."""
        with self._lock:
            self.dag_states[node] = "FAILED"
            if self.active_node == node:
                self.active_node = "N/A"
        self._trigger_broadcast()

    def set_pending_nodes(self, nodes: list[str]) -> None:
        """Set the list of next-scheduled pending nodes."""
        with self._lock:
            self.pending_nodes = [
                n for n in nodes
                if self.dag_states.get(n) != "COMPLETED" and n != self.active_node
            ]
        self._trigger_broadcast()

    def set_active_process(self, process: str) -> None:
        """Set the active process or file IO target details."""
        with self._lock:
            self.local_process = process
        self._trigger_broadcast()

    def update_rag_metrics(self, raw_matches: int, final_matches: int, latency_ms: float) -> None:
        """Update RAG retrieval telemetry metrics."""
        with self._lock:
            self.vector_queries += 1
            self.rag_raw_matches = raw_matches
            self.rag_final_matches = final_matches
            self.delta_latency = latency_ms

            if raw_matches > 0:
                self.rag_compression_ratio = (final_matches / raw_matches) * 100.0
            else:
                self.rag_compression_ratio = 0.0

            # Log formatted ingestion ratio
            logger.info(
                f"[RAG Vector Ingestion] Metrics: {raw_matches} Candidates Isolated ──► "
                f"Filtered down to {final_matches} Contextual Vectors (Compression: {self.rag_compression_ratio:.1f}%)"
            )
        self._trigger_broadcast()

    def update_llm_metrics(self, prompt: int, completion: int, total: int, latency_s: float) -> None:
        """Update LLM performance metrics."""
        with self._lock:
            self.delta_latency = latency_s * 1000.0  # store delta in ms
            self.prompt_tokens += prompt
            self.completion_tokens += completion
            self.total_tokens += total
        self._trigger_broadcast()

    def record_tool_call(
        self,
        name: str,
        args: dict[str, Any],
        path: str,
        success: bool,
        latency_ms: float = 0.0,
        error: str | None = None
    ) -> None:
        """Record details of a tool execution for aggregation and filesystem context monitoring."""
        is_fs = self._is_fs_tool(name)
        event = {
            "timestamp": time.time(),
            "tool": name,
            "path": path,
            "success": success,
            "error": error,
            "args": args,
        }

        # Track workspace files accessed or modified
        if path and path != "N/A":
            with self._lock:
                if path not in self.files_touched:
                    self.files_touched.append(path)

                write_tools = {
                    "write_file",
                    "replace_file_content",
                    "multi_replace_file_content",
                    "create_file",
                    "delete_file",
                }
                if name in write_tools:
                    if path not in self.files_modified:
                        self.files_modified.append(path)
                else:
                    if path not in self.files_targeted:
                        self.files_targeted.append(path)

        if is_fs:
            with self._fs_op_lock:
                self._fs_op_buffer.append(event)
                self.fs_raw_events.append(event)

            # Update active I/O process info
            action = "Accessing"
            if name in ("read_file", "view_file", "view_file_content", "grep_search", "search_file"):
                action = "Parsing"
            elif name in ("write_file", "replace_file_content", "multi_replace_file_content", "create_file"):
                action = "Modifying"
            elif name in ("delete_file", "mkdir"):
                action = "Updating filesystem"

            self.set_active_process(f"{action} {path}")
        else:
            self._flush_fs_buffer()
            self.fs_raw_events.append(event)

            if name == "run_command":
                cmd = args.get("cmd") or args.get("command") or ""
                self.set_active_process(f"Running: {cmd}")
            else:
                self.set_active_process(f"Executing tool: {name}")

    def _is_fs_tool(self, name: str) -> bool:
        """Check if a tool is a filesystem/IO operation."""
        fs_prefixes = ("read_", "write_", "create_", "delete_", "list_", "replace_", "grep_", "search_", "view_")
        return name.startswith(fs_prefixes) or "dir" in name or "file" in name or name == "mkdir"

    def _flush_fs_buffer(self) -> None:
        """Compile buffered filesystem calls into a single transaction event."""
        with self._fs_op_lock:
            if not self._fs_op_buffer:
                return

            count = len(self._fs_op_buffer)
            description = f"Aggregated Local Context Ingestion ({count} IO operations compiled)"
            agg_event = {
                "timestamp": time.time(),
                "description": description,
                "count": count,
            }
            self.fs_aggregated_events.append(agg_event)
            self._fs_op_buffer.clear()

            # Emit a high-level proxy log
            logger.info(f"[FS_TOOL_PROXY] {description}")

    def build_execution_track(self) -> str:
        """Generate a Unicode topological state DAG execution path track."""
        with self._lock:
            parts = []
            for n in self.completed_nodes:
                parts.append(f"[✓] {n}")
            if self.active_node and self.active_node != "N/A":
                parts.append(f"[⟳] {self.active_node}")
            for n in self.pending_nodes:
                parts.append(f"[○] {n}")
            if not parts:
                return "[○] supervisor_agent_node"
            return " ──► ".join(parts)

    def get_snapshot(self) -> dict[str, Any]:
        """Get a copy of the current state snapshot for websocket streaming."""
        with self._lock:
            return {
                "thread_id": self.thread_id,
                "active_node": self.active_node,
                "local_process": self.local_process,
                "dag_states": dict(self.dag_states),
                "unicode_track": self.build_execution_track(),
                "total_files": self.total_files,
                "files_touched": list(self.files_touched),
                "files_targeted": list(self.files_targeted),
                "files_modified": list(self.files_modified),
                "delta_latency": self.delta_latency,
                "total_tokens": self.total_tokens,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "api_retries": self.api_retries,
                "vector_queries": self.vector_queries,
                "rag_raw_matches": self.rag_raw_matches,
                "rag_final_matches": self.rag_final_matches,
                "rag_compression_ratio": self.rag_compression_ratio,
            }

    def parse_log(self, text: str) -> None:
        """Parse incoming loguru logs passively to extract metrics."""
        # Prevent log loop recursion on collector's own logger outputs
        if "[RAG Vector Ingestion]" in text or "[FS_TOOL_PROXY]" in text:
            return

        # 1. RAG Turn Stats
        # RAG Retrieval Turn Stats: query='...', latency=123.45ms, raw_matches=30, final_matches=8
        rag_match = re.search(
            r"RAG Retrieval Turn Stats:.*query='.*?',\s*latency=(?P<latency>[0-9.]+)ms,\s*raw_matches=(?P<raw>\d+),\s*final_matches=(?P<final>\d+)",
            text,
        )
        if rag_match:
            latency = float(rag_match.group("latency"))
            raw = int(rag_match.group("raw"))
            final = int(rag_match.group("final"))
            self.update_rag_metrics(raw, final, latency)
            return

        # 2. LLM Turn Stats
        # Latency: 1.23s | Tokens: 120 (Prompt: 100, Completion: 20)
        llm_match = re.search(
            r"Latency:\s*(?P<latency>[0-9.]+)s\s*\|\s*Tokens:\s*(?P<total>\d+)\s*\(Prompt:\s*(?P<prompt>\d+),\s*Completion:\s*(?P<completion>\d+)\)",
            text,
        )
        if llm_match:
            latency_s = float(llm_match.group("latency"))
            total = int(llm_match.group("total"))
            prompt = int(llm_match.group("prompt"))
            completion = int(llm_match.group("completion"))
            self.update_llm_metrics(prompt, completion, total, latency_s)
            return

        # 3. Retries check
        if any(term in text.lower() for term in ("rate limit", "api connection error", "network error", "retrying openrouter")):
            with self._lock:
                self.api_retries += 1
            self._trigger_broadcast()

    def _trigger_broadcast(self) -> None:
        """Trigger the websocket broadcast callback if registered."""
        if self.broadcast_callback:
            try:
                # If running inside a running event loop, schedule it
                loop = asyncio.get_running_loop()
                snapshot = self.get_snapshot()
                if asyncio.iscoroutinefunction(self.broadcast_callback):
                    loop.create_task(self.broadcast_callback(snapshot))
                else:
                    self.broadcast_callback(snapshot)
            except RuntimeError:
                # No event loop running in this thread (e.g. from background logger)
                pass

    @classmethod
    def handle_log_record(cls, message: Any) -> None:
        """Loguru passive sink handler."""
        record = getattr(message, "record", None)
        text = record["message"] if record else str(message)
        cls.get_instance().parse_log(text)
