# Model Context Protocol (MCP) Integration

Nakama-kun implements a client wrapper for the **Model Context Protocol (MCP)**, allowing the agentic loop to connect to external systems (e.g. databases, browsers, github) and dynamically expose their capabilities as agent tools.

---

## 1. MCP Client Architecture

MCP servers run as separate subprocesses communicating with Nakama-kun over stdin/stdout channels using JSON-RPC protocols.

**Supported:** configured **stdio** servers only, i.e. a `command` + `args` + `env` entry that Nakama-kun launches itself. **Not supported:** HTTP/SSE or streamable-HTTP servers, servers started outside Nakama-kun, and OAuth flows. The lifecycle below is proven against a real subprocess in `tests/test_mcp_stdio.py` (fixture: `tests/fixtures/mcp_stdio_server.py`).

```mermaid
graph LR
    subgraph AgentSystem [Nakama-kun Runtime]
        Loop[Agent Execution Loop] --> Router[ToolRouter]
        Router --> Registry[ToolRegistry]
        Registry --> Adapter[MCPToolAdapter]
    end

    subgraph MCPClientSubsystem [MCP Client Manager]
        Adapter --> Client[MCPClient Session]
    end

    subgraph Subprocesses [Subprocess Channel]
        Client == stdio channel ==> Sub[External Server Subprocess]
    end
```

---

## 2. Server Configuration and Lifecycle

Server definitions are configured in `mcp_config.json` or `mcp.yaml` and loaded via [MCPSettings](../src/nakama_kun/config/mcp.py). The server connection status is tracked using the `MCPServerStatus` enum (STARTING, CONNECTED, DISCONNECTED, ERROR).

```mermaid
stateDiagram-v2
    [*] --> STARTING : load_servers()
    STARTING --> CONNECTED : connect() success
    STARTING --> ERROR : launch failure
    CONNECTED --> DISCONNECTED : disconnect_all()
    CONNECTED --> ERROR : health_check() fail
    ERROR --> CONNECTED : reconnect() success
```

- **Starting**: Registry allocates `MCPServer` in `STARTING` state, initializing stdio subprocess pipes.
- **Connection Recovery**: Startup is non-blocking. If a server fails to launch, the manager logs the error and continues to load other servers.

---

## 3. Tool Discovery and Namespace Registration

Namespace registration is managed by [MCPManager](../src/nakama_kun/mcp/manager.py):

```mermaid
sequenceDiagram
    participant Manager as MCPManager
    participant Client as MCPClient
    participant Registry as MCPRegistry
    participant GlobalRegistry as ToolRegistry

    Manager->>Client: list_tools()
    Client-->>Manager: List of Schema Tools
    loop For each Tool
        Note over Manager: Check name conflicts against built-ins<br/>(read_file, write_file, etc.)
        alt Conflict Detected
            Note over Manager: Rename: mcp_{server_name}_{tool_name}
        end
        Note over Manager: Check duplicate registration in Registry
        alt New Tool
            Manager->>Registry: register tool schema
            Manager->>GlobalRegistry: register adapter
        else Duplicate
            Note over Manager: Skip registration
        end
    end
    Note over Manager: Mark server tools loaded
```

- **Namespace Conflict Resolution**: If an MCP tool shares a name with a built-in workspace tool (e.g. `write_file`), the manager renames it to `mcp_<server_name>_<original_name>` to prevent conflicts.
- **Idempotence**: A tracking set `_tools_loaded` prevents duplicate registrations.

---

## 4. Health Checks, Timeouts and Reconnect

- **Handshake**: `MCPClient.connect()` starts the subprocess and completes the MCP `initialize` exchange. Each client keeps its transport in its own owner task, so servers can be replaced independently. `MCPManager.connect_timeout_s` (30 s) bounds the handshake; a server that does not answer is marked `ERROR` and its process is stopped, and the other servers still load.
- **Call timeout**: every `list_tools` and `call_tool` is bounded by a per-call timeout, `MCP_CALL_TIMEOUT_S` (default 120 s), whether or not a task budget is active. A call that exceeds it is cancelled and the tool returns a failed `ToolResult` (`MCP server '<name>' did not answer tool '<tool>' within <n>s; the call was cancelled`); the run continues and the session stays open, so the next call works if the server is responsive, and `MCPManager.reconnect(name)` replaces a server that stays wedged. Under a task budget (`NAKAMA_TASK_*`, see the task budget notes in the README) the call is also cut at the budget's remaining time, or at `dependency_timeout_s` if set, so the effective bound is `min(MCP_CALL_TIMEOUT_S, remaining)`; when the budget is the one that expires first, the task ends as `stalled`. A timed-out call is never reported as success.
- **Health check**: `health_check()` calls `list_tools()` on each client without changing the registry; a failure sets the server to `ERROR`.
- **Reconnect**: there is no automatic reconnect. After a server dies, calls to it fail with a failed `ToolResult`. `MCPManager.reconnect(name)` stops the old client, drops the server's old tools, starts the configured command again and rediscovers its tools, without duplicate registrations. `disconnect_all()` followed by `connect_all()` does the same for every server. Each reconnect adds exactly one to `mcp_reconnect_count`.
- **Cleanup**: `disconnect()` and `disconnect_all()` stop the subprocess. A handshake that is cancelled or times out also stops it.
