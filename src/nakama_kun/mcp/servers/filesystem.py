"""MCP filesystem server, confined to its configured allowed roots.

Allowed roots come from ``NAKAMA_FS_ALLOWED_ROOTS`` (``os.pathsep``-separated),
falling back to ``WORKSPACE_ROOT``, then the process working directory. Every
path is resolved (symlinks followed) and must land inside a root, otherwise the
tool returns an ``ERROR`` and touches nothing. Writes are also refused anywhere inside
a ``.git`` directory or file (``assert_writable_path``). Directory walks never follow
symlinks and omit entries whose resolved target is outside the roots.
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from nakama_kun.tools.exceptions import PathEscapeError
from nakama_kun.tools.safety import assert_writable_path, is_within_workspace

mcp = FastMCP("filesystem")


def _allowed_roots() -> list[Path]:
    raw = os.environ.get("NAKAMA_FS_ALLOWED_ROOTS")
    names = [n for n in raw.split(os.pathsep) if n] if raw else []
    if not names:
        names = [os.environ.get("WORKSPACE_ROOT") or os.getcwd()]
    return [Path(n).resolve() for n in names]


def _in_roots(path: str | Path, roots: list[Path]) -> bool:
    return any(is_within_workspace(path, root) for root in roots)


def _confine(path: str) -> Path:
    """Resolve *path* (relative paths against the first root) inside the allowed roots."""
    roots = _allowed_roots()
    target = Path(path)
    if not target.is_absolute():
        target = roots[0] / target
    resolved = target.resolve()
    if not _in_roots(resolved, roots):
        raise PathEscapeError(f"Path '{path}' is outside the allowed roots.")
    return resolved


def _confine_write(path: str) -> Path:
    """Like :func:`_confine`, plus the shared write guard (no writes inside ``.git``)."""
    roots = _allowed_roots()
    resolved = _confine(path)
    # _confine proved the path is inside a root; check it against every root that
    # contains it, so overlapping roots cannot hide a .git component.
    for root in roots:
        if _in_roots(resolved, [root]):
            assert_writable_path(resolved, root)
    return resolved


@mcp.tool()
def read_file(path: str) -> str:
    """Read the content of a file.

    Permissions: filesystem_read
    Categories: filesystem
    Usage: Retrieve the contents of a file as a string.
    """
    try:
        with open(_confine(path), encoding="utf-8") as f:
            return f.read()
    except Exception as e:
        return f"ERROR: Failed to read file: {e}"


@mcp.tool()
def write_file(path: str, content: str) -> str:
    """Write content to a file.

    Permissions: filesystem_write
    Categories: filesystem
    Usage: Create or overwrite a file with specific text content.
    """
    try:
        abs_path = _confine_write(path)
        dir_name = os.path.dirname(abs_path)
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"File written successfully to {path}"
    except Exception as e:
        return f"ERROR: Failed to write file: {e}"


@mcp.tool()
def list_directory(path: str) -> list[str]:
    """List all files and subdirectories in a directory.

    Permissions: filesystem_read
    Categories: filesystem
    Usage: Retrieve a list of paths representing contents of a directory.
    """
    try:
        base = _confine(path)
        if not base.exists():
            return [f"ERROR: Directory '{path}' does not exist"]
        roots = _allowed_roots()
        return sorted(n for n in os.listdir(base) if _in_roots(base / n, roots))
    except Exception as e:
        return [f"ERROR: Failed to list directory: {e}"]


@mcp.tool()
def search_files(path: str, pattern: str) -> list[str]:
    """Search for files matching a pattern inside a directory.

    Permissions: filesystem_read
    Categories: filesystem
    Usage: Search recursively or flat matching glob patterns.
    """
    try:
        base = _confine(path)
        if not base.exists():
            return [f"ERROR: Base path '{path}' does not exist"]

        roots = _allowed_roots()
        show_hidden = pattern.startswith(".")
        results: list[str] = []
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            # Symlinked dirs are not descended; also hide ones pointing outside the roots.
            dirnames[:] = [
                d
                for d in dirnames
                if (show_hidden or not d.startswith(".")) and _in_roots(Path(dirpath) / d, roots)
            ]
            for name in [*dirnames, *filenames]:
                if not show_hidden and name.startswith("."):
                    continue
                candidate = Path(dirpath) / name
                rel = candidate.relative_to(base).as_posix()
                if not (fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(rel, f"*/{pattern}")):
                    continue
                if _in_roots(candidate, roots):
                    results.append(str(candidate.resolve()))
        return sorted(results)
    except Exception as e:
        return [f"ERROR: File search failed: {e}"]


if __name__ == "__main__":
    mcp.run()
