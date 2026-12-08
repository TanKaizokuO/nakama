# Offline replay benchmark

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
| `python -m bench report` | Render `bench/RESULTS.md` from the baseline `result.json`. |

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
Revisions without budget support (the pinned baseline) run unbudgeted, with `budget: null`.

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
oracle is outside the workspace but not protected from a hostile local process. Live runs need stronger isolation
and are out of scope here.

## Baseline

`results/08cb770/` holds the replay baseline for the pre-hardening commit `08cb770`, run on the unchanged source
from `git archive`, with the baseline adapter (`bench/adapter.py`), because that commit predates
`nakama_kun.orchestration.runner`. `tests/test_benchmark.py` checks that the baseline adapter and the app's
runner build the same initial state and score the same cases identically. If fixtures, oracles or replay files
change, recapture the baseline (a test compares `fixtures_sha256`).

## Deferred: live runs

Live measurement (a pinned Haiku model, at least three runs per case, paired comparisons) is a separate gate
owned by the owner and is **not implemented**. `python -m bench live` exists only as a refusal so it cannot start
by accident. The command shape reserved for it is
`uv run python -m bench live --revision <sha> --model <model-id> --repeats 3`; it will need provider credentials
supplied by the owner, a spending cap, and stronger process isolation before it is built.
