"""The analysis has to survive the process that computed it.

Smells, debt and centrality were derived and discarded: recomputed from
`code_points` and `contracts` on every call, returned to the caller, never
written down. Anything else holding this database file — and the database is
machine-wide, so other tools do hold it — could read what had been indexed and
nothing at all about what the analysis concluded. The verdict was reachable
only by being delta-cube, which a tool that cannot call another MCP server is
not.

The second half is the same shape. Every row was keyed by an absolute path and
nothing recorded which project the path belonged to, so "the smells in this
repository" had to be asked as a prefix match the caller built itself, and
"which projects are in this database" could not be asked at all.

What these tests hold is the part that is easy to get wrong in the direction
nobody notices: a snapshot that accumulates instead of replacing looks
populated and describes a tree that no longer exists.
"""

import sqlite3

import pytest

from delta_cube.db.analysis_store import (
    indexed_projects,
    store_centrality,
    store_file_debt,
    store_smells,
)
from delta_cube.db.projects import clear_cache, project_root
from delta_cube.db.schema import SCHEMA_SQL


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = _dict_factory
    c.executescript(SCHEMA_SQL)
    return c


@pytest.fixture(autouse=True)
def _fresh_project_cache():
    # The resolver caches per directory, and these tests create repositories
    # under paths a previous test already asked about.
    clear_cache()
    yield
    clear_cache()


# --- which project a file belongs to ---------------------------------------

def test_the_nearest_marker_wins(tmp_path):
    outer = tmp_path / "outer"
    (outer / ".git").mkdir(parents=True)
    inner = outer / "vendor" / "inner"
    (inner / ".git").mkdir(parents=True)
    target = inner / "src" / "mod.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1", encoding="utf-8")

    assert project_root(target) == str(inner.resolve()), (
        "a checkout inside a checkout is its own project — that is what a "
        "path-scoped query means"
    )


def test_a_file_under_no_repository_gets_none_rather_than_a_guess(tmp_path):
    loose = tmp_path / "loose.py"
    loose.write_text("x = 1", encoding="utf-8")
    assert project_root(loose) is None


@pytest.mark.parametrize("hostile", ["\0not-a-path", "", "//", "~" * 4096])
def test_a_path_that_cannot_be_read_never_raises(hostile):
    """This runs inside indexing, once per file. A project label is not worth
    failing an index over, so every unreadable path answers rather than
    raises. What it answers is not pinned — only that asking is safe."""
    project_root(hostile)


def test_an_absolute_path_under_no_repository_is_none(tmp_path):
    """The relative case is deliberately not asserted: `Path.resolve()`
    resolves it against the process's working directory, so a relative path
    would be attributed to whatever repository the server happens to be
    running in. Every caller inside this package passes an absolute path —
    `index_file` resolves before it stores — and that is the contract this
    column depends on."""
    assert (tmp_path / "nowhere.py").is_absolute()
    assert project_root(tmp_path / "nowhere.py") is None


# --- the snapshot replaces, it does not accumulate -------------------------

def _smell(path: str, kind: str = "god_file", severity: str = "high") -> dict:
    return {
        "file_path": path,
        "type": kind,
        "severity": severity,
        "description": f"{kind} in {path}",
        "suggestion": "split it",
        "metrics": {"lines": 900},
    }


def test_storing_smells_replaces_the_previous_run(conn):
    """The failure this guards is invisible from the inside: a second run that
    appends leaves the first run's findings looking current, so a smell that
    was fixed keeps being reported and the count only ever grows."""
    store_smells(conn, [_smell("/p/a.py"), _smell("/p/b.py")])
    store_smells(conn, [_smell("/p/a.py")])

    rows = list(conn.execute("SELECT file_path FROM code_smells"))
    assert [r["file_path"] for r in rows] == ["/p/a.py"]


def test_storing_an_empty_run_clears_the_snapshot(conn):
    """A run that found nothing is a result, not a reason to keep the old one."""
    store_smells(conn, [_smell("/p/a.py")])
    assert store_smells(conn, []) == 0
    assert list(conn.execute("SELECT 1 FROM code_smells")) == []


def test_a_smell_without_a_file_path_is_dropped_rather_than_stored_blank(conn):
    assert store_smells(conn, [{"type": "orphan", "severity": "low"}]) == 0


# --- debt and centrality share a row on purpose ----------------------------

