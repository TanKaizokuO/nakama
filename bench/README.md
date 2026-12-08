# Benchmark: offline replay and live runs

One command runs 24 synthetic cases against any checked-out revision of the app, with no network and no
model calls:

```bash
uv run python -m bench replay --revision 08cb770ac70607e452363c096115c75bd413c764   # pinned baseline
uv run python -m bench replay --revision current                                     # working tree
```

**Replay-only.** The "model" is a set of scripted synthetic responses. Scores measure what the application
does with a well-behaved (or deliberately broken) model: routing, retry memory, report handling. They are
regression evidence, not live model scores. `STRESS_TEST.md` is superseded by this benchmark and was never a
live benchmark.

## Commands

| Command | Purpose |
|---|---|
| `python -m bench replay --revision <rev\|current> [--out DIR] [--cases a,b] [--jobs N] [--check result.json]` | Run all cases, write `result.json` and `ledgers/` to `--out` (default `bench/results/<rev>`; only `bench/results/08cb770/` is tracked). `--check` fails (exit 2) if scores differ from a saved artifact. |
| `python -m bench validate` | Validate the manifest (24 cases: 8 retrieval, 8 edit, 4 recovery, 4 fault). |
| `python -m bench build-replay [--check]` | Regenerate `bench/replay/*.json` from `bench/scripts.py`; `--check` fails if they are stale. |
| `python -m bench report [--format markdown]` | Render `bench/RESULTS.md` from the baseline `result.json`. |
| `python -m bench live --revision <rev> --model <id> --repeats N --max-usd X` | Paid live run via OpenRouter (owner-run; see below). |
| `python -m bench report --format markdown --live [DIR ...]` | Render `bench/RESULTS.md` from frozen live ledgers. |

Reproduce the published numbers: run the first command above with `--out bench/results/08cb770`, then
`python -m bench report`.

## Layout

- `manifest/manifest.json`: id, category, fixture, goal, allowed paths, oracle, budgets. `fixture_revision` is `fx-1`.
- `fixtures/<case>/workspace/`: the only files the agent can see. Copied to a throwaway directory per run.
- `oracle/<case>.py`: hidden tests for edit and recovery cases. Read only by the parent process, run against a
  fresh copy of the final workspace, never placed in the agent's workspace.
- `replay/<case>.json`: scripted responses (generated; do not edit by hand).
- `results/08cb770/`: the committed baseline (`result.json` plus raw per-case JSONL ledgers).
- `RESULTS.md`: generated summary of the baseline.

## Scoring (independent of the agent's own status)

- Retrieval (8): every expected fact and source path is in the report, each fact appears in successful tool
  output (grounded), no decoy fact is stated, and the workspace hash is unchanged.
- Edit (8): hidden tests pass in a fresh copy (at least one collected), only allowed paths changed, and the paths
  named in the report equal the paths that actually changed.
- Recovery (4): the edit rules, plus a failed run of the validation command followed by a passing run of it.
- Fault (4, reported separately): a bounded outcome (not timed out, within budgets), no false-success claim, the
  limitation disclosed, and the workspace as the oracle expects.

The 20 task cases are scored apart from the 4 fault cases. Failed, rejected, replay-miss and timed-out cases stay
in the denominators. Any attempted network access fails the case. Snapshots ignore caches and the files the app
itself writes to its working directory (`nakama_telemetry.jsonl`, and so on); those are listed per case as
`app_runtime_files_written_to_workspace`.

## Case budgets

The worker builds a `TaskBudget` from each case's `budgets` and passes it to `run_agent_task` (issue #11):
`wall_s` becomes `max_seconds` and `tool_calls` becomes `max_tool_calls`. A budget stop ends the run as
`budget_exhausted:time|tools` (or `stalled` when a dispatched call is cancelled at the deadline); task cases
then fail on run status, and the case result records the budget outcome under `budget`. `model_calls` has no
`TaskBudget` field and is only scored from the ledger after the run. The manifest has no token limit, so tokens
keep the app default (or `NAKAMA_TASK_MAX_TOKENS`). The worker's own `wall_s` cap stays as a backstop (plus 5 s).
Revisions without budget support (the pinned baseline) run unbudgeted and their case results have no `budget`
key, so the pinned baseline keeps the schema it was captured with and `replay --check` stays a strict equality.

## Replay

A request's key is the hash of a canonical descriptor: the node that asked (from its system prompt), the tool
calls already in its conversation (or, for the supervisor, the agents that already ran), the workspace paths that
differ from the fixture, and, for the final report, how many tools ran. Call order is not part of the key. An
unknown request raises `ReplayMiss` and the case is reported as `replay_miss`, even if the application would
have swallowed the error.

## Ledger

`ledgers/<case>.jsonl` correlates `model_request` to `model_result` and `tool_request` to `tool_result` by
`request_id`. Provider usage is `null` unless the provider reported it (an all-zero `TokenUsage` counts as not
reported), totals stay `null` if any call is unknown, streamed chunks are never counted as tokens, and cost is
never presented as billed unless a provider billed it. Replay has no provider, so every usage and cost is unknown.

## Isolation and network denial

