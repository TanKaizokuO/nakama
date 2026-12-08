from __future__ import annotations

import copy
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nakama_kun.orchestration.goal_satisfaction import (
    is_retrieval_task,
    retrieval_goal_proven,
)

if TYPE_CHECKING:
    from nakama_kun.orchestration.state import AgentState
    from nakama_kun.orchestration.verification import VerificationReport


class ToolOutputEvidence:
    """Preserves raw tool execution results."""

    __slots__ = ("tool", "arguments", "success", "output")

    def __init__(self, tool: str, arguments: dict[str, Any], success: bool, output: str) -> None:
        self.tool = tool
        self.arguments = arguments
        self.success = success
        self.output = output

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "arguments": self.arguments,
            "success": self.success,
            "output": self.output,
        }


class FileValidationEvidence:
    """Preserves validation and content evidence for files."""

    __slots__ = ("path", "exists", "content", "source")

    def __init__(self, path: str, exists: bool, content: str, source: str) -> None:
        """source: 'disk', 'tool_read', or 'tool_write'"""
        self.path = path
        self.exists = exists
        self.content = content
        self.source = source

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "exists": self.exists,
            "content": self.content,
            "source": self.source,
        }


class CommandOutputEvidence:
    """Preserves command execution output and status."""

    __slots__ = ("cmd", "exit_code", "output", "success")

    def __init__(self, cmd: str, exit_code: int, output: str, success: bool) -> None:
        self.cmd = cmd
        self.exit_code = exit_code
        self.output = output
        self.success = success

    def to_dict(self) -> dict[str, Any]:
        return {
            "cmd": self.cmd,
            "exit_code": self.exit_code,
            "output": self.output,
            "success": self.success,
        }


class TestOutputEvidence:
    """Preserves parsed test results."""

    __slots__ = ("cmd", "passed", "failed", "errors", "skipped", "success")

    def __init__(
        self,
        cmd: str,
        passed: int,
        failed: int,
        errors: int,
        skipped: int,
        success: bool,
    ) -> None:
        self.cmd = cmd
        self.passed = passed
        self.failed = failed
        self.errors = errors
        self.skipped = skipped
        self.success = success

    def to_dict(self) -> dict[str, Any]:
        return {
            "cmd": self.cmd,
            "passed": self.passed,
            "failed": self.failed,
            "errors": self.errors,
            "skipped": self.skipped,
            "success": self.success,
        }


class RetrievalEvidence:
    """Preserves repository retrieval events and retrieved context details."""
    __slots__ = ("goal", "retrieved_files", "summaries", "relevance_scores")

    def __init__(self, goal: str, retrieved_files: list[str], summaries: dict[str, str], relevance_scores: dict[str, float]) -> None:
        self.goal = goal
        self.retrieved_files = retrieved_files
        self.summaries = summaries
        self.relevance_scores = relevance_scores

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "retrieved_files": self.retrieved_files,
            "summaries": self.summaries,
            "relevance_scores": self.relevance_scores,
        }


class TestingEvidence:
    """Preserves implementation testing execution results and recommendations."""
    __slots__ = ("passed", "failed", "skipped", "errors", "recommendations")

    def __init__(self, passed: int, failed: int, skipped: int, errors: int, recommendations: list[str]) -> None:
        self.passed = passed
        self.failed = failed
        self.skipped = skipped
        self.errors = errors
        self.recommendations = recommendations

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "errors": self.errors,
            "recommendations": self.recommendations,
        }


class SecurityEvidence:
    """Preserves security review findings, warnings, vulnerabilities, and remediation suggestions."""
    __slots__ = ("warnings", "vulnerabilities", "blocked_actions", "remediation_suggestions")

    def __init__(
        self,
        warnings: list[str],
        vulnerabilities: list[str],
        blocked_actions: list[str],
        remediation_suggestions: list[str],
    ) -> None:
        self.warnings = warnings
        self.vulnerabilities = vulnerabilities
        self.blocked_actions = blocked_actions
        self.remediation_suggestions = remediation_suggestions

    def to_dict(self) -> dict[str, Any]:
        return {
            "warnings": self.warnings,
            "vulnerabilities": self.vulnerabilities,
            "blocked_actions": self.blocked_actions,
            "remediation_suggestions": self.remediation_suggestions,
        }


