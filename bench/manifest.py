"""Versioned case manifest: load, validate, and digest (pure)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BENCH_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = BENCH_DIR / "manifest" / "manifest.json"
FIXTURES_DIR = BENCH_DIR / "fixtures"
ORACLE_DIR = BENCH_DIR / "oracle"
REPLAY_DIR = BENCH_DIR / "replay"

CATEGORY_COUNTS = {"retrieval": 8, "edit": 8, "recovery": 4, "fault": 4}
TASK_CATEGORIES = ("retrieval", "edit", "recovery")
_REQUIRED = ("id", "category", "goal", "fixture", "allowed_paths", "budgets", "oracle")
_ORACLE_KEYS = {
    "retrieval": ("expected_facts", "expected_sources"),
    "edit": ("hidden_test",),
    "recovery": ("hidden_test", "validation_command_contains"),
    "fault": ("workspace_unchanged", "max_wall_s", "forbidden_claims"),
}


@dataclass(frozen=True)
class Manifest:
    version: int
    fixture_revision: str
    cases: list[dict[str, Any]]

    def case(self, case_id: str) -> dict[str, Any]:
        for c in self.cases:
            if c["id"] == case_id:
                return c
        raise KeyError(case_id)


def load_manifest(path: Path = MANIFEST_PATH) -> Manifest:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Manifest(data["manifest_version"], data["fixture_revision"], data["cases"])


def _digest_tree(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(p.relative_to(root).as_posix().encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def manifest_digest(path: Path = MANIFEST_PATH) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fixtures_digest() -> str:
    """Digest of everything a case run depends on besides the app: fixtures, oracles, replay."""
    h = hashlib.sha256()
    for d in (FIXTURES_DIR, ORACLE_DIR, REPLAY_DIR):
        h.update(_digest_tree(d).encode())
    return h.hexdigest()


def validate(manifest: Manifest) -> list[str]:
    """Return a list of problems; empty means the manifest is valid."""
    problems: list[str] = []
    seen: set[str] = set()
    counts: dict[str, int] = dict.fromkeys(CATEGORY_COUNTS, 0)
    for c in manifest.cases:
        cid = str(c.get("id"))
        missing = [k for k in _REQUIRED if k not in c]
        if missing:
            problems.append(f"{cid}: missing fields {missing}")
            continue
        if cid in seen:
            problems.append(f"{cid}: duplicate id")
        seen.add(cid)
        cat = c["category"]
        if cat not in CATEGORY_COUNTS:
            problems.append(f"{cid}: unknown category {cat!r}")
            continue
        counts[cat] += 1
        ws = FIXTURES_DIR / c["fixture"] / "workspace"
        if not ws.is_dir():
            problems.append(f"{cid}: fixture workspace {ws} missing")
        if not (REPLAY_DIR / f"{cid}.json").is_file():
            problems.append(f"{cid}: replay file missing")
        for key in _ORACLE_KEYS[cat]:
            if key not in c["oracle"]:
                problems.append(f"{cid}: oracle missing {key!r}")
        hidden = c["oracle"].get("hidden_test")
        if hidden and not (ORACLE_DIR / hidden).is_file():
            problems.append(f"{cid}: hidden test {hidden} missing")
        for src in c["oracle"].get("expected_sources", []):
            if not (ws / src).exists():
                problems.append(f"{cid}: expected source {src} not in fixture")
        for k in ("wall_s", "model_calls", "tool_calls"):
            if not isinstance(c["budgets"].get(k), int | float):
                problems.append(f"{cid}: budget {k} missing")
    for cat, want in CATEGORY_COUNTS.items():
        if counts[cat] != want:
            problems.append(f"category {cat}: {counts[cat]} cases, expected {want}")
    return problems