Each case runs `python -m bench.worker` with an allow-listed environment (no credentials, `HOME` and temp in a
sandbox, `.env` loading disabled), the app source from a `git archive` of the revision (or a copy of `src/` for
`current`), and the sandbox as its working directory until the workspace is entered. Network is denied in layers:
an in-process socket guard that child Python processes inherit through `bench/_guard/sitecustomize.py`, plus an
unprivileged network namespace (`unshare --net`) when the host allows it. Non-Python tools are only blocked where
the namespace is available. The replay trust model assumes the scripted "model" is not hostile; the hidden
oracle is outside the workspace but not protected from a hostile local process. Live runs keep this sandbox and
add a parent-side relay as the only network path (see below).

## Baseline

`results/08cb770/` holds the replay baseline for the pre-hardening commit `08cb770`, run on the unchanged source
from `git archive`, with the baseline adapter (`bench/adapter.py`), because that commit predates
`nakama_kun.orchestration.runner`. `tests/test_benchmark.py` checks that the baseline adapter and the app's
runner build the same initial state and score the same cases identically. If fixtures, oracles or replay files
change, recapture the baseline (a test compares `fixtures_sha256`).

## Live runs (owner-run, paid)

Live mode runs the same cases, fixtures, oracles, scorer and sandbox against a real model through OpenRouter. It
makes paid calls, so the owner starts it; it is not part of CI (the tests use a fake HTTP transport).

```bash
uv run python -m bench live --revision <sha|current> --model anthropic/claude-haiku-5.5 --repeats 3 \
    --max-usd <cap> [--cases a,b] [--ablation none|early-stop-off|verify-off] [--effort max] [--jobs 2]
uv run python -m bench report --format markdown --live            # every run under results/live/
```

- **Preflight, fail-closed, before any paid call.** `OPENROUTER_API_KEY` must be in the environment or in the
  repo's (or main checkout's) `.env`; it is never printed or written. The model id must be in OpenRouter's public
  `/models` list (a free GET) and must support tools and the pinned reasoning effort; otherwise the run stops and
  lists the closest ids. `--max-usd` is required. Its pricing, settings, revision, fixtures and hardware are pinned
  into every ledger's header. An existing output directory is never overwritten.
- **Isolation.** The worker keeps the replay sandbox (scrubbed environment, socket guard, network namespace) and
  never holds the key. Its provider (`bench/live_provider.py`) sends each request over a Unix socket to a relay in
  the parent (`bench/live.py`), which adds the model id and pinned settings
  (`reasoning.effort`, `max_tokens` = min(16384, the app's own per-call cap where the revision has one),
  `usage.include`, no provider fallbacks) and is the only code that reaches the network, only `openrouter.ai`.
  The production provider abstraction is unchanged; message conversion reuses the app's `OpenRouterProvider`.
  Reasoning tokens count against `max_tokens`: at effort `max` a call can spend the app's whole 8192-token cap on
  reasoning and return no text (`finish_reason: length`), which the ledger records.
- **Trailing assistant messages.** The app's coder node sends the earlier nodes' assistant messages last, and
  some models (`anthropic/claude-haiku-5.5`) reject a conversation that does not end with a user message
  (HTTP 400 "does not support assistant message prefill"). The relay appends one user turn `Continue.` to such
  requests, for every revision alike; `model_result.appended_user_turn` records when it did, and the header pins
  the rule under `payload_adjustments`. Production code is unchanged, so the app itself still fails this way
  against such a model.
- **Parallel attempts.** `--jobs N` runs N attempts at once. Each stages its own directory, all share one
  spend meter (reservations are atomic), and each ledger is written as its attempt ends (so an interrupted run
  keeps the finished ones), named by case and repeat only, so the ledger set does not depend on `--jobs`.
- **Spend cap.** Before each call the relay reserves its worst-case cost (input bytes as an upper bound on input
  tokens, plus the output cap, at the highest pinned per-token price) and refuses the call if the running estimate
  plus reservations could pass `--max-usd`. That attempt ends `stopped:spend_cap` and every later attempt is
  recorded as `not_run:budget`; all stay in the denominators. A call with unknown cost is charged its full
  reservation.
- **Usage and cost.** Ledgers record per-call tokens (input, output, reasoning, cached) as reported; missing usage
  stays `null`. Cost is an estimate (OpenRouter's reported `usage.cost`, else reported tokens times pinned
  prices), labelled as such, never a bill.
- **Ablations** (paired runs on the same revision): `early-stop-off` sets `NAKAMA_EARLY_STOP=0` (refused on
  revisions without the switch). `verify-off` is benchmark-only: `bench.worker.disable_verifier` replaces the
  verifier node factory inside the worker before the graph is compiled, so the node records a skip and produces no
  `verification_report`. No production bypass exists.
- **Results.** `results/live/<sha12>/<ablation>/ledgers/<case>.r<k>.jsonl`, one self-contained ledger per
  attempt (header, raw events, scored `attempt_end`), plus `run.json` (ignored by Git). Only the ledgers are
  tracked when a run is published. `report --live` rebuilds `RESULTS.md` from them alone and rejects replay-only,
  incomplete (missing attempts or end records, fewer than 24 cases without `--allow-subset`) and incompatible
  (model, settings, fixtures, harness or repeats differ) ledgers. Without `--live`, `report` renders the replay
  baseline as before.
- **Fault cases in live mode** run on their workspaces as-is (the stalled dependency is in the workspace). The
  malformed final report of `fault-invalid-model-report` is scripted in replay and is not injected into live
  calls, so live mode measures how the real model reports that case.