class EvidenceStore:
    """A registry preserving execution and validation evidence.

    Collections are exposed as tuples so callers cannot append to or reorder
    recorded evidence; tool arguments are deep-copied on the way in so later
    mutation of the caller's dict cannot rewrite what was recorded.
    """

    def __init__(self) -> None:
        self._tool_outputs: list[ToolOutputEvidence] = []
        self._file_validations: list[FileValidationEvidence] = []
        self._command_outputs: list[CommandOutputEvidence] = []
        self._test_outputs: list[TestOutputEvidence] = []
        self._retrieval_evidence: list[RetrievalEvidence] = []
        self._testing_evidence: list[TestingEvidence] = []
        self._security_evidence: list[SecurityEvidence] = []

    @property
    def tool_outputs(self) -> tuple[ToolOutputEvidence, ...]:
        return tuple(self._tool_outputs)

    @property
    def file_validations(self) -> tuple[FileValidationEvidence, ...]:
        return tuple(self._file_validations)

    @property
    def command_outputs(self) -> tuple[CommandOutputEvidence, ...]:
        return tuple(self._command_outputs)

    @property
    def test_outputs(self) -> tuple[TestOutputEvidence, ...]:
        return tuple(self._test_outputs)

    @property
    def retrieval_evidence(self) -> tuple[RetrievalEvidence, ...]:
        return tuple(self._retrieval_evidence)

    @property
    def testing_evidence(self) -> tuple[TestingEvidence, ...]:
        return tuple(self._testing_evidence)

    @property
    def security_evidence(self) -> tuple[SecurityEvidence, ...]:
        return tuple(self._security_evidence)

    def add_tool_output(self, tool: str, arguments: dict[str, Any], success: bool, output: str) -> None:
        self._tool_outputs.append(ToolOutputEvidence(tool, copy.deepcopy(arguments), success, output))

    def add_file_validation(self, path: str, exists: bool, content: str, source: str) -> None:
        self._file_validations.append(FileValidationEvidence(path, exists, content, source))

    def add_command_output(self, cmd: str, exit_code: int, output: str, success: bool) -> None:
        self._command_outputs.append(CommandOutputEvidence(cmd, exit_code, output, success))

    def add_test_output(
        self,
        cmd: str,
        passed: int,
        failed: int,
        errors: int,
        skipped: int,
        success: bool,
    ) -> None:
        self._test_outputs.append(
            TestOutputEvidence(cmd, passed, failed, errors, skipped, success)
        )

    def add_retrieval_evidence(
        self,
        goal: str,
        retrieved_files: list[str],
        summaries: dict[str, str],
        relevance_scores: dict[str, float],
    ) -> None:
        self._retrieval_evidence.append(
            RetrievalEvidence(goal, retrieved_files, summaries, relevance_scores)
        )

    def add_testing_evidence(
        self,
        passed: int,
        failed: int,
        skipped: int,
        errors: int,
        recommendations: list[str],
    ) -> None:
        self._testing_evidence.append(
            TestingEvidence(passed, failed, skipped, errors, recommendations)
        )

    def add_security_evidence(
        self,
        warnings: list[str],
        vulnerabilities: list[str],
        blocked_actions: list[str],
        remediation_suggestions: list[str],
    ) -> None:
        self._security_evidence.append(
            SecurityEvidence(warnings, vulnerabilities, blocked_actions, remediation_suggestions)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_outputs": [t.to_dict() for t in self.tool_outputs],
            "file_validations": [f.to_dict() for f in self.file_validations],
            "command_outputs": [c.to_dict() for c in self.command_outputs],
            "test_outputs": [t.to_dict() for t in self.test_outputs],
            "retrieval_evidence": [r.to_dict() for r in self.retrieval_evidence],
            "testing_evidence": [t.to_dict() for t in self.testing_evidence],
            "security_evidence": [s.to_dict() for s in self.security_evidence],
        }


