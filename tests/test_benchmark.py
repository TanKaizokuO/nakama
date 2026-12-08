"""Tests for the offline replay benchmark in ``bench/``."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bench import adapter as baseline_adapter
from bench import canon, ledger, manifest, runner, scoring, scripts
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
    assert result["budget"] is None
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
        case.pop("budget")  # the baseline adapter predates task budgets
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
