from __future__ import annotations

import json
import re
from typing import Any

from loguru import logger

from nakama_kun.agents.base import BaseAgent
from nakama_kun.agents.models import CoderHandoff
from nakama_kun.ai.models.message import Message
from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.orchestration.goal_satisfaction import (
    check_goal_satisfaction,
    early_stop_enabled,
    retrieval_goal_proven,
)
from nakama_kun.tools import ToolRegistry, ToolResult, ToolRouter


def parse_coder_handoff(text: str) -> CoderHandoff | None:
    """Parse a structured CoderHandoff model from JSON text or code blocks."""
    text_stripped = text.strip()
    try:
        data = json.loads(text_stripped)
        return CoderHandoff.model_validate(data)
    except Exception:
        pass

    # Try matching json block ```json ... ```
    match = re.search(r"```json\s*(.*?)\s*```", text_stripped, re.DOTALL | re.IGNORECASE)
    if match:
        try:
            data = json.loads(match.group(1).strip())
            return CoderHandoff.model_validate(data)
        except Exception:
            pass

    # Try matching general block ``` ... ```
    match = re.search(r"```\s*(.*?)\s*```", text_stripped, re.DOTALL | re.IGNORECASE)
    if match:
        try:
            data = json.loads(match.group(1).strip())
            return CoderHandoff.model_validate(data)
        except Exception:
            pass

    return None