def test_debt_and_centrality_land_in_one_row_without_erasing_each_other(conn):
    """They are written by separate passes. If either replaced the row rather
    than upserting it, running one would silently drop the other's columns —
    and the row would still look complete, just wrong."""
    store_file_debt(conn, [{"file_path": "/p/a.py", "score": 71.5, "grade": "D",
                            "breakdown": {"size": 20.0}}])
    store_centrality(conn, [{"file_path": "/p/a.py", "in_degree": 9,
                             "out_degree": 2, "pagerank": 0.31,
                             "hub_score": 0.1, "authority_score": 0.4,
                             "betweenness": 0.05}])

    rows = list(conn.execute("SELECT * FROM file_metrics"))
    assert len(rows) == 1
    row = rows[0]
    assert row["debt_grade"] == "D" and row["debt_score"] == pytest.approx(71.5)
    assert row["in_degree"] == 9 and row["pagerank"] == pytest.approx(0.31)
    assert row["debt_computed_at"] and row["centrality_computed_at"]


def test_the_two_halves_keep_separate_timestamps(conn):
    """A row whose debt is fresh and whose centrality is old has to be able to
    say so, which is the only reason they are not one column."""
    store_centrality(conn, [{"file_path": "/p/a.py", "in_degree": 1}])
    conn.execute("UPDATE file_metrics SET centrality_computed_at = '1999-01-01T00:00:00+00:00'")
    store_file_debt(conn, [{"file_path": "/p/a.py", "score": 10.0, "grade": "A"}])

    row = next(iter(conn.execute("SELECT * FROM file_metrics")))
    assert row["centrality_computed_at"].startswith("1999")
    assert not row["debt_computed_at"].startswith("1999")


# --- the question the machine-wide database could not answer ---------------

def test_indexed_projects_groups_and_keeps_the_unattributed_rows(conn):
    """Rows written before the column existed have no project. Dropping them
    would make these counts disagree with `code_points`, which is the kind of
    quiet disagreement that gets believed."""
    conn.executemany(
        """
        INSERT INTO code_points (
            id, file_path, lexical_features, structural_features,
            semantic_features, content_hash, line_count, project, updated_at
        ) VALUES (?, ?, '[]', '[]', '[]', 'h', ?, ?, ?)
        """,
        [
            ("1", "/p/a.py", 100, "/p", "2026-01-01"),
            ("2", "/p/b.py", 50, "/p", "2026-01-02"),
            ("3", "/q/c.py", 10, "/q", "2026-01-03"),
            ("4", "/legacy/d.py", 5, None, "2025-01-01"),
        ],
    )

    by_project = {row["project"]: row for row in indexed_projects(conn)}
    assert by_project["/p"]["files"] == 2
    assert by_project["/p"]["lines"] == 150
    assert by_project["/p"]["last_indexed"] == "2026-01-02"
    assert by_project["/q"]["files"] == 1
    assert None in by_project, "rows with no recorded project were dropped"
    assert sum(r["files"] for r in by_project.values()) == 4


# --- end to end: indexing records the project, analysing writes it down ----

def test_indexing_records_the_project_and_analysing_persists_its_verdict(tmp_path, conn):
    """The whole point, exercised through the real entry points.

    Each of the three analyses is reached through the module-level function the
    MCP tools call, because that is the seam persistence was added at — testing
    the store functions alone would pass with nothing wired to them.
    """
    from delta_cube.cube.cube import DeltaCodeCube
    from delta_cube.cube.debt import calculate_technical_debt
    from delta_cube.cube.graph import analyze_dependency_graph
    from delta_cube.cube.smells import detect_code_smells

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "a.py").write_text(
        "import os\n\n\ndef widen(values):\n    return [os.path.basename(v) for v in values]\n",
        encoding="utf-8",
    )
    (repo / "b.py").write_text(
        "from a import widen\n\n\ndef run(paths):\n    return widen(paths)\n",
        encoding="utf-8",
    )

    cube = DeltaCodeCube(conn)
    cube.index_directory(str(repo))

    stored = {
        row["file_path"]: row["project"]
        for row in conn.execute("SELECT file_path, project FROM code_points")
    }
    assert stored, "nothing was indexed — the rest of this test proves nothing"
    assert set(stored.values()) == {str(repo.resolve())}

    assert [r["project"] for r in indexed_projects(conn)] == [str(repo.resolve())]

    # Each call must leave its verdict behind, readable by anything holding
    # the file rather than only by the process that asked.
    detect_code_smells(conn)
    calculate_technical_debt(conn)
    analyze_dependency_graph(conn)

    metrics = list(conn.execute("SELECT * FROM file_metrics"))
    assert len(metrics) == len(stored)
    for row in metrics:
        assert row["debt_computed_at"], "debt was computed and not written down"
        assert row["centrality_computed_at"], "centrality was computed and not written down"
        assert row["project"] == str(repo.resolve())
