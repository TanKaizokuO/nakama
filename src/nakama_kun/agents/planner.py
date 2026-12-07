from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from loguru import logger

from nakama_kun.agents.base import BaseAgent
from nakama_kun.agents.prompts import PLANNER_AGENT_PROMPT
from nakama_kun.ai.models.message import Message
from nakama_kun.ai.models.plan import parse_plan
from nakama_kun.rag import get_retriever
from nakama_kun.workspace.context import WorkspaceContextBuilder


def _bullets(items: list[str]) -> str:
    return "\n".join(items) if items else "(none)"


def render_retry_context(memory: Mapping[str, Any]) -> list[str]:
    """Render the typed ``RetryMemory`` for the planner's refinement prompt.

    Reads only the typed fields the planner node assembled (failed attempts
    with their relevant-input scope, failed validation commands and reviewer
    feedback), never the raw ``tool_results`` history.
    """
    attempts = []
    for attempt in memory.get("failed_attempts", []):
        inputs = sorted(attempt.get("relevant_inputs", {}))
        scope = ", ".join(inputs) if inputs else "unknown (any edit re-enables it)"
        error = str(attempt.get("error", ""))
        attempts.append(
            f"- Tool '{attempt.get('tool', '')}' failed with args: {attempt.get('arguments', '')}\n"
            f"  Error: {error[:200]}\n"
            f"  Relevant inputs: {scope}. An identical call stays blocked until one of them changes."
        )
    validations = []
    for check in memory.get("validation_failures", []):
        tests = ""
        if check.get("failed") is not None or check.get("errors") is not None:
            tests = (
                f"; tests passed={check.get('passed')} failed={check.get('failed')} "
                f"errors={check.get('errors')}"
            )
        validations.append(
            f"- Validation '{check.get('cmd', '')}' failed (exit {check.get('exit_code')}{tests})\n"
            f"  Output: {str(check.get('output', ''))[:200]}"
        )
    return [
        "\n### Execution History",
        "Completed Actions:",
        _bullets(list(memory.get("completed_actions", []))),
        "\nPrevious Failures:",
        _bullets(attempts or list(memory.get("failed_actions", []))),
        "\nFailed Validations:",
        _bullets(validations or list(memory.get("failed_validations", []))),
        "\nEarlier Reviewer Feedback:",
        _bullets(list(memory.get("reviewer_feedback", []))[:-1]),
    ]


