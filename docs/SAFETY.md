# Nakama-kun Security and Safety Framework

Nakama-kun operates with strong guardrails designed to protect the host filesystem and environment. Every safety check detailed below is actively enforced in code.

---

## 1. Directory and Path Escape Containment

The primary boundary check is `assert_within_workspace` (defined in [safety.py](../src/nakama_kun/tools/safety.py) or imported by tools):

- **Mechanism**: Resolves both the workspace root and the target file path using absolute, symlink-free representation (`Path.resolve()`).
- **Enforcement**: It checks if the target path is a sub-path of the workspace root:
  ```python
  resolved_path.relative_to(resolved_root)
  ```
- **Error Condition**: If the file path resolves outside the workspace, it raises a `PathEscapeError` and blocks tool dispatch.

### Enforced at each filesystem operation (built-in tools)

- Writes additionally go through `assert_writable_path`, which refuses any target inside `.git` (hard deny, no approval prompt; see [SECURITY.md](SECURITY.md#file-writes-and-git)).
- `read_file`, `write_file` (via `SafetyManager.propose_change`), `list_files` and `search_files` check their input path with `assert_within_workspace` before touching the filesystem. `..` traversal, absolute paths outside the root, and prefix-sibling directories (for example `/ws-evil` next to `/ws`) are refused.
- `search_files` re-checks **every candidate** found while walking (`is_within_workspace`) before any stat or read. A symlinked file or directory whose target lies outside the root contributes no lines, paths or metadata. Symlinked directories are not descended into.
- `list_files` drops entries whose symlink target lies outside the root, so the listing reveals nothing about outside paths. Links that stay inside the root still work.
- Tests: `tests/security/test_workspace_boundaries.py`.

### Limits

- The check is a point-in-time resolve. It does not protect against a concurrent process on the host swapping a path for a symlink between the check and the I/O (TOCTOU).
- Shell commands (`run_command`) and third-party MCP servers are **not** sandboxed by this check; `cwd` is not a boundary.

---

## 2. Interactive File Modification Controls

All file modifications (creations, edits, deletions) proposed by the agent route through [SafetyManager](../src/nakama_kun/safety/manager.py):

1. **Proposal Generation**: The manager reads original contents, accepts proposed changes, and generates a **Unified Diff** using `difflib.unified_diff`.
2. **Human-in-the-Loop Approval**:
   - **CLI Mode**: [TerminalApprovalProvider](../src/nakama_kun/safety/terminal.py) renders the unified diff using Rich `Syntax` syntax highlighting, and prompts the user using `questionary.confirm()`.
   - **Web UI Mode**: [WebApprovalProvider](../src/nakama_kun/web/service_wiring.py) publishes the diff to all connected WebSockets and halts execution using `asyncio.Event.wait()`. The background thread is unblocked only when the operator triggers the `/api/approvals/{id}/approve` endpoint. Both the endpoint and the WebSocket require the signed-in browser session described in [Web Session and Origin Boundary](#7-web-session-and-origin-boundary).
   - **Telegram `/agent`**: The user who started the task approves or rejects each proposed write via buttons in its chat. An expired or undeliverable prompt rejects the write.
3. **Fail-closed writes**: `write_file` requires **both** a `SafetyManager` and an `ApprovalProvider`. If either is missing it refuses the write and returns an error naming the missing dependency; there is no unapproved fallback. A rejected approval, or an approval provider that raises, also refuses the write, and the file and its parent directories are left unchanged. Registries built without these dependencies (for example `build_default_registry()` with no arguments) can read and search but cannot write.
4. **Rollback Logging**: The `SafetyManager` keeps a history stack (`self.history`). If a validation failure is encountered, the supervisor or operator can execute `rollback_last()` or `rollback_all()`, which deletes created files and restores modified files to their original states.

---

## 3. Command Execution Safety

Shell commands executed via `run_command` pass a pre-execution policy (allow / approval
required / deny), run in their own process group with a timeout, bounded output and an
allow-listed environment. Approval is terminal-only; non-interactive modes (Telegram, web,
benchmark) refuse approval-required commands without starting a process. Details, the trust
boundary and the unsupported command forms are in [SECURITY.md](SECURITY.md).

- **Retrieval guard**: in addition, the router blocks mutating commands during **RETRIEVAL**
  tasks (installers, mutating `git` operations, `touch`/`rm`/`mv`/`cp`/`chmod`/`chown`/`tee`/`sed`,
  and output redirection to files).
- **Not a sandbox**: commands run as the user, on the host. The policy and the workspace `cwd`
  do not isolate the filesystem or network.

---

## 4. Model Context Protocol (MCP) Safety

External MCP server tools are adapted into the agent registry via `MCPToolAdapter`. Because they resolve through the [ToolRouter](../src/nakama_kun/tools/router.py), they are bound by the same safety restrictions:
- All MCP tools that request file writes or run commands trigger the same verification and human-approval hooks.
- MCP client runtimes execute inside separate subprocess channels, isolating execution context.

---

## 5. Security Agent Verification

The cognitive verification workflow triggers [SecurityAgent](../src/nakama_kun/agents/security.py) checks before final review:
- **Secret Detection**: Scans proposed files for regex credentials (API keys, passwords, private keys).
- **Destructive Command Audit**: Scans execution logs to identify dangerous shell patterns (e.g. `rm -rf /`, `chmod 777`, piped downloads).

---

## 7. Web Session and Origin Boundary

The browser dashboard (`nakama_kun web`) is a local, single-operator console. Its boundary is defined in [auth.py](../src/nakama_kun/web/auth.py); the full flow is in [UI.md](UI.md#session-authentication-and-origin-rules).

- **Sign-in**: the terminal prints a one-time code (valid once, for 15 minutes). The page exchanges it by same-origin `POST /api/session` for an `HttpOnly`, `SameSite=Strict` cookie (`Secure` over TLS) that lasts 12 hours and ends on server restart. No credential is placed in a URL, log line, `localStorage` or `sessionStorage`.
- **Host and Origin**: `Host` must match the bind (`127.0.0.1`, `localhost` or `[::1]` with the port, or the exact TLS host). State-changing requests and the WebSocket handshake need an `Origin` exactly equal to `<scheme>://<Host>`; anything else is refused before it reaches a handler. CORS is not enabled.
- **TLS**: non-loopback binds are refused unless `--ssl-certfile` and `--ssl-keyfile` are given.
- **Limits**: one operator and one live session at a time. Anyone who can read the operator's terminal during the 15-minute window, or run code as the same OS user, can still sign in. Approval of file writes in the browser inherits this trust.

Smoke results against a real server: [smoke/web-auth.md](smoke/web-auth.md).

---

## 6. Threat Model

| Threat / Vector | Potential Impact | Nakama-kun Mitigations |
| :--- | :--- | :--- |
| **Path Traversal / Escape** | Reading or overwriting system files outside workspace root. | Enforced `assert_within_workspace` resolver constraints on all file tools. |
| **Malicious Code Modification** | Injecting vulnerabilities or backdoors into the project. | Mandatory Unified Diff review and human confirmation gates. |
| **Destructive Commands** | Host resource wiping, unsafe installs. | Pre-execution command policy with terminal-only approval, process-group timeouts, bounded output and a scrubbed environment (see [SECURITY.md](SECURITY.md)); SecurityAgent audits. Not a sandbox. |
| **Secrets Leaking** | Committing private credentials or API keys. | SecurityAgent credentials detector scanner flags and blocks approvals. |
| **Cross-site or DNS-rebinding access to the web console** | A foreign page or host drives the dashboard, approvals or WebSocket. | One-time sign-in code, `HttpOnly` `SameSite=Strict` session cookie, exact `Host` allow-list, exact same-origin `Origin` on writes and the WebSocket, no CORS, TLS required off loopback (section 7). |