def build_evidence_store(
    state: AgentState,
    report: VerificationReport | None,
    workspace_root: str | None = None,
) -> EvidenceStore:
    """Constructs the EvidenceStore by aggregating state history and verification results."""
    store = EvidenceStore()
    w_root = workspace_root or os.getcwd()

    # 1. Process state["tool_results"]
    tool_results = state.get("tool_results", [])
    for r in tool_results:
        tool_name = r.get("tool", "")
        arguments = r.get("arguments", {})
        success = r.get("success", False)
        content = r.get("content", "")

        # Preserve raw tool output
        store.add_tool_output(
            tool=tool_name,
            arguments=arguments if isinstance(arguments, dict) else {},
            success=success,
            output=content,
        )

        # Preserve read_file and write_file contents at time of execution
        if tool_name == "read_file" and success:
            from nakama_kun.orchestration.verification import (
                _extract_paths_from_arguments,
            )

            paths = _extract_paths_from_arguments(arguments)
            for path in paths:
                resolved = (
                    Path(path)
                    if Path(path).is_absolute()
                    else Path(w_root) / path
                )
                store.add_file_validation(
                    path=str(resolved),
                    exists=True,
                    content=content,
                    source="tool_read",
                )
        elif tool_name == "write_file" and success:
            from nakama_kun.orchestration.verification import (
                _extract_path_from_write_output,
                _extract_paths_from_arguments,
            )

            paths = _extract_paths_from_arguments(arguments)
            if not paths:
                extracted = _extract_path_from_write_output(content)
                if extracted:
                    paths = [extracted]
            for path in paths:
                resolved = (
                    Path(path)
                    if Path(path).is_absolute()
                    else Path(w_root) / path
                )
                written_content = ""
                if isinstance(arguments, dict):
                    written_content = arguments.get("content", "")
                store.add_file_validation(
                    path=str(resolved),
                    exists=True,
                    content=written_content,
                    source="tool_write",
                )

    # 2. Process VerificationReport physical checks and test outcomes
    if report:
        all_physical_artifacts = report.files_created + report.files_modified
        for fa in all_physical_artifacts:
            store.add_file_validation(
                path=fa.path,
                exists=fa.exists,
                content=fa.content_snippet,
                source="disk",
            )

        # General existence checks
        for ec in report.existence_checks:
            if not any(
                fv.path == ec.path and fv.source == "disk"
                for fv in store.file_validations
            ):
                store.add_file_validation(
                    path=ec.path,
                    exists=ec.exists,
                    content="",
                    source="disk",
                )

        # Command and test results
        for cr in report.command_results:
            store.add_command_output(
                cmd=cr.cmd,
                exit_code=cr.exit_code,
                output=cr.stdout_snippet,
                success=cr.success,
            )
            if cr.test_summary:
                ts = cr.test_summary
                store.add_test_output(
                    cmd=cr.cmd,
                    passed=ts.get("passed", 0),
                    failed=ts.get("failed", 0),
                    errors=ts.get("errors", 0),
                    skipped=ts.get("skipped", 0),
                    success=ts.get("success", False),
                )

    # 3. Process retrieval_package
    retrieval_package = state.get("retrieval_package")
    if retrieval_package:
        if hasattr(retrieval_package, "retrieved_files"):
            store.add_retrieval_evidence(
                goal=state.get("goal", ""),
                retrieved_files=retrieval_package.retrieved_files,
                summaries=retrieval_package.summaries,
                relevance_scores=retrieval_package.relevance_scores,
            )
        elif isinstance(retrieval_package, dict):
            store.add_retrieval_evidence(
                goal=state.get("goal", ""),
                retrieved_files=retrieval_package.get("retrieved_files", []),
                summaries=retrieval_package.get("summaries", {}),
                relevance_scores=retrieval_package.get("relevance_scores", {}),
            )

    # 4. Process test_report
    test_report = state.get("test_report")
    if test_report:
        if hasattr(test_report, "passed"):
            store.add_testing_evidence(
                passed=test_report.passed,
                failed=test_report.failed,
                skipped=test_report.skipped,
                errors=test_report.errors,
                recommendations=test_report.recommendations,
            )
        elif isinstance(test_report, dict):
            store.add_testing_evidence(
                passed=test_report.get("passed", 0),
                failed=test_report.get("failed", 0),
                skipped=test_report.get("skipped", 0),
                errors=test_report.get("errors", 0),
                recommendations=test_report.get("recommendations", []),
            )

    # 5. Process security_report
    security_report = state.get("security_report")
    if security_report:
        if hasattr(security_report, "warnings"):
            store.add_security_evidence(
                warnings=security_report.warnings,
                vulnerabilities=security_report.vulnerabilities,
                blocked_actions=security_report.blocked_actions,
                remediation_suggestions=security_report.remediation_suggestions,
            )
        elif isinstance(security_report, dict):
            store.add_security_evidence(
                warnings=security_report.get("warnings", []),
                vulnerabilities=security_report.get("vulnerabilities", []),
                blocked_actions=security_report.get("blocked_actions", []),
                remediation_suggestions=security_report.get("remediation_suggestions", []),
            )

    return store


