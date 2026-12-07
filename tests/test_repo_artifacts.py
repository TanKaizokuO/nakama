"""Tracked-artifact gate: runtime output and oversized blobs must stay out of Git.

The real-repository test checks ``git ls-files`` of this checkout. The other
tests build disposable Git repositories under ``tmp_path`` so they never touch
the working tree, the user's home, or any runtime data.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKER_PATH = REPO_ROOT / "scripts" / "check_repo_artifacts.py"


def _load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_repo_artifacts", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before execution so the dataclass decorator can resolve it.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _load_checker()
MAX_BYTES: int = checker.MAX_TRACKED_BYTES
TWO_MEGABYTES = 2 * 1024 * 1024

ORDINARY_FILES: dict[str, bytes] = {
    "README.md": b"# demo\n",
    "src/app.py": b"print('hi')\n",
    "docs/design/COMMAND_EXECUTION_REPORT.md": b"# report\n",
    "STRESS_TEST.md": b"# stress\n",
    "bench/results/08cb770/result.json": b"{}\n",
    "bench/results/08cb770/ledgers/edit-new-file.jsonl": b'{"ok": true}\n',
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=True
    )


def _tracked_repo(repo: Path, files: dict[str, bytes]) -> Path:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    for rel, data in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    _git(repo, "add", "--", *files)
    return repo


def _problems(repo: Path) -> list[str]:
    return checker.find_violations(checker.list_tracked(repo))


def test_repository_tracks_no_runtime_artifacts() -> None:
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    assert _problems(REPO_ROOT) == []


def test_ordinary_files_and_pinned_baseline_pass(tmp_path: Path) -> None:
    repo = _tracked_repo(tmp_path / "ordinary", ORDINARY_FILES)
    assert _problems(repo) == []


@pytest.mark.parametrize(
    "rel",
    [
        "nakama_telemetry.jsonl",
        "sessions/events.jsonl",
        "bench/results/local-run/ledgers/edit.jsonl",
    ],
)
def test_tracked_telemetry_jsonl_is_rejected(tmp_path: Path, rel: str) -> None:
    repo = _tracked_repo(tmp_path / "telemetry", {rel: b'{"event": "x"}\n'})
    problems = _problems(repo)
    assert any(p.startswith(f"{rel}: ") for p in problems), problems


@pytest.mark.parametrize(
    "rel",
    [
        ".rag/chroma.sqlite3",
        ".rag/index_metadata.json",
        ".nakama_rag/chroma.sqlite3",
        "nakama_memory.db",
        "logs/app.log",
        "src/pkg/__pycache__/mod.cpython-312.pyc",
        "analysis_report_run.md",
        "deepfake_full_text.txt",
    ],
)
def test_tracked_runtime_and_generated_paths_are_rejected(
    tmp_path: Path, rel: str
) -> None:
    repo = _tracked_repo(tmp_path / "runtime-paths", {rel: b"data\n"})
    problems = _problems(repo)
    assert any(p.startswith(f"{rel}: ") for p in problems), problems


def test_size_limit_is_inclusive_at_one_mebibyte(tmp_path: Path) -> None:
    at_limit = _tracked_repo(
        tmp_path / "at-limit", {"data/at_limit.bin": b"\0" * MAX_BYTES}
    )
    assert _problems(at_limit) == []

    over = _tracked_repo(
        tmp_path / "over-limit", {"data/over_limit.bin": b"\0" * (MAX_BYTES + 1)}
    )
    problems = _problems(over)
    assert len(problems) == 1 and problems[0].startswith("data/over_limit.bin: "), problems


def test_two_megabyte_blob_is_rejected(tmp_path: Path) -> None:
    repo = _tracked_repo(
        tmp_path / "two-mb", {"assets/large.bin": b"\0" * TWO_MEGABYTES}
    )
    problems = _problems(repo)
    assert any(p.startswith("assets/large.bin: ") for p in problems), problems


def test_untracked_runtime_output_is_not_a_violation(tmp_path: Path) -> None:
    repo = _tracked_repo(tmp_path / "untracked", {"README.md": b"# demo\n"})
    (repo / ".rag").mkdir()
    (repo / ".rag" / "chroma.sqlite3").write_bytes(b"\0" * TWO_MEGABYTES)
    (repo / "nakama_telemetry.jsonl").write_text('{"event": "x"}\n', encoding="utf-8")
    assert _problems(repo) == []


@pytest.mark.parametrize(
    ("rel", "ignored"),
    [
        ("nakama_telemetry.jsonl", True),
        ("sessions/events.jsonl", True),
        (".rag/chroma.sqlite3", True),
        (".nakama_rag/chroma.sqlite3", True),
        ("nakama_memory.db", True),
        ("logs/app.log", True),
        ("analysis_report_run.md", True),
        ("deepfake_full_text.txt", True),
        ("bench/results/08cb770/ledgers/edit-new-file.jsonl", False),
        ("bench/results/08cb770/result.json", False),
        ("README.md", False),
    ],
)
def test_gitignore_covers_runtime_output(tmp_path: Path, rel: str, ignored: bool) -> None:
    repo = tmp_path / "gitignore"
    repo.mkdir()
    _git(repo, "init", "-q")
    shutil.copy(REPO_ROOT / ".gitignore", repo / ".gitignore")
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x\n")
    result = subprocess.run(
        ["git", "-C", str(repo), "check-ignore", "-q", "--no-index", rel],
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is ignored, (rel, result.returncode, result.stderr)
