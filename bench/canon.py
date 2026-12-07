"""Canonical request keys and workspace snapshots (pure, no app imports).

Replay looks a response up by ``key(descriptor)`` where the descriptor is
built from the request itself: the node that asked, the tool calls already in
its conversation, which workspace files differ from the fixture, and (for the
final report) how many tools ran. Global call order is never part of the key.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

_SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".ruff_cache"}

# Files the application itself writes into the current directory. They are not
# agent edits, so snapshots ignore them; the runner reports them separately.
RUNTIME_ARTIFACTS = frozenset(
    {"nakama_telemetry.jsonl", "nakama_memory.db", ".nakama_memory_vectors", ".rag", ".nakama_rag", "logs"}
)

NODE_UNKNOWN = "unknown"

# Order matters: the first marker found in the system prompt wins.
_NODE_MARKERS: tuple[tuple[str, str], ...] = (
    ("supervisor", "Supervisor Agent"),
    ("retriever", "Retriever Agent"),
    ("coder", "Coder Agent"),
    ("test_agent", "Test Agent"),
    ("security", "Security Agent"),
    ("reviewer", "Reviewer Agent"),
    ("verifier", "Verifier Agent"),
    ("planner", "Planner Agent"),
    ("final_response", "reporting task results"),
)


def snapshot(root: str | Path, include_runtime: bool = False) -> dict[str, str]:
    """Map workspace-relative POSIX path -> sha256 of its bytes.

    Caches and the application's own runtime artifacts are skipped unless
    *include_runtime* is set.
    """
    base = Path(root)
    skip_dirs = _SKIP_DIRS if include_runtime else _SKIP_DIRS | RUNTIME_ARTIFACTS
    result: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")):
                continue
            if not include_runtime and name in RUNTIME_ARTIFACTS:
                continue
            path = Path(dirpath) / name
            rel = path.relative_to(base).as_posix()
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Sorted paths that were created, modified or deleted between snapshots."""
    return sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))


def snapshot_digest(snap: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(snap.items())).encode()).hexdigest()


def classify_node(system_prompt: str) -> str:
    for node, marker in _NODE_MARKERS:
        if marker in system_prompt:
            return node
    return NODE_UNKNOWN


def _canonical_args(args: Any, workspace: str | None) -> Any:
    text = json.dumps(args, sort_keys=True, default=str)
    if workspace:
        text = text.replace(workspace, "<ws>")
    return json.loads(text)


def tool_call_trail(messages: Sequence[Any], workspace: str | None) -> list[list[Any]]:
    """Every [tool, args] the assistant already requested in *messages*."""
    trail: list[list[Any]] = []
    for msg in messages:
        if getattr(msg, "role", None) != "assistant":
            continue
        for call in getattr(msg, "tool_calls", None) or []:
            fn = call.function
            args = fn.get("arguments", {})
            if isinstance(args, str):
                with contextlib.suppress(json.JSONDecodeError):
                    args = json.loads(args)
            trail.append([fn.get("name", ""), _canonical_args(args, workspace)])
    return trail


_HISTORY_RE = re.compile(r"Execution History Log:\n(.*?)\n\nTelemetry State:", re.DOTALL)
_TOOL_RUNS_RE = re.compile(r"Total Tool Executions: (\d+) runs")


def supervisor_trail(user_prompt: str) -> list[str] | None:
    """Agents that already ran, each listed once in first-run order (None if unreadable).

    Some nodes re-append the whole agent history to itself, so the raw log
    repeats entries; collapsing to first occurrences keeps the key stable.
    """
    match = _HISTORY_RE.search(user_prompt)
    if not match:
        return None
    try:
        history = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    seen: list[str] = []
    for h in history:
        if isinstance(h, dict) and h.get("agent") not in (None, "SupervisorAgent"):
            name = str(h["agent"])
            if name not in seen:
                seen.append(name)
    return seen


def tool_runs(user_prompt: str) -> int | None:
    match = _TOOL_RUNS_RE.search(user_prompt)
    return int(match.group(1)) if match else None


def descriptor(
    node: str,
    trail: Iterable[Any] | None,
    changed: Iterable[str],
    runs: int | None = None,
) -> dict[str, Any]:
    return {
        "node": node,
        "trail": None if trail is None else list(trail),
        "changed": sorted(changed),
        "tool_runs": runs,
    }


def key(desc: dict[str, Any]) -> str:
    blob = json.dumps(desc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def describe_request(
    messages: Sequence[Any],
    changed: Iterable[str],
    workspace: str | None,
) -> dict[str, Any]:
    """Build the canonical descriptor for one model request."""
    system = next((m.content or "" for m in messages if m.role == "system"), "")
    last_user = next((m.content or "" for m in reversed(messages) if m.role == "user"), "")
    node = classify_node(system)
    trail: list[Any] | None
    if node == "supervisor":
        trail = supervisor_trail(last_user)
    else:
        trail = list(tool_call_trail(messages, workspace))
    runs = tool_runs(last_user) if node == "final_response" else None
    return descriptor(node, trail, changed, runs)


_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?s\b")
_ADDRESS_RE = re.compile(r"0x[0-9a-f]{6,}")
_PYLIB_RE = re.compile(r"(?:/[\w.+\-]+)+/lib/python3\.\d+")


def scrub_output(text: str, workspace: str | None) -> str:
    """Make recorded tool output reproducible: no temp or interpreter paths, addresses or durations."""
    if workspace:
        text = text.replace(workspace, "<ws>")
    text = _PYLIB_RE.sub("<pylib>", text)
    text = _ADDRESS_RE.sub("0x<addr>", text)
    return _DURATION_RE.sub("<t>s", text)
