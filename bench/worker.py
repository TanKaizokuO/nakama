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


async def _run(spec: dict[str, Any], ledger: Ledger) -> dict[str, Any]:
    import nakama_kun
    from bench.replay import LedgerRouter, ReplayProvider, load_script
    from nakama_kun.ai.services.chat_service import ChatService
    from nakama_kun.safety.manager import SafetyManager
    from nakama_kun.safety.models import AutoApprovalProvider
    from nakama_kun.tools import build_default_registry

    workspace = str(Path(spec["workspace"]).resolve())
    initial = canon.snapshot(workspace)
    provider = ReplayProvider(load_script(Path(spec["replay_file"])), workspace, initial, ledger)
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
    ledger.emit("run_start", case_id=spec["case_id"], adapter_requested=spec.get("adapter", "auto"))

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
