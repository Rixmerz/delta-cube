"""Write the latest analysis into the database so something else can read it.

Smells, debt and centrality are derived — recomputed from ``code_points`` and
``contracts`` every time they are asked for — and they used to exist only in
the process that asked. A tool holding the database file could see what had
been indexed and nothing about what the analysis concluded.

What each function stores is a **snapshot**, never a history. An analysis
describes the tree as it is now; a row left behind by a run against an older
tree looks exactly like a current one, which is worse than having no row at
all. So the smell table is replaced wholesale per run, and the per-file
metrics carry the timestamp of the pass that wrote them.

Every function here swallows nothing and returns the number of rows it wrote.
A caller that gets 0 back knows the analysis found nothing; a caller that gets
an exception knows the write failed. Those are different, and collapsing them
is how a stale snapshot survives a failed run looking fresh.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from delta_cube.db.projects import project_root


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


#: `snapshot_meta` keys. Part of the read contract — see docs/snapshot-contract.md.
SMELLS_COMPUTED_AT = "smells_computed_at"
SMELLS_COUNT = "smells_count"


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Upsert one `snapshot_meta` row. Does not commit; the caller owns that."""
    conn.execute(
        """
        INSERT INTO snapshot_meta (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, _now()),
    )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    """One `snapshot_meta` value, or None when the key or the table is absent."""
    try:
        row = conn.execute("SELECT value FROM snapshot_meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row["value"] if row else None


def smells_computed_at(conn: sqlite3.Connection) -> str | None:
    """When the smell snapshot was taken, or None if no pass ever stored one.

    A database last analysed by a build that predates `snapshot_meta` has rows
    and no marker, so the newest `detected_at` stands in for it. That fallback
    cannot see a pass that found nothing — which is the gap the marker closes
    for every pass from now on.
    """
    marked = get_meta(conn, SMELLS_COMPUTED_AT)
    if marked:
        return marked
    row = conn.execute("SELECT MAX(detected_at) AS at FROM code_smells").fetchone()
    return row["at"] if row and row["at"] else None


def store_smells(conn: sqlite3.Connection, smells: list[dict[str, Any]]) -> int:
    """Replace the smell snapshot with this run's findings.

    The detector reads every indexed file, so its result is a statement about
    the whole database and the replacement is whole-database too. Scoping the
    delete to one project would leave the other projects' rows describing a
    tree this run did not look at.
    """
    rows = [
        (
            str(s.get("file_path") or ""),
            project_root(s.get("file_path") or ""),
            str(s.get("type") or s.get("smell_type") or "unknown"),
            str(s.get("severity") or "low"),
            str(s.get("description") or ""),
            s.get("suggestion"),
            json.dumps(s.get("metrics") or {}, default=str),
            _now(),
        )
        for s in smells
        if s.get("file_path")
    ]

    from delta_cube.db.scope import active

    scope = active()
    with conn:
        if scope is not None:
            # A scoped run looked at one project only: it replaces that
            # project's rows and leaves the others', and claims no freshness
            # for the whole database (the marker below is whole-database).
            conn.execute("DELETE FROM code_smells WHERE project = ?", (scope,))
            if rows:
                conn.executemany(
                    """
                    INSERT INTO code_smells (
                        file_path, project, smell_type, severity,
                        description, suggestion, metrics, detected_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            return len(rows)
        conn.execute("DELETE FROM code_smells")
        # Same transaction as the delete. An empty table after this point means
        # "ran and found nothing"; without the marker it was indistinguishable
        # from "never ran", and a reader comparing against it would report a
        # clean bill of health on no evidence at all.
        set_meta(conn, SMELLS_COMPUTED_AT, _now())
        set_meta(conn, SMELLS_COUNT, str(len(rows)))
        if rows:
            conn.executemany(
                """
                INSERT INTO code_smells (
                    file_path, project, smell_type, severity,
                    description, suggestion, metrics, detected_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
    return len(rows)


def store_file_debt(conn: sqlite3.Connection, debts: list[dict[str, Any]]) -> int:
    """Upsert the debt half of ``file_metrics``.

    Upsert rather than replace: the centrality columns live in the same row and
    are written by a different pass. A delete here would silently drop
    centrality that is still current.
    """
    rows = [
        (
            str(d.get("file_path") or ""),
            project_root(d.get("file_path") or ""),
            float(d.get("score") or 0.0),
            d.get("grade"),
            json.dumps(d.get("breakdown") or {}, default=str),
            _now(),
        )
        for d in debts
        if d.get("file_path")
    ]

    with conn:
        conn.executemany(
            """
            INSERT INTO file_metrics (
                file_path, project, debt_score, debt_grade,
                debt_breakdown, debt_computed_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_path) DO UPDATE SET
                project = excluded.project,
                debt_score = excluded.debt_score,
                debt_grade = excluded.debt_grade,
                debt_breakdown = excluded.debt_breakdown,
                debt_computed_at = excluded.debt_computed_at
            """,
            rows,
        )
    return len(rows)


def store_centrality(conn: sqlite3.Connection, nodes: list[dict[str, Any]]) -> int:
    """Upsert the centrality half of ``file_metrics``. Same reasoning as above."""
    rows = [
        (
            str(n.get("file_path") or ""),
            project_root(n.get("file_path") or ""),
            int(n.get("in_degree") or 0),
            int(n.get("out_degree") or 0),
            float(n.get("pagerank") or 0.0),
            float(n.get("hub_score") or 0.0),
            float(n.get("authority_score") or 0.0),
            float(n.get("betweenness") or 0.0),
            _now(),
        )
        for n in nodes
        if n.get("file_path")
    ]

    with conn:
        conn.executemany(
            """
            INSERT INTO file_metrics (
                file_path, project, in_degree, out_degree,
                pagerank, hub_score, authority_score, betweenness,
                centrality_computed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_path) DO UPDATE SET
                project = excluded.project,
                in_degree = excluded.in_degree,
                out_degree = excluded.out_degree,
                pagerank = excluded.pagerank,
                hub_score = excluded.hub_score,
                authority_score = excluded.authority_score,
                betweenness = excluded.betweenness,
                centrality_computed_at = excluded.centrality_computed_at
            """,
            rows,
        )
    return len(rows)


def indexed_projects(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every project in this database, with how much of it is indexed.

    The question the machine-wide database could not answer before the
    ``project`` column existed. Rows indexed before it are reported under
    ``None`` rather than omitted — a file whose project was never recorded is
    still in here, and hiding it would make the counts disagree with
    ``code_points``.
    """
    branches: dict[Any, list[str]] = {}
    for row in conn.execute(
        "SELECT DISTINCT project, branch FROM code_points WHERE branch IS NOT NULL ORDER BY branch"
    ):
        branches.setdefault(row["project"], []).append(row["branch"])
    return [
        {**dict(row), "branches": branches.get(row["project"], [])}
        for row in conn.execute(
            """
            SELECT project,
                   COUNT(*) AS files,
                   SUM(line_count) AS lines,
                   MAX(updated_at) AS last_indexed
              FROM code_points
             GROUP BY project
             ORDER BY files DESC
            """
        )
    ]
