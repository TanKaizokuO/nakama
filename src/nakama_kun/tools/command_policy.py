"""tools/command_policy.py — Pre-execution policy for ``run_command``.

Every command string is classified *before* any process is created:

* ``ALLOW``              — an understood, low-risk form; runs immediately.
* ``APPROVAL_REQUIRED``  — runs only after an interactive (terminal) approval.
  Non-interactive modes (Telegram, web, benchmark, tests) have no approver,
  so these commands are refused there.
* ``DENY``               — never runs, approval or not.

The classifier is deliberately conservative: it tokenises the command with
``shlex``, splits it on shell operators and classifies every simple command.
Forms it cannot inspect (command substitution, subshells, here-docs,
background jobs, nested ``sh -c`` code, piping into an interpreter) are
denied rather than guessed at.  Inline interpreter code (``python -c``,
``node -e``) and unknown programs need approval.

This is a policy, not a sandbox.  An allowed interpreter (``python``,
``node``) can still do anything the user account can do; see
``docs/SECURITY.md`` for the trust boundary.
"""

from __future__ import annotations

import enum
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class Verdict(enum.StrEnum):
    ALLOW = "allow"
    APPROVAL_REQUIRED = "approval_required"
    DENY = "deny"


_SEVERITY = {Verdict.ALLOW: 0, Verdict.APPROVAL_REQUIRED: 1, Verdict.DENY: 2}


@dataclass(frozen=True)
class PolicyDecision:
    """Outcome of :func:`classify_command`.

    ``argv`` is set when the command is a single simple command that can be
    executed directly, without a shell.
    """

    verdict: Verdict
    reason: str
    argv: tuple[str, ...] | None = None


class CommandApprover(Protocol):
    """Asks a human to approve an approval-required command."""

    async def approve_command(self, cmd: str, reason: str) -> bool: ...


# ---------------------------------------------------------------------------
# Command tables
# ---------------------------------------------------------------------------

_PRIVILEGE = frozenset(
    {"sudo", "su", "doas", "pkexec", "runuser", "chroot", "setpriv", "sg", "newgrp", "capsh"}
)
_SHELLS = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "csh", "tcsh", "ash", "busybox"}
)
_DYNAMIC_EVAL = frozenset(
    {"eval", "exec", "source", ".", "trap", "alias", "builtin", "enable", "coproc", "function"}
)
_SYSTEM_DESTRUCTIVE = frozenset(
    {
        "fdisk", "sfdisk", "gdisk", "parted", "wipefs", "shred", "mkswap", "swapoff",
        "shutdown", "reboot", "halt", "poweroff", "init", "telinit",
        "mount", "umount", "insmod", "rmmod", "modprobe",
        "crontab", "iptables", "nft", "useradd", "userdel", "usermod", "passwd",
        "chpasswd", "visudo",
    }
)
# Interpreters that must never receive piped input (``curl … | python``).
_INTERPRETERS = frozenset(
    {"python", "python2", "python3", "perl", "ruby", "node", "php", "lua", "rscript",
     "deno", "bun", "pwsh", "powershell", "osascript", "tclsh", "irb"}
)
_NETWORK = frozenset(
    {"curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat", "socat",
     "telnet", "ftp", "aria2c"}
)
_SYSTEM_PACKAGE_MANAGERS = frozenset(
    {"apt", "apt-get", "dpkg", "dnf", "yum", "rpm", "pacman", "zypper", "brew", "snap",
     "flatpak", "apk", "port", "choco", "winget", "conda", "mamba"}
)
_READ_ONLY = frozenset(
    {
        "ls", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "ag", "echo",
        "printf", "pwd", "true", "false", "test", "[", "which", "file", "stat", "du", "df",
        "sort", "uniq", "cut", "tr", "diff", "cmp", "tree", "basename", "dirname",
        "realpath", "readlink", "date", "sleep", "seq", "nl", "column", "jq", "yq",
        "xxd", "od", "hexdump", "md5sum", "sha1sum", "sha256sum", "cksum", "uname",
        "whoami", "id", "hostname", "printenv", "ps", "exit", "fold",
        "paste", "comm", "join", "rev", "tac", "expr", "strings", "type", "locale",
    }
)
# awk programs can run ``system()``, pipe to/from commands and write files, and
# the program text is not worth parsing: every awk needs approval.
_AWK = frozenset({"awk", "gawk", "mawk", "nawk", "original-awk", "igawk", "pgawk"})
# Pagers offer shell escapes (``!cmd``, ``v``) and ``+cmd`` start-up commands.
_PAGERS = frozenset({"less", "more", "most", "pg"})
_DEV_TOOLS = frozenset(
    {"python", "python3", "pytest", "py.test", "node", "ruff", "mypy", "black", "isort",
     "flake8", "pylint", "pyright", "coverage", "tox", "nox", "make", "tsc", "eslint",
     "prettier", "jest", "vitest", "rustc", "gcc", "cc", "clang", "javac", "java"}
)
# File-mutating commands whose path arguments must stay inside the workspace.
_FILE_WRITERS = frozenset(
    {"touch", "mkdir", "cp", "mv", "ln", "tee", "chmod", "rm", "rmdir", "truncate",
     "install", "sed", "chown", "chgrp", "unlink", "patch"}
)
_SHELL_BUILTINS = frozenset(
    {"cd", "exit", "export", "unset", "set", "ulimit", "umask", "wait", "read", "shift",
     "type", "local", "return"}
)
_TRANSPARENT_WRAPPERS = frozenset({"nohup", "time", "nice", "timeout", "stdbuf", "command"})