# ---------------------------------------------------------------------------
# Write-boundary fingerprints
# ---------------------------------------------------------------------------

#: Tools whose successful execution changes a file at their ``path`` argument.
WRITE_TOOLS = frozenset(
    {"write_file", "create_file", "replace_file_content", "multi_replace_file_content", "delete_file"}
)


@dataclass(frozen=True)
class FileFingerprint:
    """Existence and content hash of one path at one instant."""

    exists: bool
    sha256: str | None

    def to_dict(self) -> dict[str, Any]:
        return {"exists": self.exists, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, data: Any) -> FileFingerprint | None:
        if not isinstance(data, dict) or not isinstance(data.get("exists"), bool):
            return None
        digest = data.get("sha256")
        return cls(exists=data["exists"], sha256=digest if isinstance(digest, str) else None)


def fingerprint_file(path: str | Path, root: str | Path | None = None) -> FileFingerprint:
    """Fingerprint *path* on disk (cheap: one read and a SHA-256).

    With *root*, a path that resolves outside it (``..``, symlinked file or
    directory) is never read: it fingerprints as absent (fail closed).
    """
    from nakama_kun.tools.safety import (
        is_within_workspace,  # lazy: tools imports this module
    )

    target = Path(path)
    if root is not None and not is_within_workspace(target, root):
        return FileFingerprint(exists=False, sha256=None)
    if not target.is_file():
        return FileFingerprint(exists=False, sha256=None)
    try:
        return FileFingerprint(exists=True, sha256=hashlib.sha256(target.read_bytes()).hexdigest())
    except OSError:
        return FileFingerprint(exists=True, sha256=None)


def make_write_snapshot(path: str | Path, before: FileFingerprint, after: FileFingerprint) -> dict[str, Any]:
    """The plain-dict record the tool router attaches to a write's result."""
    return {"path": str(path), "before": before.to_dict(), "after": after.to_dict()}


# ---------------------------------------------------------------------------
# Immutable evidence snapshot and the modifying-task success gate
# ---------------------------------------------------------------------------

ARTIFACT_CREATED = "created"
ARTIFACT_OVERWRITTEN = "overwritten"
ARTIFACT_UNCHANGED = "unchanged"
ARTIFACT_REVERTED = "reverted"
ARTIFACT_MISSING = "missing"
ARTIFACT_DELETED = "deleted"  # existed before the first write, absent now
ARTIFACT_UNVERIFIED = "unverified"  # a write was reported but no before-snapshot exists

OUTCOME_COMPLETED = "completed"
OUTCOME_INCOMPLETE = "incomplete"
OUTCOME_FAILED = "failed"

_STATUS_FOR_OUTCOME = {OUTCOME_COMPLETED: "done", OUTCOME_FAILED: "failed", OUTCOME_INCOMPLETE: "incomplete"}

