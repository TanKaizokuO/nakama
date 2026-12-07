"""orchestration/goal_satisfaction.py — Deterministic, target-aware goal-satisfaction detector.

A retrieval goal is *proven* only when every target the user named has been
observed in successful, non-empty tool evidence of the matching kind. The goal
is parsed into structured :class:`RetrievalRequest` items:

* **read** — a named file (``README.md``, ``conf/db.conf``, ``report.pdf``).
  Proven by a successful ``read_file`` of that path, a read-style command that
  names it (``cat``/``head``/``tail``/``pdftotext``), or an EvidenceStore file
  validation read from disk or a tool.
* **list** — a named directory (``the plugins directory``, ``contents of
  /srv/app``). Proven by ``list_files`` on that path or an ``ls``/``find``/
  ``tree``/``dir`` command naming it.
* **version** — a named program (``node version``, ``version of python``).
  Proven by a command that runs that program with a version flag and prints a
  version number.

Paths match when they are equal after normalisation or the observed path ends
with ``/<target>``. A goal with no recognisable target (or an ambiguous one such
as "the current directory") is *unsupported*: the detector never short-circuits
it and normal routing decides. A retriever package is model-written prose, not
observed tool output, so it never proves a target on its own. Task types other
than retrieval are never satisfied here, so early stop can never bypass the
modification and verification gates.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from nakama_kun.orchestration.task_classifier import TaskType

EARLY_STOP_ENV = "NAKAMA_EARLY_STOP"


def early_stop_enabled() -> bool:
    """Return ``False`` when early stop is switched off (``NAKAMA_EARLY_STOP=0``).

    Used for paired on/off comparisons and as the rollback switch. Target
    validation and the modification gates stay active either way.
    """
    return os.environ.get(EARLY_STOP_ENV, "1").strip().lower() not in {"0", "false", "off", "no"}


def is_retrieval_task(task_type: Any) -> bool:
    """Case-insensitive check: the classifier emits ``retrieval``; older callers ``RETRIEVAL``."""
    return str(task_type or "").strip().lower() == TaskType.RETRIEVAL.value


# ---------------------------------------------------------------------------
# Result and request models
# ---------------------------------------------------------------------------


@dataclass
class GoalSatisfactionResult:
    """Outcome returned by :class:`GoalSatisfactionDetector`."""

    goal_satisfied: bool
    """``True`` only when every requested target has matching evidence."""

    confidence: float
    """Confidence in [0.0, 1.0]. 1.0 = deterministically certain."""

    explanation: str
    """Human-readable explanation of the verdict."""

    missing: tuple[str, ...] = field(default_factory=tuple)
    """Requested targets that still lack evidence (``kind:target``)."""


@dataclass(frozen=True)
class RetrievalRequest:
    """One target the user asked about, with the evidence kind that proves it."""

    kind: str  # "read" | "list" | "version"
    target: str

    def label(self) -> str:
        return f"{self.kind}:{self.target}"


# ---------------------------------------------------------------------------
# Goal parsing
# ---------------------------------------------------------------------------

_FILE_RE = re.compile(
    r"(?<![\w/.:-])((?:\.{1,2}/|/|~/)?[\w.-]+(?:/[\w.-]+)*\.[A-Za-z][A-Za-z0-9]{0,7})(?![\w/])"
)
_SLASH_PATH_RE = re.compile(
    r"(?<![\w.:-])((?:\.{1,2}/|/|~/)?[\w.-]+(?:/[\w.-]+)+/?|(?:\.{1,2}/|/|~/)[\w.-]+/?|[\w.-]+/)(?![\w])"
)
_DIR_BEFORE_RE = re.compile(r"\b([\w./-]+)\s+(?:directory|folder|dir)\b", re.IGNORECASE)
_DIR_AFTER_RE = re.compile(r"\b(?:directory|folder)\s+([\w./-]+)", re.IGNORECASE)
_LISTING_VERB_RE = re.compile(
    r"\b(?:list|ls|tree|contents?\s+of|files?\s+in|what(?:'s| is)\s+in|inside)\b", re.IGNORECASE
)
_RUN_VERB_RE = re.compile(r"\b(?:run|execute|exec|invoke)\b", re.IGNORECASE)
_VERSION_BEFORE_RE = re.compile(r"\b([a-z][\w.+-]*)\s+(?:--)?version\b", re.IGNORECASE)
_VERSION_AFTER_RE = re.compile(r"\bversion\s+of\s+([a-z][\w.+-]*)", re.IGNORECASE)

# Words that cannot name a concrete target ("the current directory", "a version").
_AMBIGUOUS = frozenset({
    "a", "an", "the", "this", "that", "these", "those", "current", "working", "same", "parent",
    "each", "every", "any", "some", "which", "what", "its", "my", "your", "our", "their",
    "his", "her", "new", "latest", "installed", "release", "and", "or", "of", "in", "project",
    "home", "root", "given", "specified", "relevant", "target", "e.g", "i.e", "etc",
    "show", "list", "print", "display", "get", "open", "read", "view", "explain", "describe",
    "check", "find", "all", "files", "contents", "content",
})


def normalize_path(path: str) -> str:
    """Normalise a path for comparison: slashes, ``./`` prefix, trailing ``/``, quotes."""
    p = str(path or "").strip().strip("`'\"").replace("\\", "/")
    while "//" in p:
        p = p.replace("//", "/")
    while p.startswith("./"):
        p = p[2:]
    if len(p) > 1:
        p = p.rstrip("/")
    return p or "."


def path_matches(observed: str, target: str) -> bool:
    """True when *observed* is the *target* path (equal, or ends with ``/target``)."""
    o, t = normalize_path(observed), normalize_path(target)
    return o == t or (t != "." and o.endswith("/" + t.lstrip("/")))


def parse_retrieval_requests(goal: str) -> tuple[RetrievalRequest, ...]:
    """Parse the targets named in *goal*. Empty when none can be resolved."""
    text = goal or ""
    out: list[RetrievalRequest] = []
    if _RUN_VERB_RE.search(text):
        # "Run dep_check.py and report" asks for an execution result, which a
        # read of the file does not prove. Leave it to normal routing.
        return ()

    def add(kind: str, target: str) -> None:
        t = normalize_path(target)
        if len(t) > 1 and not t.endswith(".."):
            t = t.rstrip(".")  # sentence punctuation, not part of the path
        if t in (".", "/") or t.lower() in _AMBIGUOUS or "://" in t:
            return
        req = RetrievalRequest(kind, t)
        if req not in out:
            out.append(req)

    files = [m.group(1) for m in _FILE_RE.finditer(text)]
    for f in files:
        add("read", f)

    file_set = {normalize_path(f) for f in files}
    for rx in (_DIR_BEFORE_RE, _DIR_AFTER_RE):
        for m in rx.finditer(text):
            if normalize_path(m.group(1)) not in file_set:
                add("list", m.group(1))
    if _LISTING_VERB_RE.search(text):
        for m in _SLASH_PATH_RE.finditer(text):
            if normalize_path(m.group(1)) not in file_set:
                add("list", m.group(1))

    for rx in (_VERSION_BEFORE_RE, _VERSION_AFTER_RE):
        for m in rx.finditer(text):
            name = m.group(1).lower().rstrip(".")
            # "Node.js version" names a program, not a file to read.
            out[:] = [r for r in out if not (r.kind == "read" and r.target.lower() == name)]
            add("version", name)
    return tuple(out)


# ---------------------------------------------------------------------------
# Evidence observation
# ---------------------------------------------------------------------------

_READ_CMDS = frozenset({"cat", "head", "tail", "less", "more", "type", "bat", "pdftotext", "nl"})
_LIST_CMDS = frozenset({"ls", "dir", "find", "tree"})
_VERSION_FLAG_RE = re.compile(r"(?:^|\s)(?:--version|-version|-v|-V|version)(?:\s|$)")
_VERSION_OUTPUT_RE = re.compile(r"\d+\.\d+")


@dataclass(frozen=True)
class _Observation:
    kind: str  # "read" | "list" | "cmd"
    subject: str  # path for read/list, command line for cmd
    output: str


def _args(raw: Any) -> dict[str, Any]:
    return raw if isinstance(raw, dict) else {}


def _from_tool(tool: str, arguments: Any, success: bool, output: str) -> _Observation | None:
    if not success or not output or not output.strip():
        return None
    args = _args(arguments)
    if tool == "read_file" and args.get("path"):
        return _Observation("read", str(args["path"]), output)
    if tool == "list_files":
        return _Observation("list", str(args.get("path") or "."), output)
    if tool == "run_command" and args.get("cmd"):
        return _Observation("cmd", str(args["cmd"]), output)
    return None


def _observations(
    tool_outputs: list[dict[str, Any]], evidence_store: Any | None
) -> Iterator[_Observation]:
    for tr in tool_outputs or []:
        if not isinstance(tr, dict):
            continue
        obs = _from_tool(
            str(tr.get("tool") or ""),
            tr.get("arguments"),
            bool(tr.get("success")),
            str(tr.get("content") or tr.get("output") or ""),
        )
        if obs:
            yield obs
    if evidence_store is None:
        return
    for to in getattr(evidence_store, "tool_outputs", ()) or ():
        obs = _from_tool(to.tool, to.arguments, to.success, to.output or "")
        if obs:
            yield obs
    for co in getattr(evidence_store, "command_outputs", ()) or ():
        if co.success and co.output and co.output.strip():
            yield _Observation("cmd", co.cmd, co.output)
    for fv in getattr(evidence_store, "file_validations", ()) or ():
        if fv.exists and fv.content and fv.content.strip() and fv.source in ("tool_read", "disk"):
            yield _Observation("read", fv.path, fv.content)


def _cmd_tokens(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


def _cmd_names_path(cmd: str, verbs: frozenset[str], target: str) -> bool:
    tokens = _cmd_tokens(cmd)
    if not tokens or os.path.basename(tokens[0]) not in verbs:
        return False
    return any(path_matches(tok, target) for tok in tokens[1:] if not tok.startswith("-"))


def _proves(req: RetrievalRequest, obs: _Observation) -> bool:
    if req.kind == "read":
        if obs.kind == "read":
            return path_matches(obs.subject, req.target)
        return obs.kind == "cmd" and _cmd_names_path(obs.subject, _READ_CMDS, req.target)
    if req.kind == "list":
        if obs.kind == "list":
            return path_matches(obs.subject, req.target)
        return obs.kind == "cmd" and _cmd_names_path(obs.subject, _LIST_CMDS, req.target)
    if req.kind == "version" and obs.kind == "cmd":
        tokens = _cmd_tokens(obs.subject)
        program = req.target.split(".")[0]
        runs_target = bool(tokens) and os.path.basename(tokens[0]).lower().startswith(program)
        return (
            runs_target
            and bool(_VERSION_FLAG_RE.search(obs.subject))
            and bool(_VERSION_OUTPUT_RE.search(obs.output))
        )
    return False


# ---------------------------------------------------------------------------
# Detector
# ---------------------------------------------------------------------------


class GoalSatisfactionDetector:
    """Evaluates whether every target of a retrieval goal has been proven.

    Parameters
    ----------
    task:
        The original user task string (``AgentState["goal"]``).
    task_type:
        The classified task type. Only retrieval can be satisfied here.
    tool_outputs:
        Tool-result dicts observed so far (state history plus the current loop).
    evidence_store:
        The structured :class:`~nakama_kun.orchestration.evidence.EvidenceStore`, if built.
    execution_history:
        Unused; kept for call-site compatibility.
    """

    def __init__(
        self,
        *,
        task: str,
        task_type: str | TaskType,
        tool_outputs: list[dict[str, Any]],
        evidence_store: Any | None = None,
        execution_history: list[dict[str, Any]] | None = None,
    ) -> None:
        self.task = task or ""
        self.task_type = str(task_type)
        self.tool_outputs = tool_outputs or []
        self.evidence_store = evidence_store
        self.execution_history = execution_history or []

    def detect(self) -> GoalSatisfactionResult:
        """Return satisfied only when every requested target has matching evidence."""
        if not is_retrieval_task(self.task_type):
            return GoalSatisfactionResult(
                goal_satisfied=False,
                confidence=1.0,
                explanation=(
                    f"Task type is '{self.task_type}', not retrieval. "
                    "Early stop never applies; the normal gates decide."
                ),
            )

        requests = parse_retrieval_requests(self.task)
        if not requests:
            return GoalSatisfactionResult(
                goal_satisfied=False,
                confidence=0.5,
                explanation=(
                    "No concrete retrieval target could be resolved from the goal; "
                    "not short-circuiting."
                ),
            )

        observations = list(_observations(self.tool_outputs, self.evidence_store))
        proven: list[str] = []
        missing: list[str] = []
        for req in requests:
            hit = next((o for o in observations if _proves(req, o)), None)
            if hit is None:
                missing.append(req.label())
            else:
                proven.append(f"{req.label()} via {hit.kind} '{hit.subject}'")

        if missing:
            return GoalSatisfactionResult(
                goal_satisfied=False,
                confidence=1.0,
                explanation=f"Missing evidence for {', '.join(missing)}.",
                missing=tuple(missing),
            )
        return GoalSatisfactionResult(
            goal_satisfied=True,
            confidence=1.0,
            explanation=f"Every requested target proven: {'; '.join(proven)}.",
        )


# ---------------------------------------------------------------------------
# Convenience functions
# ---------------------------------------------------------------------------


def check_goal_satisfaction(
    *,
    task: str,
    task_type: str | TaskType,
    tool_outputs: list[dict[str, Any]],
    evidence_store: Any | None = None,
    execution_history: list[dict[str, Any]] | None = None,
) -> GoalSatisfactionResult:
    """Convenience wrapper around :class:`GoalSatisfactionDetector`."""
    return GoalSatisfactionDetector(
        task=task,
        task_type=task_type,
        tool_outputs=tool_outputs,
        evidence_store=evidence_store,
        execution_history=execution_history,
    ).detect()


def retrieval_goal_proven(state: Any) -> GoalSatisfactionResult:
    """Evaluate the shared definition against a graph state (ignores the bare flag)."""
    return check_goal_satisfaction(
        task=str(state.get("goal") or ""),
        task_type=state.get("task_type") or "",
        tool_outputs=list(state.get("tool_results") or []),
        evidence_store=state.get("evidence_store"),
    )
