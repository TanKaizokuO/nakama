# Nakama-kun 🤖

> **Your nakama in the terminal** — A verification-driven, terminal-first autonomous AI coding agent that plans, executes, validates, reviews, learns from failures, and reports only grounded results.

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg?style=flat-square&logo=python)](https://www.python.org)
[![Managed by uv](https://img.shields.io/badge/managed%20by-uv-purple.svg?style=flat-square&logo=visual-studio-code)](https://docs.astral.sh/uv/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-green.svg?style=flat-square)](LICENSE)
[![Framework: LangGraph](https://img.shields.io/badge/framework-LangGraph-orange.svg?style=flat-square)](https://github.com/langchain-ai/langgraph)
[![CLI: Typer](https://img.shields.io/badge/cli-Typer-9cf.svg?style=flat-square)](https://typer.tiangolo.com)
[![Version: 0.4.0](https://img.shields.io/badge/version-0.4.0-brightgreen.svg?style=flat-square)](pyproject.toml)

---

## 📖 Overview

**Nakama-kun** (meaning *companion* or *colleague* in Japanese) is an OpenClaw-inspired autonomous AI assistant optimized for the developer terminal. Unlike generic LLM wrappers, Nakama-kun is built from the ground up on the principle of **verification-driven execution**. It doesn't just run tools and hope for the best; it systematically validates its work, reviews implementation quality, catches safety violations, dynamically learns from errors in-memory, and provides fully-grounded RAG/evidence reports.

```
┌────────────────────────────────────────────────────────────────────────┐
│                                                                        │
│   [PLAN] ──> [EXECUTE] ──> [VERIFY] ──> [REVIEW] ──> [GROUNDED REPORT] │
│                 │              │            │                          │
│                 └──────────────┴────────────┴─ (Re-Plan on Failures)   │
│                                                                        │
└────────────────────────────────────────────────────────────────────────┘
```

---

## 🌟 Key Features & Differentiators

*   🛡️ **Verification-Driven Execution**: Every single file modification, file creation, or command output is cross-checked against the workspace. It parses test logs (e.g. `pytest`) to verify functionality before proceeding.
*   🧠 **In-Memory Retry System**: Remembers tool failures, validation errors, and syntax issues in the current execution loop, feeding typed failure and validation context to the planner. An identical failed call is blocked until one of its relevant workspace files changes, so a real fix can rerun the original validation command.
*   🔒 **Retrieval Safety Guard**: Intelligently locks workspace mutations when executing pure search or retrieval tasks, ensuring zero unintended file modifications or environment writes.
*   🔍 **Immutable Evidence Store**: Collects read segments, written contents, command outputs, and directory trees, ensuring the final output is grounded strictly in evidence to eradicate hallucinations.
*   ⚡ **Early-Stop Execution**: For retrieval tasks that name concrete targets (files, directories, program versions), stops once successful tool evidence covers every requested target, then takes a deterministic edge to the final report. Wrong, partial or empty evidence never ends a task as success, and modifying tasks never early-stop.
*   🔍 **Workspace Understanding**: Automatically scans repository structures, extracts code symbols (classes, functions, methods, imports) via AST parsing, models dependencies using directed graphs, and runs change impact analysis.
*   🧠 **Long-Term Memory**: Semantically indexes goals, failures, resolutions, and preferences using SQLite and ChromaDB. It retrieves past experiences to drive planning, guide failure prevention, and enforce custom formatting/testing rules.
*   🤖 **Multi-Agent Architecture**: A `SupervisorAgent` dynamically decomposes goals and dispatches specialized agents (Coder, Tester, Security, Retriever, Reviewer, Verifier) concurrently, with telemetry and fallback scheduling.
*   🔌 **MCP Integration**: Connects to configured stdio Model Context Protocol (MCP) servers at startup, discovers their tools, renames name conflicts, and injects them into the agent's tool registry. Other transports (HTTP/SSE) are not supported.
*   🎙️ **Voice Mode**: Hands-free voice interaction powered by Whisper (STT) and ElevenLabs (TTS), routing spoken commands to Ask, Plan, or Agent workflows.
*   🌐 **Web Interface**: A FastAPI/Uvicorn-powered browser dashboard with session authentication — launch via `nakama_kun web`.
*   📚 **RAG Subsystem**: Full document indexing, vector store management, embedding search, and context retrieval for grounded responses.
*   📱 **Multi-Channel Interface**: Operates in your terminal (via a beautiful interactive Typer/Rich UI), remotely via Telegram Bot integration, or through the browser-based web UI.

---

## 🏗️ Architecture & Agent Workflow

Nakama-kun orchestrates tasks using a structured pipeline built on **LangGraph**. In **Agent Mode**, a `SupervisorAgent` manages a pool of specialized sub-agents:

```mermaid
graph TD
    Start([User Request]) --> Supervisor[SupervisorAgent]

    Supervisor --> Retriever[RetrieverAgent]
    Supervisor --> Coder[CoderAgent]
    Supervisor --> Tester[TestAgent]
    Supervisor --> Security[SecurityAgent]
    Supervisor --> Verifier[VerifierAgent]
    Supervisor --> Reviewer[ReviewerAgent]

    Retriever --> Supervisor
    Coder --> Supervisor
    Tester --> Supervisor
    Security --> Supervisor
    Verifier --> Supervisor
    Reviewer -- Approved --> FinalResponse[Grounded Report]
    Reviewer -- Rejected --> Supervisor
```

### Classic Linear Pipeline (Single-Agent Mode)

```mermaid
graph TD
    Start([User Request]) --> Planner[1. Planner Node]
    Planner --> Executor[2. Executor Node]
    Executor --> Router{Tool Executed Successfully?}

    Router -- Yes / No Mutations --> EarlyStop{Goal Satisfied?}
    Router -- Error / Mutation Attempt --> RetryMemory[Retry Memory Log]

    EarlyStop -- Yes --> FinalResponse[5. Final Response Node]
    EarlyStop -- No --> Verifier[3. Verifier Node]

    Verifier -- Test/File Check Success --> Reviewer[4. Reviewer Node]
    Verifier -- Check Failure --> RetryMemory

    Reviewer -- Approved --> FinalResponse
    Reviewer -- Rejected --> RetryMemory

    RetryMemory --> Planner
    FinalResponse --> End([Grounded Response])
```

1.  **Planner**: Decomposes the user prompt into structured, executable steps.
2.  **Executor**: Selects and runs workspace tools (`read_file`, `write_file`, `list_files`, `search_files`, `run_command`).
3.  **Verifier**: Validates physical changes (e.g., confirming files exist on disk, compiling checks, or verifying tests run successfully).
4.  **Reviewer**: Evaluates code changes (in `CODE_REVIEW` mode) or information accuracy and lack of side effects (in `RETRIEVAL_REVIEW` mode).
5.  **Final Response**: Compiles a report containing the exact evidence collected, tool metrics, and final grounded answer.

---

## 📊 Feature Comparison

| Feature / Capability | Nakama-kun | Standard LLM Wrapper | Legacy Code Agents |
| :--- | :---: | :---: | :---: |
| **Verification Loop** | ✅ (Automatic) | ❌ (None) | ⚠️ (Manual Tests Only) |
| **Safety Guards / Permissions** | ✅ (Retrieval Guard) | ❌ (None) | ⚠️ (Basic Path Validation) |
| **Failure Memorization** | ✅ (Retry Memory) | ❌ (Hallucinates Loops) | ⚠️ (Limited Context History) |
| **Evidence Grounding** | ✅ (Immutable Log) | ❌ (High Hallucinations) | ❌ (Unstructured Output) |
| **Multi-Agent Orchestration** | ✅ (Supervisor + Specialists) | ❌ (None) | ⚠️ (Basic Chaining) |
| **MCP Tool Integration** | ✅ (Dynamic Discovery) | ❌ (None) | ❌ (None) |
| **Voice Interface** | ✅ (Whisper + ElevenLabs) | ❌ (None) | ❌ (None) |
| **Web Interface** | ✅ (FastAPI Dashboard) | ⚠️ (Basic Markdown) | ❌ (CLI-only) |
| **TUI Interface** | ✅ (Rich/Questionary) | ⚠️ (Basic Markdown) | ❌ (CLI-only) |
| **RAG / Semantic Search** | ✅ (ChromaDB + Embeddings) | ❌ (None) | ⚠️ (Basic) |

---

## 🛠️ Technology Stack

| Layer | Technology | Role |
| --- | --- | --- |
| **Language** | Python 3.12+ | Core programming language |
| **CLI & Menus** | Typer & Questionary | Interactive menus and option routing |
| **Terminal UI** | Rich | Custom progress bars, panels, syntax highlighting, and trees |
| **Orchestration** | LangGraph | State management and agent workflow graph |
| **LLM Access** | OpenRouter | Multi-model routing (Claude 3.5, GPT-4o, etc.) |
| **Config** | Pydantic Settings | Environment and safety rule configurations |
| **Database** | SQLite | Persistent conversation histories and memory |
| **Vector Store** | ChromaDB | Semantic indexing, embedding search, and RAG retrieval |
| **Embeddings** | sentence-transformers | Local embedding generation for RAG and memory |
| **MCP** | mcp SDK | Model Context Protocol server connection and tool discovery |
| **Web Server** | FastAPI + Uvicorn | Browser-based agent dashboard |
| **Dependency Graph** | NetworkX | File/symbol dependency analysis and change impact |
| **Speech-to-Text** | Whisper (OpenAI) | Voice input transcription |
| **Text-to-Speech** | ElevenLabs | Voice output synthesis |
| **Telegram** | python-telegram-bot | Remote bot interaction channel |
| **Testing** | Pytest | Test suite runner and verification parser |
| **Package Manager** | uv | Ultra-fast dependency resolution and virtual environments |

---

## 🚀 Installation Guide

### Prerequisites

*   Python 3.12 or newer installed.
*   **uv** package manager. (If not installed: `curl -LsSf https://astral.sh/uv/install.sh | sh`).

### Installation

Clone the repository and install the project along with its dependencies:

```bash
# Clone the repository
git clone https://github.com/your-username/Nakama-Kun.git
cd Nakama-Kun

# Create a virtual environment and sync dependencies
uv sync --dev

# Install in editable mode
uv pip install -e .
```

### Configuration

Copy the sample environment file and add your credentials:

```bash
cp .env.example .env
```

Open `.env` and fill in your keys:
```ini
OPENROUTER_API_KEY="your-openrouter-key"
TELEGRAM_BOT_TOKEN="your-telegram-bot-token"    # Optional, for Telegram Bot mode
TELEGRAM_ALLOWED_CHAT_IDS="1001"                 # Telegram: allowed chats (empty denies all)
TELEGRAM_ALLOWED_USER_IDS="1001"                 # Telegram: allowed senders (empty denies all)
DATABASE_URL="sqlite:///nakama_memory.db"
ELEVENLABS_API_KEY="your-elevenlabs-key"         # Optional, for Voice Mode TTS
OPENAI_API_KEY="your-openai-key"                 # Optional, for Whisper STT
```

---

## 🎮 Quick Start & Modes

Launch the Nakama-kun interactive Terminal Dashboard:

```bash
uv run nakama_kun wakeup
```

Launch the browser-based Web Interface:

```bash
uv run nakama_kun web
```

### Execution Modes

#### 💬 Ask Mode
A lightweight, non-mutating chat interface for asking quick coding questions, searching code semantics, or explaining files. RAG context is automatically retrieved and injected.

#### 📝 Plan Mode
Allows you to feed a complex prompt and receive a structured markdown checklist detailing the steps required to achieve it. Does not execute modifying tools.

#### 🤖 Agent Mode
The full autonomous agent execution graph. You define a goal, and Nakama-kun plans, writes code, tests, and validates results until the goal is fully achieved. In **multi-agent mode**, a `SupervisorAgent` orchestrates a team of specialists.

#### 🎙️ Voice Mode
Hands-free voice interaction. Speak your goal; Nakama-kun transcribes it (Whisper STT), routes it to Ask/Plan/Agent, and speaks the result back (ElevenLabs TTS).

#### 🌐 Web Interface
A browser-based FastAPI dashboard. It auto-opens a clean URL (no credential in it) and the terminal prints a one-time sign-in code. Paste the code when the page asks. The server exchanges it once, within 15 minutes, for an `HttpOnly`, `SameSite=Strict` session cookie, adding `Secure` over TLS. The session lasts 12 hours and ends when the server restarts. Nothing is kept in `localStorage`.

Only the bound origin can use the API and the WebSocket. The `Host` header must match the bind (`127.0.0.1:<port>`, `localhost:<port>`, or `[::1]:<port>`). State-changing requests and the WebSocket handshake must also send an exact same-origin `Origin`. CORS is disabled. Non-loopback binds are refused unless you pass `--ssl-certfile` and `--ssl-keyfile`. Old `?token=` bookmarks no longer authenticate.

### Management Commands

```bash
# Inspect existing conversation sessions
uv run nakama_kun memory inspect

# Reset all persistent SQLite tables
uv run nakama_kun memory clear

# Manage RAG document index
uv run nakama_kun rag --help

# Manage MCP server connections
uv run nakama_kun mcp --help

# Analyze workspace structure
uv run nakama_kun explain

# List directory contents
uv run nakama_kun list-directory ./src
```

---

## 🧱 Project Structure

```text
nakama_kun/
├── src/
│   └── nakama_kun/
│       ├── main.py              # Application entry point & Typer command registration
│       ├── cli/                 # Typer command line interfaces
│       ├── commands/            # Sub-command implementations
│       ├── core/                # Constants, enums, and core structures
│       ├── config/              # Pydantic settings (voice, MCP, RAG, etc.)
│       ├── ui/                  # Rich TUI helpers, menus, and banners
│       ├── ai/                  # LLM prompts, services, and message models
│       ├── agents/              # Specialized agents (Coder, Tester, Security,
│       │                        #   Retriever, Reviewer, Verifier, Supervisor)
│       ├── orchestration/       # LangGraph nodes and workflow graphs
│       ├── modes/               # Ask, Plan, Agent, Voice mode runners
│       ├── tools/               # File, Command, and workspace tools
│       ├── mcp/                 # MCP client, manager, registry, and tool bridge
│       ├── rag/                 # Document indexer, vector store, embeddings,
│       │                        #   and retriever
│       ├── memory/              # SQLite persistent storage and experience retrieval
│       ├── workspace/           # AST symbol indexing, dependency graphs,
│       │                        #   and architecture analysis
│       ├── safety/              # Diff validation, path-escaping, and rollbacks
│       ├── voice/               # Whisper STT, ElevenLabs TTS, recorder, player
│       ├── web/                 # FastAPI dashboard app and session auth
│       ├── telegram/            # Bot handler and integration layer
│       └── utils/               # Telemetry, logging, and shared utilities
├── tests/                       # Automated test suites
├── docs/                        # Additional documentation
├── pyproject.toml               # UV build specification
├── README.md
└── uv.lock
```

---

## 🤖 Multi-Agent Architecture

Nakama-kun v0.4.0 introduces a full multi-agent system powered by a `SupervisorAgent` that dynamically decomposes goals and schedules specialized agents in real time.

### Agent Roster

| Agent | Role | Capabilities |
| :--- | :--- | :--- |
| **SupervisorAgent** | Orchestrator | Goal decomposition, task delegation, telemetry, fallback scheduling |
| **RetrieverAgent** | Information Gathering | Semantic search, file reading, RAG retrieval, workspace scanning |
| **CoderAgent** | Code Generation | File writing, refactoring, multi-file edits, diff application |
| **TestAgent** | Quality Assurance | Pytest execution, test coverage, failure parsing |
| **SecurityAgent** | Security Auditing | Vulnerability detection, blocked-action enforcement |
| **VerifierAgent** | Validation | File existence checks, compile checks, behavior verification |
| **ReviewerAgent** | Code Review | Implementation sanity, retrieval grounding, approval/rejection |

### Supervisor Telemetry

The `SupervisorAgent` continuously tracks:
- **Agent Utilization**: Run counts per agent.
- **Task Latency**: Duration of each agent invocation.
- **Failure Rates**: Failed runs per agent, updated after every delegation.
- **Delegation History**: Full chronological log of which agent was called when.

---

## 🔌 Model Context Protocol (MCP) Support

Nakama-kun connects to the **configured stdio MCP servers** (a command it launches as a subprocess) at startup, discovering and registering their tools into the agent's tool registry. HTTP/SSE servers are not supported. The lifecycle is exercised end to end against a real subprocess in `tests/test_mcp_stdio.py`; see [docs/MCP.md](docs/MCP.md).

### How It Works
1. MCP server configs (`command`, `args`, `env`) are loaded from `mcp_config.json` or `mcp.yaml` in the workspace, or from `MCP_SERVERS_JSON`.
2. `MCPManager` connects to each server asynchronously; failures are logged but don't halt startup.
3. Tools are discovered; a tool whose name collides with a built-in or an earlier server's tool is renamed `mcp_<server>_<tool>`; the result is injected into the `ToolRegistry`.
4. Any agent can call MCP tools exactly like built-in tools — with optional per-call approval gating.

### MCP Commands
```bash
# List connected MCP servers and their tools
uv run nakama_kun mcp list

# Check health of all configured MCP servers
uv run nakama_kun mcp health
```

---

## 🎙️ Voice Mode

Nakama-kun supports fully hands-free voice interaction via a pluggable STT/TTS pipeline.

### Pipeline
1. **Record**: Microphone audio is captured for up to 15 seconds.
2. **Transcribe**: Audio is transcribed to text using **OpenAI Whisper**.
3. **Route**: The transcribed goal is routed to Ask, Plan, or Agent Mode.
4. **Speak**: The response is synthesized sentence-by-sentence via **ElevenLabs TTS** and played back.

### Configuration (`VoiceSettings`)
```ini
VOICE_AUDIO_DEVICE_INDEX=0           # Microphone device index
ELEVENLABS_VOICE_ID="your-voice-id"  # ElevenLabs voice to use
```

---

## 🔍 Workspace Understanding

Nakama-kun integrates a comprehensive understanding layer that analyzes codebase architecture, syntax structures, and dependencies statically before planning or executing tasks.

### 1. Code Intelligence & AST Symbol Indexing
- **AST Parsing**: Leverages a pythonic AST extraction system (`PythonSymbolExtractor`) to parse classes, methods, functions, and import statements from Python files.
- **Symbol Index**: Maintains `.workspace/symbol_index.json` containing class and function locations (file, start/end lines, parents).
- **APIs**: The `SymbolIndexService` provides APIs to locate definitions across the workspace:
  - `find_symbol(name)`
  - `find_symbols_by_type(type)`
  - `find_symbols_in_file(path)`
- **Auto-invalidation**: Monitors file modifications and invalidates/rebuilds the cached index dynamically when files change.

### 2. Dependency Graph & Impact Analysis
- **Graph Modeling**: Builds a directed dependency network using **NetworkX**, saved to `.workspace/dependency_graph.json`. It maps files, classes, and functions as nodes, linking them with edges representing imports, ownership, references, and method calls.
- **Impact Analyzer**: The `ImpactAnalyzer` detects potential cascading effects before any modification:
  - Identifies direct dependencies and dependents.
  - Recursively checks downstream impact for a file or a specific symbol (`analyze_change_impact(target)`).
- **Architecture Outlining**: The `ArchitectureSummaryBuilder` compiles a high-level overview (`architecture_summary.md`), identifying:
  - Project Type & Entrypoints.
  - Core components and their relationships.
  - Active workspace tools and flow paths.
- **Prompt Injection**: The `PlannerContextBuilder` injects relevant symbol locations, module ownership, and potential impact vectors directly into the Planner agent's context.

---

## 📚 RAG Subsystem

Nakama-kun ships a full Retrieval-Augmented Generation pipeline that indexes your codebase and documents for grounded, evidence-backed responses.

### Components
- **Indexer** (`rag/indexer.py`): Scans and chunks documents from the workspace, optionally parsing PDFs (`pypdf`).
- **Embeddings** (`rag/embeddings.py`): Generates dense embeddings using local `sentence-transformers` models.
- **Vector Store** (`rag/vector_store.py`): Persists embeddings to ChromaDB (`.nakama_rag/`).
- **Retriever** (`rag/retriever.py`): Performs ranked semantic search and formats context for prompt injection.

### RAG Commands
```bash
# Index the current workspace for RAG
uv run nakama_kun rag index

# Search indexed documents
uv run nakama_kun rag search "query"

# Clear the RAG vector store
uv run nakama_kun rag clear
```

---

## 🧠 Long-Term Memory & Semantic Experience Retrieval

Instead of operating in isolation per session, Nakama-kun remembers successful runs, tool behaviors, developer choices, and failures. It leverages this context to plan smarter and avoid historical mistakes.

### 1. SQLite Experience Store
The agent logs structured execution events into a persistent SQLite database (`nakama_memory.db`):
- **Successful Tasks**: Stores goal descriptions, files modified, tool chains used, and successful outcomes.
- **Failure Records**: Logs failed goals, attempted actions, exception/error details, and the final successful resolutions.
- **User Preferences**: Automatically learns preferred coding tools, formatter preferences, framework variants, and coding guidelines from execution patterns.

### 2. ChromaDB Semantic Search
- **Embedding Search**: Uses vector embeddings to semantically index goals, outcomes, and failure resolutions in a local ChromaDB database.
- **Ranked Retrieval**: The `ExperienceRetriever` retrieves similar past experiences using a ranking algorithm that combines:
  - Semantic similarity (cosine distance of goal embeddings).
  - Recency decay (giving priority to recent tasks).
  - Success and failure frequency weights.

### 3. Experience-Driven Planning
During the Planning phase, the retrieved `ExperienceBundle` is formatted and injected into the prompt:
- **Reusing Successes**: Recommends file paths and tools that successfully solved similar goals.
- **Proactive Failure Prevention**: Translates historical errors (e.g., `ModuleNotFoundError`) into specific instructions (e.g., *"Verify import paths and PYTHONPATH configuration"*).
- **Enforcing Preferences**: Applies learned user choices (e.g. typing styles, formatter options, testing framework tools) with confidence tracking.
- **Verified outcomes only**: one success record is written per run, from the evidence snapshot, and only when the run finished `done` with observed file changes. Records are partitioned by workspace, and SQLite and the vector store share one retention policy (`MEMORY_RETENTION_DAYS`, `MEMORY_MAX_RECORDS`). `python -m nakama_kun.memory.recall_eval` reports cross-session top-k recall as `hits/total` on a synthetic set. Details: [docs/MEMORY.md](docs/MEMORY.md).
- **Feedback Loop**: When a task concludes, the `MemoryFeedbackService` updates database statistics, increments success/failure frequencies of similar tasks, and adjusts user preference confidence scores (capped at `1.0`).

---

## 🛡️ Verification, Safety & Robustness

### 1. Retrieval Safety Guard
When Nakama-kun identifies a task as a **Retrieval Task**, the router locks mutations automatically.
*   **Allowed**: `read_file`, `list_files`, `search_files`, evidence collection.
*   **Blocked**: `write_file`, `delete_file`, git operations, installing python packages, creating directories, or terminal commands containing write operators (e.g. `>` or `rm`).
*   *Attempting to modify the workspace triggers an immediate safety violation.*

### 2. Early-Stop Execution
Applies only to supported retrieval goals with verified evidence (`orchestration/goal_satisfaction.py`):
- The goal is parsed into structured targets: files to read, directories to list, programs whose version is asked. A goal with no concrete or an ambiguous target ("the current directory", "which modules ...") is never short-circuited; normal routing decides.
- A target is proven only by successful, non-empty tool output of the matching kind for that exact path (or a path ending in it). A different file, a vector-store hit, a retriever package or the bare `goal_satisfied` flag is not proof.
- The Coder loop stops once every target is proven, and the Supervisor's routing takes the final-response edge without another specialist round. The final report marks unproven targets as incomplete.
- Modifying tasks never early-stop, so the verification gate always runs. Set `NAKAMA_EARLY_STOP=0` to switch early stop off (target validation stays on).

### 3. Reviewer Modes
- **CODE_REVIEW**: Runs when files are modified. Reviews implementation sanity, styling issues, and test execution reports.
- **RETRIEVAL_REVIEW**: Runs on retrieval queries. Ensures no redundant mutations were made, all information matches the immutable evidence store, and files are not hallucinated.

### 4. MCP Approval Gating
MCP tool calls can be configured to require explicit user approval before execution, preventing unintended side effects from external tool calls.

### 5. Task Budgets
Each task gets one budget shared by every node, specialist and retry ([`orchestration/budget.py`](src/nakama_kun/orchestration/budget.py)). It is checked before every model call and every tool dispatch, so an exhausted budget never dispatches the next call.

| Limit | Default | Environment override |
|---|---|---|
| Wall clock | 1800 s | `NAKAMA_TASK_MAX_SECONDS` |
| Tokens | 2,000,000 | `NAKAMA_TASK_MAX_TOKENS` |
| Tool calls | 200 | `NAKAMA_TASK_MAX_TOOL_CALLS` |

Each model call reserves a prompt estimate plus an output cap (at most 8192 tokens, never more than what is left) and the OpenRouter request is sent with that `max_tokens`. When the provider reports no usage (streams, or the all-zero default), the whole reservation is charged and the run's usage is marked estimated. It is never counted as zero.

A run ends with a distinct status:
- `budget_exhausted:time`, `budget_exhausted:tokens` or `budget_exhausted:tools`: a preflight check refused new work.
- `stalled`: a model, tool or MCP call that was dispatched did not answer before the deadline and was cancelled.

Either way the final report says the task is not complete and lists the usage. The wall-clock limit is not a security sandbox.

---

## 🗺️ Roadmap

- [x] **Phase 1: Core CLI Skeleton** (Interactive typer routing, banners, and command-line parameters).
- [x] **Phase 2: Multi-Mode Setup** (Separating Ask, Plan, and Agent workspaces).
- [x] **Phase 3: AI Integration & LangGraph Orchestration** (Adding OpenRouter backend and task loops).
- [x] **Phase 4: Tooling Layer** (Robust file and CLI execution modules).
- [x] **Phase 5: Safety Layer** (Rollback mechanism, strict path validation, and interactive diff viewer).
- [x] **Phase 6: Persistence & Memory** (SQLite interaction storing conversations).
- [x] **Phase 7: Telegram Channel** (Remote interaction capability).
- [x] **Phase 8: Retrieval Guardrails & Early Termination** (Enforcing mutation blocks, early stop, and review separation).
- [x] **Phase 9: Multi-Agent Architectures** (SupervisorAgent orchestrating Coder, Tester, Security, Retriever, Reviewer, and Verifier agents with telemetry).
- [x] **Phase 10: Model Context Protocol (MCP) Support** (Dynamic MCP server connections, tool discovery, conflict resolution, and approval gating).
- [x] **Phase 11: Workspace Understanding** (AST symbol parsing, indexing, dependency graphs, and change impact analysis).
- [x] **Phase 12: Long-Term Memory & Experience-Driven Planning** (Structured SQLite & ChromaDB semantic indexing, ranked retrieval, failure prevention, preference learning, and feedback loops).
- [x] **Phase 13: RAG Subsystem** (Document indexing, vector store, embedding search, and context retrieval).
- [x] **Phase 14: Voice Mode** (Whisper STT + ElevenLabs TTS hands-free interface routing to Ask/Plan/Agent workflows).
- [x] **Phase 15: Web Interface** (FastAPI/Uvicorn browser dashboard with session token authentication).
- [ ] **Phase 16: Streaming Agent Responses** (Real-time token streaming to both TUI and Web UI).
- [ ] **Phase 17: Multi-Workspace Support** (Manage and switch between multiple project roots).

---

## 🧪 Development & Testing

We use **Pytest** for checking graph routing, guardrails, and agent behaviors.

### Run Tests
```bash
# Install locked dev dependencies and run the project suite
uv sync --locked --group dev
uv run pytest

# Run specific safety guardrail regression tests
uv run python -m pytest tests/test_retrieval_safety.py tests/test_early_stop.py
```

Run `uv run pytest --durations=20 --cov=src/nakama_kun` for durations and
statement coverage (measured baseline 69.6%; `fail_under = 69` in `pyproject.toml`, one point lower). Tests time out after 60 seconds. Keep tests below 10 seconds
unless the behavior requires it; mark exceptions with `@pytest.mark.slow(reason="…")`.
Calculator demos live in `examples/` and can be tested individually as shown in their READMEs.

### Code Quality Tools
Before opening pull requests, please run formatters and checkers:
```bash
# Lint checks
uv run ruff check src/

# Static typing validation
uv run mypy src/
```

### Repository Hygiene
Do not commit runtime output: telemetry (`*.jsonl`), vector stores (`.rag/`, `.nakama_rag/`),
SQLite databases, logs, caches, or generated reports. Files over 1 MiB are rejected too.
`scripts/check_repo_artifacts.py` runs in CI and reads only tracked-file metadata. The pinned
benchmark baseline in `bench/results/08cb770/` is the only allowed exception.

---

## 📄 License

This project is licensed under the Apache 2.0 License - see the [LICENSE](LICENSE) file for details.