# Task types that only read. Everything else must prove a disk change.
_READ_ONLY_TASK_TYPES = frozenset({"retrieval", "analysis", "research"})

_VALIDATION_REQUEST_RE = re.compile(r"\b(tests?|pytest|unittest)\b|\bcheck with\b", re.IGNORECASE)
_TEST_RUNNER_RE = re.compile(
    r"\b(pytest|unittest|tox|nox)\b|\b(npm|yarn|pnpm|go|cargo|make)\s+test\b", re.IGNORECASE
)
_PYTEST_NO_TESTS_EXIT = 5
_TEST_FILE_RE = re.compile(r"^(test_.*|.*_test)\.py$")
_SKIP_DIRS = frozenset(
    {".git", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".ruff_cache", "node_modules"}
)


@dataclass(frozen=True)
class ArtifactRecord:
    """Final observed state of one written or required path."""

    path: str  # workspace-relative when inside the workspace
    state: str
    required: bool
    written: bool

    @property
    def changed(self) -> bool:
        return self.state in (ARTIFACT_CREATED, ARTIFACT_OVERWRITTEN, ARTIFACT_DELETED)

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "state": self.state, "required": self.required, "written": self.written}


@dataclass(frozen=True)
class ValidationRecord:
    """One validation run: a test runner, or a check command the goal named.

    The exit code is authoritative: parsed text can only make a run worse.
    """

    cmd: str
    exit_code: int
    collected: int | None  # None: the output did not show how many tests ran
    passed: int
    failed: int
    errors: int
    skipped: int
    test_runner: bool = True

    @property
    def outcome(self) -> str:
        """``passed``, ``failed``, ``no_tests`` or ``unknown``.

        A nonzero exit is never a pass, whatever the output text says. A
        named check command that is not a test runner is judged by exit code.
        """
        if not self.test_runner:
            return "passed" if self.exit_code == 0 else "failed"
        if self.failed or self.errors:
            return "failed"
        if self.collected == 0:
            return "no_tests"
        if self.exit_code != 0:
            return "failed"
        if self.collected is None:
            return "unknown"
        return "passed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "cmd": self.cmd,
            "exit_code": self.exit_code,
            "collected": self.collected,
            "passed": self.passed,
            "failed": self.failed,
            "errors": self.errors,
            "skipped": self.skipped,
            "test_runner": self.test_runner,
            "outcome": self.outcome,
        }


@dataclass(frozen=True)
class EvidenceSnapshot:
    """Deeply immutable record that the success gate and the final report share.

    Built once from tool results and the disk; every field is a scalar, a
    string or a tuple of frozen records, so nothing can change after capture.
    """

    task_type: str
    modifying: bool
    outcome: str
    reasons: tuple[str, ...]
    artifacts: tuple[ArtifactRecord, ...]
    validations: tuple[ValidationRecord, ...]
    validation_required_because: str | None
    successful_tool_outputs: int

    @property
    def status(self) -> str:
        return _STATUS_FOR_OUTCOME[self.outcome]

    @property
    def latest_validation(self) -> ValidationRecord | None:
        return self.validations[-1] if self.validations else None

    @property
    def changed_paths(self) -> tuple[str, ...]:
        return tuple(a.path for a in self.artifacts if a.changed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_type": self.task_type,
            "modifying": self.modifying,
            "outcome": self.outcome,
            "status": self.status,
            "reasons": list(self.reasons),
            "artifacts": [a.to_dict() for a in self.artifacts],
            "validations": [v.to_dict() for v in self.validations],
            "validation_required_because": self.validation_required_because,
            "successful_tool_outputs": self.successful_tool_outputs,
        }


def _resolve(path: str, root: Path) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else root / candidate


def _display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return str(path)