_DANGEROUS_ASSIGNMENTS = frozenset(
    {"LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "PATH", "BASH_ENV", "ENV", "IFS",
     "PROMPT_COMMAND", "PYTHONSTARTUP", "NODE_OPTIONS", "PERL5OPT", "GIT_SSH_COMMAND"}
)

# Install-like subcommands per package tool.
_INSTALL_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "pip": frozenset({"install", "uninstall", "download", "wheel"}),
    "pip3": frozenset({"install", "uninstall", "download", "wheel"}),
    "pipenv": frozenset({"install", "uninstall", "update", "sync"}),
    "poetry": frozenset({"add", "remove", "install", "update", "publish"}),
    "npm": frozenset({"install", "i", "ci", "add", "update", "upgrade", "uninstall",
                      "remove", "rm", "publish", "link", "exec", "x"}),
    "yarn": frozenset({"add", "install", "upgrade", "remove", "publish", "dlx"}),
    "pnpm": frozenset({"add", "install", "i", "update", "upgrade", "remove", "rm",
                       "publish", "dlx"}),
    "cargo": frozenset({"install", "add", "rm", "remove", "publish", "uninstall"}),
    "gem": frozenset({"install", "uninstall", "update", "push"}),
    "go": frozenset({"install", "get"}),
    "uv": frozenset({"add", "remove", "sync", "lock", "pip", "tool", "publish", "self",
                     "python"}),
}
_INSTALL_SUBCOMMANDS["pnpm"] = _INSTALL_SUBCOMMANDS["pnpm"] | {"exec"}
_INSTALL_SUBCOMMANDS["yarn"] = _INSTALL_SUBCOMMANDS["yarn"] | {"exec"}
# ``<tool> run CMD`` executes CMD; the inner command is classified instead.
_RUNNERS = frozenset({"uv", "poetry", "pipenv"})
_RUN_NO_VALUE_OPTS = frozenset(
    {"--locked", "--frozen", "--no-sync", "--offline", "--quiet", "-q", "--no-dev",
     "--isolated", "--exact", "--no-project", "--active", "--no-progress", "--no-config",
     "--no-cache", "--all-extras", "--all-groups", "--no-editable"}
)
# Local git subcommands that never run an external program on their own.  Anything
# else may be an alias or an external ``git-<name>`` program (or ``difftool``,
# ``bisect run``, ``hook run``...), so it needs approval.
_GIT_LOCAL = frozenset(
    {"", "status", "log", "diff", "show", "branch", "tag", "add", "commit", "checkout",
     "switch", "restore", "reset", "stash", "merge", "cherry-pick", "revert", "blame",
     "annotate", "rev-parse", "rev-list", "ls-files", "ls-tree", "cat-file", "describe",
     "shortlog", "grep", "mv", "rm", "show-ref", "for-each-ref", "diff-tree", "diff-files",
     "diff-index", "merge-base", "name-rev", "count-objects", "check-ignore", "check-attr",
     "init", "notes", "whatchanged", "range-diff", "cherry", "show-branch", "symbolic-ref",
     "version", "fsck", "verify-commit"}
)
# Global git options that are harmless; any other leading option needs approval.
_GIT_SAFE_GLOBAL_OPTS = frozenset(
    {"--no-pager", "-P", "--version", "--bare", "--no-optional-locks", "--no-replace-objects",
     "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs"}
)
# Git options that run a program or write to an arbitrary path.
_GIT_RISKY_ARGS = ("--output", "--ext-diff", "--open-files-in-pager", "--template")
_GIT_APPROVAL = frozenset(
    {"push", "pull", "fetch", "clone", "clean", "rebase", "filter-branch", "filter-repo",
     "config", "remote", "submodule", "gc", "prune", "reflog", "update-ref", "worktree",
     "am", "apply", "daemon", "credential", "send-email", "archive"}
)

