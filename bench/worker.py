"""Per-case worker: runs one case against the app source on PYTHONPATH.

Started by ``bench.runner`` as ``python -m bench.worker <spec.json>`` with a
scrubbed environment, the network guard installed (``bench/_guard``) and the
current directory set to a throwaway sandbox. It never reads the oracle.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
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

    async def invoke() -> dict[str, Any]:
        if runner_module is not None:
            res = await runner_module.run_agent_task(
                spec["goal"], chat_service, registry, router
            )
            return dataclasses.asdict(res)
        from bench import adapter as baseline_adapter

        return await baseline_adapter.run_agent_task(
            spec["goal"], chat_service, registry, router, workspace
        )

    try:
        outcome = await asyncio.wait_for(invoke(), timeout=float(spec["wall_budget_s"]))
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
