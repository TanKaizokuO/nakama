"""Directory walkers and path readers must stay inside their root (issue #5).

Complements ``test_workspace_boundaries.py`` (file tools) for the remaining
walkers: web file tree/read, workspace scanner, verification, evidence and
retry fingerprints, the videos browser and the MCP filesystem server.

Layout (all under ``tmp_path``, inert sentinel data only):

    ws/inside.py          real file
    ws/link_file.py   ->  outside/secret.py   (symlinked file)
    ws/link_dir       ->  outside             (symlinked directory)
    outside/secret.py     SENTINEL
"""

from __future__ import annotations

import hashlib
import importlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from nakama_kun.orchestration import evidence, retry_inputs, verification
from nakama_kun.workspace.scanner import DirectoryScanner

SENTINEL = "SENTINEL_OUTSIDE_9c1d"


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    (outside / "secret.py").write_text(f"X = '{SENTINEL}'\n", encoding="utf-8")
    (outside / "test_secret.py").write_text("def test_x(): pass\n", encoding="utf-8")
    (ws / "inside.py").write_text("print('ok')\n", encoding="utf-8")
    (ws / "link_file.py").symlink_to(outside / "secret.py")
    (ws / "link_dir").symlink_to(outside, target_is_directory=True)
    return {"ws": ws, "outside": outside}


# --------------------------------------------------------------------- web


class TestWebFiles:
    @pytest.fixture(autouse=True)
    def _ctx(self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
        web_app = importlib.import_module("nakama_kun.web.app")

        ctx = SimpleNamespace(workspace_root=str(layout["ws"]))
        monkeypatch.setattr(web_app, "get_web_context", lambda: ctx)

    @pytest.mark.anyio
    async def test_tree_skips_links_out(self) -> None:
        from nakama_kun.web.app import list_workspace_files

        entries = await list_workspace_files()
        assert {e["path"] for e in entries} == {"inside.py"}

    @pytest.mark.anyio
    @pytest.mark.parametrize("path", ["link_file.py", "link_dir/secret.py", "../outside/secret.py"])
    async def test_read_refuses_escape(self, path: str) -> None:
        from nakama_kun.web.app import get_file_content

        with pytest.raises(HTTPException):
            await get_file_content(path=path)

    @pytest.mark.anyio
    async def test_read_inside_ok(self) -> None:
        from nakama_kun.web.app import get_file_content

        result = await get_file_content(path="inside.py")
        assert "ok" in result["content"]


# ----------------------------------------------------------------- scanner


def test_scanner_skips_links_out(layout: dict[str, Path]) -> None:
    result = DirectoryScanner(layout["ws"]).scan()
    assert [f.path for f in result.files] == ["inside.py"]
    assert result.folders == []
    assert result.total_size_bytes == (layout["ws"] / "inside.py").stat().st_size


# ------------------------------------------------------------ verification


class TestVerification:
    @pytest.mark.parametrize("path", ["link_file.py", "link_dir/secret.py", "../outside/secret.py"])
    def test_read_file_artifact_refuses_escape(self, layout: dict[str, Path], path: str) -> None:
        artifact, _ = verification._read_file_artifact(path, str(layout["ws"]), set())
        assert artifact.exists is False
        assert SENTINEL not in artifact.content_snippet
        assert artifact.size_bytes == 0

    def test_read_file_artifact_inside_ok(self, layout: dict[str, Path]) -> None:
        artifact, _ = verification._read_file_artifact("inside.py", str(layout["ws"]), set())
        assert artifact.exists is True
        assert "ok" in artifact.content_snippet

    def test_snapshot_skips_links_out(self, layout: dict[str, Path]) -> None:
        assert verification._snapshot_workspace(str(layout["ws"])) == ["inside.py"]


# ------------------------------------------------------- evidence / retry


class TestEvidenceAndRetry:
    def test_fingerprint_file_confined_to_root(self, layout: dict[str, Path]) -> None:
        root = layout["ws"]
        for rel in ("link_file.py", "link_dir/secret.py", "../outside/secret.py"):
            fp = evidence.fingerprint_file(root / rel, root=root)
            assert fp.sha256 is None
            assert fp.exists is False
        ok = evidence.fingerprint_file(root / "inside.py", root=root)
        assert ok.sha256 == hashlib.sha256((root / "inside.py").read_bytes()).hexdigest()

    def test_workspace_has_tests_ignores_links_out(self, layout: dict[str, Path]) -> None:
        root = layout["ws"]
        (root / "test_link.py").symlink_to(layout["outside"] / "test_secret.py")
        assert evidence._workspace_has_tests(root) is False

    def test_fingerprint_inputs_does_not_hash_outside(self, layout: dict[str, Path]) -> None:
        root = layout["ws"].resolve()
        digests = retry_inputs.fingerprint_inputs(
            ["link_file.py", "link_dir/secret.py", "../outside/secret.py"], root
        )
        leaked = hashlib.sha256((layout["outside"] / "secret.py").read_bytes()).hexdigest()
        assert leaked not in digests.values()

    def test_relevant_paths_skip_links_out(self, layout: dict[str, Path]) -> None:
        root = layout["ws"].resolve()
        (root / "pkg").mkdir()
        (root / "pkg" / "evil.py").symlink_to(layout["outside"] / "secret.py")
        (root / "pkg" / "good.py").write_text("x = 1\n", encoding="utf-8")
        paths = retry_inputs.infer_relevant_paths({"cmd": "python pkg"}, "", root)
        assert "pkg/good.py" in paths
        assert all("evil" not in p and "secret" not in p for p in paths)

    def test_python_dependencies_skip_links_out(self, layout: dict[str, Path]) -> None:
        root = layout["ws"].resolve()
        (root / "uses.py").write_text("import link_file\nimport inside\n", encoding="utf-8")
        deps = retry_inputs._python_dependencies(root / "uses.py", root)
        assert {d.name for d in deps} == {"inside.py"}


# ------------------------------------------------------------------ videos


def test_list_videos_skips_links_out(tmp_path: Path) -> None:
    from nakama_kun.agents.browse_videos_agent import list_videos

    root = tmp_path / "Videos"
    outside = tmp_path / "elsewhere"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.mp4").write_bytes(b"x")
    (root / "mine.mp4").write_bytes(b"y")
    (root / "link.mp4").symlink_to(outside / "secret.mp4")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)
    names = sorted(v["path"] for v in list_videos(root, recursive=True))
    assert names == ["mine.mp4"]