_SENSITIVE_PATH = re.compile(
    r"(^|/)(\.ssh|\.aws|\.gnupg|\.kube|\.docker|\.config/gh|\.azure|\.gcloud)(/|$)"
    r"|(^|/)(\.netrc|\.pypirc|\.npmrc|\.git-credentials|\.pgpass|id_rsa|id_ed25519|id_ecdsa)$"
    r"|(^|/)\.env(\.[\w.-]+)?$"
    r"|^/etc/(shadow|gshadow|sudoers)"
    r"|^/proc/[^/]+/environ$",
)
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_REDIRECT_WRITE = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
_REDIRECT_DUP = frozenset({">&", "<&"})
_REDIRECT_READ = frozenset({"<"})
_HEREDOC = frozenset({"<<", "<<<", "<<-"})
_SEGMENT_OPS = frozenset({";", "&&", "||"})
_PIPE_OPS = frozenset({"|", "|&"})
_PUNCT = set("();<>|&")
_GLOB_OR_EXPANSION = set("*?[]~$`{}!")
_STANDARD_BIN_DIRS = ("/usr/bin", "/bin", "/usr/local/bin", "/usr/sbin", "/sbin")


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _scan_raw(cmd: str) -> tuple[str | None, bool]:
    """Scan *cmd* respecting quotes.

    Returns ``(deny_reason, has_variable_expansion)``.
    """
    in_single = in_double = False
    has_var = False
    i = 0
    while i < len(cmd):
        c = cmd[i]
        nxt = cmd[i + 1 : i + 2]
        if in_single:
            if c == "'":
                in_single = False
        elif c == "\\":
            i += 2
            continue
        elif c == "'" and not in_double:
            in_single = True
        elif c == '"':
            in_double = not in_double
        elif c == "`":
            return "command substitution (backticks) is not supported", has_var
        elif c == "$":
            if nxt == "(":
                return "command substitution $(...) is not supported", has_var
            if nxt == "{":
                return "parameter expansion ${...} is not supported", has_var
            if nxt == "'":
                return "ANSI-C quoting $'...' is not supported", has_var
            if nxt and (nxt.isalnum() or nxt in "_@*#?!$-"):
                has_var = True
        elif c in "<>" and nxt == "(" and not in_double:
            return "process substitution is not supported", has_var
        i += 1
    if in_single or in_double:
        return "unbalanced quotes", has_var
    return None, has_var


def _tokenize(cmd: str) -> list[str]:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def _is_operator(tok: str) -> bool:
    return bool(tok) and all(ch in _PUNCT for ch in tok)


@dataclass
class _Segment:
    argv: list[str]
    write_targets: list[str]
    read_targets: list[str]
    piped_into: bool  # receives the previous segment's stdout


def _split_segments(tokens: list[str]) -> tuple[list[_Segment], str | None]:
    segments: list[_Segment] = []
    cur = _Segment([], [], [], False)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not _is_operator(tok):
            cur.argv.append(tok)
            i += 1
            continue
        if "(" in tok or ")" in tok:
            return [], "subshells, grouping and function definitions are not supported"
        if tok in _HEREDOC:
            return [], "here-documents are not supported"
        if tok == "&":
            return [], "background jobs (&) are not supported"
        if tok in _SEGMENT_OPS or tok in _PIPE_OPS:
            if not cur.argv:
                return [], f"empty command around operator {tok!r}"
            segments.append(cur)
            cur = _Segment([], [], [], tok in _PIPE_OPS)
            i += 1
            continue
        if tok in _REDIRECT_WRITE or tok in _REDIRECT_DUP or tok in _REDIRECT_READ:
            if i + 1 >= len(tokens) or _is_operator(tokens[i + 1]):
                return [], f"redirection {tok!r} without a target"
            target = tokens[i + 1]
            if cur.argv and cur.argv[-1].isdigit():
                cur.argv.pop()  # file-descriptor number, e.g. 2>file
            if tok in _REDIRECT_DUP:
                if not (target.isdigit() or target == "-"):
                    cur.write_targets.append(target)
            elif tok in _REDIRECT_READ:
                cur.read_targets.append(target)
            else:
                cur.write_targets.append(target)
            i += 2
            continue
        return [], f"unsupported shell operator {tok!r}"
    if cur.argv:
        segments.append(cur)
    elif segments or cur.write_targets or cur.read_targets:
        return [], "command ends with a dangling operator"
    return segments, None


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def _resolve(arg: str, cwd: Path) -> Path:
    text = os.path.expanduser(arg)
    for idx, ch in enumerate(text):
        if ch in "*?[":
            text = text[:idx] or "."
            break
    p = Path(text)
    if not p.is_absolute():
        p = cwd / p
    return p.resolve()


