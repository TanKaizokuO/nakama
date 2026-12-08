"""Render the live results report from frozen per-attempt ledgers (pure).

Every number comes from ``<run>/ledgers/<case>.r<k>.jsonl``: the first line is
the run's ``live_header`` (revision, model, pinned settings and pricing,
fixtures, hardware), then the raw events, then the scored ``attempt_end``.
``run.json`` is a convenience copy and is not read here.

Ledgers are rejected, never silently skipped, when they are replay-only or
headerless, incomplete (missing attempts, no end record), or incompatible
(different model, settings, fixtures, harness or repeat count across runs).
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

from bench import manifest

ABLATION_ORDER = {"none": 0, "early-stop-off": 1, "verify-off": 2}
TIMEOUT_STATUSES = ("timeout", "killed_timeout")
COMPAT_KEYS = ("harness_version", "fixture_revision", "manifest_sha256", "fixtures_sha256", "settings", "repeats",
               "payload_adjustments")


class LedgerRejected(Exception):
    """The ledgers cannot back a live report."""


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as exc:
        raise LedgerRejected(f"{path}: unreadable ledger ({type(exc).__name__})") from exc


def _attempt_stats(events: list[dict[str, Any]]) -> dict[str, Any]:
    results = [e for e in events if e.get("event") == "model_result"]
    ok = [e for e in results if e.get("outcome") == "ok"]
    requests = sum(1 for e in events if e.get("event") == "model_request")
    usages = [e.get("usage") or {} for e in ok]
    costs = [(e.get("cost") or {}).get("estimated_usd") for e in ok]

    def known(key: str) -> list[int]:
        return [int(u[key]) for u in usages if u.get(key) is not None]

    return {
        "model_requests": requests,
        "calls_ok": len(ok),
        # A request with no ok result (failed, refused, or cut off by a kill)
        # has unknown usage too.
        "calls_usage_unknown": requests - len(known("input_tokens")),
        "input_known": sum(known("input_tokens")),
        "output_known": sum(known("output_tokens")),
        "reasoning_known": sum(known("reasoning_tokens")),
        "calls_cost_unknown": requests - sum(1 for c in costs if c is not None),
        "cost_known": sum(float(c) for c in costs if c is not None),
    }


def load_run(run_dir: Path, allow_subset: bool = False) -> dict[str, Any]:
    ledger_dir = run_dir / "ledgers"
    files = sorted(ledger_dir.glob("*.jsonl")) if ledger_dir.is_dir() else []
    if not files:
        raise LedgerRejected(f"{run_dir}: no ledgers")
    header: dict[str, Any] | None = None
    attempts: list[dict[str, Any]] = []
    for path in files:
        events = _read_jsonl(path)
        first = events[0] if events else {}
        if first.get("event") != "live_header" or first.get("mode") != "live":
            raise LedgerRejected(f"{path}: not a live ledger (replay-only or missing live header)")
        if events[-1].get("event") != "attempt_end":
            raise LedgerRejected(f"{path}: incomplete ledger (no attempt_end record)")
        if header is None:
            header = first
        elif first != header:
            raise LedgerRejected(f"{path}: header differs from the rest of {run_dir}")
        end = events[-1]
        if path.name != f"{end.get('case_id')}.r{end.get('repeat')}.jsonl":
            raise LedgerRejected(f"{path}: file name does not match its attempt_end record")
        attempts.append({**end, **_attempt_stats(events[1:-1])})
    assert header is not None
    plan = list(header["plan"])
    want = {(c, r) for c in plan for r in range(1, int(header["repeats"]) + 1)}
    have = {(a["case_id"], a["repeat"]) for a in attempts}
    if have != want:
        missing = sorted(want - have)[:5]
        extra = sorted(have - want)[:5]
        raise LedgerRejected(f"{run_dir}: incomplete run (missing {missing}, unexpected {extra})")
    if not allow_subset and sorted(plan) != sorted(c["id"] for c in manifest.load_manifest().cases):
        raise LedgerRejected(f"{run_dir}: covers {len(plan)} cases, not all 24 (use --allow-subset for a smoke)")
    return {"dir": run_dir, "header": header, "attempts": sorted(attempts, key=lambda a: (a["repeat"], a["case_id"]))}


def check_compatible(runs: list[dict[str, Any]]) -> None:
    if not runs:
        raise LedgerRejected("no live runs found")
    ref = runs[0]["header"]
    for run in runs[1:]:
        h = run["header"]
        for key in COMPAT_KEYS:
            if h.get(key) != ref.get(key):
                raise LedgerRejected(f"{run['dir']}: incompatible {key} with {runs[0]['dir']}")
        if h["model"]["id"] != ref["model"]["id"]:
            raise LedgerRejected(f"{run['dir']}: incompatible model with {runs[0]['dir']}")
        if sorted(h["plan"]) != sorted(ref["plan"]):
            raise LedgerRejected(f"{run['dir']}: different case plan from {runs[0]['dir']}")
    labels = [_label(r) for r in runs]
    if len(set(labels)) != len(labels):
        raise LedgerRejected("two runs share the same revision and ablation")


def _label(run: dict[str, Any]) -> str:
    h = run["header"]
    dirty = "+dirty" if h["revision"].get("dirty_src") else ""
    return f"{str(h['revision']['sha'])[:7]}{dirty} / {h['ablation']}"


def _sort_key(run: dict[str, Any]) -> tuple[str, int]:
    h = run["header"]
    return (str(h["revision"]["sha"]), ABLATION_ORDER.get(h["ablation"], 9))


def _mean_var(values: list[int]) -> str:
    mean = statistics.fmean(values)
    if len(values) < 2:
        return f"{mean:.2f} (variance n/a: 1 repeat)"
    return f"{mean:.2f} (variance {statistics.variance(values):.2f}, sd {statistics.stdev(values):.2f})"


def _usd(value: float) -> str:
    return f"${value:.4f}"


def _run_section(run: dict[str, Any]) -> list[str]:
    h = run["header"]
    attempts = run["attempts"]
    repeats = int(h["repeats"])
    cases = {a["case_id"]: a["category"] for a in attempts}
    cats = [c for c in manifest.CATEGORY_COUNTS if c != "fault"]
    lines = [
        f"### {_label(run)}",
        "",
        f"- Revision `{h['revision']['sha']}` ({h['revision']['origin']}), source digest "
        f"`{h['revision']['app_source_sha256'][:16]}`, dirty `src/`: {h['revision']['dirty_src']}",
        f"- Ablation: `{h['ablation']}`. Invocation: `{h['invocation']}`",
        f"- Spend cap: ${h['max_usd']:.2f}",
        "",
        "| Repeat | Tasks | " + " | ".join(cats) + " | Faults |",
        "|---:|---:|" + "---:|" * len(cats) + "---:|",
    ]
    task_counts: list[int] = []
    fault_counts: list[int] = []
    cat_counts: dict[str, list[int]] = {c: [] for c in cats}
    n_task = sum(1 for c in cases.values() if c != "fault")
    n_fault = sum(1 for c in cases.values() if c == "fault")
    n_cat = {c: sum(1 for v in cases.values() if v == c) for c in cats}
    for r in range(1, repeats + 1):
        sel = [a for a in attempts if a["repeat"] == r]
        task = sum(1 for a in sel if a["passed"] and a["category"] != "fault")
        fault = sum(1 for a in sel if a["passed"] and a["category"] == "fault")
        task_counts.append(task)
        fault_counts.append(fault)
        row = []
        for c in cats:
            k = sum(1 for a in sel if a["passed"] and a["category"] == c)
            cat_counts[c].append(k)
            row.append(f"{k}/{n_cat[c]}")
        lines.append(f"| {r} | {task}/{n_task} | " + " | ".join(row) + f" | {fault}/{n_fault} |")
    lines += [
        "",
        f"- Task cases passed per repeat (out of {n_task}): mean {_mean_var(task_counts)}",
    ]
    lines += [f"  - {c} (out of {n_cat[c]}): mean {_mean_var(cat_counts[c])}" for c in cats]
    lines.append(f"- Fault cases passed per repeat (out of {n_fault}): mean {_mean_var(fault_counts)}")
    statuses: dict[str, int] = {}
    for a in attempts:
        statuses[a["status"]] = statuses.get(a["status"], 0) + 1
    timeouts = sum(statuses.get(s, 0) for s in TIMEOUT_STATUSES)
    lines.append(
        f"- Attempts: {len(attempts)} (all kept in the denominators). Statuses: "
        + ", ".join(f"`{k}` {v}" for k, v in sorted(statuses.items()))
        + f". Timed out: {timeouts}."
    )
    requests = sum(a["model_requests"] for a in attempts)
    unknown = sum(a["calls_usage_unknown"] for a in attempts)
    cost_unknown = sum(a["calls_cost_unknown"] for a in attempts)
    tokens = (
        f"input {sum(a['input_known'] for a in attempts)}, output {sum(a['output_known'] for a in attempts)} "
        f"(of which reasoning {sum(a['reasoning_known'] for a in attempts)})"
    )
    lines += [
        f"- Model calls: {requests}; with unknown usage: {unknown}. "
        + (f"Tokens: {tokens}." if unknown == 0 else f"Tokens are unknown in total; known calls only: {tokens}."),
        "- Estimated cost (not a bill): "
        + (
            f"{_usd(sum(a['cost_known'] for a in attempts))}."
            if cost_unknown == 0
            else f"unknown in total ({cost_unknown} calls without an estimate); known calls: "
            f"{_usd(sum(a['cost_known'] for a in attempts))}."
        ),
        f"- Mean wall time per attempt: {statistics.fmean(a['wall_seconds'] for a in attempts):.1f} s.",
        "",
    ]
    return lines


def _paired(runs: list[dict[str, Any]]) -> list[str]:
    if len(runs) < 2:
        return []
    labels = [_label(r) for r in runs]
    ids = sorted({a["case_id"] for a in runs[0]["attempts"]})
    passes = [
        {cid: sum(1 for a in r["attempts"] if a["case_id"] == cid and a["passed"]) for cid in ids}
        for r in runs
    ]
    repeats = int(runs[0]["header"]["repeats"])
    lines = [
        "## Paired comparison",
        "",
        "Same cases, fixtures, model and settings in every column; each cell is passes out of "
        f"{repeats} repeats.",
        "",
        "| Pair | Cases better in first | Cases better in second | Equal |",
        "|---|---:|---:|---:|",
    ]
    for i in range(len(runs)):
        for j in range(i + 1, len(runs)):
            a = sum(1 for c in ids if passes[i][c] > passes[j][c])
            b = sum(1 for c in ids if passes[i][c] < passes[j][c])
            lines.append(f"| {labels[i]} vs {labels[j]} | {a} | {b} | {len(ids) - a - b} |")
    lines += ["", "| Case | " + " | ".join(labels) + " |", "|---|" + "---:|" * len(runs)]
    lines += [f"| `{c}` | " + " | ".join(f"{p[c]}/{repeats}" for p in passes) + " |" for c in ids]
    lines.append("")
    return lines


def render(runs: list[dict[str, Any]]) -> str:
    check_compatible(runs)
    runs = sorted(runs, key=_sort_key)
    h = runs[0]["header"]
    env = h.get("environment") or {}
    model = h["model"]
    lines = [
        "# Benchmark results",
        "",
        f"> **{h['label']}**",
        "",
        "Generated by `python -m bench report --format markdown --live` from frozen per-attempt ledgers; "
        "do not edit by hand.",
        "",
        "## Setup (identical for every run below)",
        "",
        f"- Provider: OpenRouter (`{h['provider']['base_url']}`). Model: `{model['id']}` "
        f"(`{model.get('canonical_slug')}`).",
        f"- Pinned request settings: `{json.dumps(h['settings'], sort_keys=True)}`",
        f"- Pinned pricing (USD per token, fetched {h['pricing_pinned_at']}): "
        f"`{json.dumps(model['pricing'], sort_keys=True)}`",
        f"- Fixture revision: `{h['fixture_revision']}` (manifest `{h['manifest_sha256'][:12]}`, "
        f"fixtures+oracles+replay `{h['fixtures_sha256'][:12]}`), harness version {h['harness_version']}",
        f"- Repeats per case: {h['repeats']}. Cases: {len(h['plan'])}.",
        f"- Hardware: {env.get('machine', '?')}, {env.get('cpu_count', '?')} CPUs, Python {env.get('python', '?')}, "
        f"{env.get('platform', '?')}",
        "- Isolation: each attempt runs in the replay sandbox with no network; model calls go through a "
        "relay in the parent process, the only code that reaches the network (OpenRouter only).",
        "",
        "## Results by run",
        "",
        "Task cases (retrieval, edit, recovery; 20 in a full run) are counted apart from the 4 fault cases. "
        "Failed, timed-out, spend-capped and not-run attempts stay in every denominator. Missing usage is "
        "shown as unknown, never as zero. Costs are estimates from OpenRouter-reported usage cost or pinned "
        "per-token pricing, not bills.",
        "",
    ]
    for run in runs:
        lines += _run_section(run)
    lines += _paired(runs)
    lines += ["Raw evidence: `ledgers/<case>.r<repeat>.jsonl` in each run directory.", ""]
    return "\n".join(lines)


def discover(root: Path) -> list[Path]:
    return sorted(p.parent for p in root.glob("*/*/ledgers") if p.is_dir())
