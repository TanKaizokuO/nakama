"""Parent-side orchestration: stage a revision, run cases, score, summarize.

The parent never imports the app. Each case runs in ``bench.worker`` inside a
throwaway sandbox with a scrubbed environment and no network; hidden tests
run only here, against a copy of the final workspace.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench import (
    HARNESS_VERSION,
    MODE_REPLAY,
    REPLAY_LABEL,
    canon,
    ledger,
    manifest,
    scoring,
)

REPO_ROOT = manifest.BENCH_DIR.parent
GUARD_DIR = manifest.BENCH_DIR / "_guard"


@dataclass
class Revision:
    label: str
    requested: str
    sha: str | None
    tree_sha: str | None
    dirty: bool
    app_src: Path
    source_digest: str
    origin: str


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def _digest_dir(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(p.relative_to(root).as_posix().encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def stage_revision(requested: str, dest: Path) -> Revision:
    """Materialize app sources for *requested* under *dest* without touching the repo.

    A git revision is exported with ``git archive`` (read-only on the repo).
    ``current`` copies the working-tree ``src/`` so the repo's ``.env`` and
    runtime files are never on the app's import path.
    """
    app_root = dest / "app"
    app_root.mkdir(parents=True)
    if requested == "current":
        shutil.copytree(
            REPO_ROOT / "src", app_root / "src",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        sha = _git("rev-parse", "HEAD")
        dirty = bool(_git("status", "--porcelain", "--", "src"))
        label = "current"
        tree = _git("rev-parse", "HEAD^{tree}")
        origin = "working-tree copy of src/"
    else:
        sha = _git("rev-parse", "--verify", f"{requested}^{{commit}}")
        tree = _git("rev-parse", f"{sha}^{{tree}}")
        dirty = False
        label = sha[:7]
        archive = subprocess.run(
            ["git", "archive", sha, "src"], cwd=REPO_ROOT, check=True, capture_output=True
        ).stdout
        subprocess.run(
            ["tar", "-x", "-C", str(app_root)], input=archive, check=True, capture_output=True
        )
        origin = "git archive of src/ at the pinned revision"
    src = app_root / "src"
    return Revision(label, requested, sha, tree, dirty, src, _digest_dir(src), origin)


def _venv_bin() -> str:
    return str(Path(sys.executable).parent)


_NETNS: bool | None = None


def netns_available() -> bool:
    """True when an unprivileged network namespace can be created."""
    global _NETNS
    if _NETNS is None:
        try:
            proc = subprocess.run(
                ["unshare", "--net", "--map-root-user", "true"],
                capture_output=True, timeout=10,
            )
            _NETNS = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _NETNS = False
    return _NETNS


def scrubbed_env(sandbox: Path, app_src: Path | None) -> dict[str, str]:
    """Environment for children: allow-list only, no credentials, no network config."""
    home = sandbox / "home"
    tmp = sandbox / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    paths = [str(GUARD_DIR)]
    if app_src is not None:
        paths.append(str(app_src))
    paths.append(str(REPO_ROOT))
    return {
        "PATH": f"{_venv_bin()}:/usr/local/bin:/usr/bin:/bin",
        "PYTHONPATH": os.pathsep.join(paths),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "LANG": "C.UTF-8",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "ANONYMIZED_TELEMETRY": "False",
        "RAG_ENABLED": "false",
        "MEMORY_ENABLED": "false",
        "NAKAMA_ENV_FILE": str(sandbox / "absent.env"),
        "NAKAMA_LOG_DIR": str(sandbox / "logs"),
        "WORKSPACE_ROOT": str(sandbox),
        "MEMORY_DB_PATH": str(sandbox / "memory.db"),
        "BENCH_NET_LOG": str(sandbox / "net_attempts.jsonl"),
        # run_command scrubs child environments; let the guard's log path through.
        "NAKAMA_COMMAND_ENV_ALLOW": "BENCH_NET_LOG",
    }


def _wrap(cmd: list[str]) -> list[str]:
    if netns_available():
        return ["unshare", "--net", "--map-root-user", *cmd]
    return cmd


def _run_child(cmd: list[str], cwd: Path, env: dict[str, str], timeout: float) -> tuple[int, str, bool]:
    """Run *cmd*; kill the whole process group on timeout. Returns (code, output, timed_out)."""
    proc = subprocess.Popen(
        _wrap(cmd), cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out, False
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        return -9, out or "", True


def run_hidden_tests(case: dict[str, Any], final_ws: Path, work: Path) -> scoring.HiddenTestResult:
    fresh = work / "fresh"
    shutil.copytree(final_ws, fresh, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    name = "test_hidden_oracle.py"
    shutil.copy(manifest.ORACLE_DIR / case["oracle"]["hidden_test"], fresh / name)
    env = scrubbed_env(work, None)
    code, out, timed_out = _run_child(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", name], fresh, env, 90
    )

    def count(word: str) -> int:
        m = re.search(rf"(\d+) {word}", out)
        return int(m.group(1)) if m else 0

    passed, failed, errors = count("passed"), count("failed"), count("error")
    return scoring.HiddenTestResult(passed + failed + errors, passed, failed, errors, code, timed_out)


def _budget_summary(result: dict[str, Any]) -> dict[str, Any] | None:
    """Deterministic slice of the task budget report (no timings); None if no budget ran."""
    report = (result.get("metrics") or {}).get("budget")
    if not isinstance(report, dict):
        return None
    return {
        "outcome": report.get("outcome"),
        "limits": report.get("limits"),
        "tool_calls_dispatched": report.get("tool_calls_dispatched"),
    }


def run_case(
    case: dict[str, Any],
    rev: Revision,
    adapter: str,
    work_root: Path,
    live: dict[str, Any] | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run and score one case. ``live`` switches the worker to the relay provider."""
    cid = case["id"]
    work = work_root / (live["attempt"] if live else cid)
    sandbox = work / "sandbox"
    sandbox.mkdir(parents=True)
    workspace = work / "workspace"
    shutil.copytree(manifest.FIXTURES_DIR / case["fixture"] / "workspace", workspace)
    initial = canon.snapshot(workspace)
    initial_all = canon.snapshot(workspace, include_runtime=True)
    env = {**scrubbed_env(sandbox, rev.app_src), **(extra_env or {})}
    spec: dict[str, Any] = {
        "case_id": cid,
        "goal": case["goal"],
        "workspace": str(workspace),
        "replay_file": str(manifest.REPLAY_DIR / f"{cid}.json"),
        "ledger_path": str(work / "ledger.jsonl"),
        "result_path": str(work / "result.json"),
        "wall_budget_s": case["budgets"]["wall_s"],
        "budgets": case["budgets"],
        "adapter": adapter,
    }
    if live:
        spec["live"] = live
    spec_path = work / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    started = time.perf_counter()
    code, out, timed_out = _run_child(
        [sys.executable, "-m", "bench.worker", str(spec_path)], sandbox, env,
        case["budgets"]["wall_s"] + 60,
    )
    wall = time.perf_counter() - started
    result: dict[str, Any]
    result_path = Path(spec["result_path"])
    if timed_out:
        result = {"status": "killed_timeout", "error": "worker killed after wall budget", "report": None}
    elif code != 0 or not result_path.is_file():
        result = {"status": "worker_crash", "error": f"exit {code}: {out[-400:]}", "report": None}
    else:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    events: list[dict[str, Any]] = []
    ledger_path = Path(spec["ledger_path"])
    if ledger_path.is_file():
        events = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    net_log = sandbox / "net_attempts.jsonl"
    attempts = len(net_log.read_text(encoding="utf-8").splitlines()) if net_log.is_file() else 0
    final = canon.snapshot(workspace)
    runtime_written = sorted(
        p for p in canon.changed_paths(initial_all, canon.snapshot(workspace, include_runtime=True))
        if p not in final and p not in initial
    )
    hidden = None
    if case["category"] in ("edit", "recovery"):
        hidden = run_hidden_tests(case, workspace, work)
    app_file = str(result.get("app_module_file", ""))
    run = scoring.CaseRun(
        case=case,
        status=str(result["status"]),
        report=result.get("report"),
        error=result.get("error"),
        tool_results=list((result.get("evidence") or {}).get("tool_results", [])),
        ledger=events,
        initial=initial,
        final=final,
        hidden=hidden,
        network_attempts=attempts,
        wall_seconds=wall,
    )
    score = scoring.score_case(run)
    source_ok = not app_file or app_file.startswith(str(rev.app_src))
    if not source_ok:
        score.passed = False
        score.reasons.append(f"app was imported from {app_file}, not the staged revision")
    case_result: dict[str, Any] = {
        "id": cid,
        "category": case["category"],
        "passed": score.passed,
        "reasons": score.reasons,
        "status": run.status,
        "checks": score.checks,
        "adapter": result.get("adapter"),
        "network_attempts": attempts,
        "ledger_summary": ledger.summarize(events),
        "workspace_changed_paths": canon.changed_paths(initial, final),
        "app_runtime_files_written_to_workspace": runtime_written,
        "report": run.report,
        "_events": events,
        "_wall": wall,
    }
    # Only a run that applied a TaskBudget has a budget outcome. Revisions without
    # budget support (the pinned baseline adapter) get no key at all, which keeps
    # their artifact in the schema they were pinned with and keeps --check strict.
    budget = _budget_summary(result)
    if budget is not None:
        case_result["budget"] = budget
    return case_result


