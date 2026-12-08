from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph
from loguru import logger

from nakama_kun.ai.services.chat_service import ChatService
from nakama_kun.ai.services.planner_service import PlannerService
from nakama_kun.orchestration.goal_satisfaction import (
    early_stop_enabled,
    is_retrieval_task,
    retrieval_goal_proven,
)
from nakama_kun.orchestration.nodes import (
    make_coder_agent_node,
    make_final_response_node,
    make_planner_agent_node,
    make_retriever_agent_node,
    make_reviewer_agent_node,
    make_security_agent_node,
    make_supervisor_agent_node,
    make_test_agent_node,
    make_verifier_agent_node,
)
from nakama_kun.orchestration.state import AgentState
from nakama_kun.tools import ToolRegistry, ToolRouter


def route_from_supervisor(state: AgentState) -> str | list[str]:
    """Determine the next node(s) to execute based on Supervisor decisions."""
    status = state.get("status", "planning")
    if status == "done":
        logger.info("[LangGraph] Supervisor marked task as done. Routing to final response.")
        return "final_response"
    elif status == "failed":
        logger.warning("[LangGraph] Supervisor marked task as failed. Routing to final response.")
        return "final_response"

    # Proven-retrieval edge: once observed evidence covers every requested
    # target, finish without another specialist round. Recomputed from the
    # evidence, never from the bare ``goal_satisfied`` flag; only retrieval
    # tasks qualify, so a modifying task can never early-stop past its gates.
    if early_stop_enabled() and is_retrieval_task(state.get("task_type")):
        proof = retrieval_goal_proven(state)
        if proof.goal_satisfied:
            logger.info(f"[LangGraph] Retrieval targets proven ({proof.explanation}). Routing to final response.")
            return "final_response"

    # Limit retries to 3 attempts to prevent infinite agent loops
    retry_count = state.get("retry_count", 0)
    if retry_count >= 3:
        logger.warning("[LangGraph] Retry limit reached in route_from_supervisor. Forcing final_response.")
        return "final_response"

    # Check for reviewer rejection cycle. Count over the whole history: the
    # evidence gate can reject repeatedly while spokes scheduled in the same
    # step push older entries out of any fixed window, and the run must still
    # end (as incomplete) at the final response node rather than at the
    # recursion limit.
    history = state.get("agent_history") or []
    recent_reviewer_rejections = sum(
        1 for h in history
        if h.get("agent") == "ReviewerAgent"
        and h.get("handoff", {}).get("approved") is False
    )
    if recent_reviewer_rejections >= 2:
        logger.warning("[LangGraph] Reviewer rejection loop detected in route_from_supervisor. Forcing final_response.")
        return "final_response"

    # Get the latest supervisor scheduling decisions
    next_agents: list[str] = []
    for h in reversed(history):
        if h.get("agent") == "SupervisorAgent":
            handoff = h.get("handoff") or {}
            next_agents = handoff.get("next_agents") or []
            break

    if not next_agents:
        logger.warning("[LangGraph] No next agents scheduled by Supervisor. Routing to final response.")
        return "final_response"

    mapping = {
        "PlannerAgent": "planner_agent_node",
        "RetrieverAgent": "retriever_agent_node",
        "CoderAgent": "coder_agent_node",
        "TestAgent": "test_agent_node",
        "SecurityAgent": "security_agent_node",
        "VerifierAgent": "verifier_agent_node",
        "ReviewerAgent": "reviewer_agent_node",
        "final_response": "final_response",
    }

    routed_nodes = []
    for na in next_agents:
        node = mapping.get(na)
        if node:
            routed_nodes.append(node)

    if not routed_nodes:
        logger.warning(f"[LangGraph] Scheduled agents {next_agents} could not be mapped. Routing to final response.")
        return "final_response"

    from nakama_kun.utils.telemetry import TelemetryCollector
    pending = [rn for rn in routed_nodes if rn != "final_response"]
    TelemetryCollector.get_instance().set_pending_nodes(pending)

    if len(routed_nodes) == 1:
        logger.info(f"[LangGraph] Supervisor routing to single node: {routed_nodes[0]}")
        return routed_nodes[0]

    logger.info(f"[LangGraph] Supervisor scheduling nodes together in one step: {routed_nodes}")
    return routed_nodes


def route_after_review(state: AgentState) -> str:
    """Determine the next node to route to based on QA review feedback and retries."""
    # Only proven targets bypass the rejection loop; the bare flag does not.
    if early_stop_enabled() and retrieval_goal_proven(state).goal_satisfied:
        logger.info("[LangGraph] Goal satisfied. Bypassing QA rejection / retry routing to final response.")
        return "final_response"

    feedback = state.get("reviewer_feedback")
    retry_count = state.get("retry_count", 0)

    if feedback is None:
        logger.info("[LangGraph] QA approved. Routing to final response.")
        return "final_response"

    # Limit retries to 3 attempts to prevent infinite agent loops
    if retry_count >= 3:
        logger.warning(
            f"[LangGraph] QA rejected but retry limit ({retry_count}/3) reached. "
            f"Routing to final response with failure state."
        )
        return "final_response"

    route = state.get("reviewer_route") or "planner"
    if route not in ("planner", "coder"):
        route = "planner"

    logger.info(
        f"[LangGraph] QA rejected. Routing back to {route.capitalize()} Node (Retry {retry_count + 1}/3)."
    )
    
    if route == "planner":
        return "planner_agent_node"
    return "coder_agent_node"


