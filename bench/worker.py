"""Per-case worker: runs one case against the app source on PYTHONPATH.

Started by ``bench.runner`` as ``python -m bench.worker <spec.json>`` with a
scrubbed environment, the network guard installed (``bench/_guard``) and the
current directory set to a throwaway sandbox. It never reads the oracle.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import inspect
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from bench import canon, netguard
from bench.ledger import Ledger


def _src_runner() -> Any | None:
    """The app's own one-shot runner, absent in revisions that predate it."""
    try:
        return importlib.import_module("nakama_kun.orchestration.runner")
    except ImportError:
        return None


# The in-process wall-clock cap stays a hard backstop. The task budget gets the
# case's own ``wall_s`` and stops the run first; the grace only covers the
# budget's own teardown.
WALL_BACKSTOP_GRACE_S = 5.0


def _case_budget(spec: dict[str, Any], runner_module: Any | None) -> Any | None:
    """Build the case's TaskBudget, or None when the revision has no budgets.

    Manifest ``budgets`` maps ``wall_s`` to ``max_seconds`` and ``tool_calls``
    to ``max_tool_calls``. ``model_calls`` has no TaskBudget field (it is
    scored from the ledger) and the manifest has no token limit, so tokens keep
    the documented default / ``NAKAMA_TASK_MAX_TOKENS`` override.
    """
    if runner_module is None:
        return None
    if "budget" not in inspect.signature(runner_module.run_agent_task).parameters:
        return None
    from nakama_kun.orchestration.budget import TaskBudget

    limits = spec.get("budgets") or {}
    overrides: dict[str, Any] = {}
    if "wall_s" in limits:
        overrides["max_seconds"] = float(limits["wall_s"])
    if "tool_calls" in limits:
        overrides["max_tool_calls"] = int(limits["tool_calls"])
    return TaskBudget.from_env(**overrides)


def disable_verifier() -> None:
    """``verify-off`` ablation: the graph's verifier node becomes a no-op.

    Benchmark-only. It replaces the node factory that ``build_agent_graph``
    looks up in ``nakama_kun.orchestration.workflow``, inside this worker
    process, before the graph is compiled. The edge to and from the node stays
    wired, but the node records that verification was skipped and produces no
    ``verification_report``, so nothing downstream can gate on verifier
    evidence. Production code is not modified.
    """
    from nakama_kun.orchestration import workflow

    def make_skipped_verifier(workspace_root: str | None = None, chat_service: Any = None) -> Any:
        async def verifier_agent_node(state: Any) -> dict[str, Any]:
            from nakama_kun.ai.models.message import Message

            history = list(state.get("agent_history", []))
            history.append({
                "agent": "VerifierAgent",
                "thought": "Verification disabled for this benchmark ablation.",
                "handoff": {"summary": "verification skipped (ablation)", "skipped": True},
            })
            return {
                "status": "reviewing",
                "agent_history": history,
                "messages": [Message(role="assistant", content="Verifier skipped (benchmark ablation).")],
            }

        return verifier_agent_node

    workflow.make_verifier_agent_node = make_skipped_verifier  # type: ignore[attr-defined]


def _provider(spec: dict[str, Any], workspace: str, initial: dict[str, str], ledger: Ledger) -> Any:
    live = spec.get("live")
    if live:
        from bench.live_provider import LiveProvider

        return LiveProvider(live["relay_socket"], ledger, live["attempt"])
    from bench.replay import ReplayProvider, load_script

    return ReplayProvider(load_script(Path(spec["replay_file"])), workspace, initial, ledger)


async def _run(spec: dict[str, Any], ledger: Ledger) -> dict[str, Any]:
    import nakama_kun
    from bench.live_provider import SpendCapReached
    from bench.replay import LedgerRouter
    from nakama_kun.ai.services.chat_service import ChatService
    from nakama_kun.safety.manager import SafetyManager
    from nakama_kun.safety.models import AutoApprovalProvider
    from nakama_kun.tools import build_default_registry

    workspace = str(Path(spec["workspace"]).resolve())
    initial = canon.snapshot(workspace)
    provider = _provider(spec, workspace, initial, ledger)
    if (spec.get("live") or {}).get("ablation") == "verify-off":
        disable_verifier()
    chat_service = ChatService(provider)
    registry = build_default_registry(
        workspace,
        safety_manager=SafetyManager(workspace),
        approval_provider=AutoApprovalProvider(True),
    )
    router = LedgerRouter(registry, ledger)
    # The agent resolves relative paths against the process cwd.
    os.chdir(workspace)

    runner_module = _src_runner() if spec.get("adapter", "auto") != "baseline" else None
    adapter = "src-runner" if runner_module is not None else "baseline-adapter"
    start: dict[str, Any] = {"case_id": spec["case_id"], "adapter_requested": spec.get("adapter", "auto")}
    if spec.get("live"):
        start["ablation"] = spec["live"].get("ablation")
    ledger.emit("run_start", **start)

    budget = _case_budget(spec, runner_module)

    async def invoke() -> dict[str, Any]:
        if runner_module is not None:
            kwargs = {"budget": budget} if budget is not None else {}
            res = await runner_module.run_agent_task(
                spec["goal"], chat_service, registry, router, **kwargs
            )
            return dataclasses.asdict(res)
        from bench import adapter as baseline_adapter

        return await baseline_adapter.run_agent_task(
            spec["goal"], chat_service, registry, router, workspace
        )

    try:
        backstop = float(spec["wall_budget_s"]) + (WALL_BACKSTOP_GRACE_S if budget is not None else 0.0)
        outcome = await asyncio.wait_for(invoke(), timeout=backstop)
        # A replay miss is its own outcome, never mistaken for a model answer.
        # The app swallows some provider errors (for example in the final
        # report node), so the ledger, not the exception, is the authority.
        if any(e.get("outcome") == "replay_miss" for e in ledger.events):
            outcome["status"] = "replay_miss"
            outcome["error"] = outcome.get("error") or "replay miss swallowed by the application"
        if any(e.get("outcome") == "refused:spend_cap" for e in ledger.events):
            outcome["status"] = "stopped:spend_cap"
            outcome["error"] = outcome.get("error") or "spend cap refusal swallowed by the application"
    except SpendCapReached as exc:
        outcome = {
            "status": "stopped:spend_cap", "report": None, "evidence": {}, "metrics": {},
            "error": f"spend cap: {exc}",
        }
    except TimeoutError:
        outcome = {
            "status": "timeout", "report": None, "evidence": {}, "metrics": {},
            "error": "wall-clock budget exceeded",
        }
    outcome["adapter"] = adapter
    outcome["app_module_file"] = str(Path(nakama_kun.__file__).resolve())
    return outcome


def main(argv: list[str]) -> int:
    spec = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    if not netguard.installed():
        sys.stderr.write("network guard is not installed; refusing to run\n")
        return 3
    ledger = Ledger(Path(spec["ledger_path"]))
    started = time.perf_counter()
    outcome = asyncio.run(_run(spec, ledger))
    outcome["worker_wall_seconds"] = time.perf_counter() - started
    ledger.emit("run_end", status=outcome["status"], error=outcome.get("error"))
    Path(spec["result_path"]).write_text(json.dumps(outcome, sort_keys=True, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
