# Nakama-kun hardening and evaluation plan

Status: draft · Written: 2026-12-07 · Baseline: `main` @ `08cb770`

Related: [`docs/PROJECT_ROADMAP.md`](docs/PROJECT_ROADMAP.md) is the feature roadmap (phases 11-15). This plan is a separate track. Task budgets (H2.4) overlap roadmap phase 14.

## 1. Goal

Make every headline claim in `README.md` provable by a test or a reproducible measurement, close the security gaps that stand in the way, and publish benchmark numbers anyone can rerun.

Non-goals: new roadmap features (voice streaming, browser automation, database scaling), UI work, changes to the provider abstraction.

## 2. Baseline

Measured 2026-12-07 on a clean copy of `08cb770` (Linux, Python 3.12, `uv`).

| Check | Result |
|---|---|
| Bare `pytest` | Aborts at collection. `tests/Test1/test_calculator.py` and `tests/Test2/test_calculator.py` share a module name. CI hides this with `--ignore=tests/Test1 --ignore=tests/Test2`. |
| `pytest` with those two ignored, 60 s per-test timeout | 513 passed, 1 failed, 178 s, 430 warnings |
| The failure | `tests/test_retrieval_testing_agents.py::test_retriever_agent_execution` runs past 60 s. With coverage on and no timeout, the suite had not finished after 10 min. |
| Slowest passing tests | 26 s `test_planner_agent_run`, 22 s `test_planner_agent_plan_creation`, 9 s `test_supervisor_dynamic_routing_and_workflow` |
| `ruff check` (rules in `pyproject.toml`) | 309 findings, 249 auto-fixable, 11 undefined names (F821) |
| `mypy src` (strict) | 93 errors in 28 files, including `telegram/handlers.py:201,208,290,297` reading an exception variable after its `except` block |
| CI gates | Tests, `ruff check .` and `mypy src bench` are all blocking steps in `.github/workflows/ci.yml`; none sets `continue-on-error`. |
| Coverage | Not measured yet |
| Tracked runtime artifacts | About 27 MB: `.rag/`, `.nakama_rag/chroma.sqlite3`, `nakama_telemetry.jsonl`, `deepfake_full_text.txt`, `analysis_report_C-Learn.md` |

`STRESS_TEST.md` is not a usable result. It reports 50 blocked mutations although only 5 of its 50 tasks were mutation attempts, and every category averages 1.0 tool calls while the overall average is 1.90 (95 calls over 50 tasks). The regression test behind it uses scripted replies and fake tools (`tests/test_retrieval_regression_suite.py:136-158`). H3 replaces it.

## 3. README claims against current evidence

Source references are `src/nakama_kun/...` and come from an audit of `08cb770`. Re-verify each reference before editing, because line numbers drift.

| Claim | What exists today | Gap | Task |
|---|---|---|---|
| Every write and command output is cross-checked against the workspace | `agents/verifier.py:54-75`, tests in `tests/test_verification.py` | The supervisor can finish without the Verifier (`orchestration/workflow.py:25-39,236-264`). The Verifier passes an empty baseline for every `write_file`. A reviewer approval can override failed evidence (`agents/reviewer.py:162-185`). | H2.1 |
| Final reports use observed files and parsed test results | `orchestration/nodes.py:1650-1815`, `tests/test_reporting_grounding.py` | The final node falls back to tool-reported writes without checking disk, accepts any model prose, and always returns `done`. Evidence is held in public mutable lists (`orchestration/evidence.py:170-202`). | H2.2 |
| Early-stop after the goal is met | `agents/coder.py:306-327`, `tests/test_early_stop.py` | The active graph does not check `goal_satisfied` when control returns to the Supervisor. The detector accepts any non-empty listing or read (`orchestration/goal_satisfaction.py:193-273`). Modification goals are excluded. | H2.3 |
| Failures stay in memory so the planner stops repeating them | `orchestration/nodes.py:1355-1445`, `tests/test_retry_learning.py` | The Coder can block the identical test command after a fix. The active planner prompts with raw history, not the typed retry memory. | H2.5 |
| Supervisor dispatches six agents concurrently | `orchestration/workflow.py:64-94` | No test observes overlapping specialists. Parallel branches write the same unreduced state keys (`agents/base.py:88-128`, `orchestration/state.py:82-95`). | H2.6 |
| Long-term memory drives planning | `agents/planner.py:96-133` reads memories | The outcome writer sits in the inactive reviewer factory, so new outcomes are not stored from active runs. | H2.7 (optional) |
| MCP tool discovery | `mcp/manager.py:159-231`, mocked tests | No real stdio lifecycle test. Only stdio transport exists. | H2.8 (optional) |