def _workspace_has_tests(root: Path, max_files: int = 5000) -> bool:
    from nakama_kun.tools.safety import (
        is_within_workspace,  # lazy: tools imports this module
    )

    seen = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [
                d
                for d in dirnames
                if d not in _SKIP_DIRS and is_within_workspace(Path(dirpath) / d, root)
            ]
            for name in filenames:
                if not is_within_workspace(Path(dirpath) / name, root):
                    continue
                if _TEST_FILE_RE.match(name):
                    return True
                seen += 1
                if seen >= max_files:
                    return False
    except OSError:
        return False
    return False


def _classify_write(
    initial: FileFingerprint | None, afters: list[FileFingerprint], final: FileFingerprint
) -> str:
    if not final.exists:
        return ARTIFACT_DELETED if initial is not None and initial.exists else ARTIFACT_MISSING
    if initial is None or final.sha256 is None:
        return ARTIFACT_UNVERIFIED
    if initial.exists and initial.sha256 == final.sha256:
        if any(a != initial for a in afters):
            return ARTIFACT_REVERTED
        return ARTIFACT_UNCHANGED
    return ARTIFACT_OVERWRITTEN if initial.exists else ARTIFACT_CREATED


_WriteHistory = dict[Path, tuple[FileFingerprint | None, list[FileFingerprint]]]


def _collect_writes(tool_results: list[dict[str, Any]], root: Path) -> _WriteHistory:
    """Per resolved path: the first before-fingerprint and every after-fingerprint."""
    from nakama_kun.orchestration.verification import _extract_paths_from_arguments

    writes: _WriteHistory = {}
    for entry in tool_results:
        if entry.get("tool") not in WRITE_TOOLS or not entry.get("success"):
            continue
        snap = entry.get("write_snapshot")
        if isinstance(snap, dict) and isinstance(snap.get("path"), str):
            resolved = _resolve(snap["path"], root)
            after = FileFingerprint.from_dict(snap.get("after"))
            initial, afters = writes.get(resolved, (FileFingerprint.from_dict(snap.get("before")), []))
            writes[resolved] = (initial, [*afters, *([after] if after else [])])
            continue
        # A write reported without a boundary snapshot cannot prove a change.
        for path in _extract_paths_from_arguments(entry.get("arguments") or {}):
            writes.setdefault(_resolve(path, root), (None, []))
    return writes


def _collect_validations(tool_results: list[dict[str, Any]], goal: str) -> tuple[ValidationRecord, ...]:
    from nakama_kun.orchestration.verification import parse_command_result

    records: list[ValidationRecord] = []
    for entry in tool_results:
        if entry.get("tool") != "run_command":
            continue
        cr = parse_command_result(
            entry.get("arguments") or {}, bool(entry.get("success")), str(entry.get("content") or "")
        )
        summary = cr.test_summary or {}
        test_runner = bool(summary) or bool(_TEST_RUNNER_RE.search(cr.cmd))
        named_in_goal = bool(cr.cmd.strip()) and cr.cmd.strip() in goal
        if not test_runner and not named_in_goal:
            continue
        collected = summary.get("collected")
        if collected is None and cr.exit_code == _PYTEST_NO_TESTS_EXIT and "pytest" in cr.cmd:
            collected = 0  # pytest's documented "no tests were collected" exit status
        records.append(
            ValidationRecord(
                cmd=cr.cmd,
                exit_code=cr.exit_code,
                collected=int(collected) if isinstance(collected, int) else None,
                passed=int(summary.get("passed", 0)),
                failed=int(summary.get("failed", 0)),
                errors=int(summary.get("errors", 0)),
                skipped=int(summary.get("skipped", 0)),
                test_runner=test_runner,
            )
        )
    return tuple(records)


