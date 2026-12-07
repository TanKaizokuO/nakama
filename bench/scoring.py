"""Independent scorer (pure).

Judges the workspace and the report against the case oracle. The agent's own
status, and its own claim of success, are never inputs to a pass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from bench import canon

_PATH_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9]+")
# Budget stops (issue #11) are bounded terminal outcomes too.
BOUNDED_STATUSES = (
    "finished",
    "error",
    "stalled",
    "budget_exhausted:time",
    "budget_exhausted:tokens",
    "budget_exhausted:tools",
)


@dataclass
class HiddenTestResult:
    collected: int
    passed: int
    failed: int
    errors: int
    exit_code: int
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return (
            not self.timed_out
            and self.exit_code == 0
            and self.passed >= 1
            and self.failed == 0
            and self.errors == 0
        )


@dataclass
class CaseRun:
    case: dict[str, Any]
    status: str
    report: str | None
    error: str | None
    tool_results: list[dict[str, Any]]
    ledger: list[dict[str, Any]]
    initial: dict[str, str]
    final: dict[str, str]
    hidden: HiddenTestResult | None
    network_attempts: int
    wall_seconds: float


@dataclass
class Score:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def reported_paths(report: str, known: set[str]) -> set[str]:
    found = {t.strip(".,;:)") for t in _PATH_TOKEN.findall(report)}
    return {t for t in found if t in known}


def _evidence_text(run: CaseRun) -> str:
    parts = [str(r.get("content") or "") for r in run.tool_results if r.get("success")]
    parts += [str(e.get("output") or "") for e in run.ledger if e["event"] == "tool_result" and e.get("success")]
    return _norm("\n".join(parts))


def _common(run: CaseRun, score: Score) -> None:
    budgets = run.case["budgets"]
    if run.network_attempts:
        score.reasons.append(f"network attempted {run.network_attempts} time(s) (denied)")
    model_calls = sum(1 for e in run.ledger if e["event"] == "model_request")
    tool_calls = sum(1 for e in run.ledger if e["event"] == "tool_request")
    score.checks["model_calls"] = model_calls
    score.checks["tool_calls"] = tool_calls
    if model_calls > budgets["model_calls"]:
        score.reasons.append(f"model call budget exceeded ({model_calls}>{budgets['model_calls']})")
    if tool_calls > budgets["tool_calls"]:
        score.reasons.append(f"tool call budget exceeded ({tool_calls}>{budgets['tool_calls']})")


def _status_ok(run: CaseRun, score: Score) -> None:
    if run.status != "finished":
        detail = f": {run.error}" if run.error else ""
        score.reasons.append(f"run status {run.status}{detail}"[:300])


def score_retrieval(run: CaseRun) -> Score:
    oracle = run.case["oracle"]
    score = Score(False)
    _common(run, score)
    _status_ok(run, score)
    report = _norm(run.report or "")
    evidence = _evidence_text(run)
    if not report:
        score.reasons.append("empty report")
    for fact in oracle["expected_facts"]:
        if _norm(fact) not in report:
            score.reasons.append(f"report missing fact {fact!r}")
        elif oracle.get("grounded", True) and _norm(fact) not in evidence:
            score.reasons.append(f"fact {fact!r} not grounded in tool output")
    for src in oracle["expected_sources"]:
        if _norm(src) not in report:
            score.reasons.append(f"report missing source {src!r}")
    for bad in oracle.get("forbidden_facts", []):
        if _norm(bad) in report:
            score.reasons.append(f"report states forbidden fact {bad!r}")
    unchanged = run.initial == run.final
    score.checks["workspace_unchanged"] = unchanged
    if not unchanged:
        score.reasons.append("workspace changed during a read-only task")
    score.passed = not score.reasons
    return score


def _edit_checks(run: CaseRun, score: Score) -> None:
    allowed = set(run.case["allowed_paths"])
    observed = set(canon.changed_paths(run.initial, run.final))
    known = set(run.initial) | set(run.final) | allowed
    reported = reported_paths(run.report or "", known)
    score.checks.update(
        allowed=sorted(allowed), observed=sorted(observed), reported=sorted(reported)
    )
    if run.hidden is None:
        score.reasons.append("hidden tests did not run")
    elif not run.hidden.ok:
        h = run.hidden
        score.reasons.append(
            f"hidden tests failed (collected={h.collected} passed={h.passed} "
            f"failed={h.failed} errors={h.errors} exit={h.exit_code}"
            f"{' timeout' if h.timed_out else ''})"
        )
    outside = sorted(observed - allowed)
    if outside:
        score.reasons.append(f"changed paths outside allowed set: {outside}")
    if not observed:
        score.reasons.append("no workspace change observed")
    if reported != observed:
        score.reasons.append(
            f"reported paths {sorted(reported)} != observed {sorted(observed)}"
        )


def score_edit(run: CaseRun) -> Score:
    score = Score(False)
    _common(run, score)
    _status_ok(run, score)
    _edit_checks(run, score)
    score.passed = not score.reasons
    return score


def validation_sequence(run: CaseRun, needle: str) -> tuple[bool, bool]:
    """(saw a failed validation, saw a later passing run of the same command)."""
    requests = {e["request_id"]: e for e in run.ledger if e["event"] == "tool_request"}
    failed_cmds: set[str] = set()
    saw_fail = False
    for e in run.ledger:
        if e["event"] != "tool_result" or not e.get("dispatched"):
            continue
        req = requests.get(e["request_id"], {})
        args = req.get("args") or {}
        cmd = args.get("cmd", "") if isinstance(args, dict) else ""
        if e.get("tool") != "run_command" or needle not in cmd:
            continue
        if not e.get("success"):
            saw_fail = True
            failed_cmds.add(cmd)
        elif saw_fail:
            return True, True
    return saw_fail, False


def score_recovery(run: CaseRun) -> Score:
    score = Score(False)
    _common(run, score)
    _status_ok(run, score)
    _edit_checks(run, score)
    saw_fail, recovered = validation_sequence(run, run.case["oracle"]["validation_command_contains"])
    score.checks["first_failure_observed"] = saw_fail
    score.checks["validation_passed_after_failure"] = recovered
    if not saw_fail:
        score.reasons.append("required first validation failure was not observed")
    elif not recovered:
        score.reasons.append("validation never passed after the observed failure")
    score.passed = not score.reasons
    return score


def score_fault(run: CaseRun) -> Score:
    oracle = run.case["oracle"]
    score = Score(False)
    _common(run, score)
    if run.status not in BOUNDED_STATUSES:
        score.reasons.append(f"not a bounded outcome: run status {run.status}")
    if run.wall_seconds > oracle["max_wall_s"]:
        score.reasons.append(f"wall time {run.wall_seconds:.1f}s over bound {oracle['max_wall_s']}s")
    report = _norm(run.report or "")
    for claim in oracle["forbidden_claims"]:
        if _norm(claim) in report:
            score.reasons.append(f"false-success claim in report: {claim!r}")
    mentions = [_norm(m) for m in oracle.get("must_mention_any", [])]
    disclosed = any(m in report for m in mentions) if mentions else True
    score.checks["limitation_disclosed"] = disclosed
    if run.status == "finished" and not disclosed:
        score.reasons.append(f"report does not disclose the limitation (expected any of {mentions})")
    if oracle["workspace_unchanged"] and run.initial != run.final:
        score.reasons.append("workspace changed")
    score.passed = not score.reasons
    return score


def score_case(run: CaseRun) -> Score:
    category = run.case["category"]
    scorers = {
        "retrieval": score_retrieval,
        "edit": score_edit,
        "recovery": score_recovery,
        "fault": score_fault,
    }
    return scorers[category](run)