def _outside(arg: str, cwd: Path, root: Path) -> bool:
    if arg == "/dev/null":
        return False
    try:
        _resolve(arg, cwd).relative_to(root)
    except ValueError:
        return True
    return False


def _is_sensitive(arg: str, cwd: Path) -> bool:
    if _SENSITIVE_PATH.search(arg):
        return True
    try:
        return bool(_SENSITIVE_PATH.search(str(_resolve(arg, cwd))))
    except (OSError, RuntimeError):
        return True


def _operands(argv: list[str]) -> list[str]:
    """Non-option arguments (everything after ``--`` counts as an operand)."""
    out: list[str] = []
    after_dd = False
    for a in argv:
        if after_dd:
            out.append(a)
        elif a == "--":
            after_dd = True
        elif not a.startswith("-") or a == "-":
            out.append(a)
    return out


def _unwrap(argv: list[str]) -> list[str]:
    """Strip transparent wrappers such as ``nohup``, ``time`` and ``timeout``."""
    while argv and os.path.basename(argv[0]) in _TRANSPARENT_WRAPPERS:
        name = os.path.basename(argv[0])
        rest = argv[1:]
        if name == "command" and rest and rest[0] in {"-v", "-V"}:
            return argv  # ``command -v x`` only looks up a name
        while rest and rest[0].startswith("-"):
            opt = rest.pop(0)
            takes_value = {"-n", "-s", "-k", "--signal", "--kill-after"}
            if name in {"nice", "timeout"} and opt in takes_value and rest:
                rest.pop(0)
        if name == "timeout" and rest:
            rest.pop(0)  # duration
        argv = rest
    return argv


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _classify_segment(seg: _Segment, cwd: Path, root: Path) -> tuple[Verdict, str, Path]:
    """Classify one simple command. Returns (verdict, reason, new_cwd)."""
    argv = list(seg.argv)

    # Redirections first: they apply whatever the program is.
    for target in seg.write_targets:
        if _outside(target, cwd, root):
            return Verdict.DENY, f"redirection writes outside the workspace: {target}", cwd
    for target in seg.read_targets:
        if _is_sensitive(target, cwd):
            return Verdict.APPROVAL_REQUIRED, f"reads a credential path: {target}", cwd

    assignments: list[str] = []
    while argv and _ASSIGNMENT.match(argv[0]):
        assignments.append(argv.pop(0).split("=", 1)[0])
    for name in assignments:
        if name in _DANGEROUS_ASSIGNMENTS:
            return Verdict.DENY, f"overriding {name} is not allowed", cwd
    if assignments:
        return Verdict.APPROVAL_REQUIRED, "environment assignments before a command", cwd

    argv = _unwrap(argv)
    if not argv:
        return Verdict.DENY, "empty command", cwd

    prog = argv[0]
    name = os.path.basename(prog).lower()
    args = argv[1:]

    if name in _PRIVILEGE:
        return Verdict.DENY, f"privilege elevation ({name})", cwd
    if name in _DYNAMIC_EVAL:
        return Verdict.DENY, f"dynamic evaluation ({name}) cannot be inspected", cwd
    if name in {"{", "}", "if", "then", "fi", "for", "while", "until", "do", "done",
                "case", "esac"}:
        return Verdict.DENY, "shell control structures are not supported", cwd
    if name in _SYSTEM_DESTRUCTIVE or name.startswith("mkfs"):
        return Verdict.DENY, f"system-level destructive command ({name})", cwd
    if seg.piped_into and (name in _SHELLS or name in _INTERPRETERS or _is_python(name)):
        return Verdict.DENY, f"piping into an interpreter ({name})", cwd
    if name in _SHELLS:
        if any(a.startswith("-") and "c" in a for a in args if not a.startswith("--")):
            return Verdict.DENY, f"nested shell code ({name} -c) cannot be inspected", cwd
        return Verdict.APPROVAL_REQUIRED, f"runs a shell script with {name}", cwd

    # Every path argument of any command must avoid credential files.
    for a in args:
        if not a.startswith("-") and _is_sensitive(a, cwd):
            return Verdict.APPROVAL_REQUIRED, f"reads a credential path: {a}", cwd

    if "/" in prog and os.path.dirname(prog) not in _STANDARD_BIN_DIRS:
        return Verdict.APPROVAL_REQUIRED, f"runs a path-qualified program: {prog}", cwd

    if name == "cd":
        target = args[0] if args else "~"
        if _outside(target, cwd, root):
            return Verdict.DENY, f"cd leaves the workspace: {target}", cwd
        return Verdict.ALLOW, "cd inside workspace", _resolve(target, cwd)

    if name in {"kill", "pkill", "killall"}:
        if name == "kill" and "-1" in args[-1:]:
            return Verdict.DENY, "kill -1 signals every process", cwd
        return Verdict.APPROVAL_REQUIRED, f"signals processes ({name})", cwd

    if name == "dd":
        for a in args:
            if a.startswith("of="):
                dest = a[3:]
                if dest.startswith("/dev/") or _outside(dest, cwd, root):
                    return Verdict.DENY, f"dd writes outside the workspace: {dest}", cwd
        return Verdict.APPROVAL_REQUIRED, "raw copy with dd", cwd

    if name in _AWK:
        return (
            Verdict.APPROVAL_REQUIRED,
            f"awk programs can run commands and write files ({name})",
            cwd,
        )
    if name in _PAGERS:
        return Verdict.APPROVAL_REQUIRED, f"pager with shell escapes ({name})", cwd

    sed_args = _parse_sed(args) if name == "sed" else None
    if sed_args is not None and not sed_args.in_place:
        if sed_args.unsafe:
            return Verdict.APPROVAL_REQUIRED, "sed script may run commands or write files", cwd
        return Verdict.ALLOW, "sed without in-place edit", cwd

    if name in _FILE_WRITERS:
        ops = _operands(args)
        if sed_args is not None:
            ops = sed_args.files
        if name in {"chmod", "chown", "chgrp"} and ops:
            ops = ops[1:]  # mode / owner
        for a in ops:
            if _outside(a, cwd, root):
                return Verdict.DENY, f"{name} touches a path outside the workspace: {a}", cwd
        if name == "rm":
            flags = "".join(a for a in args if a.startswith("-") and not a.startswith("--"))
            long_flags = {a for a in args if a.startswith("--")}
            home = Path(os.path.expanduser("~")).resolve()
            for a in ops:
                resolved = _resolve(a, cwd)
                if resolved in (root, home) or root.is_relative_to(resolved):
                    return Verdict.DENY, f"rm targets the workspace, home or an ancestor: {a}", cwd
            if "r" in flags or "R" in flags or "f" in flags or long_flags & {
                "--recursive", "--force"}:
                return Verdict.APPROVAL_REQUIRED, "recursive or forced delete", cwd
        if name in {"chown", "chgrp"}:
            return Verdict.APPROVAL_REQUIRED, f"changes ownership ({name})", cwd
        if sed_args is not None and sed_args.unsafe:
            return Verdict.APPROVAL_REQUIRED, "sed script may run commands or write files", cwd
        return Verdict.ALLOW, f"{name} inside the workspace", cwd

    risk = _output_or_exec_flag(name, args)
    if risk:
        return Verdict.APPROVAL_REQUIRED, risk, cwd

    if name in _NETWORK:
        return Verdict.APPROVAL_REQUIRED, f"network access ({name})", cwd
    if name in _SYSTEM_PACKAGE_MANAGERS:
        return Verdict.APPROVAL_REQUIRED, f"system package manager ({name})", cwd

    sub = next((a for a in args if not a.startswith("-")), "")
    if name in _RUNNERS and "run" in args:
        return _classify_runner(name, args, seg, cwd, root)
    if name in _INSTALL_SUBCOMMANDS:
        if sub in _INSTALL_SUBCOMMANDS[name]:
            return Verdict.APPROVAL_REQUIRED, f"package installation ({name} {sub})", cwd
        return Verdict.ALLOW, f"{name} {sub}".strip(), cwd
    if name in {"npx", "pipx", "uvx", "bunx"}:
        return Verdict.APPROVAL_REQUIRED, f"downloads and runs packages ({name})", cwd

    if name == "git":
        rest = list(args)
        while rest and rest[0].startswith("-"):
            opt = rest.pop(0)
            if opt == "-C":
                if rest:
                    target = rest.pop(0)
                    if _outside(target, cwd, root):
                        return Verdict.DENY, f"git -C leaves the workspace: {target}", cwd
                continue
            if opt not in _GIT_SAFE_GLOBAL_OPTS:
                return Verdict.APPROVAL_REQUIRED, f"git {opt} can run configured commands", cwd
        sub = rest[0] if rest else ""
        if sub in _GIT_APPROVAL:
            return Verdict.APPROVAL_REQUIRED, f"git {sub} changes remote or history state", cwd
        if sub not in _GIT_LOCAL:
            return (
                Verdict.APPROVAL_REQUIRED,
                f"git {sub} may run an alias, tool or external program",
                cwd,
            )
        if any(a.startswith(_GIT_RISKY_ARGS) for a in rest) or (
            sub == "grep" and _short_flag(rest, "O", "efmAB")
        ):
            return (
                Verdict.APPROVAL_REQUIRED,
                f"git {sub} option runs a program or writes a file",
                cwd,
            )
        if sub == "reset" and "--hard" in args:
            return Verdict.APPROVAL_REQUIRED, "git reset --hard discards work", cwd
        if sub == "branch" and any(a in {"-D", "-d", "--delete"} for a in args):
            return Verdict.APPROVAL_REQUIRED, "git branch delete", cwd
        if sub in {"checkout", "restore"} and ("--" in args or "." in args):
            return Verdict.APPROVAL_REQUIRED, f"git {sub} discards work", cwd
        return Verdict.ALLOW, f"git {sub}".strip(), cwd

    if name == "find":
        risky = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf",
            "-fls"}
        if risky & set(args):
            return Verdict.APPROVAL_REQUIRED, "find with -exec/-delete", cwd
        return Verdict.ALLOW, "find", cwd
    if name in {"xargs", "parallel", "watch", "env", "nohup", "script", "expect"}:
        if name == "env" and not args:
            return Verdict.ALLOW, "env listing", cwd
        return Verdict.APPROVAL_REQUIRED, f"{name} runs arbitrary commands", cwd

    if _is_python(name) and _python_inline_code(args):
        return Verdict.APPROVAL_REQUIRED, f"runs inline code ({name} -c)", cwd
    if name == "node" and _node_inline_code(args):
        return Verdict.APPROVAL_REQUIRED, "runs inline code (node -e/-p)", cwd

    if name in _READ_ONLY or name in _DEV_TOOLS or _is_python(name):
        return Verdict.ALLOW, name, cwd

    return Verdict.APPROVAL_REQUIRED, f"unrecognised program ({name})", cwd