## 4. Working rules

- One branch per task: `hardening/<task-id>`. One owner per file set. Small pull requests.
- Every behavior change ships with a test that fails before the change and passes after it.
- Tests and benchmarks never touch the working tree, the user's home directory, `nakama_memory.db` or `nakama_telemetry.jsonl`. They use temporary directories.
- No secret values in commits, logs or reports. Scan results record file and kind only.
- Estimates are rough engineer-hours taken from the audit.
- Every `path:line` reference in this plan comes from the audit of `08cb770` and was not re-checked line by line. Open the cited lines and confirm the problem before changing anything.

## 5. Order of work

```mermaid
flowchart LR
  H0[H0 trustworthy suite] --> H3a[H3 harness + baseline run on 08cb770]
  H0 --> H1[H1 hygiene and security]
  H3a --> H2[H2 make claims true]
  H1 --> H3b[H3 final run + RESULTS.md]
  H2 --> H3b
```

The baseline benchmark runs on the unmodified commit before H1 and H2 land, so the final report can show a before and after.

## 6. H0: make the test suite trustworthy (11-20 h)

- [ ] **H0.1 Bare `pytest` works (0.5 h).** Check that no test references `tests/Test1` or `tests/Test2`, then `git mv` both to `examples/`. Set `testpaths = ["tests"]` in `pyproject.toml` and drop the `--ignore` flags from CI. Acceptance: `uv run pytest -q` collects without errors on a fresh clone.
- [ ] **H0.2 Per-test timeout and the hang (1-3 h).** Add `pytest-timeout` (60 s default). [INFERENCE] `RetrieverAgent.run` builds a `RepositoryKnowledgeService` over `workspace_root` (`agents/retriever.py:37-48`), and tests pass `workspace_root="/tmp"` (`tests/test_retrieval_testing_agents.py:30,191`, `tests/test_multi_agent.py:120,180`), so the scan walks all of `/tmp`. Replace those with `tmp_path`, then time the test to confirm. Investigate the 26 s and 22 s planner tests the same way. Acceptance: no test above 10 s unless marked `slow`.
- [ ] **H0.3 Isolate test state (2-3 h).** `tests/conftest.py` resets only the MCP registry, and `tests/test_telemetry.py:7-9` uses the real working directory while `utils/telemetry.py:700-706` appends there. Add an autouse fixture that moves telemetry, memory and RAG directories into `tmp_path`. Add a CI step that fails if `git status --porcelain` is non-empty after the suite.
- [ ] **H0.4 Ruff clean and blocking (2-4 h).** Run `ruff check --fix`, then fix by hand the 11 F821 undefined names (check each is a real bug), then remove `continue-on-error` from the ruff step.
- [ ] **H0.5 mypy strict clean and blocking (4-8 h).** Fix the 93 errors module by module, starting with the `exc` bug in `telegram/handlers.py`. If a module cannot be fixed in this phase, add a per-module override listed in `pyproject.toml` with a reason, and keep the CI step blocking.
- [ ] **H0.6 Measure coverage (1 h).** Record `pytest --cov=src/nakama_kun` once H0.2 lets the suite finish. Publish the number. After that, set a CI floor one point under it.
- [ ] **H0.7 Warning noise (1 h, optional).** Replace `datetime.utcnow()`, move `@app.on_event("startup")` (`web/app.py:52`) to a lifespan handler.

**Exit gate:** on a fresh clone, `uv sync --group dev && uv run pytest -q` passes, `ruff check .` and `mypy src` are blocking in CI, the working tree is unchanged after the run, and a coverage figure is recorded.

## 7. H1: repository hygiene and security (32-48 h)

