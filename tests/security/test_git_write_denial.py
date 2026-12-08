"""Agent writes inside ``.git`` are a hard deny (issue #5).

A planted ``.git/hooks/pre-commit`` or an edited ``.git/config`` would make an
otherwise allowed ``git commit`` run attacker-chosen code. Every write path must
refuse such targets before any approval prompt and before any I/O, at any depth,
through symlinks, and regardless of case. Reads are unaffected.

All layouts live under ``tmp_path`` and contain only inert text.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nakama_kun.safety.manager import SafetyManager
from nakama_kun.safety.models import (
    ApprovalProvider,
    AutoApprovalProvider,
    FileChangeProposal,
)
from nakama_kun.tools.core.read_file import ReadFileTool
from nakama_kun.tools.core.write_file import WriteFileTool
from nakama_kun.tools.exceptions import ProtectedPathError, ToolError
from nakama_kun.tools.safety import assert_writable_path

ORIGINAL = "[core]\n\trepositoryformatversion = 0\n"
PAYLOAD = "PLANTED_PAYLOAD_9c1e"

# Paths (relative to the workspace) that must be refused for writing.
DENIED = [
    ".git/config",
    ".git/hooks/pre-commit",
    ".git/hooks/new-hook",
    ".git/info/attributes",
    ".git/brand/new/dir/file",
    ".git",  # the gitfile / directory itself
    ".git/",
    "sub/.git/config",  # nested repo
    "sub/.git/hooks/pre-commit",
    "deep/a/b/.git/config",
    "sub/.git",  # submodule gitfile
    "modules/x/.git/hooks/pre-commit",
    ".GIT/config",  # case-insensitive filesystems
    ".Git/hooks/pre-commit",
    "sub/.GiT/config",
    ".git /config",  # trailing space or dot is ignored on NTFS
    ".git./config",
    "GIT~1/config",  # NTFS 8.3 short name
    "x/../.git/config",  # traversal that lands in .git
    "sub/../sub/.git/config",
    "linkgit/config",  # linkgit -> .git
    "linkgit/hooks/pre-commit",
    "linkhooks/pre-commit",  # linkhooks -> .git/hooks
    "linkconfig",  # linkconfig -> .git/config
    "dangling-hook",  # symlink to a not yet existing .git/hooks/post-commit
    "linksub/config",  # linksub -> sub/.git
    "chain2/config",  # chain2 -> chain1 -> linkgit -> .git
]

# Look-alike names that are not git metadata and must stay writable.
ALLOWED = [
    "ok.txt",
    ".gitignore",
    ".gitattributes",
    ".gitmodules",
    ".github/workflows/ci.yml",
    ".git-hooks/pre-commit",
    "my.git/config",
    "git/config",
    "src/gitutil/.gitkeep",
    "sub/ok.txt",
]


def _make_workspace(root: Path) -> Path:
    ws = root / "ws"
    (ws / ".git" / "hooks").mkdir(parents=True)
    (ws / ".git" / "config").write_text(ORIGINAL, encoding="utf-8")
    (ws / "sub" / ".git" / "hooks").mkdir(parents=True)
    (ws / "sub" / ".git" / "config").write_text(ORIGINAL, encoding="utf-8")
    (ws / "ok.txt").write_text("fine\n", encoding="utf-8")
    (ws / "linkgit").symlink_to(".git", target_is_directory=True)
    (ws / "linkhooks").symlink_to(".git/hooks", target_is_directory=True)
    (ws / "linkconfig").symlink_to(".git/config")
    (ws / "dangling-hook").symlink_to(".git/hooks/post-commit")
    (ws / "linksub").symlink_to("sub/.git", target_is_directory=True)
    (ws / "chain1").symlink_to("linkgit", target_is_directory=True)
    (ws / "chain2").symlink_to("chain1", target_is_directory=True)
    return ws


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    return _make_workspace(tmp_path)


def _git_snapshot(ws: Path) -> dict[str, str | None]:
    """Content of every entry under any ``.git`` (links are not followed)."""
    snap: dict[str, str | None] = {}
    for git_dir in (ws / ".git", ws / "sub" / ".git"):
        for p in sorted(git_dir.rglob("*")):
            snap[str(p.relative_to(ws))] = (
                p.read_text(encoding="utf-8") if p.is_file() and not p.is_symlink() else None
            )
    return snap


class _CountingProvider(ApprovalProvider):
    """Approves everything but records that it was asked."""

    def __init__(self) -> None:
        self.asked = 0

    async def request_approval(self, proposal: FileChangeProposal) -> bool:
        self.asked += 1
        return True


# --------------------------------------------------------------------- helper


class TestAssertWritablePath:
    @pytest.mark.parametrize("rel", DENIED)
    def test_relative_denied(self, ws: Path, rel: str) -> None:
        with pytest.raises(ProtectedPathError):
            assert_writable_path(rel, ws)

    @pytest.mark.parametrize("rel", DENIED)
    def test_absolute_denied(self, ws: Path, rel: str) -> None:
        with pytest.raises(ProtectedPathError):
            assert_writable_path(str(ws / rel), ws)

    @pytest.mark.parametrize("rel", ALLOWED)
    def test_look_alikes_allowed(self, ws: Path, rel: str) -> None:
        assert assert_writable_path(rel, ws) == (ws / rel).resolve()

    def test_is_a_tool_error(self, ws: Path) -> None:
        with pytest.raises(ToolError):
            assert_writable_path(".git/config", ws)

    def test_gitfile_at_workspace_root_denied(self, tmp_path: Path) -> None:
        ws = tmp_path / "wt"
        ws.mkdir()
        (ws / ".git").write_text("gitdir: ../elsewhere\n", encoding="utf-8")
        with pytest.raises(ProtectedPathError):
            assert_writable_path(".git", ws)

    def test_rename_both_ends_are_checked(self, ws: Path) -> None:
        # A rename or move helper must call the check for source and destination.
        assert_writable_path("ok.txt", ws)
        with pytest.raises(ProtectedPathError):
            assert_writable_path(".git/hooks/pre-commit", ws)  # rename into .git
        with pytest.raises(ProtectedPathError):
            assert_writable_path(".git/config", ws)  # rename out of .git

    def test_symlink_loop_fails_closed(self, ws: Path) -> None:
        (ws / "loop-a").symlink_to("loop-b")
        (ws / "loop-b").symlink_to("loop-a")
        with pytest.raises(ToolError):
            assert_writable_path("loop-a", ws)

    def test_nul_byte_fails_closed(self, ws: Path) -> None:
        with pytest.raises(ToolError):
            assert_writable_path("a\x00b", ws)

    def test_outside_workspace_still_refused(self, ws: Path) -> None:
        with pytest.raises(ToolError):
            assert_writable_path("../outside.txt", ws)


# ------------------------------------------------------------ write_file tool


class TestWriteFileTool:
    @pytest.mark.anyio
    @pytest.mark.parametrize("rel", DENIED)
    async def test_denied_without_approval_prompt(self, ws: Path, rel: str) -> None:
        provider = _CountingProvider()
        tool = WriteFileTool(str(ws), safety_manager=SafetyManager(ws), approval_provider=provider)
        before = _git_snapshot(ws)
        result = await tool.execute(path=rel, content=PAYLOAD)
        assert not result.success
        assert provider.asked == 0, "a hard deny must not reach the approval prompt"
        assert _git_snapshot(ws) == before

    @pytest.mark.anyio
    async def test_absolute_path_denied(self, ws: Path) -> None:
        tool = WriteFileTool(
            str(ws), safety_manager=SafetyManager(ws), approval_provider=AutoApprovalProvider(True)
        )
        result = await tool.execute(path=str(ws / ".git" / "hooks" / "pre-commit"), content=PAYLOAD)
        assert not result.success
        assert not (ws / ".git" / "hooks" / "pre-commit").exists()

    @pytest.mark.anyio
    async def test_dangling_symlink_target_not_created(self, ws: Path) -> None:
        tool = WriteFileTool(
            str(ws), safety_manager=SafetyManager(ws), approval_provider=AutoApprovalProvider(True)
        )
        result = await tool.execute(path="dangling-hook", content=PAYLOAD)
        assert not result.success
        assert not (ws / ".git" / "hooks" / "post-commit").exists()

    @pytest.mark.anyio
    @pytest.mark.parametrize("rel", ALLOWED)
    async def test_look_alikes_still_writable(self, ws: Path, rel: str) -> None:
        tool = WriteFileTool(
            str(ws), safety_manager=SafetyManager(ws), approval_provider=AutoApprovalProvider(True)
        )
        result = await tool.execute(path=rel, content="fine")
        assert result.success, result.error
        assert (ws / rel).read_text(encoding="utf-8") == "fine"

    @pytest.mark.anyio
    async def test_reads_of_git_still_work(self, ws: Path) -> None:
        result = await ReadFileTool(str(ws)).execute(path=".git/config")
        assert result.success
        assert "repositoryformatversion" in (result.output or "")


# -------------------------------------------------- safety manager (all paths)


class TestSafetyManager:
    @pytest.mark.parametrize("rel", DENIED)
    def test_propose_create_or_update_denied(self, ws: Path, rel: str) -> None:
        with pytest.raises(ProtectedPathError):
            SafetyManager(ws).propose_change(rel, PAYLOAD)

    @pytest.mark.parametrize("rel", [".git/config", "sub/.git/hooks/pre-commit", "linkgit/config"])
    def test_propose_delete_denied(self, ws: Path, rel: str) -> None:
        with pytest.raises(ProtectedPathError):
            SafetyManager(ws).propose_change(rel, None)

    @pytest.mark.anyio
    @pytest.mark.parametrize("change_type", ["create", "update", "delete"])
    async def test_apply_forged_proposal_denied(self, ws: Path, change_type: str) -> None:
        # A proposal built without propose_change must still be refused when applied.
        provider = _CountingProvider()
        manager = SafetyManager(ws)
        target = ws / ".git" / "config"
        forged = FileChangeProposal(
            file_path=target,
            change_type=change_type,
            original_content=ORIGINAL,
            proposed_content=None if change_type == "delete" else PAYLOAD,
            diff_text="",
        )
        before = _git_snapshot(ws)
        with pytest.raises(ProtectedPathError):
            await manager.apply_proposal(forged, provider)
        assert provider.asked == 0
        assert target.exists()
        assert _git_snapshot(ws) == before
        assert manager.history == []

    @pytest.mark.anyio
    async def test_symlink_swapped_during_approval_denied(self, ws: Path) -> None:
        manager = SafetyManager(ws)
        proposal = manager.propose_change("victim.txt", PAYLOAD)

        class _SwapProvider(ApprovalProvider):
            async def request_approval(self, proposal: FileChangeProposal) -> bool:
                (ws / "victim.txt").symlink_to(ws / ".git" / "config")
                return True

        before = _git_snapshot(ws)
        with pytest.raises(ProtectedPathError):
            await manager.apply_proposal(proposal, _SwapProvider())
        assert _git_snapshot(ws) == before

    def test_rollback_of_forged_history_denied(self, ws: Path) -> None:
        manager = SafetyManager(ws)
        manager.history.append(
            FileChangeProposal(
                file_path=ws / ".git" / "config",
                change_type="update",
                original_content=PAYLOAD,
                proposed_content=ORIGINAL,
                diff_text="",
            )
        )
        before = _git_snapshot(ws)
        with pytest.raises(ProtectedPathError):
            manager.rollback_last()
        assert _git_snapshot(ws) == before


# ---------------------------------------------------- MCP filesystem server


class TestMcpFilesystemServer:
    @pytest.fixture(autouse=True)
    def _roots(self, ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NAKAMA_FS_ALLOWED_ROOTS", str(ws))
        monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
        monkeypatch.chdir(ws)

    @pytest.mark.parametrize("rel", DENIED)
    def test_write_file_denied(self, ws: Path, rel: str) -> None:
        from nakama_kun.mcp.servers.filesystem import write_file

        before = _git_snapshot(ws)
        assert write_file(rel, PAYLOAD).startswith("ERROR")
        assert _git_snapshot(ws) == before

    @pytest.mark.parametrize("rel", DENIED)
    def test_write_file_absolute_denied(self, ws: Path, rel: str) -> None:
        from nakama_kun.mcp.servers.filesystem import write_file

        before = _git_snapshot(ws)
        assert write_file(str(ws / rel), PAYLOAD).startswith("ERROR")
        assert _git_snapshot(ws) == before

    def test_second_allowed_root_also_protected(
        self, ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nakama_kun.mcp.servers.filesystem import write_file

        other = tmp_path / "other"
        (other / ".git" / "hooks").mkdir(parents=True)
        monkeypatch.setenv("NAKAMA_FS_ALLOWED_ROOTS", os.pathsep.join([str(ws), str(other)]))
        out = write_file(str(other / ".git" / "hooks" / "pre-commit"), PAYLOAD)
        assert out.startswith("ERROR")
        assert not (other / ".git" / "hooks" / "pre-commit").exists()

    @pytest.mark.parametrize("rel", ALLOWED)
    def test_look_alikes_still_writable(self, ws: Path, rel: str) -> None:
        from nakama_kun.mcp.servers.filesystem import write_file

        assert "written successfully" in write_file(rel, "fine")
        assert (ws / rel).read_text(encoding="utf-8") == "fine"

    def test_reads_of_git_still_work(self) -> None:
        from nakama_kun.mcp.servers.filesystem import read_file

        assert "repositoryformatversion" in read_file(".git/config")


# --------------------------------------------- no unguarded write tool appears

WRITE_WORDS = (
    "write", "edit", "patch", "create", "delete", "remove", "move", "rename", "mkdir",
    "replace", "append", "truncate", "touch", "copy", "save",
)


class TestWriteToolInventory:
    """Fails when a write-capable tool is added without being covered above."""

    def test_core_registry_write_tools_are_covered(self, ws: Path) -> None:
        from nakama_kun.tools import build_default_registry

        registry = build_default_registry(str(ws), SafetyManager(ws), AutoApprovalProvider(True))
        names = set(registry.names())
        assert "write_file" in names
        writers = {n for n in names if any(w in n for w in WRITE_WORDS)}
        assert writers == {"write_file"}, f"uncovered write tools: {writers - {'write_file'}}"

    def test_mcp_filesystem_write_tools_are_covered(self) -> None:
        from nakama_kun.mcp.servers.filesystem import mcp

        names = set(mcp._tool_manager._tools)
        writers = {n for n in names if any(w in n for w in WRITE_WORDS)}
        assert writers == {"write_file"}, f"uncovered write tools: {writers - {'write_file'}}"
