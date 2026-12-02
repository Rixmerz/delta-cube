"""Read tools answer about one project, not the whole machine.

The database is machine-wide: every repository the owner ever indexed. A read
tool that scans `code_points` therefore reported on every project at once, so
a ten-file project's export showed four hundred files and its stats, smells,
clones and debt grade were polluted by unrelated code (issue #7).

Scoping is done once, where every scan already goes: a temporary view named
`code_points` that holds only the project's rows. SQLite resolves an
unqualified name in the `temp` schema first, so every query of every analysis
module reads the project alone without being rewritten, and a contract joins
two files only when both ends are in it — cross-project lines are left out by
the same view. Writes to `code_points` stay where they were: the view is only
in place for the read tools, and dropped when they return.

`project` is an indexed project's name or root (as cube_list_projects reports
it), `"*"` for the whole database, or omitted: then the most recently indexed
project, said in the answer, since a default nobody can see is a guess.
"""

from __future__ import annotations

import contextvars
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

#: Every project at once: the global view the tools gave before scoping.
ALL = "*"

#: The project root the running tool is scoped to, None when it is global.
_ACTIVE: contextvars.ContextVar[str | None] = contextvars.ContextVar("cube_scope", default=None)


def active() -> str | None:
    """The project root a scoped read runs under, or None for the whole database."""
    return _ACTIVE.get()


def latest_project(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT project FROM main.code_points WHERE project IS NOT NULL "
        "GROUP BY project ORDER BY MAX(updated_at) DESC, project LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return row["project"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]


def resolve(conn: sqlite3.Connection, project: str | None) -> tuple[str | None, dict[str, Any], dict | None]:
    """(root or None for global, what the answer says of its scope, an error payload or None)."""
    if project == ALL:
        return None, {"project": ALL}, None
    if project:
        from delta_cube.cube.review import _resolve_project

        root, err = _resolve_project(conn, project)
        if err:
            return None, {}, err
        return root, {"project": root}, None
    root = latest_project(conn)
    if root is None:
        return None, {"project": ALL}, None
    others = conn.execute(
        "SELECT COUNT(DISTINCT project) AS n FROM main.code_points WHERE project IS NOT NULL AND project != ?",
        (root,),
    ).fetchone()
    others = others["n"] if hasattr(others, "keys") or isinstance(others, dict) else others[0]
    said: dict[str, Any] = {"project": root}
    if others:
        said["scope_note"] = (
            f"Scoped to the most recently indexed project; {others} other project(s) are indexed. "
            "Pass project='<name>' or project='<root>' for another, or project='*' for all."
        )
    return root, said, None


@contextmanager
def scoped(conn: sqlite3.Connection, root: str | None) -> Iterator[None]:
    """Within the block, `code_points` holds only `root`'s rows (no change when None)."""
    if root is None:
        yield
        return
    literal = root.replace("'", "''")
    conn.execute("DROP VIEW IF EXISTS temp.code_points")
    conn.execute(
        f"CREATE TEMP VIEW code_points AS SELECT * FROM main.code_points WHERE project = '{literal}'"
    )
    token = _ACTIVE.set(root)
    try:
        yield
    finally:
        _ACTIVE.reset(token)
        conn.execute("DROP VIEW IF EXISTS temp.code_points")