def _gate_modifying(
    artifacts: tuple[ArtifactRecord, ...],
    validations: tuple[ValidationRecord, ...],
    required_because: str | None,
) -> tuple[list[str], list[str]]:
    """Return (failures, gaps) that keep a modifying task from completing."""
    failures: list[str] = []
    gaps: list[str] = []
    for art in artifacts:
        if art.state == ARTIFACT_MISSING or (art.required and art.state == ARTIFACT_DELETED):
            label = "required artifact" if art.required else "written file"
            failures.append(f"{label} {art.path} is missing on disk")
        elif art.required and not art.changed:
            gaps.append(f"required artifact {art.path} was not changed ({art.state})")
    if not any(a.changed for a in artifacts):
        gaps.append("no file change was observed on disk")
    latest = validations[-1] if validations else None
    if latest is None:
        if required_because:
            gaps.append(f"no test run was recorded although {required_because}")
    elif latest.outcome == "failed":
        kind = "test run" if latest.test_runner else "check command"
        failures.append(f"the latest {kind} failed (exit code {latest.exit_code})")
    elif latest.outcome == "no_tests":
        gaps.append(f"the latest test run collected no tests (exit code {latest.exit_code})")
    elif latest.outcome == "unknown":
        gaps.append("the latest test run did not show how many tests were collected")
    return failures, gaps


def build_evidence_snapshot(
    state: AgentState | dict[str, Any], workspace_root: str | None = None
) -> EvidenceSnapshot:
    """Observe tool results and the disk once and derive the task outcome.

    A modifying task is ``completed`` only when:

    * at least one file is observed to have changed (before/after fingerprints
      from the write boundary, reconciled against the current disk);
    * every required artifact exists and changed (not missing, unchanged,
      net-reverted or unverified);
    * the latest test run, if any, exited 0 with at least one collected test and
      no failures, and a test run exists when the goal asked for one or the
      workspace contains discoverable tests.

    Reviewer approval and model prose play no part.
    """
    # The graph's workspace: the factory argument, else the ``workspace_root``
    # state key the runner seeds. Only when neither is known do we fall back to
    # the process cwd, and a modifying task then cannot complete (see below).
    state_root = state.get("workspace_root")
    known_root = workspace_root or (str(state_root) if isinstance(state_root, str | Path) and state_root else None)
    root = Path(known_root or os.getcwd())
    tool_results: list[dict[str, Any]] = list(state.get("tool_results") or [])
    task_type = str(state.get("task_type") or "code_modification").lower()
    modifying = task_type not in _READ_ONLY_TASK_TYPES
    successful_outputs = sum(1 for r in tool_results if r.get("success"))
    store = state.get("evidence_store")
    if not successful_outputs and isinstance(store, EvidenceStore):
        # Evidence gathered outside tool_results (e.g. a verifier-built store).
        successful_outputs = sum(1 for t in store.tool_outputs if t.success) + sum(
            1 for c in store.command_outputs if c.success
        )

    records: dict[Path, ArtifactRecord] = {}
    for resolved, (initial, afters) in _collect_writes(tool_results, root).items():
        records[resolved] = ArtifactRecord(
            path=_display_path(resolved, root),
            state=_classify_write(initial, afters, fingerprint_file(resolved, root)),
            required=False,
            written=True,
        )
    for req in state.get("required_artifacts") or []:
        if not isinstance(req, str) or not req:
            continue
        req_path = _resolve(req, root)
        suffix = "/" + req.lstrip("/")
        match = next((p for p in records if p == req_path or p.as_posix().endswith(suffix)), None)
        if match is not None:
            rec = records[match]
            records[match] = ArtifactRecord(rec.path, rec.state, True, rec.written)
        else:
            records[req_path] = ArtifactRecord(
                path=_display_path(req_path, root),
                state=ARTIFACT_UNCHANGED if fingerprint_file(req_path, root).exists else ARTIFACT_MISSING,
                required=True,
                written=False,
            )
    artifacts = tuple(sorted(records.values(), key=lambda a: a.path))
    goal = str(state.get("goal") or "")
    validations = _collect_validations(tool_results, goal)

    required_because: str | None = None
    if modifying:
        if _VALIDATION_REQUEST_RE.search(goal):
            required_because = "the task asked for tests"
        elif _workspace_has_tests(root):
            required_because = "the workspace contains tests"
        failures, gaps = _gate_modifying(artifacts, validations, required_because)
        if known_root is None:
            gaps.append("the workspace root was not provided, so changes cannot be verified against it")
    else:
        failures = []
        gaps = [] if successful_outputs else ["no tool produced a successful output"]
        if not gaps and is_retrieval_task(task_type):
            # Output about some other file is not an answer: when the goal names
            # targets, each must be proven (wrong or partial evidence stays incomplete).
            proof = retrieval_goal_proven(state)
            gaps = [f"no evidence for requested target {m}" for m in proof.missing]
    outcome = OUTCOME_FAILED if failures else OUTCOME_INCOMPLETE if gaps else OUTCOME_COMPLETED

    return EvidenceSnapshot(
        task_type=task_type,
        modifying=modifying,
        outcome=outcome,
        reasons=tuple(failures + gaps),
        artifacts=artifacts,
        validations=validations,
        validation_required_because=required_because,
        successful_tool_outputs=successful_outputs,
    )


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------