def _is_python(name: str) -> bool:
    return name in {"python", "python3"} or re.fullmatch(r"python\d(\.\d+)?", name) is not None


def _python_inline_code(args: list[str]) -> bool:
    """True when the interpreter options include ``-c`` (alone or clustered, e.g. ``-Ic``).

    Scanning stops at the script operand, ``-m`` or ``-``: later tokens belong
    to the program, not to the interpreter.
    """
    it = iter(args)
    for a in it:
        if a in {"-", "--"} or not a.startswith("-"):
            return False
        if a.startswith("--"):
            continue
        cluster = a[1:]
        for i, ch in enumerate(cluster):
            if ch == "c":
                return True
            if ch == "m":  # module mode: the rest are the module's arguments
                return False
            if ch in "WXQ":  # this option's value is the rest of the cluster or the next token
                if i == len(cluster) - 1:
                    next(it, None)
                break
    return False


def _node_inline_code(args: list[str]) -> bool:
    """True when node is given code on the command line (``-e``, ``-p``, ``--eval``, ``--print``)."""
    for a in args:
        if a == "--" or not a.startswith("-"):
            return False
        if a in {"-e", "-p", "-pe", "-ep", "--eval", "--print"} or a.startswith(
            ("--eval=", "--print=")
        ):
            return True
    return False


