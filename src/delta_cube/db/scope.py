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

A branch is part of the scope too: two branches of one repository hold
different code, and every row keeps the branch its checkout was on when it was
written. `branch` narrows the view to the rows written on it; without it the
answer still says which branch(es) the project's rows were read on, and warns
when the checkout is on another one now (the index describes code that is not
checked out) or when the rows mix branches (indexed on one, then partly on
another).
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


def _first(row: Any) -> Any:
    return next(iter(row.values())) if isinstance(row, dict) else row[0]


def branch_said(conn: sqlite3.Connection, root: str, branch: str | None) -> tuple[dict[str, Any], dict | None]:
    """What the answer says of the branch its project's rows were read on."""
    from delta_cube.db.projects import current_branch

    indexed = [
        _first(r)
        for r in conn.execute(
            "SELECT DISTINCT branch FROM main.code_points WHERE project = ? AND branch IS NOT NULL ORDER BY branch",
            (root,),
        )
    ]
    checkout = current_branch(root)
    if branch is not None:
        if branch not in indexed:
            return {}, {
                "error": f"No rows of {root} were indexed on branch {branch!r}.",
                "isError": True,
                "hint": "Check out that branch and run cube_index_directory, or pass one of `branches`.",
                "branches": indexed,
            }
        said: dict[str, Any] = {"branch": branch}
    else:
        said = {"branch": indexed[0] if len(indexed) == 1 else indexed}
    notes = []
    if len(indexed) > 1 and branch is None:
        notes.append(
            f"The index mixes rows read on branches {', '.join(indexed)}: files indexed on one branch and "
            "not again since. Re-run cube_index_directory on the checkout, or pass branch=."
        )
    shown = branch or (indexed[0] if len(indexed) == 1 else None)
    if checkout and shown and checkout != shown:
        notes.append(
            f"The checkout is on {checkout!r} now; these rows were read on {shown!r}. "
            "Re-run cube_index_directory to describe the code checked out."
        )
    if notes:
        said["branch_note"] = " ".join(notes)
    return said, None


def resolve(
    conn: sqlite3.Connection, project: str | None, branch: str | None = None
) -> tuple[str | None, dict[str, Any], dict | None]:
    """(root or None for global, what the answer says of its scope, an error payload or None)."""
    if project == ALL:
        if branch is not None:
            return None, {}, {
                "error": "A branch belongs to one project; project='*' takes no branch.",
                "isError": True,
            }
        return None, {"project": ALL}, None
    if project:
        from delta_cube.cube.review import _resolve_project

        root, err = _resolve_project(conn, project)
        if err:
            return None, {}, err
        said, err = branch_said(conn, root, branch)
        if err:
            return None, {}, err
        return root, {"project": root, **said}, None
    root = latest_project(conn)
    if root is None:
        return None, {"project": ALL}, None
    said_branch, err = branch_said(conn, root, branch)
    if err:
        return None, {}, err
    others = conn.execute(
        "SELECT COUNT(DISTINCT project) AS n FROM main.code_points WHERE project IS NOT NULL AND project != ?",
        (root,),
    ).fetchone()
    others = others["n"] if hasattr(others, "keys") or isinstance(others, dict) else others[0]
    said: dict[str, Any] = {"project": root, **said_branch}
    if others:
        said["scope_note"] = (
            f"Scoped to the most recently indexed project; {others} other project(s) are indexed. "
            "Pass project='<name>' or project='<root>' for another, or project='*' for all."
        )
    return root, said, None


@contextmanager
def scoped(conn: sqlite3.Connection, root: str | None, branch: str | None = None) -> Iterator[None]:
    """Within the block, `code_points` holds only `root`'s rows, on `branch` when given."""
    if root is None:
        yield
        return
    where = "project = '" + root.replace("'", "''") + "'"
    if branch is not None:
        where += " AND branch = '" + branch.replace("'", "''") + "'"
    conn.execute("DROP VIEW IF EXISTS temp.code_points")
    conn.execute(f"CREATE TEMP VIEW code_points AS SELECT * FROM main.code_points WHERE {where}")
    token = _ACTIVE.set(root)
    try:
        yield
    finally:
        _ACTIVE.reset(token)
        conn.execute("DROP VIEW IF EXISTS temp.code_points")
