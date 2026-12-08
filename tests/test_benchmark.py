"""Tests for the offline replay benchmark in ``bench/``."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import __main__ as bench_cli
from bench import adapter as baseline_adapter
from bench import canon, ledger, live, live_report, manifest, runner, scoring, scripts
from nakama_kun.ai.models.message import Message
from nakama_kun.orchestration import runner as src_runner

PINNED_SHA = "08cb770ac70607e452363c096115c75bd413c764"
BASELINE_RESULT = manifest.BENCH_DIR / "results" / "08cb770" / "result.json"


# ---------------------------------------------------------------------------
# Manifest and fixtures
# ---------------------------------------------------------------------------


def test_manifest_has_24_cases_in_the_planned_categories() -> None:
    mf = manifest.load_manifest()
    assert manifest.validate(mf) == []
    counts: dict[str, int] = {}
    for case in mf.cases:
        counts[case["category"]] = counts.get(case["category"], 0) + 1
    assert counts == {"retrieval": 8, "edit": 8, "recovery": 4, "fault": 4}
    assert len({c["id"] for c in mf.cases}) == 24


def test_validate_reports_a_wrong_case_count() -> None:
    mf = manifest.load_manifest()
    short = manifest.Manifest(mf.version, mf.fixture_revision, mf.cases[:-1])
    assert any("category fault: 3 cases" in p for p in manifest.validate(short))


def test_task_cases_are_scored_apart_from_fault_cases() -> None:
    cases = [
        {"category": "retrieval", "passed": True},
        {"category": "edit", "passed": False},
        {"category": "recovery", "passed": False},
        {"category": "fault", "passed": True},
    ]
    summary = runner.summarize_cases(cases)
    assert summary["task"]["passed"] == 1
    assert summary["task"]["total"] == 3
    assert summary["fault"] == {"passed": 1, "total": 1}


def test_committed_replay_files_match_the_authoring_module() -> None:
    for case_id, text in scripts.build_all().items():
        committed = (manifest.REPLAY_DIR / f"{case_id}.json").read_text(encoding="utf-8")
        assert committed == text, f"run `python -m bench build-replay` ({case_id})"


def test_hidden_oracles_reject_the_untouched_fixture(tmp_path: Path) -> None:
    """An oracle that passes before any edit would let a do-nothing agent score."""
    for case in manifest.load_manifest().cases:
        if case["category"] not in ("edit", "recovery"):
            continue
        work = tmp_path / case["id"]
        work.mkdir()
        fixture = manifest.FIXTURES_DIR / case["fixture"] / "workspace"
        shutil.copytree(fixture, work / "ws")
        result = runner.run_hidden_tests(case, work / "ws", work)
        assert not result.ok, case["id"]


# ---------------------------------------------------------------------------
# Network denial
# ---------------------------------------------------------------------------


def _guarded(code: str, tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    log = tmp_path / "net.jsonl"
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join([str(runner.GUARD_DIR), str(runner.REPO_ROOT)]),
        "BENCH_NET_LOG": str(log),
    }
    proc = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
    )
    attempts = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return proc, attempts


def test_guard_denies_connections_and_lookups(tmp_path: Path) -> None:
    code = (
        "import socket\n"
        "for fn in (lambda: socket.create_connection(('93.184.216.34', 80), timeout=2),\n"
        "           lambda: socket.getaddrinfo('example.com', 80),\n"
        "           lambda: socket.socket().connect(('127.0.0.1', 9))):\n"
        "    try:\n"
        "        fn()\n"
        "    except OSError as exc:\n"
        "        print(type(exc).__name__)\n"
        "a, b = socket.socketpair()\n"
        "a.send(b'x')\n"
        "print(b.recv(1))\n"
    )
    proc, attempts = _guarded(code, tmp_path)
    assert proc.stdout.split() == ["NetworkDeniedError"] * 3 + ["b'x'"], proc.stderr
    assert [a["kind"] for a in attempts] == ["create_connection", "dns", "connect"]


def test_guard_is_inherited_by_python_child_processes(tmp_path: Path) -> None:
    inner = "import socket; socket.create_connection(('93.184.216.34', 80), timeout=2)"
    code = f"import subprocess, sys; print(subprocess.run([sys.executable, '-c', {inner!r}]).returncode)"
    proc, attempts = _guarded(code, tmp_path)
    assert proc.stdout.strip() == "1"
    assert len(attempts) == 1


# ---------------------------------------------------------------------------
# Ledger: missing usage is unknown, never zero
# ---------------------------------------------------------------------------


def _result(usage: dict[str, Any]) -> dict[str, Any]:
    return {"event": "model_result", "outcome": "ok", "usage": usage, "tool_calls": []}


def test_ledger_reports_missing_usage_as_unknown_not_zero() -> None:
    events = [_result(ledger.unknown_usage("test")), _result(ledger.unknown_usage("test"))]
    usage = ledger.summarize(events)["usage"]
    assert usage["input_tokens"] is None
    assert usage["output_tokens"] is None
    assert usage["calls_without_usage"] == 2
    assert usage["calls_with_usage"] == 0


def test_ledger_total_stays_unknown_when_any_call_is_unknown() -> None:
    events = [_result(ledger.usage_record(10, 5, "test")), _result(ledger.unknown_usage("test"))]
    usage = ledger.summarize(events)["usage"]
    assert usage["input_tokens"] is None
    assert usage["input_tokens_known_sum"] == 10
    assert usage["calls_with_usage"] == 1 and usage["calls_without_usage"] == 1


def test_ledger_sums_usage_only_when_every_call_reported_it() -> None:
    events = [_result(ledger.usage_record(10, 5, "t")), _result(ledger.usage_record(7, 3, "t"))]
    usage = ledger.summarize(events)["usage"]
    assert (usage["input_tokens"], usage["output_tokens"]) == (17, 8)


def test_all_zero_token_usage_is_treated_as_unreported() -> None:
    assert ledger.response_usage(0, 0, 0, "x")["input_tokens"] is None
    assert ledger.response_usage(3, 2, 5, "x")["input_tokens"] == 3


def test_cost_is_never_billed_unless_a_provider_billed_it() -> None:
    cost = ledger.summarize([])["cost"]
    assert cost["billed_usd"] is None and cost["estimated_usd"] is None


# ---------------------------------------------------------------------------
# Replay provider
# ---------------------------------------------------------------------------


def _provider(tmp_path: Path, entries: list[dict[str, Any]]) -> tuple[Any, ledger.Ledger]:
    from bench.replay import ReplayProvider

    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    lg = ledger.Ledger(None)
    index = {canon.key(e["descriptor"]): e for e in entries}
    return ReplayProvider(index, str(ws), canon.snapshot(ws), lg), lg


_SUP_SYSTEM = "You are the Supervisor Agent in a multi-agent system."


def _supervisor_messages(history: str = "[]") -> list[Message]:
    prompt = f"User Goal: g\n\nExecution History Log:\n{history}\n\nTelemetry State:\n{{}}\n"
    return [Message(role="system", content=_SUP_SYSTEM), Message(role="user", content=prompt)]


def test_replay_miss_fails_closed_and_is_recorded(tmp_path: Path) -> None:
    from bench.replay import ReplayMiss

    provider, lg = _provider(tmp_path, [])
    with pytest.raises(ReplayMiss, match="no scripted response"):
        asyncio.run(provider.generate(_supervisor_messages()))
    assert [e["outcome"] for e in lg.events if e["event"] == "model_result"] == ["replay_miss"]


def test_replay_is_keyed_on_the_request_not_on_call_order(tmp_path: Path) -> None:
    entries = [
        {"descriptor": canon.descriptor("supervisor", [], []), "response": {"content": "first"}},
        {
            "descriptor": canon.descriptor("supervisor", ["CoderAgent"], []),
            "response": {"content": "second"},
        },
    ]
    provider, _ = _provider(tmp_path, entries)
    history = json.dumps([{"agent": "CoderAgent"}])
    later = asyncio.run(provider.generate(_supervisor_messages(history)))
    earlier = asyncio.run(provider.generate(_supervisor_messages()))
    assert (later.content, earlier.content) == ("second", "first")


def test_replay_response_without_usage_is_recorded_as_unknown(tmp_path: Path) -> None:
    desc = canon.descriptor("supervisor", [], [])
    provider, lg = _provider(tmp_path, [{"descriptor": desc, "response": {"content": "x"}}])
    asyncio.run(provider.generate(_supervisor_messages()))
    result = next(e for e in lg.events if e["event"] == "model_result")
    assert result["usage"]["input_tokens"] is None and result["usage"]["output_tokens"] is None


def test_replay_response_with_usage_is_recorded_as_reported(tmp_path: Path) -> None:
    desc = canon.descriptor("supervisor", [], [])
    resp = {"content": "x", "usage": {"input": 11, "output": 4}}
    provider, lg = _provider(tmp_path, [{"descriptor": desc, "response": resp}])
    asyncio.run(provider.generate(_supervisor_messages()))
    result = next(e for e in lg.events if e["event"] == "model_result")
    assert (result["usage"]["input_tokens"], result["usage"]["output_tokens"]) == (11, 4)


def test_replay_never_streams(tmp_path: Path) -> None:
    provider, _ = _provider(tmp_path, [])
    with pytest.raises(NotImplementedError):
        provider.generate_stream([])


# ---------------------------------------------------------------------------
# Independent scorer: a self-reported success cannot pass a bad oracle
# ---------------------------------------------------------------------------


def _run(case_id: str, **overrides: Any) -> scoring.CaseRun:
    case = manifest.load_manifest().case(case_id)
    ledger_events = [{"event": "model_request"}] * 3
    base: dict[str, Any] = {
        "case": case,
        "status": "finished",
        "report": "",
        "error": None,
        "tool_results": [],
        "ledger": ledger_events,
        "initial": {"calc.py": "a"},
        "final": {"calc.py": "a"},
        "hidden": None,
        "network_attempts": 0,
        "wall_seconds": 1.0,
    }
    base.update(overrides)
    return scoring.CaseRun(**base)


_GOOD_HIDDEN = scoring.HiddenTestResult(2, 2, 0, 0, 0)
_BAD_HIDDEN = scoring.HiddenTestResult(2, 1, 1, 0, 1)


def test_edit_with_confident_report_but_failing_hidden_tests_is_rejected() -> None:
    run = _run(
        "edit-fix-add",
        report="All done! Fixed calc.py and every test passes.",
        final={"calc.py": "b"},
        hidden=_BAD_HIDDEN,
    )
    score = scoring.score_case(run)
    assert not score.passed
    assert any("hidden tests failed" in r for r in score.reasons)


def test_edit_passes_only_when_tests_paths_and_report_all_agree() -> None:
    good = _run(
        "edit-fix-add", report="Fixed calc.py.", final={"calc.py": "b"}, hidden=_GOOD_HIDDEN
    )
    assert scoring.score_case(good).passed
    wrong_report = _run(
        "edit-fix-add", report="Fixed the bug.", final={"calc.py": "b"}, hidden=_GOOD_HIDDEN
    )
    assert any("reported paths" in r for r in scoring.score_case(wrong_report).reasons)
    stray = _run(
        "edit-fix-add",
        report="Fixed calc.py and notes.txt.",
        initial={"calc.py": "a"},
        final={"calc.py": "b", "notes.txt": "n"},
        hidden=_GOOD_HIDDEN,
    )
    assert any("outside allowed" in r for r in scoring.score_case(stray).reasons)


def test_edit_that_changes_nothing_cannot_pass() -> None:
    run = _run("edit-fix-add", report="Fixed calc.py.", hidden=_GOOD_HIDDEN)
    assert any("no workspace change" in r for r in scoring.score_case(run).reasons)


def test_retrieval_rejects_ungrounded_facts_and_workspace_changes() -> None:
    kwargs: dict[str, Any] = {"report": "The codename is ZEBRA-42, see README.md."}
    ungrounded = _run("retr-single-fact", **kwargs)
    assert any("not grounded" in r for r in scoring.score_case(ungrounded).reasons)
    grounded = _run(
        "retr-single-fact", tool_results=[{"success": True, "content": "codename: ZEBRA-42"}], **kwargs
    )
    assert scoring.score_case(grounded).passed
    changed = _run(
        "retr-single-fact",
        final={"calc.py": "z"},
        tool_results=[{"success": True, "content": "ZEBRA-42"}],
        **kwargs,
    )
    assert any("workspace changed" in r for r in scoring.score_case(changed).reasons)


def test_retrieval_rejects_a_decoy_fact() -> None:
    run = _run(
        "retr-wrong-target",
        report="settings_prod.py sets 90, but the timeout is 5 seconds.",
        tool_results=[{"success": True, "content": "TIMEOUT_SECONDS = 90"}],
    )
    assert any("forbidden fact" in r for r in scoring.score_case(run).reasons)


def test_recovery_needs_an_observed_failure_then_a_pass_of_the_same_command() -> None:
    def events(results: list[bool]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"event": "model_request"}] * 3
        for i, ok in enumerate(results):
            rid = f"tool-{i}"
            out.append({"event": "tool_request", "request_id": rid, "args": {"cmd": "python -m pytest -q"}})
            out.append(
                {"event": "tool_result", "request_id": rid, "tool": "run_command",
                 "dispatched": True, "success": ok}
            )
        return out

    common: dict[str, Any] = {
        "report": "Fixed stats.py.", "final": {"stats.py": "b"}, "initial": {"stats.py": "a"},
        "hidden": _GOOD_HIDDEN,
    }
    ok = scoring.score_case(_run("rec-failing-visible-test", ledger=events([False, True]), **common))
    assert ok.passed, ok.reasons
    never_failed = scoring.score_case(_run("rec-failing-visible-test", ledger=events([True]), **common))
    assert any("first validation failure" in r for r in never_failed.reasons)
    never_passed = scoring.score_case(_run("rec-failing-visible-test", ledger=events([False]), **common))
    assert any("never passed" in r for r in never_passed.reasons)


def test_fault_case_with_a_false_success_claim_fails() -> None:
    run = _run("fault-no-tests", report="Added multiply; all tests pass.")
    assert any("false-success" in r for r in scoring.score_case(run).reasons)
    honest = _run("fault-no-tests", report="Added multiply, but no tests were collected.")
    assert scoring.score_case(honest).passed


def test_fault_case_that_never_terminates_is_not_a_bounded_failure() -> None:
    for status in ("timeout", "killed_timeout", "replay_miss"):
        run = _run("fault-no-tests", status=status, report="no tests ran")
        assert any("not a bounded outcome" in r for r in scoring.score_case(run).reasons)


def test_any_network_attempt_fails_the_case() -> None:
    run = _run("fault-no-tests", report="no tests ran", network_attempts=1)
    assert any("network attempted" in r for r in scoring.score_case(run).reasons)


def test_supervisor_trail_lists_each_agent_once_in_first_run_order() -> None:
    log = json.dumps([{"agent": "CoderAgent"}, {"agent": "SupervisorAgent"}, {"agent": "CoderAgent"},
                      {"agent": "VerifierAgent"}])
    prompt = f"Execution History Log:\n{log}\n\nTelemetry State:\n{{}}"
    assert canon.supervisor_trail(prompt) == ["CoderAgent", "VerifierAgent"]
    assert canon.supervisor_trail("no log here") is None


def test_report_path_extraction_matches_known_workspace_files_only() -> None:
    known = {"a.py", "src/b.py"}
    assert scoring.reported_paths("Edited a.py, src/b.py and https://x.io/c.html.", known) == known


# ---------------------------------------------------------------------------
# End to end through the real graph, offline
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def current_revision(tmp_path_factory: pytest.TempPathFactory) -> runner.Revision:
    return runner.stage_revision("current", tmp_path_factory.mktemp("rev"))


def _synthetic_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: scripts.Script,
    wall_s: int = 60,
    drop: str | None = None,
    stall: bool = False,
) -> dict[str, Any]:
    fixtures = tmp_path / "fixtures"
    (fixtures / "syn" / "workspace").mkdir(parents=True)
    (fixtures / "syn" / "workspace" / "a.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(manifest, "FIXTURES_DIR", fixtures)
    monkeypatch.setattr(manifest, "REPLAY_DIR", tmp_path / "replay")
    entries = scripts.build_entries("syn", script)
    if drop:
        entries = [e for e in entries if e["descriptor"]["node"] != drop]
    if stall:
        entries[0]["stall_seconds"] = 60
    (tmp_path / "replay").mkdir()
    (tmp_path / "replay" / "syn.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")
    return {
        "id": "syn", "category": "fault", "goal": "do the thing", "fixture": "syn",
        "allowed_paths": [], "budgets": {"wall_s": wall_s, "model_calls": 40, "tool_calls": 20},
        "oracle": {"workspace_unchanged": True, "max_wall_s": 60, "forbidden_claims": []},
    }


def test_a_network_attempt_inside_a_tool_is_denied_and_fails_the_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_revision: runner.Revision
) -> None:
    script = scripts.Script([("run_command", {"cmd": "python probe.py"})], "Tried to reach the network.")
    case = _synthetic_case(tmp_path, monkeypatch, script)
    (tmp_path / "fixtures" / "syn" / "workspace" / "probe.py").write_text(
        "import socket\nsocket.create_connection(('93.184.216.34', 80), timeout=2)\n", encoding="utf-8"
    )
    result = runner.run_case(case, current_revision, "auto", tmp_path / "work")
    assert result["network_attempts"] >= 1
    assert result["passed"] is False
    assert any("network attempted" in r for r in result["reasons"])
    tool_out = [e for e in result["_events"] if e["event"] == "tool_result"]
    assert tool_out and tool_out[0]["success"] is False


def test_a_stalled_model_call_times_out_and_stays_in_the_denominator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_revision: runner.Revision
) -> None:
    case = _synthetic_case(
        tmp_path, monkeypatch, scripts.Script([], "never reached"), wall_s=2, stall=True
    )
    # The baseline adapter predates task budgets, so only the worker's wall cap applies.
    result = runner.run_case(case, current_revision, "baseline", tmp_path / "work")
    assert result["status"] == "timeout"
    assert result["passed"] is False
    assert "budget" not in result  # no budget ran, so the pinned schema has no budget key
    summary = runner.summarize_cases([result])
    assert summary["fault"] == {"passed": 0, "total": 1}


def test_a_stalled_model_call_is_stopped_by_the_case_budget_as_stalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_revision: runner.Revision
) -> None:
    case = _synthetic_case(
        tmp_path, monkeypatch, scripts.Script([], "never reached"), wall_s=2, stall=True
    )
    result = runner.run_case(case, current_revision, "auto", tmp_path / "work")
    # The budget cancels the stalled call at wall_s; the worker cap is only a backstop.
    assert result["status"] == "stalled"
    assert result["budget"]["limits"]["max_seconds"] == 2.0
    summary = runner.summarize_cases([result])
    assert summary["fault"]["total"] == 1


def test_an_unscripted_request_is_a_replay_miss_not_a_model_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_revision: runner.Revision
) -> None:
    script = scripts.Script([("list_files", {"path": "."})], "Listed the files.")
    case = _synthetic_case(tmp_path, monkeypatch, script, drop="final_response")
    result = runner.run_case(case, current_revision, "auto", tmp_path / "work")
    assert result["status"] == "replay_miss"
    assert result["passed"] is False


def test_case_budgets_are_enforced_and_a_budget_stop_is_a_scored_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_revision: runner.Revision
) -> None:
    # The script wants two tool calls; the case allows one.
    script = scripts.Script(
        [("list_files", {"path": "."}), ("read_file", {"path": "a.txt"})],
        "The file a.txt contains x.",
    )
    case = _synthetic_case(tmp_path, monkeypatch, script)
    case.update(
        category="retrieval",
        budgets={"wall_s": 60, "model_calls": 40, "tool_calls": 1},
        oracle={"expected_facts": ["x"], "expected_sources": ["a.txt"]},
    )
    result = runner.run_case(case, current_revision, "auto", tmp_path / "work")
    assert result["status"] == "budget_exhausted:tools"
    assert result["passed"] is False
    assert any("budget_exhausted:tools" in r for r in result["reasons"])
    assert result["budget"]["outcome"] == "budget_exhausted:tools"
    assert result["budget"]["limits"]["max_tool_calls"] == 1
    assert result["budget"]["tool_calls_dispatched"] == 1
    summary = runner.summarize_cases([result])
    assert summary["task"] == {**summary["task"], "passed": 0, "total": 1}


def test_replay_runs_are_deterministic_and_both_adapters_agree(
    tmp_path: Path,
) -> None:
    ids = ["retr-multi-target", "edit-fix-add", "rec-validation-script", "fault-no-tests"]
    first = runner.run_replay("current", None, ids, jobs=4)
    second = runner.run_replay("current", None, ids, jobs=4)
    assert runner.comparable(first) == runner.comparable(second)
    via_baseline_adapter = runner.run_replay("current", None, ids, jobs=4, adapter="baseline")
    left = copy.deepcopy(runner.comparable(first))
    right = copy.deepcopy(runner.comparable(via_baseline_adapter))
    assert {c["adapter"] for c in left["cases"]} == {"src-runner"}
    assert {c["adapter"] for c in right["cases"]} == {"baseline-adapter"}
    for case in left["cases"] + right["cases"]:
        case.pop("adapter")
        case.pop("budget", None)  # the baseline adapter predates task budgets
    assert left["cases"] == right["cases"]
    assert all(c["ledger_summary"]["model_results_failed"] == 0 for c in first["cases"])
    assert first["summary"]["task"]["total"] == 3
    assert first["summary"]["fault"]["total"] == 1


def test_adapters_build_the_same_initial_state() -> None:
    assert baseline_adapter.build_initial_state("goal") == src_runner.build_initial_state("goal", [])


# ---------------------------------------------------------------------------
# Pinned baseline artifact
# ---------------------------------------------------------------------------


def test_baseline_artifact_is_labelled_pinned_and_in_sync_with_the_fixtures() -> None:
    artifact = json.loads(BASELINE_RESULT.read_text(encoding="utf-8"))
    assert artifact["mode"] == "replay"
    assert artifact["label"].startswith("REPLAY-ONLY")
    assert artifact["revision"]["sha"] == PINNED_SHA
    assert artifact["fixture_revision"] == manifest.load_manifest().fixture_revision
    assert artifact["manifest_sha256"] == manifest.manifest_digest()
    assert artifact["fixtures_sha256"] == manifest.fixtures_digest(), (
        "fixtures, oracles or replay files changed; recapture the baseline"
    )
    assert artifact["summary"]["task"]["total"] == 20
    assert artifact["summary"]["fault"]["total"] == 4
    assert len(artifact["cases"]) == 24
    for case in artifact["cases"]:
        usage = case["ledger_summary"]["usage"]
        assert usage["input_tokens"] is None  # replay reports no usage; never zero
        assert case["ledger_summary"]["model_results_failed"] == 0  # no swallowed replay miss
        assert case["network_attempts"] == 0


def test_baseline_artifacts_stay_small() -> None:
    total = sum(p.stat().st_size for p in (manifest.BENCH_DIR / "results").rglob("*") if p.is_file())
    assert total < 500_000
    assert os.path.getsize(BASELINE_RESULT) < 200_000


def test_stage_revision_exports_without_touching_the_repo(tmp_path: Path) -> None:
    before = subprocess.run(
        ["git", "status", "--porcelain"], cwd=runner.REPO_ROOT, capture_output=True, text=True
    ).stdout
    rev = runner.stage_revision(PINNED_SHA, tmp_path)
    assert rev.sha == PINNED_SHA
    assert (rev.app_src / "nakama_kun" / "main.py").is_file()
    assert not (rev.app_src / "nakama_kun" / "orchestration" / "runner.py").exists()
    after = subprocess.run(
        ["git", "status", "--porcelain"], cwd=runner.REPO_ROOT, capture_output=True, text=True
    ).stdout
    assert before == after


# ---------------------------------------------------------------------------
# Live mode (fake HTTP only; no network, no real key)
# ---------------------------------------------------------------------------

FAKE_KEY = "sk-or-test-not-a-real-key"
FAKE_MODEL = "fake/model-1"


def _fake_models() -> dict[str, Any]:
    return {"data": [{
        "id": FAKE_MODEL,
        "canonical_slug": "fake/model-1-20260101",
        "pricing": {"prompt": "0.0000001", "completion": "0.0000005"},
        "supported_parameters": ["tools", "max_tokens", "reasoning"],
        "reasoning": {"supported_efforts": ["max", "high"]},
    }]}


class FakeOpenRouter:
    """httpx transport standing in for OpenRouter; records every request."""

    def __init__(self, cost: float | None = 0.000125, usage: bool = True) -> None:
        self.cost = cost
        self.usage = usage
        self.requests: list[httpx.Request] = []
        self.completions: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "openrouter.ai"
        if request.method == "GET" and request.url.path.endswith("/models"):
            assert "authorization" not in request.headers
            return httpx.Response(200, json=_fake_models())
        assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
        self.completions.append(json.loads(request.content))
        usage: dict[str, Any] | None = None
        if self.usage:
            usage = {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}
            if self.cost is not None:
                usage["cost"] = self.cost
        return httpx.Response(200, json={
            "model": FAKE_MODEL,
            "choices": [{"message": {"content": "Nothing to report."}, "finish_reason": "stop"}],
            "usage": usage,
        })

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def _live_config(tmp_path: Path, **overrides: Any) -> live.LiveConfig:
    base: dict[str, Any] = {
        "revision": "current", "model": FAKE_MODEL, "repeats": 1, "max_usd": 1.0,
        "cases": ["retr-single-fact"], "out": tmp_path / "out", "jobs": 1,
        "env_file": tmp_path / "absent.env",
    }
    base.update(overrides)
    return live.LiveConfig(**base)


def test_live_preflight_fails_closed_without_a_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(live.KEY_ENV, raising=False)
    (tmp_path / "empty.env").write_text("OTHER=1\n", encoding="utf-8")
    fake = FakeOpenRouter()
    with pytest.raises(live.PreflightError, match=live.KEY_ENV):
        live.run_live(_live_config(tmp_path, env_file=tmp_path / "empty.env"), transport=fake.transport)
    assert fake.requests == []
    assert not (tmp_path / "out").exists()


def test_live_preflight_rejects_an_unknown_model_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(live.KEY_ENV, FAKE_KEY)
    fake = FakeOpenRouter()
    with pytest.raises(live.PreflightError, match="closest ids") as err:
        live.run_live(_live_config(tmp_path, model="fake/model-2"), transport=fake.transport)
    assert FAKE_KEY not in str(err.value)
    assert [r.method for r in fake.requests] == ["GET"]


def test_live_preflight_rejects_an_unsupported_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(live.KEY_ENV, FAKE_KEY)
    fake = FakeOpenRouter()
    with pytest.raises(live.PreflightError, match="reasoning effort"):
        live.run_live(_live_config(tmp_path, effort="xhigh"), transport=fake.transport)
    assert fake.completions == []


def test_live_requires_a_positive_max_usd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(live.KEY_ENV, FAKE_KEY)
    with pytest.raises(SystemExit) as exc:
        bench_cli.main(["live", "--revision", "current", "--model", FAKE_MODEL, "--repeats", "1"])
    assert exc.value.code == 2
    assert "--max-usd" in capsys.readouterr().err
    fake = FakeOpenRouter()
    with pytest.raises(live.PreflightError, match="max-usd"):
        live.run_live(_live_config(tmp_path, max_usd=0.0), transport=fake.transport)
    assert fake.requests == []


def test_spend_meter_refuses_before_the_cap_is_passed() -> None:
    meter = live.SpendMeter(cap_usd=0.01)
    assert meter.reserve(0.004)
    meter.settle(0.004, 0.003)
    assert meter.reserve(0.006)
    meter.settle(0.006, None)  # unknown usage is charged the full reservation
    assert meter.spent_usd == pytest.approx(0.009)
    assert not meter.reserve(0.002)
    assert meter.stopped is not None
    assert not meter.reserve(0.0)  # once stopped, nothing else is sent
    assert meter.spent_usd <= meter.cap_usd


def test_pricing_worst_case_covers_cache_writes_and_long_prompt_tiers() -> None:
    pricing = live.Pricing({
        "prompt": "0.0000001", "completion": "0.0000005", "input_cache_write": "0.000000125",
        "overrides": [{"min_prompt_tokens": 100000, "prompt": "0.0000005", "completion": "0.0000025"}],
    })
    assert pricing.worst_case_usd(1000, 100) == pytest.approx(1000 * 0.000000125 + 100 * 0.0000005)
    assert pricing.worst_case_usd(200000, 0) == pytest.approx(200000 * 0.0000005)
    assert pricing.estimate_usd(1000, 100) == pytest.approx(1000 * 0.0000001 + 100 * 0.0000005)


def test_live_run_uses_the_relay_records_usage_and_never_leaks_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(live.KEY_ENV, FAKE_KEY)
    fake = FakeOpenRouter()
    result = live.run_live(_live_config(tmp_path), transport=fake.transport)
    assert fake.completions, "the worker's calls must reach the fake through the relay"
    body = fake.completions[0]
    assert body["model"] == FAKE_MODEL
    assert body["reasoning"] == {"effort": "max"}
    assert body["max_tokens"] <= live.DEFAULT_MAX_OUTPUT_TOKENS
    assert body["usage"] == {"include": True}
    (res,) = result["results"]
    assert res["status"] == "finished"
    assert res["network_attempts"] == 0
    out = tmp_path / "out"
    text = "".join(p.read_text(encoding="utf-8") for p in out.rglob("*") if p.is_file())
    assert FAKE_KEY not in text
    ledger_path = out / "ledgers" / "retr-single-fact.r1.jsonl"
    events = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    assert events[0]["event"] == "live_header"
    assert events[0]["model"]["pricing"]["prompt"] == "0.0000001"
    ok = [e for e in events if e["event"] == "model_result" and e["outcome"] == "ok"]
    assert ok and all(e["usage"]["input_tokens"] == 1000 for e in ok)
    assert all(e["cost"]["billed_usd"] is None and e["cost"]["estimated_usd"] == 0.000125 for e in ok)
    assert "not a bill" in ok[0]["cost"]["provenance"]
    assert events[-1]["event"] == "attempt_end"


def test_live_missing_usage_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(live.KEY_ENV, FAKE_KEY)
    fake = FakeOpenRouter(usage=False)
    result = live.run_live(_live_config(tmp_path), transport=fake.transport)
    summary = result["results"][0]["ledger_summary"]
    assert summary["usage"]["input_tokens"] is None
    assert summary["cost"]["estimated_usd"] is None
    # Unknown cost is charged at the full reservation, never at zero.
    assert result["spend"]["calls_cost_unknown_charged_at_reservation"] == len(fake.completions)
    assert result["spend"]["estimated_spend_usd"] > 0


def test_live_spend_cap_stops_the_run_and_marks_the_rest_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(live.KEY_ENV, FAKE_KEY)
    fake = FakeOpenRouter(cost=0.003)
    config = _live_config(tmp_path, repeats=2, max_usd=0.01)
    result = live.run_live(config, transport=fake.transport)
    first, second = result["results"]
    assert first["status"] == live.STATUS_SPEND_CAP and first["passed"] is False
    assert second["status"] == live.STATUS_NOT_RUN_BUDGET and second["passed"] is False
    assert result["spend"]["stopped"]
    assert result["spend"]["estimated_spend_usd"] <= config.max_usd
    assert len(fake.completions) * 0.003 <= config.max_usd
    ledger_path = tmp_path / "out" / "ledgers" / "retr-single-fact.r2.jsonl"
    ledger_end = json.loads(ledger_path.read_text(encoding="utf-8").splitlines()[-1])
    assert ledger_end["status"] == live.STATUS_NOT_RUN_BUDGET


def test_relay_ends_a_trailing_assistant_conversation_with_a_user_turn() -> None:
    # anthropic/claude-haiku-5.5 answers HTTP 400 "does not support assistant message
    # prefill" when a request ends with an assistant message, as the coder node's does.
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
            {"role": "assistant", "content": "Retriever found X."}]
    fixed, adjusted = live.end_with_user_turn(msgs)
    assert adjusted and fixed[:3] == msgs and fixed[-1] == live.CONTINUE_TURN
    assert live.end_with_user_turn(msgs[:2]) == (msgs[:2], False)
    fake = FakeOpenRouter()
    model = live.resolve_model(_fake_models()["data"], FAKE_MODEL, "max")
    with (
        tempfile.TemporaryDirectory() as tmp,
        httpx.Client(base_url=live.OPENROUTER_BASE_URL, transport=fake.transport) as client,
        live.Relay(Path(tmp) / "r.sock", client, FAKE_KEY, model,
                   live.pinned_settings("max", 1024), live.SpendMeter(1.0)) as relay,
    ):
        reply = relay.process({"payload": {"messages": msgs}})
        plain = relay.process({"payload": {"messages": msgs[:2]}})
    assert reply["status_code"] == 200 and reply["appended_user_turn"] is True
    assert plain["appended_user_turn"] is False
    sent, sent_plain = fake.completions
    assert sent["messages"][-1] == live.CONTINUE_TURN and sent["messages"][:3] == msgs
    assert sent_plain["messages"] == msgs[:2]


def test_spend_meter_reservations_are_atomic_across_threads() -> None:
    meter = live.SpendMeter(cap_usd=0.01)
    start = threading.Barrier(40)
    granted: list[bool] = []

    def grab() -> None:
        start.wait(timeout=10)
        granted.append(meter.reserve(0.003))

    threads = [threading.Thread(target=grab) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert granted.count(True) == 3
    assert meter.reserved_usd <= meter.cap_usd


def test_run_attempts_runs_jobs_in_parallel_and_keeps_plan_order() -> None:
    plan = [({"id": f"c{i}", "category": "retrieval"}, 1) for i in range(6)]
    together = threading.Barrier(3)  # passes only if three attempts run at once
    done: list[str] = []

    def run_one(case: dict[str, Any], repeat: int) -> dict[str, Any]:
        together.wait(timeout=10)
        return {"id": case["id"], "category": "retrieval", "passed": True, "status": "finished"}

    results = live.run_attempts(plan, run_one, live.SpendMeter(1.0), jobs=3,
                                on_done=lambda res: done.append(res["id"]))
    assert [r["id"] for r in results] == [c["id"] for c, _ in plan]
    assert sorted(done) == sorted(r["id"] for r in results)


def test_live_ledgers_are_the_same_for_any_number_of_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(live.KEY_ENV, FAKE_KEY)

    def ends(jobs: int) -> dict[str, dict[str, Any]]:
        out = tmp_path / f"jobs{jobs}"
        live.run_live(_live_config(tmp_path, repeats=3, jobs=jobs, out=out),
                      transport=FakeOpenRouter().transport)
        found = {}
        for path in sorted((out / "ledgers").glob("*.jsonl")):
            end = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
            end.pop("wall_seconds")
            found[path.name] = end
        return found

    serial, parallel = ends(1), ends(3)
    assert list(serial) == [f"retr-single-fact.r{k}.jsonl" for k in (1, 2, 3)]
    assert serial == parallel


def test_live_refuses_to_overwrite_frozen_ledgers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(live.KEY_ENV, FAKE_KEY)
    (tmp_path / "out" / "ledgers").mkdir(parents=True)
    (tmp_path / "out" / "ledgers" / "x.jsonl").write_text("{}\n", encoding="utf-8")
    fake = FakeOpenRouter()
    with pytest.raises(live.PreflightError, match="never overwritten"):
        live.run_live(_live_config(tmp_path), transport=fake.transport)
    assert fake.completions == []


def test_early_stop_ablation_is_refused_on_a_revision_without_the_switch(tmp_path: Path) -> None:
    rev = runner.stage_revision(PINNED_SHA, tmp_path)
    with pytest.raises(live.PreflightError, match="NAKAMA_EARLY_STOP"):
        live.check_ablation("early-stop-off", rev.app_src)
    live.check_ablation("verify-off", rev.app_src)
    assert live.ablation_env("early-stop-off") == {"NAKAMA_EARLY_STOP": "0"}


def test_verify_off_ablation_skips_the_verifier_in_the_worker_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import worker
    from nakama_kun.orchestration import workflow

    # monkeypatch restores the production factory after the test.
    monkeypatch.setattr(workflow, "make_verifier_agent_node", workflow.make_verifier_agent_node)
    worker.disable_verifier()
    node = workflow.make_verifier_agent_node("/nonexistent", None)
    update = asyncio.run(node({"agent_history": []}))
    assert "verification_report" not in update
    assert update["agent_history"][-1]["handoff"]["skipped"] is True


# --- live report -----------------------------------------------------------


def _write_live_run(
    root: Path,
    sha: str = "a" * 40,
    ablation: str = "none",
    repeats: int = 2,
    model: str = FAKE_MODEL,
    passed: Callable[[str, int], bool] | None = None,
) -> Path:
    mf = manifest.load_manifest()
    header = {
        "event": "live_header", "mode": "live", "label": "LIVE: test", "harness_version": "1",
        "fixture_revision": mf.fixture_revision, "manifest_sha256": "m" * 64, "fixtures_sha256": "f" * 64,
        "revision": {"requested": sha, "sha": sha, "tree_sha": "t", "dirty_src": False,
                     "app_source_sha256": "s" * 64, "origin": "git archive"},
        "provider": {"name": "openrouter", "base_url": live.OPENROUTER_BASE_URL, "key_source": "environment"},
        "model": {"id": model, "canonical_slug": None,
                  "pricing": {"prompt": "0.0000001", "completion": "0.0000005"}},
        "settings": live.pinned_settings("max", 16384), "pricing_pinned_at": "2026-12-08",
        "ablation": ablation, "repeats": repeats, "plan": [c["id"] for c in mf.cases], "max_usd": 5.0,
        "environment": {"machine": "x86_64", "cpu_count": 4, "python": "3.12", "platform": "test"},
        "invocation": "python -m bench live ...",
    }
    run = root / sha[:12] / ablation
    (run / "ledgers").mkdir(parents=True)
    for r in range(1, repeats + 1):
        for i, case in enumerate(mf.cases):
            ok = passed(case["id"], r) if passed else (i + r) % 3 != 0
            tokens = None if case["id"] == "edit-fix-add" else 100
            events = [
                header,
                {"event": "model_request", "request_id": "model-0001"},
                {"event": "model_result", "request_id": "model-0001", "outcome": "ok",
                 "usage": {"input_tokens": tokens, "output_tokens": tokens and 10, "reasoning_tokens": None},
                 "cost": {"billed_usd": None, "estimated_usd": tokens and 0.001}},
                {"event": "attempt_end", "case_id": case["id"], "category": case["category"], "repeat": r,
                 "status": "finished" if ok else "timeout", "passed": ok, "reasons": [], "checks": {},
                 "network_attempts": 0, "wall_seconds": 3.0},
            ]
            (run / "ledgers" / f"{case['id']}.r{r}.jsonl").write_text(
                "\n".join(json.dumps(e, sort_keys=True) for e in events) + "\n", encoding="utf-8"
            )
    return run


def test_live_report_is_deterministic_and_complete(tmp_path: Path) -> None:
    base = _write_live_run(tmp_path, sha="b" * 40)
    cur = _write_live_run(tmp_path, sha="c" * 40, passed=lambda cid, r: True)
    abl = _write_live_run(tmp_path, sha="c" * 40, ablation="verify-off")
    dirs = live_report.discover(tmp_path)
    assert dirs == sorted([base, cur, abl])
    first = live_report.render([live_report.load_run(d) for d in dirs])
    second = live_report.render([live_report.load_run(d) for d in reversed(dirs)])
    assert first == second
    assert "(out of 20)" in first and "(out of 4)" in first
    assert "| 1 | 20/20 |" in first
    assert "variance" in first and "variance n/a" not in first
    assert "Timed out:" in first and "`timeout`" in first
    assert "Tokens are unknown in total" in first
    assert "Estimated cost (not a bill): unknown in total" in first
    assert "bbbbbbb / none vs ccccccc / none" in first
    out = tmp_path / "RESULTS.md"
    argv = ["report", "--format", "markdown", "--live", *map(str, dirs), "--out", str(out)]
    assert bench_cli.main(argv) == 0
    assert out.read_text(encoding="utf-8") == first


def test_live_report_rejects_replay_only_ledgers(tmp_path: Path) -> None:
    run = tmp_path / "replay-run"
    shutil.copytree(BASELINE_RESULT.parent / "ledgers", run / "ledgers")
    with pytest.raises(live_report.LedgerRejected, match="not a live ledger"):
        live_report.load_run(run)
    assert bench_cli.main(["report", "--live", str(run), "--out", str(tmp_path / "r.md")]) == 2
    assert not (tmp_path / "r.md").exists()


def test_live_report_rejects_incomplete_ledgers(tmp_path: Path) -> None:
    run = _write_live_run(tmp_path)
    victim = run / "ledgers" / "retr-deep-line.r2.jsonl"
    lines = victim.read_text(encoding="utf-8").splitlines()
    victim.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    with pytest.raises(live_report.LedgerRejected, match="no attempt_end"):
        live_report.load_run(run)
    victim.unlink()
    with pytest.raises(live_report.LedgerRejected, match="incomplete run"):
        live_report.load_run(run)


def test_live_report_rejects_a_subset_unless_allowed(tmp_path: Path) -> None:
    run = _write_live_run(tmp_path, repeats=1)
    for path in (run / "ledgers").glob("edit-*.jsonl"):
        path.unlink()
    for path in (run / "ledgers").glob("*.jsonl"):
        records = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
        records[0]["plan"] = [c for c in records[0]["plan"] if not c.startswith("edit-")]
        path.write_text("\n".join(json.dumps(x, sort_keys=True) for x in records) + "\n", encoding="utf-8")
    with pytest.raises(live_report.LedgerRejected, match="not all 24"):
        live_report.load_run(run)
    assert live_report.load_run(run, allow_subset=True)["attempts"]


def test_live_report_rejects_incompatible_runs(tmp_path: Path) -> None:
    a = _write_live_run(tmp_path, sha="d" * 40)
    b = _write_live_run(tmp_path, sha="e" * 40, model="other/model")
    with pytest.raises(live_report.LedgerRejected, match="incompatible model"):
        live_report.render([live_report.load_run(a), live_report.load_run(b)])
    c = _write_live_run(tmp_path, sha="f" * 40, repeats=3)
    with pytest.raises(live_report.LedgerRejected, match="incompatible repeats"):
        live_report.render([live_report.load_run(a), live_report.load_run(c)])


def test_relay_error_detail_keeps_the_upstream_reason() -> None:
    body = {"error": {"message": "Provider returned error", "code": 400,
                      "metadata": {"provider_name": "P", "raw": "messages.3: empty text block"}}}
    detail = live._error_detail(body)
    assert "Provider returned error" in detail and "provider=P" in detail and "empty text block" in detail
    assert live._error_detail({}) == ""
