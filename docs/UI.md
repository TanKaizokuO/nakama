# Nakama-kun User Interface Architecture

Nakama-kun is built on a **multi-interface** design: a terminal-first command line interface (CLI) with interactive REPLs, a Telegram Bot, and a web-based graphical dashboard.

---

## 1. Interaction Topology

The navigation hierarchy is managed by the central [Router](../src/nakama_kun/core/router.py) and [CLIMode](../src/nakama_kun/modes/cli_mode.py) orchestrator:

```
                            [main.py Entry]
                                   │
                                   ├──► nakama_kun wakeup (Interactive TUI)
                                   │     │
                                   │     ├──► CLI Mode Orchestrator
                                   │     │     ├──► Ask Mode (Streaming REPL)
                                   │     │     ├──► Plan Mode (Planning REPL)
                                   │     │     ├──► Agent Mode (Orchestrator TUI)
                                   │     │     ├──► Explain Project (Markdown)
                                   │     │     └──► Memory Actions (SQLite Tables)
                                   │     │
                                   │     └──► Telegram Mode Bot Loop
                                   │
                                   ├──► nakama_kun web (FastAPI dashboard)
                                   └──► nakama_kun explain | list-directory | memory | rag
```

---

## 2. Terminal-First UI (TUI) Design

Nakama-kun's TUI is designed using a terminal visual style styled using [Rich](https://github.com/Textualize/rich) and [Questionary](https://github.com/tmbo/questionary).

### Shared Console visual language
Central colors and theme styling are defined in `src/nakama_kun/core/constants.py`:
- **Primary / Action**: Bright Cyan (`bright_cyan`)
- **Secondary / Accents**: Bright Magenta (`bright_magenta`)
- **Success / Positive**: Bright Green (`bright_green`)
- **Warning / Alert**: Yellow (`yellow`)
- **Error / Failure**: Bright Red (`bright_red`)

Interactive Questionary select menus use a custom style sheet defined in [menus.py](../src/nakama_kun/ui/menus.py):
- `pointer`: Bold magenta arrow (`❯`)
- `highlighted`: Magenta background selection
- `selected`: Green confirmation badge

### Mode Switching & Navigation
Modes inherit from `BaseMode` in [base.py](../src/nakama_kun/modes/base.py):
- Navigation intents are communicated back to the router using the `NavSignal` enum:
  - `NavSignal.CONTINUE`: Stay in active mode loop.
  - `NavSignal.BACK`: Return to parent/previous menu level.
  - `NavSignal.EXIT`: Clean terminate the entire application.

---

## 3. Web Dashboard Architecture (FastAPI & WebSockets)

Nakama-kun exposes a web graphical interface via a FastAPI server (`src/nakama_kun/web/app.py`).

```mermaid
sequenceDiagram
    participant WebUser as Web Browser
    participant API as FastAPI App
    participant WS as WebSocket Connection
    participant Graph as LangGraph Workflow
    participant Approve as WebApprovalProvider

    WebUser->>API: POST /api/session {code} (one-time code -> HttpOnly cookie)
    WebUser->>API: GET /api/status (Load settings/RAG/MCP)
    WebUser->>API: GET /api/workspace/files (List code files)
    WebUser->>WS: Connect /api/ws/agent (Establish websocket)
    WebUser->>WS: Send {"type": "agent", "text": "Task goal"}
    WS->>Graph: Compile & Stream graph.astream()
    
    loop Node Execution
        Graph->>WS: Broadcast {"type": "agent_node", "node": "current", "status": "running"}
        Graph->>Approve: Proposal diff generated
        activate Approve
        Approve->>WS: Broadcast {"type": "approval_required", "id": "uuid", "diff": "..."}
        WebUser->>API: POST /api/approvals/uuid/approve
        API->>Approve: Event.set() (Unblock)
        deactivate Approve
        Approve->>Graph: Return approved = True
    end
    
    Graph->>WS: Broadcast {"type": "done", "final_response": "Markdown Summary"}
```

### Session Authentication and Origin Rules

Implemented in `src/nakama_kun/web/auth.py`, `src/nakama_kun/web/__init__.py` and `src/nakama_kun/web/app.py`.

**How to log in**
1. Run `uv run nakama_kun web [--host H] [--port P]` (defaults `127.0.0.1:8000`). The terminal prints a clean URL (`http(s)://host:port/`, no query string or fragment) and a one-time sign-in code. The browser is opened automatically for non-wildcard hosts.
2. Paste the code into the dashboard when it asks. The page POSTs `{"code": ...}` (JSON body, same-origin) to `/api/session`.
3. On success the server answers `204` with a session cookie. The code is invalidated at that moment, so a second exchange fails with `401`.

**Lifetimes**
- Bootstrap code: valid once, for 15 minutes after startup. It is regenerated on every server start.
- Session: 12 hours. Only one session is live at a time, and a server restart drops it.

**Session cookie** (`nakama_session`): `HttpOnly`, `SameSite=Strict`, `Path=/`, `Max-Age=43200`, plus `Secure` when the request arrived over HTTPS. Nothing is stored in `localStorage` or `sessionStorage`, and no credential appears in a URL (old `?token=` links do nothing). The frontend calls the API with `credentials: 'same-origin'`.

**Host and Origin checks**
- `Host` must be in the allow-list for the bind: `127.0.0.1:<port>`, `localhost:<port>` and `[::1]:<port>` for loopback binds, or exactly `<host>:<port>` for a TLS non-loopback bind. Any other `Host` gets `403` on every API request.
- State-changing methods (anything other than GET, HEAD, OPTIONS) and the WebSocket handshake must carry an `Origin` equal to `<scheme>://<Host>`. Missing or foreign origins get `403`; the WebSocket is closed before `accept`, so no message from it reaches a handler.
- The WebSocket (`/api/ws/agent`) additionally needs a valid session cookie, otherwise it is refused.
- Every `/api/*` route except `POST /api/session` requires the session cookie (`401` otherwise).
- No CORS middleware is installed, and no `Access-Control-Allow-*` headers are sent. The dashboard is same-origin only.
- Non-loopback binds are refused at startup unless `--ssl-certfile` and `--ssl-keyfile` are both given.
- Codes and session ids are compared with `secrets.compare_digest` and are never logged.

### Key API Endpoints
- `POST /api/session`: Exchanges the one-time sign-in code for the session cookie (the only unauthenticated API route).
- `GET /api/status`: Checks active LLM settings, registered tools, and MCP connections.
- `GET /api/workspace/files` / `file`: Exposes file browsing capabilities.
- `GET /api/memory/conversations` / `tasks`: Queries the SQLite memory repository.
- `POST /api/rag/build` / `refresh` / `clear`: Direct control of RAG index building.
- `GET /api/approvals/pending`: Lists current blocked modifications.
- `POST /api/approvals/{id}/approve` | `reject`: Responds to safety gates.

---

## 4. Telegram Bot Interface

Telegram Mode launches a polling bot defined in `src/nakama_kun/telegram/service.py` using `python-telegram-bot`. 

### Command Mapping
- `/start`: Shows initial greeting, active version, and model configurations.
- `/status`: Checks system workspace details, tools registered, and memory status.
- `/ask <query>`: Triggers ChatService to compute a quick answer.
- `/plan <goal>`: Runs the PlannerService and formats a structured Markdown plan.
- `/agent <task>`: Launches the autonomous LangGraph agent loop in the background and sends periodic updates.
- **Plain Text Message**: Routes to Ask Mode behavior by default.