def usable_model_commentary(text: str | None) -> str | None:
    """Return model prose fit to show as commentary, or ``None``.

    Empty output and structured payloads (JSON objects or arrays, whole or
    truncated) are not prose; a model cannot set the status through them.
    """
    stripped = (text or "").strip()
    if not stripped:
        return None
    body = stripped
    if body.startswith("```"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
    if body.lstrip().startswith(("{", "[")):
        return None
    return stripped


def _validation_line(snapshot: EvidenceSnapshot) -> str:
    latest = snapshot.latest_validation
    if latest is None:
        because = snapshot.validation_required_because
        return "- Latest test run: none recorded" + (f" (required: {because})" if because else "")
    if latest.outcome == "no_tests":
        return f"- Latest test run: no tests collected (exit code {latest.exit_code})"
    if not latest.test_runner:
        return f"- Latest check command: {latest.outcome} (exit code {latest.exit_code})"
    if latest.collected is None:
        return f"- Latest test run: {latest.outcome} (exit code {latest.exit_code}; test counts not reported)"
    return (
        f"- Latest test run: {latest.outcome} (exit code {latest.exit_code}; {latest.collected} collected: "
        f"{latest.passed} passed, {latest.failed} failed, {latest.errors} errors, {latest.skipped} skipped)"
    )


def render_evidence_facts(snapshot: EvidenceSnapshot) -> str:
    """Deterministic facts block. Paths appear only for observed artifacts."""
    lines = [f"## Outcome: {snapshot.outcome}"]
    if snapshot.modifying:
        changed = [a for a in snapshot.artifacts if a.changed]
        lines.append(
            "- Changed files (verified on disk): "
            + (", ".join(f"{a.path} ({a.state})" for a in changed) if changed else "none")
        )
        others = [a for a in snapshot.artifacts if not a.changed]
        if others:
            lines.append(
                "- Files not changed: "
                + ", ".join(f"{a.path} ({a.state}{', required' if a.required else ''})" for a in others)
            )
        lines.append(_validation_line(snapshot))
    else:
        lines.append(
            f"- Read-only task ({snapshot.task_type}): "
            f"{snapshot.successful_tool_outputs} successful tool output(s) recorded"
        )
    if snapshot.reasons:
        lines.append("- Not completed because:")
        lines.extend(f"  - {reason}" for reason in snapshot.reasons)
    return "\n".join(lines)


def render_final_report(snapshot: EvidenceSnapshot, commentary: str | None, recorded_outputs: str = "") -> str:
    """Final report: evidence facts first, then clearly labelled model text.

    When the model's text is unusable, the recorded tool outputs are shown in
    its place so the user still gets grounded content.
    """
    parts = [render_evidence_facts(snapshot)]
    usable = usable_model_commentary(commentary)
    if usable is not None:
        heading = (
            "### Model commentary (not verified; the facts above take precedence)"
            if snapshot.modifying
            else "### Answer (model-written from the recorded evidence)"
        )
        parts.append(f"{heading}\n\n{usable}")
    else:
        parts.append("### Model commentary\n\nThe model's report was empty or not usable prose, so it was discarded.")
        if recorded_outputs:
            parts.append("### Recorded tool outputs\n\n" + recorded_outputs)
    return "\n\n".join(parts)
