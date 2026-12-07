"""Adversarial workspace-boundary and fail-closed write tests (issue #5, H1.2/H1.4).

Every test uses a disposable ``tmp_path`` layout with inert sentinel data:

    tmp_path/ws        - the workspace root handed to the tools
    tmp_path/ws-evil   - a sibling whose name shares the workspace prefix
    tmp_path/outside   - a directory that must never be read or written
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nakama_kun.safety.manager import SafetyManager
from nakama_kun.safety.models import (
    ApprovalProvider,
    AutoApprovalProvider,
    FileChangeProposal,
)
from nakama_kun.tools.core.list_files import ListFilesTool
from nakama_kun.tools.core.search_files import SearchFilesTool
from nakama_kun.tools.core.write_file import WriteFileTool

SENTINEL = "SENTINEL_OUTSIDE_7f3a"


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    evil = tmp_path / "ws-evil"
    for d in (ws, outside, evil):
        d.mkdir()
    (outside / "secret.txt").write_text(f"{SENTINEL}\n", encoding="utf-8")
    (evil / "secret.txt").write_text(f"{SENTINEL}\n", encoding="utf-8")
    (ws / "inside.txt").write_text(f"{SENTINEL} inside-ok\n", encoding="utf-8")
    return {"ws": ws, "outside": outside, "evil": evil}


# ---------------------------------------------------------------------------
# search_files
# ---------------------------------------------------------------------------


class TestSearchBoundaries:
    @pytest.mark.anyio
    async def test_within_root_search_works(self, layout: dict[str, Path]) -> None:
        tool = SearchFilesTool(str(layout["ws"]))
        result = await tool.execute(query=SENTINEL)
        assert result.success
        assert result.output is not None
        assert "inside.txt" in result.output

    @pytest.mark.anyio
    @pytest.mark.parametrize("path", ["..", "../outside", "../ws-evil"])
    async def test_parent_traversal_refused(self, layout: dict[str, Path], path: str) -> None:
        tool = SearchFilesTool(str(layout["ws"]))
        result = await tool.execute(query=SENTINEL, path=path)
        assert not result.success
        assert SENTINEL not in (result.output or "")

    @pytest.mark.anyio
    @pytest.mark.parametrize("which", ["outside", "evil"])
    async def test_absolute_outside_refused(self, layout: dict[str, Path], which: str) -> None:
        tool = SearchFilesTool(str(layout["ws"]))
        result = await tool.execute(query=SENTINEL, path=str(layout[which]))
        assert not result.success
        assert SENTINEL not in (result.output or "")

    @pytest.mark.anyio
    async def test_symlinked_file_not_read(self, layout: dict[str, Path]) -> None:
        (layout["ws"] / "link.txt").symlink_to(layout["outside"] / "secret.txt")
        tool = SearchFilesTool(str(layout["ws"]))
        result = await tool.execute(query=SENTINEL)
        assert result.success
        assert "link.txt" not in (result.output or "")
        assert "inside.txt" in (result.output or "")

    @pytest.mark.anyio
    async def test_symlinked_directory_not_walked(self, layout: dict[str, Path]) -> None:
        (layout["ws"] / "linkdir").symlink_to(layout["outside"], target_is_directory=True)
        tool = SearchFilesTool(str(layout["ws"]))
        result = await tool.execute(query=SENTINEL)
        assert result.success
        assert "linkdir" not in (result.output or "")

    @pytest.mark.anyio
    async def test_symlinked_directory_as_start_refused(self, layout: dict[str, Path]) -> None:
        (layout["ws"] / "linkdir").symlink_to(layout["outside"], target_is_directory=True)
        tool = SearchFilesTool(str(layout["ws"]))
        result = await tool.execute(query=SENTINEL, path="linkdir")
        assert not result.success
        assert SENTINEL not in (result.output or "")

    @pytest.mark.anyio
    async def test_prefix_sibling_symlink_not_read(self, layout: dict[str, Path]) -> None:
        (layout["ws"] / "evil.txt").symlink_to(layout["evil"] / "secret.txt")
        (layout["ws"] / "evildir").symlink_to(layout["evil"], target_is_directory=True)
        tool = SearchFilesTool(str(layout["ws"]))
        result = await tool.execute(query=SENTINEL)
        assert result.success
        assert "evil" not in (result.output or "")

    @pytest.mark.anyio
    async def test_nested_symlink_inside_subdir_not_read(self, layout: dict[str, Path]) -> None:
        sub = layout["ws"] / "pkg"
        sub.mkdir()
        (sub / "deep.txt").symlink_to(layout["outside"] / "secret.txt")
        tool = SearchFilesTool(str(layout["ws"]))
        result = await tool.execute(query=SENTINEL, path="pkg")
        assert result.success
        assert "deep.txt" not in (result.output or "")


# ---------------------------------------------------------------------------
# list_files: no metadata about link targets outside the workspace
# ---------------------------------------------------------------------------


class TestListBoundaries:
    @pytest.mark.anyio
    async def test_escaping_links_not_listed(self, layout: dict[str, Path]) -> None:
        (layout["ws"] / "link.txt").symlink_to(layout["outside"] / "secret.txt")
        (layout["ws"] / "linkdir").symlink_to(layout["outside"], target_is_directory=True)
        tool = ListFilesTool(str(layout["ws"]))
        result = await tool.execute(path=".")
        assert result.success
        assert "inside.txt" in (result.output or "")
        assert "link.txt" not in (result.output or "")
        assert "linkdir" not in (result.output or "")

    @pytest.mark.anyio
    @pytest.mark.parametrize("path", ["..", "../ws-evil", "linkdir"])
    async def test_outside_start_refused(self, layout: dict[str, Path], path: str) -> None:
        (layout["ws"] / "linkdir").symlink_to(layout["outside"], target_is_directory=True)
        tool = ListFilesTool(str(layout["ws"]))
        result = await tool.execute(path=path)
        assert not result.success
        assert "secret.txt" not in (result.output or "")


# ---------------------------------------------------------------------------
# write_file: fail closed
# ---------------------------------------------------------------------------


class _RaisingProvider(ApprovalProvider):
    async def request_approval(self, proposal: FileChangeProposal) -> bool:
        raise RuntimeError("approval channel down")


def _snapshot(root: Path) -> dict[str, str | None]:
    return {
        str(p.relative_to(root)): (p.read_text() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


class TestWriteFailsClosed:
    @pytest.mark.anyio
    async def test_approved_write_works(self, layout: dict[str, Path]) -> None:
        ws = layout["ws"]
        tool = WriteFileTool(
            str(ws), safety_manager=SafetyManager(ws), approval_provider=AutoApprovalProvider(True)
        )
        result = await tool.execute(path="new/ok.txt", content="approved")
        assert result.success
        assert (ws / "new" / "ok.txt").read_text() == "approved"

    @pytest.mark.anyio
    @pytest.mark.parametrize("case", ["no_manager", "no_provider", "neither"])
    async def test_missing_dependency_refuses(self, layout: dict[str, Path], case: str) -> None:
        ws = layout["ws"]
        manager = None if case in ("no_manager", "neither") else SafetyManager(ws)
        provider = None if case in ("no_provider", "neither") else AutoApprovalProvider(True)
        tool = WriteFileTool(str(ws), safety_manager=manager, approval_provider=provider)
        before = _snapshot(ws)
        for target in ("inside.txt", "fresh.txt", "newdir/fresh.txt"):
            result = await tool.execute(path=target, content="UNAPPROVED")
            assert not result.success
            assert result.error
        assert _snapshot(ws) == before

    @pytest.mark.anyio
    @pytest.mark.parametrize("provider", [AutoApprovalProvider(False), _RaisingProvider()])
    async def test_rejected_or_erroring_approval_refuses(
        self, layout: dict[str, Path], provider: ApprovalProvider
    ) -> None:
        ws = layout["ws"]
        tool = WriteFileTool(str(ws), safety_manager=SafetyManager(ws), approval_provider=provider)
        before = _snapshot(ws)
        for target in ("inside.txt", "fresh.txt", "newdir/fresh.txt"):
            result = await tool.execute(path=target, content="UNAPPROVED")
            assert not result.success
        assert _snapshot(ws) == before

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "target", ["../outside/secret.txt", "../ws-evil/secret.txt", "link.txt", "linkdir/x.txt"]
    )
    async def test_approved_write_cannot_escape(self, layout: dict[str, Path], target: str) -> None:
        ws = layout["ws"]
        (ws / "link.txt").symlink_to(layout["outside"] / "secret.txt")
        (ws / "linkdir").symlink_to(layout["outside"], target_is_directory=True)
        tool = WriteFileTool(
            str(ws), safety_manager=SafetyManager(ws), approval_provider=AutoApprovalProvider(True)
        )
        result = await tool.execute(path=target, content="PWNED")
        assert not result.success
        assert (layout["outside"] / "secret.txt").read_text() == f"{SENTINEL}\n"
        assert (layout["evil"] / "secret.txt").read_text() == f"{SENTINEL}\n"
        assert not (layout["outside"] / "x.txt").exists()