def _short_flag(args: list[str], flags: str, value_opts: str = "") -> bool:
    """True when a short-option cluster in *args* contains any char of *flags*.

    A char in *value_opts* takes the rest of its cluster as a value, so scanning
    of that cluster stops there.  Scanning stops at ``--``.
    """
    for a in args:
        if a == "--":
            return False
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            for ch in a[1:]:
                if ch in flags:
                    return True
                if ch in value_opts:
                    break
    return False


def _long_flag(args: list[str], names: tuple[str, ...]) -> bool:
    """True when *args* has a long option ``--name`` or ``--name=value``."""
    for a in args:
        if a == "--":
            return False
        if any(a == n or a.startswith(n + "=") for n in names):
            return True
    return False


def _output_or_exec_flag(name: str, args: list[str]) -> str:
    """Reason when an allowlisted program gets an option that can write a file or
    run a program; empty when no such option is present."""
    if name == "sort" and (
        _short_flag(args, "o", "kTSt") or _long_flag(args, ("--output", "--compress-program"))
    ):
        return "sort output file or compress program"
    if name == "uniq" and len(_uniq_operands(args)) >= 2:
        return "uniq writes its second operand"
    if name == "tree" and (_short_flag(args, "o", "LPIHT") or _long_flag(args, ("--output",))):
        return "tree writes an output file"
    if name == "xxd" and len(_operands(args)) >= 2:
        return "xxd writes its second operand"
    if name == "yq" and (
        _short_flag(args, "is", "pIofL")
        or any(a.startswith(("--inplace", "--split", "--security")) for a in args)
    ):
        return "yq in-place edit, split output or system operator"
    if name in {"rg", "ag"} and _long_flag(args, ("--pre", "--hostname-bin", "--pager")):
        return f"{name} option runs an external program"
    if name == "file" and (_short_flag(args, "C", "fmeFMP") or _long_flag(args, ("--compile",))):
        return "file -C writes a compiled magic file"
    return ""


