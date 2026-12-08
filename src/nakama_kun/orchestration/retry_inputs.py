"""Workspace-sensitive identity for failed tool calls (H2.5, issue #12).

A failed tool call is remembered as its normalized signature plus a content
fingerprint of the workspace files it depends on. An identical call is
blocked only while those files are unchanged, so a real fix re-enables the
original validation command while an unchanged repeat stays blocked.

Relevant inputs are inferred when the failure is recorded:

1. Paths named in the call's arguments (``path``-like keys and the tokens of
   ``cmd``). Explicit path arguments are kept even when absent, so creating
   the file counts as a change.
2. Workspace files named in the failure output (tracebacks, pytest
   ``file:line`` lines).
3. Their bounded dependencies: for Python sources, workspace-local imports and
   string literals that name an existing workspace file (``open('data.json')``).
   The closure stops at ``MAX_RELEVANT_FILES`` files.

If nothing is inferred the dependency set is *unknown*. Then any file the
agent writes (as recorded by the router's ``write_snapshot`` evidence) counts
as relevant, so an edit anywhere can re-enable the call, but an untouched
workspace still blocks it. Hashes reuse :func:`fingerprint_file` from the
evidence module; nothing here walks the whole workspace.
"""

from __future__ import annotations

import ast
import re
import shlex
from collections.abc import Iterable
from pathlib import Path
from typing import Any, TypedDict

from nakama_kun.orchestration.evidence import fingerprint_file
from nakama_kun.tools.safety import is_within_workspace

MAX_RELEVANT_FILES = 64
_ABSENT = "<absent>"
_UNREADABLE = "<unreadable>"
_PATH_ARG_KEYS = ("path", "file_path", "file", "TargetFile", "target", "directory")
_IGNORED_PARTS = frozenset({".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache"})
_PATH_TOKEN = re.compile(r"[\w./\\-]*[\w-]+\.[A-Za-z0-9]{1,8}\b")


class FailedAttempt(TypedDict):
    """One failed tool call and the workspace inputs it was judged against."""

    tool: str
    signature: str
    arguments: str
    error: str
    relevant_inputs: dict[str, str]
    dependencies_known: bool


class ValidationFailure(TypedDict):
    """A validation command the verifier saw fail."""

    cmd: str
    exit_code: int | None
    passed: int | None
    failed: int | None
    errors: int | None
    output: str


def workspace_root_of(registry: Any, default: object = None) -> Path:
    """The workspace root the registry's tools run in (falls back to *default* or cwd)."""
    tools = getattr(registry, "_tools", None)
    if isinstance(tools, dict):
        for tool in tools.values():
            for attr in ("_workspace_root", "cwd"):
                value = getattr(tool, attr, None)
                if isinstance(value, (str, Path)) and str(value):
                    return Path(value).resolve()
    return Path(str(default) if default else Path.cwd()).resolve()


def _resolve(token: str, root: Path) -> Path | None:
    token = token.strip().strip("'\"`()[],;")
    token = re.sub(r":\d+(:\d+)?$", "", token)
    token = token.split("::", 1)[0]
    if not token or token.startswith("-"):
        return None
    try:
        candidate = Path(token)
        resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
        resolved.relative_to(root)
    except (ValueError, OSError):
        return None
    if any(part in _IGNORED_PARTS for part in resolved.relative_to(root).parts):
        return None
    return resolved


