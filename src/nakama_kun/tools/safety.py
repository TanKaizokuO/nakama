"""
tools/safety.py — Workspace path-safety guardrails for file tools.

Every file-based tool must call ``assert_within_workspace`` before performing
any I/O.  The check resolves both paths fully (following symlinks) and raises
``PathEscapeError`` if the target lies outside the declared workspace root.

Every file-*writing* path must call ``assert_writable_path`` instead (or in
addition, for both ends of a rename or move). It adds the hard deny for
git metadata and is the only place that rule lives.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path

from nakama_kun.tools.exceptions import PathEscapeError, ProtectedPathError

# Characters filesystems such as HFS+ ignore when matching names (zero-width and
# bidi controls, BOM). ``.g\u200cit`` must not slip past the ``.git`` check.
_IGNORABLE = dict.fromkeys(
    [*range(0x200B, 0x2010), *range(0x202A, 0x202F), *range(0x2060, 0x2070), 0xFEFF]
)
_GIT_NAMES = frozenset({".git", "git~1"})  # "git~1" is the NTFS 8.3 short name


def assert_within_workspace(path: str | Path, workspace_root: str | Path) -> Path:
    """Resolve *path* and verify it is contained within *workspace_root*.

    Args:
        path: The path to validate (absolute or relative).
        workspace_root: The allowed root directory.

    Returns:
        The fully-resolved :class:`~pathlib.Path` if it is safe.

    Raises:
        PathEscapeError: If the resolved path escapes the workspace root.
    """
    root = Path(workspace_root).resolve()

    # Resolve relative paths relative to workspace_root rather than os.getcwd()
    target = Path(path)
    if not target.is_absolute():
        target = root / target

    resolved = target.resolve()

    try:
        resolved.relative_to(root)
    except ValueError:
        raise PathEscapeError(
            f"Path '{resolved}' is outside the workspace root '{root}'."
        ) from None

    return resolved


def is_within_workspace(path: str | Path, workspace_root: str | Path) -> bool:
    """Return ``True`` if *path* resolves (following symlinks) inside *workspace_root*.

    Non-raising form of :func:`assert_within_workspace` for filtering walk
    candidates: a symlink whose target lies outside the root yields ``False``.
    """
    try:
        assert_within_workspace(path, workspace_root)
    except (PathEscapeError, OSError, RuntimeError):
        return False
    return True


def _is_git_name(name: str) -> bool:
    """Return ``True`` if a path component names git metadata.

    Matching is deliberately wider than any one platform: case-insensitive,
    Unicode-normalised, ignoring HFS+-ignorable characters and the trailing dots
    and spaces NTFS drops. Over-matching on a case-sensitive filesystem only
    refuses a directory literally called ``.GIT``, which is the safe direction.
    """
    folded = unicodedata.normalize("NFKC", name).translate(_IGNORABLE)
    return folded.rstrip(" .").casefold() in _GIT_NAMES


def assert_writable_path(path: str | Path, workspace_root: str | Path) -> Path:
    """Validate *path* as a write target (create, modify, delete, rename end).

    This is the single shared write guard. On top of the workspace confinement of
    :func:`assert_within_workspace` it refuses any target whose **resolved**
    location has a ``.git`` component (directory or gitfile, at any depth, so
    nested repos and submodules are covered). Symlinks are followed first, so a
    ``link -> .git`` or a dangling link to ``.git/hooks/x`` is caught, and
    ``..`` segments are collapsed before the check.

    Writing into ``.git`` can plant hooks or config (``core.hooksPath``,
    ``core.fsmonitor``, aliases, filters) that run code on the next allowed
    ``git`` command. This is a hard deny: approval prompts must not be offered,
    and callers must not treat approval as an override. A rename or move must
    call this for both the source and the destination. Reads are not affected.

    Fails closed: if the path cannot be resolved or verified (symlink loop,
    NUL byte, OS error) it is refused.

    Returns:
        The fully-resolved path.

    Raises:
        PathEscapeError: The path resolves outside the workspace root.
        ProtectedPathError: The path is inside git metadata, or could not be verified.
    """
    try:
        resolved = assert_within_workspace(path, workspace_root)
        parts = resolved.relative_to(Path(workspace_root).resolve()).parts
    except PathEscapeError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProtectedPathError(
            f"Write to '{path}' refused: the path could not be verified ({exc})."
        ) from None
    if any(_is_git_name(part) for part in parts):
        raise ProtectedPathError(
            f"Write to '{path}' refused: it resolves to '{resolved}', inside git "
            "metadata (.git), which agents may not modify."
        )
    return resolved