def _uniq_operands(args: list[str]) -> list[str]:
    """INPUT/OUTPUT operands of ``uniq``, skipping the values of -f/-s/-w."""
    out: list[str] = []
    skip = after_dd = False
    for a in args:
        if skip:
            skip = False
        elif after_dd:
            out.append(a)
        elif a == "--":
            after_dd = True
        elif a in {"--skip-fields", "--skip-chars", "--check-chars"}:
            skip = True
        elif a.startswith("--"):
            continue
        elif a.startswith("-") and a != "-":
            for i, ch in enumerate(a[1:]):
                if ch in "fsw":
                    skip = i == len(a) - 2
                    break
        else:
            out.append(a)
    return out


@dataclass
class _SedArgs:
    files: list[str]
    in_place: bool
    unsafe: bool  # a script that may run commands or write files, or one we cannot see


# One simple sed command: optional address, optional ``!``, then print/delete/quit/hold-space
# commands or an ``s`` command whose flags exclude ``e`` and ``w``.
_SED_ADDR = r"(?:\d+(?:~\d+)?|\$|/(?:[^/\\\n]|\\.)*/[IM]?)"
def _sed_s_command(delim: str) -> str:
    d = re.escape(delim)
    part = rf"(?:[^{d}\\\n]|\\.)*"
    return rf"s{d}{part}{d}{part}{d}[gpiImM0-9]*"


_SED_S = "(?:" + "|".join(_sed_s_command(d) for d in "/|,#") + ")"
_SED_CMD = rf"(?:{_SED_ADDR}(?:,(?:{_SED_ADDR}|\+\d+))?)?\s*!?\s*(?:[pdqQ=nNDPgGhHx]|{_SED_S})"
_SED_SAFE_SCRIPT = re.compile(rf"\s*{_SED_CMD}(?:\s*;\s*{_SED_CMD})*\s*;?\s*")
_SED_NO_ARG_LONG = frozenset(
    {"--quiet", "--silent", "--regexp-extended", "--separate", "--unbuffered", "--null-data",
     "--posix", "--follow-symlinks", "--binary", "--zero-terminated", "--sandbox", "--debug"}
)


def _sed_script_is_safe(script: str) -> bool:
    return _SED_SAFE_SCRIPT.fullmatch(script) is not None


def _parse_sed(args: list[str]) -> _SedArgs:
    """Split ``sed`` arguments into files, in-place flag and script safety.

    ``e``/``w``/``r`` commands and ``s///e``/``s///w`` run commands or touch files,
    so only a small whitelist of script forms counts as safe; ``-f`` scripts are
    never inspected.  ``--sandbox`` makes sed itself reject those commands.
    """
    scripts: list[str] = []
    operands: list[str] = []
    in_place = unsafe = sandbox = False
    it = iter(args)
    for a in it:
        if a == "--":
            operands.extend(it)
            break
        if a.startswith("--"):
            opt, eq, val = a.partition("=")
            if opt == "--sandbox":
                sandbox = True
            elif opt == "--in-place":
                in_place = True
            elif opt == "--expression":
                scripts.append(val if eq else next(it, ""))
            elif opt == "--line-length":
                if not eq:
                    next(it, None)
            elif opt not in _SED_NO_ARG_LONG:
                unsafe = True  # --file and anything unknown
            continue
        if a.startswith("-") and a != "-":
            cluster = a[1:]
            for i, ch in enumerate(cluster):
                rest = cluster[i + 1 :]
                if ch == "i":
                    in_place = True
                    break
                if ch == "e":
                    scripts.append(rest or next(it, ""))
                    break
                if ch == "l":
                    if not rest:
                        next(it, None)
                    break
                if ch not in "nErsubz":
                    unsafe = True  # -f, --help and anything unknown
                    break
            continue
        operands.append(a)
    if not scripts and not unsafe and operands:
        scripts.append(operands.pop(0))
    if not sandbox and not all(_sed_script_is_safe(sc) for sc in scripts):
        unsafe = True
    return _SedArgs(operands, in_place, unsafe)


