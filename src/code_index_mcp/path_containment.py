"""
Project containment check shared by every component that reads project files.

Kept free of package imports so services, indexing and search can all use it.
"""

import os
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

ROOT_NOT_ALLOWED = (
    "Project path is not allowed by this server. "
    "The server operator can allow more directories with --allowed-root."
)


def is_path_within(path: str, base_path: str) -> bool:
    """Return True if the real target of path is base_path or lies below it."""
    try:
        real_base = os.path.realpath(base_path)
        real_path = os.path.realpath(path)
    except (OSError, ValueError):
        return False

    # realpath stops following links once the resolved path is too long, open() does not
    if os.path.exists(path) and not _is_same_file(path, real_path):
        return False

    # Compare whole path components: a plain string prefix check would
    # accept a sibling such as "<base>_other" reached through a symlink.
    try:
        if os.path.commonpath([real_base, real_path]) == real_base:
            return True
    except ValueError:
        # Paths on different drives (Windows) cannot share a common path
        pass

    # On case-insensitive file systems a path may spell the root differently.
    real = Path(real_path)
    return any(_is_same_file(str(candidate), real_base) for candidate in (real, *real.parents))


def is_allowed_root(path: str, allowed_roots: Optional[Tuple[str, ...]]) -> bool:
    """
    Return True if a client may select path as its project root.

    allowed_roots is None when the server does not restrict roots.
    """
    if allowed_roots is None:
        return True
    # Services collapse ".." without following links, so the directory checked
    # here could differ from the one used later.
    if ".." in Path(path).parts:
        return False
    return any(is_path_within(path, root) for root in allowed_roots)


def _is_same_file(path: str, other: str) -> bool:
    try:
        return os.path.samefile(path, other)
    except OSError:
        return False


def is_link_outside(path: str, base_path: str) -> bool:
    """
    Return True if path is a link whose real target is outside base_path.

    For files in a directory already known to be inside: only links can leave
    it, so regular files are not resolved.
    """
    return os.path.islink(path) and not is_path_within(path, base_path)


def walk_project(base_path: str) -> Iterator[Tuple[str, List[str], List[str]]]:
    """
    Walk base_path like os.walk, leaving out everything whose real target is outside it.

    As with os.walk, callers may prune the yielded directory list in place.
    """
    for root, dirs, files in os.walk(base_path):
        # os.walk skips symlinked directories but descends into Windows junctions
        if not is_path_within(root, base_path):
            dirs.clear()
            continue

        yield root, dirs, [
            name for name in files if not is_link_outside(os.path.join(root, name), base_path)
        ]
