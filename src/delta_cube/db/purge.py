"""Forget what was indexed, so a bad index can be read again from nothing.

An index can be wrong in ways a re-index does not repair: files read from a
directory that should have been excluded, a tree indexed under the wrong root,
rows of a branch that is gone, or rows written by an older build. Re-indexing
updates the files it finds and prunes the ones deleted from disk, so a file
that still exists but should never have been indexed stays.

A purge deletes every row of a project (by its root), of a branch of it, or
under a directory (by path, whatever project the row names: rows written before
the project column existed have none). The cascades take each file's contracts,
deltas and tensions with it, and the stored analysis (smells, debt, centrality)
of those files goes too. Its history goes with it: that is the price, and the
answer says what it cost. `dry_run` counts without deleting.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any


def _n(conn: sqlite3.Connection, sql: str, args: tuple) -> int:
    row = conn.execute(sql, args).fetchone()
    return int(row["n"] if hasattr(row, "keys") or isinstance(row, dict) else row[0])


def purge(
    conn: sqlite3.Connection,
    *,
    root: str | None = None,
    path: str | None = None,
    branch: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete the rows of `root` (on `branch` when given) or under `path`."""
    if path is not None:
        prefix = str(Path(path).expanduser().resolve()).rstrip(os.sep) + os.sep
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where, args = "(file_path LIKE ? ESCAPE '\\')", (escaped + "%",)
        if branch is not None:
            where += " AND branch = ?"
            args += (branch,)
        scope: dict[str, Any] = {"path": prefix.rstrip(os.sep)}
    elif root is not None:
        where, args = "project = ?", (root,)
        if branch is not None:
            where += " AND branch = ?"
            args += (branch,)
        scope = {"project": root}
    else:
        raise ValueError("a purge names a project or a path")
    if branch is not None:
        scope["branch"] = branch

    ids = f"SELECT id FROM code_points WHERE {where}"
    paths = f"SELECT file_path FROM code_points WHERE {where}"
    counts = {
        "files": _n(conn, f"SELECT COUNT(*) AS n FROM code_points WHERE {where}", args),
        "contracts": _n(
            conn,
            f"SELECT COUNT(*) AS n FROM contracts WHERE caller_id IN ({ids}) OR callee_id IN ({ids})",
            args + args,
        ),
        "deltas": _n(conn, f"SELECT COUNT(*) AS n FROM deltas WHERE code_point_id IN ({ids})", args),
        "smells": _n(conn, f"SELECT COUNT(*) AS n FROM code_smells WHERE file_path IN ({paths})", args),
        "file_metrics": _n(conn, f"SELECT COUNT(*) AS n FROM file_metrics WHERE file_path IN ({paths})", args),
    }
    if not dry_run and counts["files"]:
        with conn:
            conn.execute(f"DELETE FROM code_smells WHERE file_path IN ({paths})", args)
            conn.execute(f"DELETE FROM file_metrics WHERE file_path IN ({paths})", args)
            # Contracts, deltas and tensions go by the schema's cascades.
            conn.execute(f"DELETE FROM code_points WHERE {where}", args)
    return {**scope, "dry_run": dry_run, "purged" if not dry_run else "would_purge": counts}