# --------------------------------------------------------------- MCP server


class TestMcpFilesystem:
    @pytest.fixture(autouse=True)
    def _roots(self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NAKAMA_FS_ALLOWED_ROOTS", str(layout["ws"]))
        monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
        monkeypatch.chdir(layout["ws"])

    @pytest.mark.parametrize("rel", ["link_file.py", "link_dir/secret.py", "../outside/secret.py"])
    def test_read_refused(self, layout: dict[str, Path], rel: str) -> None:
        from nakama_kun.mcp.servers.filesystem import read_file

        out = read_file(str(layout["ws"] / rel))
        assert SENTINEL not in out
        assert out.startswith("ERROR")

    def test_read_absolute_outside_refused(self, layout: dict[str, Path]) -> None:
        from nakama_kun.mcp.servers.filesystem import read_file

        out = read_file(str(layout["outside"] / "secret.py"))
        assert SENTINEL not in out
        assert out.startswith("ERROR")

    def test_read_relative_resolves_against_root(self) -> None:
        from nakama_kun.mcp.servers.filesystem import read_file

        assert "ok" in read_file("inside.py")

    @pytest.mark.parametrize("rel", ["link_dir", "..", "../outside"])
    def test_list_refused(self, layout: dict[str, Path], rel: str) -> None:
        from nakama_kun.mcp.servers.filesystem import list_directory

        out = list_directory(str(layout["ws"] / rel))
        assert len(out) == 1 and out[0].startswith("ERROR")

    def test_list_hides_links_out(self, layout: dict[str, Path]) -> None:
        from nakama_kun.mcp.servers.filesystem import list_directory

        assert list_directory(str(layout["ws"])) == ["inside.py"]

    @pytest.mark.parametrize("rel", ["link_dir", "../outside"])
    def test_search_refused_base(self, layout: dict[str, Path], rel: str) -> None:
        from nakama_kun.mcp.servers.filesystem import search_files

        out = search_files(str(layout["ws"] / rel), "*.py")
        assert len(out) == 1 and out[0].startswith("ERROR")

    def test_search_skips_links_out(self, layout: dict[str, Path]) -> None:
        from nakama_kun.mcp.servers.filesystem import search_files

        out = search_files(str(layout["ws"]), "*.py")
        assert out == [str((layout["ws"] / "inside.py").resolve())]

    @pytest.mark.parametrize("rel", ["link_file.py", "link_dir/new.py", "../outside/new.py"])
    def test_write_refused(self, layout: dict[str, Path], rel: str) -> None:
        from nakama_kun.mcp.servers.filesystem import write_file

        out = write_file(str(layout["ws"] / rel), "pwned")
        assert out.startswith("ERROR")
        assert not (layout["outside"] / "new.py").exists()
        assert "pwned" not in (layout["outside"] / "secret.py").read_text(encoding="utf-8")

    def test_write_inside_ok(self, layout: dict[str, Path]) -> None:
        from nakama_kun.mcp.servers.filesystem import write_file

        assert not write_file("sub/new.txt", "hi").startswith("ERROR")
        assert (layout["ws"] / "sub" / "new.txt").read_text(encoding="utf-8") == "hi"

    def test_multiple_roots(self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
        from nakama_kun.mcp.servers.filesystem import read_file

        monkeypatch.setenv(
            "NAKAMA_FS_ALLOWED_ROOTS", os.pathsep.join([str(layout["ws"]), str(layout["outside"])])
        )
        assert SENTINEL in read_file(str(layout["outside"] / "secret.py"))
