# Nakama-kun Memory and Experience Persistence System

Nakama-kun integrates a local, persistent memory system. It captures successes, failures, and user choices from previous tasks, feeding them back into the Planner Agent's context to guide future decisions.

---

## 1. Persistence Layer Architecture

Memory is backed by a local SQLite database (`nakama_memory.db`) managed via `SQLiteMemoryStore` (refer to [sqlite_store.py](file:///home/tankaizokuo/Code/Nakama-Kun/src/nakama_kun/memory/sqlite_store.py)):

```mermaid
erDiagram
    SUCCESSFUL_TASKS {
        int id PK
        text goal
        text plan_summary
        text files_changed "JSON list"
        text tools_used "JSON list"
        text outcome
        text timestamp
        int success_frequency
    }

    FAILURE_RECORDS {
        int id PK
        text goal
        text attempted_actions "JSON list"
        text failure_type
        text failure_message
        text resolution
        text timestamp
        int failure_frequency
    }

    USER_PREFERENCES {
        text key PK
        text value
        real confidence
        text source
        text updated_at
    }
```

---

## 2. Session and Long-Term Memory Lifecycle

1. **Short-Term/Session Memory**: Tracks conversation message nodes inside `AgentState.messages`. When running REPL modes (Ask, Plan), previous conversation messages are fetched and appended to pre-warm the LLM context.
2. **Experience Logging**:
   - **On Approval**: If the `ReviewerAgent` approves the task, `MemoryManager.save_successful_task()` writes the goal, plan summary, tool history, and changed files to the database.
   - **On Rejection**: If the Reviewer rejects the task (e.g. missing artifacts, test failures), the manager saves a `FailureRecord` detailing the attempts, failure type, resolution strategy, and counts.
3. **User Preferences**: Dynamic keys extracted or specified by the user.

---

## 3. Experience Injection in Planning

When the `PlannerAgent` decomposes a new goal:
1. **Semantic Querying**: The `ExperienceRetriever` matches the user's current goal against the stored SQLite successes and failures (refer to [planner.py](file:///home/tankaizokuo/Code/Nakama-Kun/src/nakama_kun/agents/planner.py)).
2. **Context Compilation**:
   - Matches are processed by `ExperienceAwarePlanner` to format a `Past Experiences` prompt context block.
   - It lists successful plans that solved similar goals.
   - It builds a **Failure Prevention Guidance** checklist indicating similar attempts that failed, their error messages, and what resolutions worked.
3. **LLM Conditioning**: The prompt is appended to the system prompt of the `PlannerAgent`, allowing it to reuse successful patterns and avoid repeating past failure strategies.

---

## 4. Verified outcomes, workspace scope, retention and the recall metric

**What is persisted.** One success record per run, written by the final response node from the same immutable
`EvidenceSnapshot` that decided the run's status. A record is written only when the status is `done`, the task
is a modifying task, and at least one changed file was observed on disk. `failed` and `incomplete` runs write
nothing, reviewer approval alone writes nothing, and with `MEMORY_ENABLED=false` nothing is created. The record
holds the goal (truncated to 500 characters, needed to match later goals), a plan summary (300 characters), the
observed changed paths, the tools that succeeded, and a one-line evidence summary such as
`completed; 2 file(s) changed; latest validation passed (exit 0)`. It never holds file contents, tool output or
model prose. Repeating an identical goal and outcome raises that record's frequency instead of adding a row.
Failure records written by the legacy reviewer path are unchanged. Read-only (retrieval) runs are not persisted.

**Workspace scope.** Every success and failure row and every vector document carries an opaque `workspace_id`
(a truncated SHA-256 of the resolved workspace path; the path itself is not stored). Retrieval filters on it in
both stores, the in-process cache is keyed by `(workspace_id, goal)`, and index rebuilds only touch the current
workspace. Rows written before this change have an empty `workspace_id` and are never returned for any
workspace; there is no automatic backfill. User preferences are still global to the database. The planner is
given the graph's `workspace_root`, so writer and reader resolve the same workspace.

**Retention.** One policy applies to both stores, by the same record IDs (`memory/models.py:record_id`), after
each save (`MemoryManager.apply_retention`):

| Setting | Default | Meaning |
|---|---|---|
| `MEMORY_RETENTION_DAYS` | 90 | Records older than this are deleted from SQLite and the vector store (0 = keep). |
| `MEMORY_MAX_RECORDS` | 500 | Newest N per kind and workspace are kept in both stores (0 = no cap). |
| `MEMORY_CACHE_MAX_ENTRIES` | 128 | LRU bound on the in-process retrieval cache. |

Retrieval also skips records past the age limit even before a purge runs. A purge only deletes the current
workspace's records. Rollback: set both retention values to 0 to stop deleting; no data is purged without a save.

**Metric.** `uv run python -m nakama_kun.memory.recall_eval [--k 3]` writes 8 labeled synthetic outcomes in one
session and queries them from a fresh retriever (new objects, empty cache, same files). It prints
`cross-session top-K retrieval: HITS/TOTAL labeled queries hit (...)`; a hit means the labeled outcome is in the
top K results. K and the denominator are always printed. It runs offline with a deterministic hashing embedding in
a throwaway directory (no home directory, no real memory database, no model download). It measures this tiny
synthetic set only. It is not a quality target and says nothing about real user goals.