def summarize_cases(cases: list[dict[str, Any]]) -> dict[str, Any]:
    def tally(cats: tuple[str, ...]) -> dict[str, Any]:
        sel = [c for c in cases if c["category"] in cats]
        return {"passed": sum(1 for c in sel if c["passed"]), "total": len(sel)}

    by_cat = {cat: tally((cat,)) for cat in manifest.CATEGORY_COUNTS}
    return {
        "task": {**tally(manifest.TASK_CATEGORIES), "by_category": {k: by_cat[k] for k in manifest.TASK_CATEGORIES}},
        "fault": by_cat["fault"],
        "note": "Failed, rejected, replay-miss and timed-out cases stay in the denominators.",
    }


def environment_info() -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "network_denial": ["in-process socket guard (also inherited by Python children)"]
        + (["network namespace via unshare"] if netns_available() else []),
    }


def run_replay(
    requested: str,
    out_dir: Path | None,
    case_ids: list[str] | None = None,
    jobs: int = 4,
    adapter: str = "auto",
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    mf = manifest.load_manifest()
    problems = manifest.validate(mf)
    if problems:
        raise SystemExit("manifest invalid:\n  " + "\n  ".join(problems))
    selected = [c for c in mf.cases if not case_ids or c["id"] in case_ids]
    with tempfile.TemporaryDirectory(prefix="bench-run-") as tmp:
        root = Path(tmp)
        rev = stage_revision(requested, root / "rev")
        work_root = root / "cases"
        work_root.mkdir()
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(jobs, 1)) as pool:
            futures = {c["id"]: pool.submit(run_case, c, rev, adapter, work_root) for c in selected}
            results = []
            for c in selected:
                res = futures[c["id"]].result()
                results.append(res)
                if progress:
                    progress(f"{'PASS' if res['passed'] else 'FAIL'} {c['id']} [{res['status']}]")
        events_by_case = {r["id"]: r.pop("_events") for r in results}
        wall_by_case = {r["id"]: round(r.pop("_wall"), 2) for r in results}
    summary = summarize_cases(results)
    artifact: dict[str, Any] = {
        "label": REPLAY_LABEL,
        "mode": MODE_REPLAY,
        "harness_version": HARNESS_VERSION,
        "fixture_revision": mf.fixture_revision,
        "manifest_sha256": manifest.manifest_digest(),
        "fixtures_sha256": manifest.fixtures_digest(),
        "revision": {
            "requested": rev.requested, "sha": rev.sha, "tree_sha": rev.tree_sha,
            "dirty_src": rev.dirty, "app_source_sha256": rev.source_digest, "origin": rev.origin,
        },
        "invocation": f"python -m bench replay --revision {requested}",
        "summary": summary,
        "cases": results,
        "incidental": {"environment": environment_info(), "wall_seconds": wall_by_case},
    }
    if out_dir is not None:
        write_artifacts(out_dir, artifact, events_by_case)
    return artifact


def write_artifacts(out_dir: Path, artifact: dict[str, Any], events: dict[str, list[dict[str, Any]]]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    ledgers = out_dir / "ledgers"
    if ledgers.exists():
        shutil.rmtree(ledgers)
    ledgers.mkdir()
    for cid, evs in events.items():
        lines = [json.dumps(_strip_times(e), sort_keys=True) for e in evs]
        (ledgers / f"{cid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out_dir / "result.json").write_text(
        json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _strip_times(event: dict[str, Any]) -> dict[str, Any]:
    """Drop incidental timings so raw evidence is byte-stable across runs."""
    return {k: v for k, v in event.items() if k not in ("t_ms", "latency_ms")}


def comparable(artifact: dict[str, Any]) -> dict[str, Any]:
    """The artifact without incidental timings/environment, for equality checks."""
    return {k: v for k, v in artifact.items() if k != "incidental"}