class CoderAgent(BaseAgent):
    """Coder Agent performs implementation and writes code in the workspace using tools."""

    def __init__(
        self,
        chat_service: ChatService,
        tool_registry: ToolRegistry | None = None,
        tool_router: ToolRouter | None = None,
    ) -> None:
        from nakama_kun.agents.prompts import CODER_AGENT_PROMPT
        if tool_registry is None:
            from nakama_kun.tools import build_default_registry
            reg = build_default_registry()
        else:
            reg = tool_registry

        if tool_router is None:
            from nakama_kun.tools import ToolRouter
            router = ToolRouter(reg)
        else:
            router = tool_router

        super().__init__(
            name="CoderAgent",
            role="coder",
            system_prompt=CODER_AGENT_PROMPT,
            chat_service=chat_service,
            tools=reg.all_schemas() if reg else [],
        )
        self.tool_registry = reg
        self.tool_router = router
        self.memory["implementation_history"] = []

    @property
    def implementation_history(self) -> list[Any]:
        """Returns the history of implementations performed by the coder."""
        history: list[Any] = self.memory.get("implementation_history", [])
        return history

    async def execute(self, state: dict[str, Any]) -> dict[str, Any]:
        from nakama_kun.orchestration.nodes import (
            DELIVERY_TOOLS,
            EXPLORATION_TOOLS,
            RESEARCH_THRESHOLD,
            _action_signature,
            _build_attempt_history,
            _count_research_actions,
            _delivery_guidance,
            _extract_tool_error,
            _missing_required_artifacts,
            _prioritize_tool_schemas,
            _render_tool_observation,
            _tool_call_key,
        )

        logger.info("[CoderAgent] Starting coding/execution task...")
        goal = state["goal"]
        plan = state.get("plan")
        plan_desc = plan.goal_summary if plan else "Execute target goal."
        
        task_type = state.get("task_type") or "MODIFICATION"
        # Recompute from evidence rather than trusting the flag: only a retrieval
        # task whose requested targets are all proven may skip execution.
        early_stop = early_stop_enabled()
        goal_satisfied = early_stop and retrieval_goal_proven(state).goal_satisfied

        if goal_satisfied:
            logger.info("[CoderAgent] Goal is already satisfied. Skipping execution.")
            return {
                "messages": [],
                "tool_results": [],
                "created_artifacts": list(state.get("created_artifacts", [])),
                "research_budget_remaining": state.get("research_budget_remaining", 15),
                "delivery_mode": state.get("delivery_mode", False),
                "agent_history": list(state.get("agent_history", [])),
                "status": "reviewing",
                "goal_satisfied": True,
            }

        # 1. Setup system prompt including coder proposals
        system_prompt = (
            f"{self.system_prompt}\n\n"
            f"### Active Goal\n{goal}\n\n"
            f"### Active Plan\n{plan_desc}\n"
        )
        if plan and plan.ordered_steps:
            steps_str = "\n".join(f"{i}. {s}" for i, s in enumerate(plan.ordered_steps, 1))
            system_prompt += f"\n### Planned Steps:\n{steps_str}\n"

        tool_schemas = self.tool_registry.all_schemas()

        # Gather messages for LLM context
        messages = [
            Message(role="system", content=system_prompt),
            Message(role="user", content=f"Execute this task: {goal}"),
            *state["messages"],
        ]

        max_rounds = 10
        new_messages: list[Message] = []
        new_tool_results: list[dict[str, Any]] = []
        attempt_history = _build_attempt_history(state.get("tool_results", []))

        required_artifacts = state.get("required_artifacts", [])
        created_artifacts = list(state.get("created_artifacts", []))
        missing_artifacts = _missing_required_artifacts(required_artifacts, created_artifacts)
        research_actions_used = _count_research_actions(state.get("tool_results", []))
        research_budget_remaining = state.get(
            "research_budget_remaining",
            max(RESEARCH_THRESHOLD - research_actions_used, 0),
        )
        delivery_mode = state.get("delivery_mode", False)
        from nakama_kun.orchestration.retry_inputs import RetryGuard, workspace_root_of

        retry_guard = RetryGuard(state, workspace_root_of(self.tool_registry, state.get("workspace_root")))

        early_stop_telemetry = state.get("early_stop_telemetry")

        round_idx = 1
        for round_idx in range(1, max_rounds + 1):
            if goal_satisfied:
                break
            logger.info(f"[CoderAgent] Coder Round {round_idx}/{max_rounds}...")

            missing_artifacts = _missing_required_artifacts(required_artifacts, created_artifacts)
            if missing_artifacts and (
                research_budget_remaining <= 0
                or research_actions_used >= RESEARCH_THRESHOLD
                or round_idx >= max_rounds - 2
            ):
                delivery_mode = True

            current_messages = messages + new_messages

            if missing_artifacts and delivery_mode:
                current_messages.append(_delivery_guidance(missing_artifacts))
            elif missing_artifacts:
                current_messages.append(
                    Message(
                        role="system",
                        content=(
                            f"Missing required artifacts: {missing_artifacts}. "
                            f"Research budget remaining: {research_budget_remaining}. "
                            "You must create them to complete the task."
                        ),
                    )
                )

            response = await self.chat_service.chat_with_tools(
                current_messages, _prioritize_tool_schemas(tool_schemas, delivery_mode)
            )

            # Check if execution finished
            if response.finish_reason == "stop" or not response.tool_calls:
                assistant_msg = Message(
                    role="assistant", content=response.content or ""
                )
                new_messages.append(assistant_msg)
                if missing_artifacts and not delivery_mode:
                    delivery_mode = True
                    logger.info("[CoderAgent] LLM stopped before required artifacts; forcing delivery mode.")
                    continue
                logger.info("[CoderAgent] Execution completed.")
                break

            # Process tool calls
            assistant_msg = Message(
                role="assistant",
                content=response.content,
                tool_calls=response.tool_calls,
            )
            new_messages.append(assistant_msg)

            for tc in response.tool_calls:
                name = tc.function.get("name", "")
                arguments = tc.function.get("arguments", {})

                # Tool Selection Layer Optimization
                from nakama_kun.tools.selection import ToolSelectionLayer
                selection = ToolSelectionLayer(new_tool_results + state.get("tool_results", []))
                final_name, final_arguments, block_reason = selection.filter_and_optimize(name, arguments)

                key = _tool_call_key(final_name, final_arguments)
                previous_attempt = attempt_history.get(key)
                signature = _action_signature(final_name, final_arguments)

                logger.info(f"[CoderAgent] Dispatching tool {final_name} with args: {final_arguments}")
                error: str | None = None
                repeat_blocked = False

                if block_reason:
                    error = block_reason
                    result = ToolResult(success=False, error=error)
                    success = result.success
                    content = result.to_content()
                    logger.warning(f"[CoderAgent] ToolSelectionLayer blocked: {block_reason}")
                elif delivery_mode and missing_artifacts and final_name in EXPLORATION_TOOLS:
                    error = (
                        f"BUDGET EXHAUSTED: RESEARCH PHASE COMPLETE. Tool '{final_name}' is blocked. "
                        "Further repository exploration is prohibited unless explicitly justified. "
                        f"Create the missing artifacts now: {missing_artifacts}. Preferred tool: write_file."
                    )
                    result = ToolResult(success=False, error=error)
                    success = result.success
                    content = result.to_content()
                    logger.warning(
                        f"[CoderAgent] Blocked exploratory tool call {final_name} in delivery mode."
                    )
                elif retry_guard.blocks(
                    signature, [*state.get("tool_results", []), *new_tool_results]
                ):
                    # Same normalized call, and none of its relevant workspace
                    # inputs changed since it failed: running it again is futile.
                    repeat_blocked = True
                    error = (
                        "Identical tool call already failed. "
                        "WARNING: This action already failed. Choose a different strategy."
                    )
                    result = ToolResult(success=False, error=error)
                    success = result.success
                    content = result.to_content()
                    attempt_num = (previous_attempt["attempt_count"] if previous_attempt else 0) + 1
                    logger.warning(
                        f"[CoderAgent] Blocked repeated failed tool call {final_name} "
                        f"attempt={attempt_num}"
                    )
                else:
                    try:
                        result = await self.tool_router.dispatch(final_name, final_arguments, task_type=task_type)
                        success = result.success
                        content = result.to_content()
                    except Exception as exc:
                        logger.error(f"[CoderAgent] Tool execution failed: {exc}")
                        result = ToolResult(success=False, error=str(exc))
                        success = False
                        content = result.to_content()

                error = _extract_tool_error(result, content) if not success else None
                observation = _render_tool_observation(final_name, success, content, error)
                attempt_count = (previous_attempt["attempt_count"] if previous_attempt else 0) + 1
                attempt_history[key] = {
                    "attempt_count": attempt_count,
                    "last_result": success,
                    "last_error": error,
                }
                failed_attempt = None
                if not success and not repeat_blocked:
                    failed_attempt = retry_guard.record(
                        final_name,
                        signature,
                        final_arguments,
                        error or content,
                        [*state.get("tool_results", []), *new_tool_results],
                    )

                tool_result_msg = Message(
                    role="tool",
                    content=observation,
                    tool_call_id=tc.id,
                    name=final_name,
                )
                new_messages.append(tool_result_msg)

                # Record tool results (with the write-boundary snapshot, if any)
                tool_record: dict[str, Any] = {
                    "tool": final_name,
                    "arguments": final_arguments,
                    "success": success,
                    "content": content,
                    "error": error,
                }
                if result.metadata.get("write_snapshot"):
                    tool_record["write_snapshot"] = result.metadata["write_snapshot"]
                if failed_attempt is not None:
                    tool_record["failed_attempt"] = failed_attempt
                new_tool_results.append(tool_record)

                if success and early_stop and not goal_satisfied:
                    gsr = check_goal_satisfaction(
                        task=goal,
                        task_type=task_type,
                        tool_outputs=[*state.get("tool_results", []), *new_tool_results],
                        evidence_store=state.get("evidence_store"),
                        execution_history=state.get("agent_history", []),
                    )
                    if gsr.goal_satisfied:
                        goal_satisfied = True
                        early_stop_telemetry = {
                            "stop_reason": gsr.explanation,
                            "stop_round": round_idx,
                            "evidence_used": new_tool_results[-1] if new_tool_results else None,
                        }
                        logger.info(
                            f"[CoderAgent] GoalSatisfactionDetector: {gsr.explanation} "
                            f"(confidence={gsr.confidence:.2f})"
                        )

                if goal_satisfied:
                    break

                if final_name in EXPLORATION_TOOLS:
                    research_actions_used += 1
                    research_budget_remaining = max(RESEARCH_THRESHOLD - research_actions_used, 0)
                elif final_name in DELIVERY_TOOLS:
                    from nakama_kun.orchestration.verification import (
                        _extract_path_from_write_output,
                    )
                    written_path = _extract_path_from_write_output(content)
                    if not written_path and isinstance(final_arguments, dict) and "path" in final_arguments:
                        written_path = final_arguments["path"]
                    if written_path:
                        import os
                        from pathlib import Path
                        try:
                            abs_path = Path(written_path) if Path(written_path).is_absolute() else Path(os.getcwd()) / written_path
                            rel_path = str(abs_path.resolve().relative_to(Path(os.getcwd()).resolve()))
                            if rel_path not in created_artifacts:
                                created_artifacts.append(rel_path)
                        except Exception:
                            if written_path not in created_artifacts:
                                created_artifacts.append(written_path)

            if goal_satisfied:
                logger.info("[CoderAgent] Goal satisfied. Terminating execution early.")
                break

        # 5. Log decisions to agent_history
        thought = f"Executed {len(new_tool_results)} tool actions."
        log_entry = {
            "agent": "CoderAgent",
            "thought": thought,
            "handoff": {
                "rounds": round_idx,
                "created_artifacts": created_artifacts,
                "tool_results_count": len(new_tool_results)
            }
        }
        history = list(state.get("agent_history", []))
        history.append(log_entry)

        return {
            "messages": new_messages,
            "tool_results": new_tool_results,
            "created_artifacts": created_artifacts,
            "research_budget_remaining": research_budget_remaining,
            "delivery_mode": delivery_mode,
            "agent_history": history,
            "status": "reviewing",
            "goal_satisfied": goal_satisfied,
            "early_stop_telemetry": early_stop_telemetry,
            "coder_proposals": [],  # compatible legacy empty proposals list
        }
