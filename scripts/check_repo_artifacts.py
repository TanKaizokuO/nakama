"""Fail when Git tracks runtime output, caches, or oversized blobs.

Only tracked-file metadata is read: paths from ``git ls-files`` and blob sizes
from ``git cat-file --batch-check``. File contents are never opened, so the
check is safe to run in CI on private data.

Usage: python scripts/check_repo_artifacts.py [REPO_ROOT]
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

# Blobs strictly larger than this many bytes fail the check (1 MiB).
MAX_TRACKED_BYTES = 1024 * 1024

# The pinned replay baseline and the frozen live-run ledgers (the inputs of
# bench/RESULTS.md) are the only committed output allowed to look like runtime
# data. Keep in sync with .gitignore.
ALLOWED_PREFIXES: tuple[str, ...] = ("bench/results/08cb770/", "bench/results/live/")

# Directories the application or its tooling writes into the working tree.
RUNTIME_DIRS: frozenset[str] = frozenset(
    {
        ".rag",
        ".nakama_rag",
        ".nakama_memory_vectors",
        ".workspace",
        "logs",
        ".cache",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)

# Telemetry and log output, SQLite databases (and their journals), bytecode.
RUNTIME_FILE = re.compile(r"\.(jsonl|log|pyc|db|sqlite|sqlite3)(-journal|-wal|-shm)?$")

# Generated reports, matched only at the repository root.
ROOT_REPORT_GLOBS: tuple[str, ...] = (
    "*_report*.md",
    "*_report*.txt",
    "*_full_text.txt",
)


@dataclass(frozen=True)
class TrackedBlob:
    path: str
    size: int


def _git(repo: Path, args: Sequence[str], stdin: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        check=True,
    )
    return result.stdout


def list_tracked(repo: Path) -> list[TrackedBlob]:
    """Return every index entry with its blob size, read from metadata only."""
    entries: list[tuple[str, str]] = []
    for record in _git(repo, ["ls-files", "-s", "-z"]).split(b"\0"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        _mode, sha, _stage = meta.split()
        entries.append((raw_path.decode("utf-8", "replace"), sha.decode("ascii")))

    sizes: dict[str, int] = {}
    unique = sorted({sha for _, sha in entries})
    if unique:
        payload = ("\n".join(unique) + "\n").encode("ascii")
        info = _git(repo, ["cat-file", "--batch-check=%(objectname) %(objectsize)"], payload)
        for line in info.decode("ascii").splitlines():
            sha, size = line.split(maxsplit=1)
            if size.isdigit():  # "<sha> missing" for submodule gitlinks
                sizes[sha] = int(size)

    return [TrackedBlob(path, sizes.get(sha, 0)) for path, sha in entries]


def violation_reason(path: str) -> str | None:
    """Return why a tracked path must not be committed, or None if it is fine."""
    if path.startswith(ALLOWED_PREFIXES):
        return None
    *dirs, name = path.split("/")
    if RUNTIME_DIRS.intersection(dirs):
        return "runtime or cache directory"
    if RUNTIME_FILE.search(name):
        return "runtime data file"
    if not dirs and any(fnmatch.fnmatchcase(name, glob) for glob in ROOT_REPORT_GLOBS):
        return "generated report at repository root"
    return None


def find_violations(tracked: Iterable[TrackedBlob]) -> list[str]:
    problems: list[str] = []
    for blob in sorted(tracked, key=lambda item: item.path):
        reason = violation_reason(blob.path)
        if reason is not None:
            problems.append(f"{blob.path}: tracked {reason}")
        if blob.size > MAX_TRACKED_BYTES:
            problems.append(
                f"{blob.path}: {blob.size} bytes exceeds the "
                f"{MAX_TRACKED_BYTES}-byte limit"
            )
    return problems


def main(argv: Sequence[str]) -> int:
    repo = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent
    try:
        tracked = list_tracked(repo)
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.decode("utf-8", "replace").strip()
        print(f"check_repo_artifacts: git failed in {repo}: {message}", file=sys.stderr)
        return 2

    problems = find_violations(tracked)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(
            f"check_repo_artifacts: {len(problems)} problem(s) in "
            f"{len(tracked)} tracked files",
            file=sys.stderr,
        )
        return 1
    print(f"check_repo_artifacts: {len(tracked)} tracked files ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
