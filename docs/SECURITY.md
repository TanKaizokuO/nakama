# Security: trust boundary and command execution

This page states what Nakama-kun does and does not protect against when the agent runs
shell commands. It complements [SAFETY.md](SAFETY.md), which covers file-write approvals.

## Trust boundary

- **Nakama-kun is not a sandbox.** Commands run as the same OS user, on the same host, with
  the same filesystem and network access as the process that started the agent. The working
  directory is set to the workspace, but that is a convenience, not isolation.
- The command policy is a text-level classifier. It refuses forms it cannot inspect and asks
  for approval for risky ones, but an allowed interpreter (`python`, `node`, `make`, `pytest`
  running project code) can still do anything the user account can do. Treat the workspace's
  own code as trusted, or run the agent inside a container or VM you control.
- Git hooks and repository config (`.git/hooks/*`, `.git/config`) run code during otherwise
  allowed commands such as `git commit` or `git log`. The agent's file-write tools therefore
  refuse to write inside `.git` (see [File writes and `.git`](#file-writes-and-git)). That
  guard covers the file tools only: shell commands and project code the agent runs are still
  not a sandbox (a hardlink to a `.git` file or a command that writes there is outside it).
- Process-group cleanup bounds the lifetime of what a command starts. A descendant that
  deliberately calls `setsid` or double-forks out of the group is not tracked.
- Linux is the verified platform. Process-group handling uses POSIX `killpg`; other platforms
  are not supported for `run_command`.

## File writes and `.git`

Source: `assert_writable_path` in `src/nakama_kun/tools/safety.py`, the one shared guard for
every file-writing path. No tool re-implements it.

- **Hard deny.** A write (create, modify, delete, or either end of a rename or move) is refused
  when the target's resolved location has a `.git` component, whether it is a directory or a
  gitfile, at any depth. That covers `.git/hooks/*`, `.git/config`, nested repositories,
  submodule gitfiles (`sub/.git`) and a `.git` file at the workspace root. Approval does not
  override it: the check runs before the approval prompt is offered, so the user is never asked,
  and it runs again after approval and before any I/O, in case a symlink was swapped while the
  user was deciding.
- **Resolution first.** Paths are resolved (symlinks followed, `..` collapsed) before the check,
  so `link -> .git`, `link -> .git/hooks` and a dangling `link -> .git/hooks/post-commit` are
  caught, including chains of links.
- **Name matching is wider than one platform**: case-insensitive (`.GIT`), Unicode-normalised,
  ignoring zero-width characters, ignoring trailing dots and spaces (`.git.`, `.git `) and
  matching the NTFS short name `GIT~1`. On a case-sensitive filesystem this also refuses a
  directory literally named `.GIT`; that is intended. Look-alikes such as `.gitignore`,
  `.github/`, `.gitattributes`, `my.git/` and `.git-hooks/` stay writable.
- **Fail closed.** A path that cannot be verified (symlink loop, NUL byte, OS error) is refused.
- **Wired into**: `SafetyManager.propose_change`, `apply_proposal` (before and after approval)
  and `rollback_last` in `src/nakama_kun/safety/manager.py`, which is what the `write_file`
  tool uses for create, update and delete; and `write_file` in the MCP filesystem server
  (`src/nakama_kun/mcp/servers/filesystem.py`), checked against every allowed root that
  contains the path. A tool added later that edits, patches, deletes or moves files must call
  `assert_writable_path` (for a move, on source and destination); an inventory test fails when
  a new write-looking tool appears that the tests do not cover.
- **Reads are unchanged.** `read_file`, `list_files` and `search_files` may still read `.git`.
- **Not covered**: shell commands (`run_command` stays subject to the command policy and is not
  a sandbox), project code the agent runs, hardlinks created by a command that alias a `.git`
  file under another name, and gitdirs relocated outside the `.git` name (`--separate-git-dir`,
  bare repositories). Other `git` writes, for example `git config`, remain under the command
  policy, where `git config` needs approval.

## Command policy (`run_command`)

Source: `src/nakama_kun/tools/command_policy.py`, enforced in
`src/nakama_kun/tools/core/run_command.py` before any process is created.

Every command is classified as one of:

| Class | Behaviour | Examples |
| :--- | :--- | :--- |
| **allow** | Runs. | `ls`, `cat`, `grep`, `python -m pytest -q`, `git status`, `ruff check .`, writes such as `touch`/`mkdir`/`cp` inside the workspace |
| **approval required** | Runs only after a yes in the **terminal** UI. Refused in every non-interactive mode. | package installs (`pip install`, `npm install`, `uv add`), network tools (`curl`, `wget`, `ssh`), `git push`/`pull`/`reset --hard`/`clean`/`config`, `rm -r`/`rm -f`, `find -exec`/`-delete`, `xargs`, shell scripts (`bash x.sh`), path-qualified programs (`./run.sh`), variable expansion (`$VAR`), env assignments (`FOO=1 cmd`), inline interpreter code (`python -c`, `node -e`/`-p`), `awk`/`gawk`/`mawk`/`nawk` (programs can call `system()`, pipe to commands and write files), pagers (`less`, `more`), `sed` scripts other than plain print/delete/substitute (`e`, `w`, `r`, `s///e`, `-f`), output-writing options (`sort -o`, `uniq IN OUT`, `tree -o`, `xxd IN OUT`, `yq -i`, `git diff --output`), program-running options (`sort --compress-program`, `rg --pre`, `ag --pager`, `git grep -O`, `git diff --ext-diff`), git aliases, external `git-<name>` programs and tool subcommands (`git difftool`, `bisect run`, `hook run`, `help`), `uv run`/`poetry run`/`pipenv run` of anything that is not itself allowed (the inner command is classified), reading credential files (`~/.ssh`, `.env`, `.netrc`), unknown programs |
| **deny** | Never runs, approval or not. | privilege elevation (`sudo`, `su`, `doas`, `pkexec`); system-destructive commands (`mkfs`, `dd of=/dev/…`, `shutdown`, `mount`); `rm` of the workspace, home or an ancestor; writes or `cd` outside the workspace (`> /etc/x`, `cp a /tmp/b`, `ln -s /etc/passwd x`); piping into a shell or interpreter (`curl … \| sh`, `… \| python`); nested shell code (`bash -c`, `sh -c`); `eval`, `exec`, `source`; command or process substitution (`$(…)`, backticks, `<(…)`), `${…}`; subshells and grouping (`( … )`, `{ …; }`, function definitions); background jobs (`&`); here-documents; multi-line commands; overriding `PATH`, `LD_PRELOAD` and similar |

How classification works:

1. The raw string is scanned with quote tracking. Substitutions, multi-line input and
   unbalanced quotes are denied.
2. It is tokenised with `shlex` and split on `;`, `&&`, `||` and `|`. Redirections are
   extracted; every write target must resolve inside the workspace.
3. Every simple command is classified on its own (transparent wrappers such as `nohup`,
   `time` and `timeout` are unwrapped first). The most severe verdict wins.
4. Anything not recognised needs approval. Allowlisted programs are allowed only in forms
   that cannot run a program or write outside their stated operands; when that cannot be
   shown without parsing a program (awk, sed scripts), the program needs approval. The policy prefers refusing a legitimate
   compound command to guessing that arbitrary shell code is safe.

A single simple command without globs or expansions runs directly with `exec` (no shell).
Compound commands that passed the policy run through `/bin/sh -c`.

### Approval is terminal-only

- The terminal agent mode wires `TerminalCommandApprover` (`src/nakama_kun/safety/terminal.py`).
- Telegram, the web UI, the benchmark and `build_default_registry()` without a
  `command_approver` are **non-interactive**: approval-required commands return
  `APPROVAL_REQUIRED … The command was not run.` and no process is created. There is no
  remote approval channel for shell commands.
- Denied commands are never offered for approval.

## Execution lifecycle

- **Asynchronous**: `asyncio.create_subprocess_exec` / `_shell`; the event loop stays responsive.
- **Own process group**: the child starts with `start_new_session=True`.
- **Timeout** (default 30 s, max 600 s) and **cancellation**: the whole group gets `SIGTERM`,
  then `SIGKILL` after a 1 s grace period, and the leader is reaped. A timeout raises
  `CommandTimeoutError`.
- **Normal exit**: any group members still running after the leader exits are killed, so
  they cannot hold the output pipes open or outlive the call.
- **Bounded output**: stdout and stderr are drained concurrently under one combined cap
  (8000 bytes by default). Bytes past the cap are read and discarded, never stored; the
  result marks the stream `...[stdout truncated]`.
- **Result shape** is unchanged: JSON with `success`, `exit_code`, `stdout`, `stderr`. A
  program that cannot be found reports exit code 127.

## Environment scrub

Children get an **allow-listed** environment (`build_child_env` in `run_command.py`): `PATH`,
`HOME`, `USER`, locale (`LANG`, `LC_*`), `TERM`, `TZ`, temp dirs, `VIRTUAL_ENV`, non-secret
`PYTHON*` settings, `XDG_*` dirs, `CI`, colour flags and CA-bundle paths. Everything else —
API keys, bot tokens, cloud credentials — is dropped.

Extra names can be passed through with `NAKAMA_COMMAND_ENV_ALLOW=NAME1,NAME2` (the benchmark
uses this for `BENCH_NET_LOG`). Names that look secret (`KEY`, `TOKEN`, `SECRET`, `PASSW`,
`AUTH`, `CREDENTIAL`, `SESSION`, `COOKIE`, `PRIVATE`) are refused even when listed.

## Logging

Command strings are passed through `redact_command` before they are logged by the router or
the command tool: `Bearer`/`token` values, `*KEY=`/`*TOKEN=`/`*SECRET=`-style assignments,
`--password`/`--token` flags and `user:password@` URL credentials are masked. Redaction is
best-effort pattern matching; do not put credentials in commands.

## Tests

- `tests/security/test_command_policy.py`: the adversarial corpus (allow, approval and deny,
  including chaining and metacharacter bypasses), a no-spawn check for every blocked command in
  non-interactive mode, timeout and cancellation reaping a grandchild, output flood
  truncation, environment scrub and a secret sentinel that must not reach the child or logs.
- `tests/security/test_git_write_denial.py`: the `.git` write deny (helper, `write_file`,
  `SafetyManager` apply and rollback, MCP filesystem server) with nested repos, gitfiles,
  case variants, symlinks and the no-approval-prompt check.
- `tests/test_tools.py`, `tests/test_retrieval_safety.py`: result shape and the retrieval
  guard working together with the policy.