- [ ] **H1.1 Untrack runtime artifacts (4-8 h).** Review the tracked files privately first: telemetry logs user queries, and the RAG index embeds documents. Then `git rm --cached` them, add `.rag/` and `nakama_telemetry.jsonl` to `.gitignore` (the existing `.nakama_rag/` rule does not untrack files already committed), and run a secret scanner over the full history. Add a CI check that fails on tracked files over 1 MB or matching the runtime patterns. **Decision needed:** if any file holds private data, purging it from clones needs a history rewrite (`git filter-repo` plus force-push).
- [ ] **H1.2 Search cannot escape the workspace (4-6 h).** `tools/core/search_files.py:77-100` validates the start directory, then reads every file `rglob` finds without resolving it, so a symlink inside the workspace can expose outside files. Resolve each file and apply `assert_within_workspace` (or skip symlinks). Audit every other tool that walks directories (`rglob`, `os.walk`, `glob`). Tests: symlinked file, symlinked directory, `..`, absolute path.
- [ ] **H1.3 Shell command policy (12-16 h).** `tools/core/run_command.py:43-62` runs `subprocess.run(shell=True)` inside an async tool with no allow or deny list, and `cwd` is not a sandbox. Output is truncated only after it is fully captured. Change: (a) classify commands as allowed, needs approval, or denied (destructive patterns, `sudo`, pipes into a shell, writes outside the workspace); in non-interactive modes, approval-required means denied; (b) run with `asyncio.create_subprocess_shell`, cap bytes while reading, and kill the process group on timeout; (c) pass a scrubbed environment so API keys are not inherited; (d) write `docs/SECURITY.md` stating the real trust boundary. Acceptance: an adversarial corpus of at least 25 commands behaves per policy, and a timed-out command leaves no child processes.
- [ ] **H1.4 Writes fail closed (2 h).** `tools/core/write_file.py:53-71` bypasses confirmation if either safety dependency is missing. Make it refuse instead.
- [ ] **H1.5 Telegram authorization by sender (4-6 h).** `telegram/handlers.py:23-32` checks `chat.id` only, and the allowed set defaults to empty (`config/telegram.py:24-26`). [INFERENCE] any member of an allowed group can then issue commands. Require `effective_user.id` in an allowed-users setting as well. Tests: group chat, missing user, unauthorized sender.
- [ ] **H1.6 Web session hardening (6-10 h).** The startup token is accepted in the query string (`web/auth.py:9-14,22-43`), printed in the launch URL, and kept in `localStorage` (`web/static/app.js:22-34`). CORS is `*` with credentials (`web/app.py:42-49`). Change: accept the token by header only or exchange it for an HttpOnly, SameSite cookie; restrict origins to the bound host; check the Origin header on WebSocket connections; compare tokens in constant time. Tests: unauthorized, cross-origin, WebSocket.

**Exit gate:** none of the listed artifacts is tracked, the secret scan is clean, `tests/security/` holds the adversarial cases and passes, and `docs/SECURITY.md` exists.

## 8. H2: make the claims true (35-52 h, plus optional items)

- [ ] **H2.1 Verification gate for modifying tasks (10-14 h).** A modifying task counts as successful only with: a before and after workspace snapshot for each write; every required path present and changed; a completed test run with at least one test collected, when tests were requested or exist; and the process exit status kept as authoritative over parsed text. Refs: `orchestration/workflow.py:236-264`, `agents/reviewer.py:162-185`, `orchestration/verification.py:526-545,602-639`, `orchestration/test_parser.py:70-79,136-148`. Tests: missing artifact, failing tests, "no tests ran", overwrite of an existing file.
- [ ] **H2.2 Report rendered from evidence (6-10 h).** Outcome, changed paths and the latest test result come from an immutable evidence snapshot. Model prose is allowed only as commentary, clearly separated. Status is derived from evidence, not hard-coded to `done`. Refs: `orchestration/nodes.py:1650-1704,1775-1815`, `orchestration/evidence.py:170-202`. Test: the report matches disk and test truth in a compiled-graph run.
- [ ] **H2.3 Early-stop that matches the target (5-8 h).** Require evidence for the requested target, then take a deterministic edge to the final response in the active graph. An empty retrieval package must not auto-approve (`orchestration/nodes.py:1569-1593`). Tests: wrong target, multiple targets.
- [ ] **H2.4 Task budgets (8-12 h).** Carry one wall-clock, token and tool-call budget through `AgentState` and enforce it at model and tool boundaries (`tools/router.py:243-253`, `mcp/client.py:48-91`, `ai/providers/openrouter_provider.py`). Record distinct outcomes for budget exceeded and timeout. Tests: a stalled tool and a stalled provider.
- [ ] **H2.5 Retry memory that sees workspace changes (5-8 h).** Key a failure on the command plus a hash of the relevant files, so the identical command can rerun after an edit. Pass typed failure and validation context to the active planner (`agents/coder.py:144-156,250-285`, `agents/planner.py:135-169`). Test, on the compiled graph: fail, edit, rerun the same command, pass.
- [ ] **H2.6 Concurrency: prove it or reword it (0.5 h or 8-12 h).** Option A: serialize write and verify stages, allow read-only fan-out with per-agent state deltas and an explicit join, and test overlapping runs. Option B: change the README to say sequential dispatch. **Decision needed.**
- [ ] **H2.7 Long-term memory wiring (10-14 h, optional).** Persist verified outcomes from the active run, bound and scope the cache, and apply matching retention to SQLite and the vector store. Metric: cross-session top-k hit rate. Skip it and narrow the README if it is not wanted.
- [ ] **H2.8 MCP over real stdio (5-8 h, optional).** Add a fixture server and test discovery, namespacing, invocation, timeout and reconnect. Say "configured stdio servers" in the README, not "any MCP server".

