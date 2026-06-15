from __future__ import annotations

import asyncio
import os
import re
import time
import threading
from pathlib import Path
from typing import Any

from loguru import logger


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
        for r, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in ignore_dirs]
            count += len(files)
    except Exception:
        pass
    return count


class TelemetryCollector:
    _lock = threading.Lock()
    _instance: TelemetryCollector | None = None

    def __new__(cls, *args, **kwargs):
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

        self.workspace_root: str = os.getcwd()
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

        self._trigger_broadcast()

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

    def record_tool_call(self, name: str, args: dict[str, Any], path: str, success: bool, error: str | None = None) -> None:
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
