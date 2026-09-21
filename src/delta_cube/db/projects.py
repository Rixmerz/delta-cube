"""Which project a file belongs to.

The database is machine-wide — one file, every repository the owner ever
indexed — and until now the only thing distinguishing them was the absolute
path. That works for a lookup and fails for a question: "the smells in this
project" had to be asked as a prefix match by whoever was asking, and "which
projects are in here" could not be asked at all.

A project is identified the way every tool on the machine already identifies
one: the nearest ancestor directory holding a VCS marker. A file with no such
ancestor gets ``None`` rather than a guess. Absent and unknown are different,
and a column that invents a root for a scratch file would make every scoped
query quietly wrong instead of quietly empty.
"""

from __future__ import annotations

from pathlib import Path

#: Directories whose presence marks a repository root. Checked in order, and
#: the first ancestor holding any of them wins — a `.git` inside a `.hg`
#: checkout is the inner project, which is what a path-based scope means.
_VCS_MARKERS: tuple[str, ...] = (".git", ".hg", ".svn")

#: Resolved directory -> project root (or None). An index run asks this once
#: per file and a repository has one answer, so the cache turns thousands of
#: filesystem walks into one per directory.
_CACHE: dict[str, str | None] = {}


def project_root(file_path: str | Path) -> str | None:
    """The repository root this path sits under, or None if it sits under none.

    **Pass an absolute path.** A relative one is resolved against the process's
    working directory, which for a long-lived server is not the tree being
    indexed — so it would be attributed to whatever repository the server was
    started in. Every caller inside this package resolves before it stores.

    Never raises: a path that cannot be resolved, or a directory that cannot be
    read, answers None. This runs inside indexing, once per file, and a project
    label is not worth failing an index over.
    """
    try:
        path = Path(file_path)
        directory = path if path.is_dir() else path.parent
        directory = directory.resolve()
    except (OSError, ValueError):
        return None

    key = str(directory)
    if key in _CACHE:
        return _CACHE[key]

    found: str | None = None
    try:
        for candidate in (directory, *directory.parents):
            if any((candidate / marker).exists() for marker in _VCS_MARKERS):
                found = str(candidate)
                break
    except OSError:
        found = None

    _CACHE[key] = found
    return found


def clear_cache() -> None:
    """Forget every resolved root.

    Called by tests, and by anything that creates a repository under a path it
    has already asked about — the cache would otherwise keep answering None for
    a directory that has since become a project.
    """
    _CACHE.clear()