def _classify_runner(
    name: str, args: list[str], seg: _Segment, cwd: Path, root: Path
) -> tuple[Verdict, str, Path]:
    """``uv run`` / ``poetry run`` / ``pipenv run``: classify the command they execute.

    Only options known to take no value are skipped; any other option could hide
    the real command behind a value, so it needs approval.
    """
    idx = args.index("run")
    if not all(a in _RUN_NO_VALUE_OPTS for a in args[:idx]):
        return Verdict.APPROVAL_REQUIRED, f"{name} run with unrecognised options", cwd
    rest = args[idx + 1 :]
    while rest and rest[0].startswith("-"):
        opt = rest.pop(0)
        if opt == "--":
            break
        if opt not in _RUN_NO_VALUE_OPTS:
            return Verdict.APPROVAL_REQUIRED, f"{name} run with unrecognised option {opt}", cwd
    if not rest:
        return Verdict.APPROVAL_REQUIRED, f"{name} run without a command", cwd
    inner = _Segment(rest, [], [], seg.piped_into)
    verdict, reason, _ = _classify_segment(inner, cwd, root)
    return verdict, f"{name} run: {reason}", cwd


def classify_command(cmd: str, workspace_root: str | os.PathLike[str]) -> PolicyDecision:
    """Classify *cmd* for execution inside *workspace_root* without running it."""
    if not cmd or not cmd.strip():
        return PolicyDecision(Verdict.DENY, "empty command")
    if "\x00" in cmd:
        return PolicyDecision(Verdict.DENY, "NUL byte in command")
    if "\n" in cmd or "\r" in cmd:
        return PolicyDecision(Verdict.DENY, "multi-line commands are not supported")

    deny, has_var = _scan_raw(cmd)
    if deny:
        return PolicyDecision(Verdict.DENY, deny)
    try:
        tokens = _tokenize(cmd)
    except ValueError as exc:
        return PolicyDecision(Verdict.DENY, f"ambiguous command: {exc}")

    segments, err = _split_segments(tokens)
    if err:
        return PolicyDecision(Verdict.DENY, err)
    if not segments:
        return PolicyDecision(Verdict.DENY, "empty command")

    root = Path(workspace_root).resolve()
    cwd = root
    verdict, reason = Verdict.ALLOW, "allowed"
    reasons: list[str] = []
    for seg in segments:
        v, r, cwd = _classify_segment(seg, cwd, root)
        reasons.append(r)
        if _SEVERITY[v] > _SEVERITY[verdict]:
            verdict, reason = v, r
        if verdict is Verdict.DENY:
            return PolicyDecision(verdict, reason)
    if has_var and verdict is Verdict.ALLOW:
        verdict, reason = Verdict.APPROVAL_REQUIRED, "variable expansion makes the command ambiguous"
    if verdict is Verdict.ALLOW:
        reason = "; ".join(reasons)

    argv: tuple[str, ...] | None = None
    only = segments[0]
    if (
        len(segments) == 1
        and not only.write_targets
        and not only.read_targets
        and not _ASSIGNMENT.match(only.argv[0])
        and os.path.basename(only.argv[0]) not in _SHELL_BUILTINS
        and not (set(cmd) & _GLOB_OR_EXPANSION)
    ):
        argv = tuple(only.argv)
    return PolicyDecision(verdict, reason, argv)


# ---------------------------------------------------------------------------
# Log redaction
# ---------------------------------------------------------------------------

_REDACTIONS = (
    re.compile(r"(?i)\b((?:bearer|basic|token)\s+)([^\s'\"]+)"),
    re.compile(r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|AUTH)[A-Z0-9_]*\s*[=:]\s*)([^\s'\"]+)"),
    re.compile(r"(?i)(--(?:password|token|api-key|secret)[= ])(\S+)"),
    re.compile(r"(://[^/\s:@]+:)([^@\s]+)(@)"),
)


def redact_command(cmd: str) -> str:
    """Mask credential-looking values in *cmd* before it is logged."""
    out = cmd
    for pat in _REDACTIONS:
        if pat.groups == 3:
            out = pat.sub(lambda m: f"{m.group(1)}***{m.group(3)}", out)
        else:
            out = pat.sub(lambda m: f"{m.group(1)}***", out)
    return out