def route_after_executor(state: AgentState) -> str:
    """Determine the next node to route to after the Executor."""
    if state.get("goal_satisfied", False):
        logger.info("[LangGraph] Goal satisfied early. Routing directly to final response.")
        return "final_response"
    return "verifier"


def route_after_coder(state: AgentState) -> str:
    """Determine the next node to route to after the Coder."""
    if state.get("goal_satisfied", False):
        logger.info("[LangGraph] Goal satisfied early. Routing directly to final response.")
        return "final_response"
    return "test_agent_node"


def wrap_node_with_telemetry(node_name: str, node_func: Any) -> Any:
    from langchain_core.runnables import RunnableConfig

    from nakama_kun.utils.telemetry import TelemetryCollector

    async def wrapper(state: Any, config: RunnableConfig | None = None) -> Any:
        TelemetryCollector.get_instance().mark_node_running(node_name)
        
        # Log ingress indicators
        if node_name == "supervisor_agent_node":
            logger.info("[SupervisorAgentNode] Intercepting Task Payload -> Generating Execution Schema")
        elif node_name == "retriever_agent_node":
            logger.info("[RetrieverAgentNode] Query Vector Space Mapping -> Executing Semantic Search & Reranking")
        elif node_name == "verifier_agent_node":
            logger.info("[VerifierAgentNode] Running workspace verification and testing")
        
        try:
            import inspect
            sig = inspect.signature(node_func)
            if "config" in sig.parameters:
                result = await node_func(state, config)
            else:
                result = await node_func(state)
            TelemetryCollector.get_instance().mark_node_completed(node_name)
            return result
        except Exception as e:
            TelemetryCollector.get_instance().mark_node_failed(node_name)
            raise e

    return wrapper


class ConfiguredStateGraph(StateGraph[AgentState]):
    """Subclass of StateGraph that automatically sets a default recursion limit of 20 when compiled."""
    def compile(self, *args: Any, **kwargs: Any) -> Any:
        compiled = super().compile(*args, **kwargs)
        if not hasattr(compiled, "config") or compiled.config is None:
            compiled.config = {}
        compiled.config["recursion_limit"] = 20
        return compiled


def build_agent_graph(
    chat_service: ChatService,
    planner_service: PlannerService,
    tool_registry: ToolRegistry,
    tool_router: ToolRouter,
    workspace_root: str | None = None,
) -> Any:
    """Build and return compiled StateGraph workflow for Agent execution."""
    workflow = ConfiguredStateGraph(AgentState)

    # 1. Create nodes
    planner_agent_node: Any = make_planner_agent_node(chat_service, tool_registry, workspace_root)
    retriever_agent_node: Any = make_retriever_agent_node(chat_service, workspace_root)
    coder_agent_node: Any = make_coder_agent_node(chat_service, tool_registry, tool_router)
    test_agent_node: Any = make_test_agent_node(chat_service, tool_registry, tool_router)
    security_agent_node: Any = make_security_agent_node(chat_service)
    verifier_agent_node: Any = make_verifier_agent_node(workspace_root, chat_service)
    reviewer_agent_node: Any = make_reviewer_agent_node(chat_service, workspace_root)
    supervisor_agent_node: Any = make_supervisor_agent_node(chat_service)
    final_response_node: Any = make_final_response_node(chat_service, workspace_root)

    # 2. Add nodes to graph (wrapped with telemetry)
    workflow.add_node("planner_agent_node", wrap_node_with_telemetry("planner_agent_node", planner_agent_node))
    workflow.add_node("retriever_agent_node", wrap_node_with_telemetry("retriever_agent_node", retriever_agent_node))
    workflow.add_node("coder_agent_node", wrap_node_with_telemetry("coder_agent_node", coder_agent_node))
    workflow.add_node("test_agent_node", wrap_node_with_telemetry("test_agent_node", test_agent_node))
    workflow.add_node("security_agent_node", wrap_node_with_telemetry("security_agent_node", security_agent_node))
    workflow.add_node("verifier_agent_node", wrap_node_with_telemetry("verifier_agent_node", verifier_agent_node))
    workflow.add_node("reviewer_agent_node", wrap_node_with_telemetry("reviewer_agent_node", reviewer_agent_node))
    workflow.add_node("supervisor_agent_node", wrap_node_with_telemetry("supervisor_agent_node", supervisor_agent_node))
    workflow.add_node("final_response", wrap_node_with_telemetry("final_response", final_response_node))

    # 3. Define transitions / edges
    workflow.add_edge(START, "supervisor_agent_node")
    
    # Conditional edge from Supervisor
    workflow.add_conditional_edges(
        "supervisor_agent_node",
        route_from_supervisor,
        {
            "planner_agent_node": "planner_agent_node",
            "retriever_agent_node": "retriever_agent_node",
            "coder_agent_node": "coder_agent_node",
            "test_agent_node": "test_agent_node",
            "security_agent_node": "security_agent_node",
            "verifier_agent_node": "verifier_agent_node",
            "reviewer_agent_node": "reviewer_agent_node",
            "final_response": "final_response",
        }
    )

    # Spoke nodes return to Supervisor
    workflow.add_edge("planner_agent_node", "supervisor_agent_node")
    workflow.add_edge("retriever_agent_node", "supervisor_agent_node")
    workflow.add_edge("coder_agent_node", "supervisor_agent_node")
    workflow.add_edge("test_agent_node", "supervisor_agent_node")
    workflow.add_edge("security_agent_node", "supervisor_agent_node")
    workflow.add_edge("verifier_agent_node", "supervisor_agent_node")
    workflow.add_edge("reviewer_agent_node", "supervisor_agent_node")

    workflow.add_edge("final_response", END)

    return workflow