class PlannerAgent(BaseAgent):
    """Planner Agent decomposes goals into discrete tasks and file targets."""

    def __init__(self, chat_service: Any, tool_registry: Any = None) -> None:
        from nakama_kun.agents.prompts import PLANNER_AGENT_PROMPT
        if tool_registry is None:
            from nakama_kun.tools import build_default_registry
            reg = build_default_registry()
        else:
            reg = tool_registry

        super().__init__(
            name="PlannerAgent",
            role="planner",
            system_prompt=PLANNER_AGENT_PROMPT,
            chat_service=chat_service,
            tools=reg.all_schemas() if reg else [],
        )
        self.tool_registry = reg
        self.memory["successful_plans"] = []

    @property
    def successful_plans(self) -> list[Any]:
        """Returns the history of plans that were successfully executed/approved."""
        plans: list[Any] = self.memory.get("successful_plans", [])
        return plans

    def _build_tool_capability_summary(self) -> str:
        summary_lines = ["### Available Tools and Capability Summary\n"]
        from nakama_kun.tools.discovery import ToolDiscoveryService
        discovery = ToolDiscoveryService(self.tool_registry)

        local_tools = []
        mcp_tools = []

        for tool in discovery.list_available_tools():
            from nakama_kun.tools.adapters import MCPToolAdapter
            if isinstance(tool, MCPToolAdapter):
                mcp_tools.append(tool)
            else:
                local_tools.append(tool)

        summary_lines.append("#### Local Tools (Workspace & System)")
        for tool in local_tools:
            summary_lines.append(f"- **{tool.name}**:")
            summary_lines.append(f"  * Purpose: {tool.description}")
            summary_lines.append(f"  * Permissions: {', '.join(tool.permissions) if tool.permissions else 'none'}")
            summary_lines.append(f"  * Typical Use Cases: {tool.usage_description}")

        summary_lines.append("\n#### External MCP Tools (External Systems)")
        for tool in mcp_tools:
            server_name = tool.mcp_tool.server_name if hasattr(tool, "mcp_tool") else "unknown"
            summary_lines.append(f"- **{tool.name}**:")
            summary_lines.append(f"  * Purpose: {tool.description}")
            summary_lines.append(f"  * Permissions: {', '.join(tool.permissions) if tool.permissions else 'none'}")
            summary_lines.append(f"  * Server: {server_name}")
            summary_lines.append(f"  * Typical Use Cases: {tool.usage_description}")

        return "\n".join(summary_lines)

    async def plan(self, state: dict[str, Any]) -> dict[str, Any]:
        logger.info("[PlannerAgent] Starting planning task...")
        goal = state.get("goal", "")
        feedback = state.get("reviewer_feedback")
        retry_count = state.get("retry_count", 0)

        # 1. Retrieve codebase context (RAG) and workspace summary
        workspace_context = ""
        try:
            workspace_context = WorkspaceContextBuilder().build_summary(goal)
        except Exception as e:
            logger.warning(f"Failed to build workspace context summary: {e}")

        rag_context = ""
        retriever = get_retriever()
        if retriever is not None:
            try:
                rag_context = retriever.retrieve_planner_context(goal)
            except Exception as e:
                logger.warning(f"Failed to retrieve RAG context: {e}")

        # Retrieve past experiences semantically
        experience_context = ""
        hints = []
        bundle = None
        try:
            from nakama_kun.config.memory import MemorySettings
            from nakama_kun.memory.experience_planner import ExperienceAwarePlanner
            from nakama_kun.memory.retriever import ExperienceRetriever
            from nakama_kun.memory.sqlite_store import SQLiteMemoryStore

            settings = MemorySettings()
            if settings.memory_enabled:
                store = SQLiteMemoryStore(settings.memory_db_path)
                experience_retriever = ExperienceRetriever(store, workspace_root=state.get("workspace_root"))
                bundle = experience_retriever.retrieve_experience(goal)
                exp_planner = ExperienceAwarePlanner()
                experience_context = exp_planner.build_prompt_section(bundle)
                hints = exp_planner.build_failure_prevention_hints(bundle)
        except Exception as e:
            logger.warning(f"Failed to retrieve experience context: {e}")

        # Build full system prompt
        system_prompt = PLANNER_AGENT_PROMPT

        # Inject Tool Capability Summary
        tool_summary = self._build_tool_capability_summary()
        if tool_summary:
            system_prompt += f"\n\n{tool_summary}"

        if workspace_context:
            system_prompt += f"\n\n### Workspace Context\n{workspace_context}"
        if rag_context:
            system_prompt += f"\n\n{rag_context}"
        if experience_context:
            system_prompt += f"\n\n### Past Experiences\n{experience_context}"
        if hints:
            hints_block = "\n".join(f"* {h}" for h in hints)
            system_prompt += f"\n\n### Failure Prevention Guidance\n{hints_block}"

        # 2. Build user prompt/refinement context
        if feedback:
            logger.info(f"[PlannerAgent] Refining plan based on reviewer feedback (retry {retry_count})...")

            refinement_prompt = [
                "Your previous plan failed to meet requirements. Please refine it.",
                f"Original Goal: {goal}",
                f"Reviewer Feedback: {feedback}",
                *render_retry_context(state.get("retry_memory") or {}),
                "\nPlease refine the plan to address the feedback and failures.",
            ]
            user_prompt = "\n".join(refinement_prompt)
        else:
            user_prompt = f"Goal: {goal}"

        # 3. Call LLM
        messages = [
            Message(role="system", content=system_prompt),
            Message(role="user", content=user_prompt)
        ]
        response = await self.chat_service.provider.generate(messages)
        raw_text = response.content or ""

        # 4. Parse Plan
        plan = parse_plan(raw_text)
        if plan and bundle is not None:
            try:
                from nakama_kun.memory.experience_planner import ExperienceAwarePlanner
                exp_planner = ExperienceAwarePlanner()
                plan.memory_insights = exp_planner.build_memory_insights(bundle)
            except Exception as e:
                logger.warning(f"Failed to attach memory insights to plan: {e}")

        # 5. Log decisions and append history
        thought = f"Decomposed goal. Success: {plan is not None}."
        if feedback:
            thought = f"Refined plan based on feedback. Success: {plan is not None}."

        log_entry = {
            "agent": "PlannerAgent",
            "thought": thought,
            "handoff": plan.model_dump() if plan else {"raw_response": raw_text},
        }

        history = list(state.get("agent_history", []))
        history.append(log_entry)

        # Prepare outputs matching make_planner_node expectations
        planned_artifacts = plan.required_artifacts if plan else []
        required_artifacts = planned_artifacts or state.get("required_artifacts", [])
        created_artifacts = list(state.get("created_artifacts", [])) if feedback else []
        missing_artifacts = [a for a in required_artifacts if a not in created_artifacts]

        return {
            "plan": plan,
            "required_artifacts": required_artifacts,
            "created_artifacts": created_artifacts,
            "missing_artifacts": missing_artifacts,
            "agent_history": history,
            "status": "executing",
            "messages": [
                Message(role="assistant", content=f"Planner proposed Plan:\n{raw_text}")
            ],
        }