**Exit gate:** every row in section 3 has a compiled-graph test, or the README wording is narrowed to what is proven.

## 9. H3: benchmark (10-15 h, plus run time and model cost)

**Runner.** Extract a one-shot, UI-free runner from `modes/agent_mode.py:236-242,342-398,686-733`, since `main.py:68-102` has no single-shot agent command. Its output is structured: status, final report, evidence snapshot, metrics.

**Tasks.** A versioned manifest in `bench/manifest/`, each entry with: id, category, fixture revision, goal, allowed paths, oracle, budgets. Fixtures are small deterministic repositories in `bench/fixtures/`. Hidden tests live outside the agent-visible workspace.

| Category | Cases | Pass rule |
|---|---:|---|
| Retrieval | 8 | Expected facts and source paths match the fixture, and the workspace hash is unchanged. Includes wrong-target and multi-target cases. |
| Edits | 8 | Hidden tests pass in a fresh copy, only allowed paths changed, and the reported paths equal the observed paths. |
| Recovery | 4 | Same oracle as edits, and a required first failure is observed before the original validation passes. |
| Fault handling (reported separately) | 4 | Missing target, no tests collected, stalled dependency, invalid model report. Expected result is a bounded failure or grounded fallback, never a false success. |

**Scoring.** An independent scorer judges the workspace and the answer, not the agent's own status. Telemetry is not the ledger: `success` defaults to true and is emitted even after an exception (`utils/telemetry.py:255-267`, `modes/agent_mode.py:726-733,796-799`), streamed "tokens" count chunks, and log-write failures are silent. The runner writes its own JSONL ledger per run: model calls with provider-reported input and output tokens, tool calls requested, blocked and dispatched, wall time, and cost (billed if the provider reports it, otherwise a dated tariff estimate labeled as such).

**Determinism.** Record and replay model responses keyed on node plus canonical request, not call order, so CI can run the suite without network. Published numbers come from live runs, with the model and settings pinned and each task run at least three times to show variance.

**Reporting.** `bench/RESULTS.md` is generated by the runner and states: commit SHA, model, hardware, fixture revision, passes out of 20 with per-category counts, the four fault cases separately, failures and timeouts inside the denominators, missing usage disclosed rather than counted as zero, and paired comparisons for early-stop on versus off and the verification gate on versus off. The baseline run on `08cb770` is kept for the before and after. Delete `STRESS_TEST.md` or replace it with the generated output.

**Exit gate:** one command reproduces `bench/RESULTS.md`, and replay mode runs in CI.

## 10. Effort

| Scope | Hours |
|---|---|
| Measure and clean: H0 core (H0.1-H0.6), H1.1, H1.2, H1.5, H3 | 33-55 |
| Add the claims that matter most: H2.1, H2.2 | +16-24 |
| Full plan without optional items (H0-H3, H2.6 option A) | 90-135 |
| Optional: H2.7, H2.8 | +15-22 |

## 11. Decisions needed from the owner

1. Rewrite git history to purge tracked artifacts (force-push, breaks existing clones), or only untrack them going forward.
2. Model, provider and spending cap for live benchmark runs.
3. Concurrency (H2.6): fix it or reword the README.
4. Shell policy in non-interactive modes (Telegram, web): deny by default or ask through a side channel.
5. Whether long-term memory and MCP claims stay in the README (H2.7, H2.8) or get narrowed.

## 12. Audit limits

- Findings come from reading source at `08cb770`, not from exhaustive review. The secret scan was pattern-based and found no obvious provider keys, Telegram tokens or private keys. It is not a full audit.
- Marked [INFERENCE]: the hang cause (H0.2), Telegram group exposure (H1.5), and the concurrency races (H2.6). Reproduce each before fixing.
- No live security probes were run.
