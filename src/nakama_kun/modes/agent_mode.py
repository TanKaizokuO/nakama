"""
modes/agent_mode.py — Agent Mode: LangGraph streaming execution with Rich Live TUI.

The agent receives a user task, streams LangGraph node updates, and renders a
developer-focused real-time execution monitor:

  ┌──────────────────────────────────────────────────────┐  Header
  ├─────────────────────┬────────────────────────────────┤
  │ Workflow Exec Graph │ Evidence Summary                │  Body
  ├─────────────────────┼────────────────────────────────┤
  │ Active Agent Panel  │ Execution Timeline             │
  ├─────────────────────┤                                │
  │ Telemetry Panel     │                                │
  └─────────────────────┴────────────────────────────────┘
  ┌──────────────────────────────────────────────────────┐  Debug Drawer
  │ Debug Trace (collapsed by default)                   │
  └──────────────────────────────────────────────────────┘
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import time
from typing import Any

import questionary
from rich.layout import Layout
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from nakama_kun.ai.exceptions import (
    AIError,
    APIKeyNotFoundError,
    InvalidModelError,
    NetworkError,
    RateLimitError,
)
from nakama_kun.ai.models.message import Message, ToolCall
from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.core.constants import APP_VERSION, Colours, NavSignal
from nakama_kun.modes.base import BaseMode
from nakama_kun.tools import ToolRegistry, ToolRouter, build_default_registry
from nakama_kun.ui.console import console
from nakama_kun.ui.menus import _MENU_STYLE

# ---------------------------------------------------------------------------
# Node label mapping: internal graph name → human-readable short label
# ---------------------------------------------------------------------------

NODE_LABELS: dict[str, str] = {
    "supervisor_agent_node": "Supervisor",
    "planner_agent_node":    "Planner",
    "retriever_agent_node":  "Retriever",
    "coder_agent_node":      "Coder",
    "test_agent_node":       "Tester",
    "security_agent_node":   "Security",
    "verifier_agent_node":   "Verifier",
    "reviewer_agent_node":   "Reviewer",
    "final_response":        "Final Response",
}

# Ordered display sequence for the workflow graph panel
NODE_ORDER: list[str] = [
    "supervisor_agent_node",
    "planner_agent_node",
    "retriever_agent_node",
    "coder_agent_node",
    "test_agent_node",
    "security_agent_node",
    "verifier_agent_node",
    "reviewer_agent_node",
    "final_response",
]

# Verbose mode driven by environment variable
_VERBOSE_MODE: bool = os.environ.get("NAKAMA_VERBOSE", "0").strip() == "1"
_LOG_DRAWER_LINES: int = 12 if _VERBOSE_MODE else 3
_LOG_DRAWER_SIZE: int = 14 if _VERBOSE_MODE else 5

# Maximum tool-call rounds per single user request before forcing a stop.
_MAX_ITERATIONS: int = 10


class AgentMode(BaseMode):
    """Agent Mode — streaming LangGraph execution with a Rich Live TUI dashboard."""

    name: str = "Agent Mode"

    def __init__(
        self,
        chat_service: ChatService,
        tool_registry: ToolRegistry | None = None,
        workspace_root: str | None = None,
        safety_manager: Any = None,
        approval_provider: Any = None,
    ) -> None:
        self._chat_service = chat_service
        self._workspace_root = workspace_root or os.getcwd()

        from nakama_kun.safety.manager import SafetyManager
        from nakama_kun.safety.terminal import TerminalApprovalProvider

        self.safety_manager = safety_manager or SafetyManager(self._workspace_root)
        self.approval_provider = approval_provider or TerminalApprovalProvider()

        if tool_registry is not None:
            self._registry = tool_registry
        else:
            self._registry = build_default_registry(
                self._workspace_root,
                safety_manager=self.safety_manager,
                approval_provider=self.approval_provider,
            )

        self._router = ToolRouter(self._registry)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def run(self) -> NavSignal:
        try:
            return asyncio.run(self._run_async())
        except KeyboardInterrupt:
            console.print("\n[yellow]Returning to menu...[/yellow]")
            return NavSignal.BACK

    # ------------------------------------------------------------------
    # Async implementation
    # ------------------------------------------------------------------

    async def _run_async(self) -> NavSignal:
        console.print()
        console.print(
            Panel(
                Text(
                    "nakama_kun Agent Mode\n"
                    "Describe your task, or type 'exit' to return.",
                    style=f"bold {Colours.AGENT}",
                    justify="center",
                ),
                border_style=Colours.AGENT,
                title="Agent Mode",
                subtitle=f"v{APP_VERSION}",
            )
        )

        from nakama_kun.mcp.manager import MCPManager

        mcp_manager = MCPManager(
            workspace_root=self._workspace_root,
            approval_provider=self.approval_provider,
        )

        try:
            await mcp_manager.connect_all()
            mcp_tools = await mcp_manager.get_tools()
            new_mcp_tools = [t for t in mcp_tools if not self._registry.has(t.name)]
            for tool in new_mcp_tools:
                self._registry.register(tool)

            console.print(
                f"[dim]Tools available: {', '.join(self._registry.names())}[/dim]\n"
            )

            # Persistent conversation history across tasks within this session
            history: list[Message] = []

            while True:
                try:
                    user_input = await questionary.text(
                        "Task:", style=_MENU_STYLE
                    ).ask_async()

                    if user_input is None:
                        console.print()
                        break

                    user_input = user_input.strip()
                    if not user_input:
                        continue
                    if user_input.lower() == "exit":
                        break

                    # Run the streaming LangGraph agent loop
                    final_answer = await self._agent_loop(user_input, history)

                    if final_answer:
                        console.print("\n[bold cyan]nakama_kun:[/bold cyan]")
                        console.print(
                            f"[bold dim]Model: "
                            f"{self._chat_service.provider.settings.openrouter_model}"
                            f"[/bold dim]\n"
                        )
                        with Live(Markdown(""), auto_refresh=False) as live:
                            live.update(Markdown(final_answer))
                            live.refresh()
                        console.print()

                        # Persist assistant reply in shared history
                        history.append(Message(role="assistant", content=final_answer))

                except APIKeyNotFoundError:
                    console.print("\n[bold red]API key not found.[/bold red]\n")
                except RateLimitError:
                    console.print(
                        "\n[bold red]Rate limit exceeded. Try again later.[/bold red]\n"
                    )
                except NetworkError:
                    console.print("\n[bold red]Unable to reach provider.[/bold red]\n")
                except InvalidModelError:
                    console.print(
                        "\n[bold red]Configured model unavailable.[/bold red]\n"
                    )
                except AIError as e:
                    console.print(f"\n[bold red]AI Error: {e}[/bold red]\n")
                except Exception as e:
                    console.print(f"\n[bold red]Unexpected error: {e}[/bold red]\n")

        finally:
            await mcp_manager.disconnect_all()

        return NavSignal.BACK

    # ------------------------------------------------------------------
    # Core agent loop — streaming LangGraph + Rich Live dashboard
    # ------------------------------------------------------------------

    async def _agent_loop(
        self,
        user_task: str,
        history: list[Message],
        tool_schemas: list[dict[str, Any]] | None = None,
    ) -> str:
        """Execute the task via LangGraph astream and render a live TUI dashboard."""
        import uuid

        from loguru import logger

        from nakama_kun.ai.services.planner_service import PlannerService
        from nakama_kun.memory import get_memory_repository
        from nakama_kun.orchestration.nodes import RESEARCH_THRESHOLD
        from nakama_kun.orchestration.workflow import build_agent_graph
        from nakama_kun.rag import get_retriever
        from nakama_kun.utils.telemetry import (
            TelemetryCollector,
            request_id_ctx,
            request_start_time_ctx,
            session_id_ctx,
        )

        task_id = str(uuid.uuid4())
        repo = get_memory_repository()

        req_id = task_id[:6]
        token_req = request_id_ctx.set(req_id)
        token_sess = session_id_ctx.set(task_id)
        start_time_val = time.time()
        token_start = request_start_time_ctx.set(start_time_val)

        from nakama_kun.orchestration.task_classifier import TaskClassifier
        from nakama_kun.utils.telemetry_events import (
            RequestStarted,
            TaskClassified,
            WorkflowSelected,
        )
        
        telemetry = TelemetryCollector.get_instance()
        telemetry.reset_for_request(req_id, start_time_val)
        telemetry.emit(RequestStarted(request_id=req_id, session_id=task_id, timestamp=start_time_val, query=user_task))
        
        classifier = TaskClassifier()
        task_type, confidence, reason = classifier.classify(user_task)
        telemetry.emit(TaskClassified(query=user_task, predicted_type=task_type.value, confidence=confidence, alternatives=getattr(classifier, "_last_scores", {})))
        telemetry.emit(WorkflowSelected(selected="agent_execution", reason=reason, skipped=["rag_chat", "planner_workflow"]))

        try:
            repo.save_task_metadata(task_id, user_task, "running")
        except Exception as e:
            logger.warning(f"Failed to log task execution start: {e}")

        # ── Telemetry setup ────────────────────────────────────────────
        telemetry = TelemetryCollector.get_instance()
        telemetry.reset(thread_id=task_id, workspace_root=self._workspace_root)

        # ── Timeline & debug log buffers ───────────────────────────────
        timeline_events: collections.deque[str] = collections.deque(maxlen=200)
        verbose_logs: collections.deque[str] = collections.deque(maxlen=500)

        def _ts() -> str:
            return time.strftime("%H:%M:%S")

        timeline_events.append(f"[{_ts()}] Telemetry initialized — task starting")

        # ── Telemetry subscription ─────────────────────────────────────
        from queue import Queue

        from nakama_kun.telemetry.events import TelemetryEvent
        telemetry_queue: Queue[TelemetryEvent] = Queue()
        telemetry_events: collections.deque[TelemetryEvent] = collections.deque(maxlen=200)
        last_rag_event: list[TelemetryEvent | None] = [None]
        last_mcp_event: list[TelemetryEvent | None] = [None]

        def _handle_telemetry(event: TelemetryEvent) -> None:
            telemetry_queue.put(event)

        from nakama_kun.telemetry.event_bus import telemetry_bus
        telemetry_bus.subscribe(_handle_telemetry)

        def drain_telemetry_queue() -> None:
            while not telemetry_queue.empty():
                try:
                    ev = telemetry_queue.get_nowait()
                except Exception:
                    break
                telemetry_events.append(ev)
                if ev.category == "rag":
                    last_rag_event[0] = ev
                    timeline_events.append(f"[{_ts()}] 🔍 RAG: Retrieved {ev.metadata.get('retrieved_chunks', 0)} chunks")
                elif ev.category == "mcp":
                    last_mcp_event[0] = ev
                elif ev.category == "tool":
                    status_icon = "✓" if ev.metadata.get("status") == "success" else "✗"
                    tool_name = ev.metadata.get("tool", "unknown")
                    timeline_events.append(f"[{_ts()}] {status_icon} Tool: {tool_name}")
                elif ev.category == "workflow":
                    # Extract title and first line of content
                    first_line = ev.content.splitlines()[0] if ev.content else ""
                    timeline_events.append(f"[{_ts()}] ◆ {ev.title}: {first_line}")

        # ── Local loguru sink ──────────────────────────────────────────
        def local_log_handler(message: Any) -> None:
            record = getattr(message, "record", None)
            text = record["message"] if record else str(message)
            verbose_logs.append(f"[{_ts()}] {text[:160]}")

        sink_id = logger.add(local_log_handler, level="INFO")

        # ── LangGraph setup ────────────────────────────────────────────
        planner_service = PlannerService(self._chat_service)
        graph = build_agent_graph(
            chat_service=self._chat_service,
            planner_service=planner_service,
            tool_registry=self._registry,
            tool_router=self._router,
        ).compile()

        initial_messages = list(history)
        retriever = get_retriever(self._workspace_root)
        if retriever is not None:
            rag_context = retriever.retrieve_formatted_context(user_task)
            if rag_context:
                initial_messages.append(Message(role="system", content=rag_context))

        initial_state: dict[str, Any] = {
            "goal": user_task,
            "plan": None,
            "required_artifacts": [],
            "created_artifacts": [],
            "missing_artifacts": [],
            "research_budget_remaining": RESEARCH_THRESHOLD,
            "delivery_mode": False,
            "retry_memory": {
                "completed_actions": [],
                "failed_actions": [],
                "failed_validations": [],
                "reviewer_feedback": [],
                "failed_attempt_signatures": [],
            },
            "messages": initial_messages,
            "tool_results": [],
            "reviewer_feedback": None,
            "retry_count": 0,
            "final_response": None,
            "status": "planning",
            "goal_satisfied": False,
            "active_agent": "",
            "agent_outputs": {},
            "agent_metrics": {},
            "retrieval_package": None,
            "test_report": None,
            "security_report": None,
            "agent_messages": [],
            "delegations": [],
            "supervisor_telemetry": {
                "agent_utilization": {},
                "task_latency": [],
                "delegation_history": [],
                "failure_rates": {},
            },
        }

        history.append(Message(role="user", content=user_task))

        config = {"configurable": {"thread_id": task_id}}

        # ── Elapsed time counter (background async task) ───────────────
        elapsed_s: list[int] = [0]   # mutable container so nested closure can update
        stop_clock = asyncio.Event()

        async def _tick_clock() -> None:
            while not stop_clock.is_set():
                await asyncio.sleep(1)
                elapsed_s[0] += 1

        clock_task = asyncio.create_task(_tick_clock())

        # ── Runtime state ──────────────────────────────────────────────
        iteration_count: list[int] = [0]
        last_node: list[str | None] = [None]
        prev_node: list[str | None] = [None]
        agent_calls: list[int] = [0]
        final_answer: list[str] = ["Task completed."]

        # ── Layout builder ─────────────────────────────────────────────
        def _make_layout() -> Layout:
            root = Layout()
            root.split_column(
                Layout(name="header", size=3),
                Layout(name="body", ratio=1),
                Layout(name="logs", size=_LOG_DRAWER_SIZE),
            )
            root["body"].split_row(
                Layout(name="left", ratio=1),
                Layout(name="right", ratio=1),
            )
            root["left"].split_column(
                Layout(name="graph", ratio=3),
                Layout(name="active_agent", ratio=2),
                Layout(name="telemetry", ratio=2),
            )
            root["right"].split_column(
                Layout(name="evidence", ratio=2),
                Layout(name="timeline", ratio=3),
            )
            return root

        # ── Panel builders ─────────────────────────────────────────────
        def _format_elapsed(s: int) -> str:
            h, rem = divmod(s, 3600)
            m, sec = divmod(rem, 60)
            if h:
                return f"{h:02d}:{m:02d}:{sec:02d}"
            return f"{m:02d}:{sec:02d}"

        def _build_header(snap: dict[str, Any]) -> Panel:
            tid = snap["thread_id"]
            tid_short = tid[:8] if len(tid) >= 8 else tid
            model = self._chat_service.provider.settings.openrouter_model
            elapsed = _format_elapsed(elapsed_s[0])
            text = Text(
                f"nakama_kun  ◈  Thread: {tid_short}…  ◈  Model: {model}  ◈  Elapsed: {elapsed}",
                style="bold magenta",
                justify="center",
            )
            return Panel(text, border_style="magenta", padding=(0, 1))

        def _build_graph_panel(snap: dict[str, Any]) -> Panel:
            dag = snap["dag_states"]
            cur = snap["active_node"]
            table = Table.grid(expand=True, padding=(0, 1))
            table.add_column(width=3, no_wrap=True)   # icon
            table.add_column(ratio=1)                  # label
            table.add_column(width=12, no_wrap=True)  # status tag

            for node_key in NODE_ORDER:
                state = dag.get(node_key, "PENDING")
                label = NODE_LABELS.get(node_key, node_key)
                if state == "COMPLETED":
                    icon = Text("✓", style="bold bright_green")
                    tag = Text("done", style="dim green")
                    label_style = "dim"
                elif state == "RUNNING":
                    icon = Text("⟳", style="bold bright_yellow")
                    tag = Text("running", style="bold bright_yellow")
                    label_style = "bold bright_yellow"
                elif state == "FAILED":
                    icon = Text("✗", style="bold bright_red")
                    tag = Text("failed", style="dim red")
                    label_style = "dim red"
                else:
                    icon = Text("○", style="dim white")
                    tag = Text("pending", style="dim")
                    label_style = "dim"

                table.add_row(icon, Text(label, style=label_style), tag)

            prev_label = NODE_LABELS.get(prev_node[0] or "", "—") if prev_node[0] else "—"
            cur_label  = NODE_LABELS.get(cur, "—") if cur and cur != "N/A" else "Idle"

            footer = Text(
                f" ▸ Previous: {prev_label}   Current: {cur_label}   Iterations: {iteration_count[0]}",
                style="dim cyan",
            )
            inner = Table.grid(expand=True)
            inner.add_column(ratio=1)
            inner.add_row(table)
            inner.add_row(footer)

            return Panel(
                inner,
                title="[bold cyan]Workflow Execution Graph[/bold cyan]",
                border_style="cyan",
                padding=(0, 1),
            )

        def _build_active_agent_panel(snap: dict[str, Any]) -> Panel:
            active_node = snap["active_node"]
            agent_name = NODE_LABELS.get(active_node, "Supervisor") if active_node != "N/A" else "Supervisor"
            process = snap["local_process"]
            elapsed = _format_elapsed(elapsed_s[0])

            # Truncate goal to fit the panel
            goal_display = user_task[:80] + "…" if len(user_task) > 80 else user_task

            table = Table.grid(expand=True, padding=(0, 1))
            table.add_column(width=22, no_wrap=True, style="bold yellow")
            table.add_column(ratio=1)
            table.add_row("Active Subroutine:", Text(agent_name, style="bold bright_yellow"))
            table.add_row("Current Process:", Text(process, style="white", overflow="fold"))
            table.add_row("Objective:", Text(goal_display, style="dim white", overflow="fold"))
            table.add_row("Elapsed:", Text(elapsed, style="cyan"))
            table.add_row("Agent Calls:", Text(str(agent_calls[0]), style="cyan"))

            return Panel(
                table,
                title="[bold yellow]Active Agent Monitor[/bold yellow]",
                border_style="yellow",
                padding=(0, 1),
            )

        def _build_telemetry_cards_panel(snap: dict[str, Any]) -> Panel:
            from rich.console import Group

            # Create cards
            # RAG Card
            rag_table = Table.grid(expand=True, padding=(0, 1))
            rag_table.add_column(width=24, no_wrap=True)
            rag_table.add_column(justify="right")
            
            if last_rag_event[0]:
                meta = last_rag_event[0].metadata
                rag_table.add_row("Query Latency:", f"{meta.get('total_latency_ms', 0.0):.0f}ms")
                rag_table.add_row("Chunks Retrieved:", str(meta.get('retrieved_chunks', 0)))
                rag_table.add_row("Chunks Reranked:", str(meta.get('after_rerank_chunks', 0)))
                rag_table.add_row("Tokens:", f"{meta.get('retrieved_tokens', 0):,}")
            else:
                rag_table.add_row("Query Latency:", "-")
                rag_table.add_row("Chunks Retrieved:", "-")
                rag_table.add_row("Chunks Reranked:", "-")
                rag_table.add_row("Tokens:", "-")
                
            rag_panel = Panel(
                rag_table,
                title="[bold green]Retrieval[/bold green]",
                border_style="green",
                padding=(0, 1)
            )

            # MCP Card
            mcp_table = Table.grid(expand=True, padding=(0, 1))
            mcp_table.add_column(width=24, no_wrap=True)
            mcp_table.add_column(justify="right")
            
            if last_mcp_event[0]:
                meta = last_mcp_event[0].metadata
                mcp_table.add_row("Connected Servers:", str(meta.get('servers_connected', 0)))
                mcp_table.add_row("Registered Tools:", str(meta.get('tools_registered', 0)))
                mcp_table.add_row("Conflicts Renamed:", str(meta.get('conflicts_renamed', 0)))
            else:
                mcp_table.add_row("Connected Servers:", "-")
                mcp_table.add_row("Registered Tools:", "-")
                mcp_table.add_row("Conflicts Renamed:", "-")
                
            mcp_panel = Panel(
                mcp_table,
                title="[bold blue]MCP[/bold blue]",
                border_style="blue",
                padding=(0, 1)
            )

            # Recent Events Card
            recent_table = Table.grid(expand=True, padding=(0, 1))
            recent_evs = list(telemetry_events)[-8:]
            if recent_evs:
                for ev in recent_evs:
                    cat_color = {
                        "rag": "green",
                        "llm": "magenta",
                        "tool": "cyan",
                        "workflow": "yellow",
                        "mcp": "blue",
                        "lifecycle": "white",
                        "planner": "orange3",
                        "verifier": "red",
                    }.get(ev.category, "white")
                    recent_table.add_row(
                        Text.assemble(
                            (f"[{ev.category}] ", f"bold {cat_color}"),
                            (ev.title, "white")
                        )
                    )
            else:
                recent_table.add_row(Text("No telemetry events yet.", style="dim"))
                
            recent_panel = Panel(
                recent_table,
                title="[bold white]Recent Telemetry Events[/bold white]",
                border_style="white",
                padding=(0, 1)
            )

            return Panel(
                Group(rag_panel, mcp_panel, recent_panel),
                title="[bold cyan]Telemetry Event Monitor[/bold cyan]",
                border_style="cyan",
                padding=(0, 1)
            )

        def _build_evidence_panel(snap: dict[str, Any]) -> Panel:
            targeted = snap["files_targeted"]
            modified = snap["files_modified"]
            touched  = snap["files_touched"]

            # Show last 5 basenames
            recent_names = [os.path.basename(f) for f in touched[-5:]]
            scope_str = "  ".join(recent_names) if recent_names else "none"

            table = Table.grid(expand=True, padding=(0, 1))
            table.add_column(width=24, no_wrap=True, style="bold green")
            table.add_column(ratio=1)
            table.add_row("Files Examined:", Text(str(len(targeted)), style="bright_green"))
            table.add_row("Files Modified:", Text(str(len(modified)), style="bright_green" if modified else "dim"))
            table.add_row("Total IO Touch:", Text(str(len(touched)), style="bright_green"))
            table.add_row("Recent Files:", Text(scope_str, style="dim", overflow="fold"))

            return Panel(
                table,
                title="[bold green]Evidence Summary[/bold green]",
                border_style="green",
                padding=(0, 1),
            )

        def _build_timeline_panel() -> Panel:
            recent = list(timeline_events)[-12:]
            lines = "\n".join(recent) if recent else "Waiting for first node to fire…"
            return Panel(
                Text(lines, style="dim white", overflow="fold"),
                title="[bold white]Execution Timeline[/bold white]",
                border_style="white",
                padding=(0, 1),
            )

        def _build_log_drawer() -> Panel:
            if _VERBOSE_MODE:
                recent = list(verbose_logs)[-_LOG_DRAWER_LINES:]
                title = "[bold red]Debug Trace (verbose)[/bold red]"
            else:
                recent = list(verbose_logs)[-_LOG_DRAWER_LINES:]
                title = "[dim red]Debug Trace (set NAKAMA_VERBOSE=1 to expand)[/dim red]"
            lines = "\n".join(recent) if recent else "[dim]No debug output captured.[/dim]"
            return Panel(
                Text(lines, style="dim italic", overflow="fold"),
                title=title,
                border_style="red",
                padding=(0, 1),
            )

        def _generate_renderable() -> Layout:
            snap = telemetry.get_snapshot()
            lay = _make_layout()
            lay["header"].update(_build_header(snap))
            lay["graph"].update(_build_graph_panel(snap))
            lay["active_agent"].update(_build_active_agent_panel(snap))
            lay["telemetry"].update(_build_telemetry_cards_panel(snap))
            lay["evidence"].update(_build_evidence_panel(snap))
            lay["timeline"].update(_build_timeline_panel())
            lay["logs"].update(_build_log_drawer())
            return lay

        # ── Streaming execution + Live TUI ─────────────────────────────
        # ── Streaming execution + Live TUI ─────────────────────────────
        is_test = "PYTEST_CURRENT_TEST" in os.environ or not console.is_terminal

        try:
            if is_test:
                try:
                    async for update in graph.astream(
                        initial_state, config=config, stream_mode="updates"
                    ):
                        drain_telemetry_queue()
                        node_name, node_data = next(iter(update.items()))
                        iteration_count[0] += 1
                        agent_calls[0] += 1

                        if last_node[0] and last_node[0] != node_name:
                            prev_node[0] = last_node[0]

                        last_node[0] = node_name

                        if node_name == "final_response" and node_data.get("final_response"):
                            final_answer[0] = node_data["final_response"]

                        if "tool_results" in node_data and node_data["tool_results"]:
                            latest_tool = node_data["tool_results"][-1]
                            t_name = latest_tool.get("tool", "unknown")
                            success = latest_tool.get("success", False)
                            status_icon = "✓" if success else "✗"
                            timeline_events.append(
                                f"[{_ts()}] {status_icon} {t_name}"
                            )

                    drain_telemetry_queue()
                    if last_node[0]:
                        timeline_events.append(f"[{_ts()}] ✓ Graph execution complete")

                    try:
                        repo.save_task_metadata(task_id, user_task, "done")
                    except Exception as e:
                        logger.warning(f"Failed to log task success: {e}")

                except Exception as exc:
                    drain_telemetry_queue()
                    timeline_events.append(f"[{_ts()}] ✗ Execution error: {exc}")
                    try:
                        repo.save_task_metadata(task_id, user_task, "failed")
                    except Exception as e:
                        logger.warning(f"Failed to log task failure: {e}")
                    raise exc
            else:
                with Live(
                    _generate_renderable(),
                    screen=True,
                    auto_refresh=True,
                    refresh_per_second=4,
                ) as live:
                    try:
                        async for update in graph.astream(
                            initial_state, config=config, stream_mode="updates"
                        ):
                            drain_telemetry_queue()
                            node_name, node_data = next(iter(update.items()))
                            iteration_count[0] += 1
                            agent_calls[0] += 1

                            # Track node transitions
                            if last_node[0] and last_node[0] != node_name:
                                prev_node[0] = last_node[0]

                            last_node[0] = node_name

                            # Extract final response if this is the final_response node
                            if node_name == "final_response" and node_data.get("final_response"):
                                final_answer[0] = node_data["final_response"]

                            # Capture tool call events for timeline
                            if "tool_results" in node_data and node_data["tool_results"]:
                                latest_tool = node_data["tool_results"][-1]
                                t_name = latest_tool.get("tool", "unknown")
                                success = latest_tool.get("success", False)
                                status_icon = "✓" if success else "✗"
                                timeline_events.append(
                                    f"[{_ts()}] {status_icon} {t_name}"
                                )

                            live.update(_generate_renderable())

                        drain_telemetry_queue()
                        # Mark final node completed
                        if last_node[0]:
                            timeline_events.append(f"[{_ts()}] ✓ Graph execution complete")

                        try:
                            repo.save_task_metadata(task_id, user_task, "done")
                        except Exception as e:
                            logger.warning(f"Failed to log task success: {e}")

                    except Exception as exc:
                        drain_telemetry_queue()
                        timeline_events.append(f"[{_ts()}] ✗ Execution error: {exc}")
                        try:
                            repo.save_task_metadata(task_id, user_task, "failed")
                        except Exception as e:
                            logger.warning(f"Failed to log task failure: {e}")
                        live.update(_generate_renderable())
                        raise exc

                # ── Exit alternate screen cleanly before questionary prompt ──
                console.clear()

        finally:
            from nakama_kun.utils.telemetry_events import RequestCompleted
            elapsed = time.time() - start_time_val
            telemetry.emit(RequestCompleted(request_id=req_id, total_latency_s=elapsed, workflow="agent_execution", success=telemetry.request_success))
            
            request_id_ctx.reset(token_req)
            session_id_ctx.reset(token_sess)
            request_start_time_ctx.reset(token_start)

            stop_clock.set()
            clock_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await clock_task
            logger.remove(sink_id)

        return final_answer[0]

    async def _execute_tool_call(self, tc: ToolCall) -> str:
        """Dispatch a single ``ToolCall`` and return the result as a string."""
        import json

        from nakama_kun.tools.exceptions import ToolError

        name: str = tc.function.get("name", "")
        arguments = tc.function.get("arguments", {})

        console.print(
            f"[dim]  → Tool call: [bold]{name}[/bold] "
            f"args={json.dumps(arguments, ensure_ascii=False)[:120]}[/dim]"
        )

        try:
            result = await self._router.dispatch(name, arguments)
        except ToolError as exc:
            console.print(f"[yellow]  ✗ Tool '{name}' error: {exc}[/yellow]")
            return f"ERROR: {exc}"
        except Exception as exc:
            console.print(f"[red]  ✗ Tool '{name}' unexpected error: {exc}[/red]")
            return f"ERROR: {exc}"

        status = "✓" if result.success else "✗"
        console.print(
            f"[dim]  {status} Tool '{name}' "
            f"({'ok' if result.success else 'failed'})[/dim]"
        )
        return result.to_content()