def _python_dependencies(source: Path, root: Path) -> list[Path]:
    try:
        tree = ast.parse(source.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, ValueError, OSError):
        return []
    modules: list[str] = []
    literals: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
            modules.extend(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 256:
            literals.append(node.value)
    found: list[Path] = []
    bases = (root, source.parent)
    for module in modules:
        rel = Path(*module.split("."))
        for base in bases:
            for candidate in (base / rel.with_suffix(".py"), base / rel / "__init__.py"):
                if is_within_workspace(candidate, root) and candidate.is_file():
                    found.append(candidate.resolve())
    for literal in literals:
        if not _PATH_TOKEN.fullmatch(literal):
            continue
        for base in bases:
            resolved = _resolve(literal, base)
            if resolved is not None and resolved.is_file():
                found.append(resolved)
    return [p for p in found if is_within_workspace(p, root)]


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _fingerprint(path: Path, root: Path) -> str:
    fp = fingerprint_file(path, root)
    if not fp.exists:
        return _ABSENT
    return fp.sha256 or _UNREADABLE


def infer_relevant_paths(
    arguments: dict[str, Any] | str, error_text: str, root: Path
) -> list[str]:
    """Workspace-relative paths a failed call depends on (bounded, may be empty)."""
    seeds: list[Path] = []
    explicit: list[Path] = []
    args = arguments if isinstance(arguments, dict) else {}
    for key in _PATH_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value:
            resolved = _resolve(value, root)
            if resolved is not None:
                explicit.append(resolved)
    cmd = args.get("cmd") or args.get("command")
    if isinstance(cmd, str):
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        for token in tokens:
            resolved = _resolve(token, root)
            if resolved is None:
                continue
            if resolved.is_file():
                seeds.append(resolved)
            elif resolved.is_dir() and resolved != root:
                seeds.extend(
                    sorted(
                        p
                        for p in resolved.rglob("*.py")
                        if is_within_workspace(p, root) and p.is_file()
                    )[:MAX_RELEVANT_FILES]
                )
    for match in _PATH_TOKEN.finditer(error_text or ""):
        resolved = _resolve(match.group(0), root)
        if resolved is not None and resolved.is_file():
            seeds.append(resolved)

    ordered: dict[Path, None] = dict.fromkeys(explicit)
    queue = list(dict.fromkeys(seeds))
    while queue and len(ordered) < MAX_RELEVANT_FILES:
        current = queue.pop(0)
        if current in ordered and current not in explicit:
            continue
        ordered[current] = None
        if current.suffix == ".py" and current.is_file():
            queue.extend(dep for dep in _python_dependencies(current, root) if dep not in ordered)
    return [_rel(p, root) for p in list(ordered)[:MAX_RELEVANT_FILES]]


def fingerprint_inputs(paths: Iterable[str], root: Path) -> dict[str, str]:
    """Content fingerprint (sha256, ``<absent>`` or ``<unreadable>``) per path."""
    return {rel: _fingerprint(root / rel, root) for rel in paths}


def written_paths(tool_results: Iterable[dict[str, Any]], root: Path) -> list[str]:
    """Workspace-relative paths the agent wrote, from the router's write snapshots."""
    paths: dict[str, None] = {}
    for entry in tool_results:
        snapshot = entry.get("write_snapshot")
        if not isinstance(snapshot, dict) or not snapshot.get("path"):
            continue
        resolved = _resolve(str(snapshot["path"]), root)
        if resolved is not None:
            paths[_rel(resolved, root)] = None
    return list(paths)


def record_failure(
    tool: str,
    signature: str,
    arguments: dict[str, Any] | str,
    error: str,
    root: Path,
    tool_results: Iterable[dict[str, Any]],
) -> FailedAttempt:
    """Capture a failed call with the fingerprint of its relevant inputs now."""
    from nakama_kun.orchestration.nodes import _normalize_tool_arguments

    relevant = infer_relevant_paths(arguments, error, root)
    known = bool(relevant)
    paths = relevant if known else written_paths(tool_results, root)
    return {
        "tool": tool,
        "signature": signature,
        "arguments": _normalize_tool_arguments(arguments),
        "error": (error or "")[:500],
        "relevant_inputs": fingerprint_inputs(paths, root),
        "dependencies_known": known,
    }


def inputs_changed(attempt: FailedAttempt, root: Path, tool_results: Iterable[dict[str, Any]]) -> bool:
    """True if a relevant input differs from when *attempt* failed.

    With known dependencies only those files count, so unrelated edits do not
    re-enable the call. With unknown dependencies any agent-written file counts.
    """
    stored = attempt.get("relevant_inputs", {})
    paths: list[str] = list(stored)
    if not attempt.get("dependencies_known", False):
        paths.extend(p for p in written_paths(tool_results, root) if p not in stored)
    current = fingerprint_inputs(paths, root)
    return any(stored.get(path, _ABSENT) != digest for path, digest in current.items())


def is_blocked_repeat(
    signature: str,
    attempts: Iterable[FailedAttempt],
    root: Path,
    tool_results: Iterable[dict[str, Any]],
) -> bool:
    """Block *signature* if any earlier failure of it saw the same relevant inputs."""
    results = list(tool_results)
    return any(
        a["signature"] == signature and not inputs_changed(a, root, results)
        for a in attempts
    )


class RetryGuard:
    """Decides whether an identical failed call may run again.

    Seeds itself from the typed ``retry_memory`` and from earlier tool results,
    so the Coder and the legacy executor share one policy.
    """

    def __init__(self, state: Any, root: Path) -> None:
        self.root = root
        memory = state.get("retry_memory") or {}
        self.attempts: list[FailedAttempt] = list(memory.get("failed_attempts", []))
        for entry in state.get("tool_results", []):
            attempt = entry.get("failed_attempt")
            if isinstance(attempt, dict) and attempt not in self.attempts:
                self.attempts.append(attempt)  # type: ignore[arg-type]
        typed = {a["signature"] for a in self.attempts}
        # Signatures with no recorded inputs (older state) stay blocked.
        self.untyped: set[str] = {
            s for s in memory.get("failed_attempt_signatures", []) if s not in typed
        }

    def blocks(self, signature: str, tool_results: Iterable[dict[str, Any]]) -> bool:
        if signature in self.untyped:
            return True
        return is_blocked_repeat(signature, self.attempts, self.root, tool_results)

    def record(
        self,
        tool: str,
        signature: str,
        arguments: dict[str, Any] | str,
        error: str,
        tool_results: Iterable[dict[str, Any]],
    ) -> FailedAttempt:
        attempt = record_failure(tool, signature, arguments, error, self.root, tool_results)
        self.attempts.append(attempt)
        return attempt
