# Nakama-kun Retry and Replanning System

Nakama-kun implements a self-correcting feedback loop. When a task execution fails to meet quality standards, unit tests fail, or safety rules are violated, the system routes the state back through a planning or coding refinement cycle rather than aborting.

---

## 1. The Refinement Loop

The retry cycle is initiated by the [ReviewerAgent](file:///home/tankaizokuo/Code/Nakama-Kun/src/nakama_kun/agents/reviewer.py) and routed by conditional edges in the [StateGraph](file:///home/tankaizokuo/Code/Nakama-Kun/src/nakama_kun/orchestration/workflow.py):

```mermaid
graph TD
    Nodes[Node Execution: Coder / Test / Security] --> Verifier[VerifierAgent Node]
    Verifier --> QA[ReviewerAgent Node]
    QA -->|Evaluation| Decision{Approved?}
    Decision -->|Yes| Done[Final Response Node]
    Decision -->|No| BudgetCheck{Retry Count < 3?}
    BudgetCheck -->|No| Fail[Final Response - Failure State]
    BudgetCheck -->|Yes| RouteDecision{Route Target?}
    RouteDecision -->|Bugs / Test Failures| Coder[CoderAgent Node]
    RouteDecision -->|Structural / Plan Error| Planner[PlannerAgent Node]
    Planner --> Nodes
    Coder --> Nodes
```

---

## 2. Structured Retry Context: `RetryMemory`

During a retry, standard LLMs often repeat previous strategies if they do not know what went wrong. Nakama-kun solves this using a dedicated `RetryMemory` model stored in the state (refer to [state.py](file:///home/tankaizokuo/Code/Nakama-Kun/src/nakama_kun/orchestration/state.py)):

```python
class RetryMemory(TypedDict):
    completed_actions: list[str]
    failed_actions: list[str]
    failed_validations: list[str]
    reviewer_feedback: list[str]
    failed_attempt_signatures: list[str]
    failed_attempts: NotRequired[list[FailedAttempt]]          # typed, see section 3
    validation_failures: NotRequired[list[ValidationFailure]]  # typed failed validation commands
```

`FailedAttempt` and `ValidationFailure` live in [retry_inputs.py](../src/nakama_kun/orchestration/retry_inputs.py).

### Context preservation and formatting
When a transition to `planner` or `coder` is triggered on rejection:
1. `make_planner_agent_node` or `make_planner_node` scans all `tool_results` to extract:
   - **Completed Actions**: Tool invocations that succeeded, alongside their JSON arguments.
   - **Previous Failures**: Tool invocations that returned errors, including output/error snippets (truncated to `200` characters to optimize prompt budgets).
2. The node extracts **Failed Validations** by auditing the `verification_report`:
   - Expected required files that are missing.
   - Referenced files that do not exist.
   - Commands or unit tests that exited with non-zero codes, appending stdout/stderr snippet warnings (truncated to `200` characters).
3. It copies each failure's typed `FailedAttempt` (tool, normalized arguments, error, relevant-input fingerprints) and each failed validation command as a typed `ValidationFailure` (command, exit code, test counts, output snippet).
4. The node generates a **Failed Attempt Signature** (e.g. `write_file:{"path": "result.py", "content": "x = 42"}`) for each failed tool execution.

The active `PlannerAgent` renders its refinement prompt from this typed `retry_memory` (`render_retry_context` in `agents/planner.py`). It no longer re-parses the raw `tool_results` history. The free-text lists are used only when no typed entries exist. A sketch of the prompt:

```markdown
We previously attempted this, but the task was not fully successful and requires a revised plan.

### Reviewer Feedback
[REJECTED]
Test suite failed: NameError: name 'utils' is not defined.

### Completed Actions
- Tool 'write_file' succeeded with args: {"path": "src/module.py", ...}

### Previous Failures
- Tool 'run_command' failed with args: {"cmd": "pytest"}
  Output/Error: ...NameError: name 'utils' is not defined...

### Failed Validations
- Test runner command failed: 'pytest' (Exit code: 1)
```

---

## 3. Duplicate Prevention: Signatures Plus Relevant Inputs

A failed call is keyed on its normalized **Action Signature** (tool name plus canonical JSON arguments) *and* a content fingerprint of the workspace files it depends on. An identical call is blocked only while those files are unchanged. A real fix therefore re-enables the original validation command, and an unchanged repeat stays blocked.

How it works (`RetryGuard` in `orchestration/retry_inputs.py`, used by `CoderAgent` and the legacy executor node):

1. When a dispatched call fails, `record_failure` infers its **relevant inputs**:
   - paths in the arguments (`path`-like keys, tokens of `cmd`; a directory argument contributes its `.py` files);
   - workspace files named in the failure output (for example `tests/test_stats.py:5` in pytest output);
   - their bounded dependencies: workspace-local imports of Python files, and string literals that name an existing workspace file (`open('data.json')`).
   The closure stops at 64 files. Files outside the workspace and under `.git`, `.venv`, `__pycache__` and similar are ignored.
2. Each relevant file is hashed with `fingerprint_file` from the evidence module (the same SHA-256 the router uses for write snapshots). An absent file is recorded as `<absent>`, so creating it counts as a change.
3. The typed `FailedAttempt` is stored on the tool result (`failed_attempt`) and carried into `RetryMemory.failed_attempts`.
4. Before dispatching, the guard blocks the call if *any* earlier failure with the same signature sees the same fingerprints now. Reverting a file to content that already failed blocks the command again.

**Unknown dependency sets.** If nothing is inferred (an opaque command such as `make check` with no file names in its output), the dependency set is unknown. Then every file the agent wrote, taken from the router's `write_snapshot` evidence, counts as relevant: any agent edit re-enables the call, but an untouched workspace keeps it blocked.

**Known dependency sets.** Only the inferred files count. An unrelated edit (for example to `README.md`) does not re-enable a failed `pytest` run whose failing test and imports are unchanged.

**Limitations.** Inference is heuristic. A dependency reached only through dynamic imports, configuration files that are not named in the source, or non-Python test runners can be missed. In that case a real fix to the missed file leaves the command blocked, and the agent must change a known input or use a different command. Signatures carried in `failed_attempt_signatures` without a typed record (older state) stay blocked.

A blocked call never reaches the tool router. The agent receives a deterministic failure observation:
`Identical tool call already failed. WARNING: This action already failed. Choose a different strategy.`

The compiled-graph test `test_compiled_graph_reruns_same_validation_after_fix` (`tests/test_verification.py`) runs a fixture that fails `python -m pytest -q`, edits `stats.py`, and dispatches the identical command again, which passes.
