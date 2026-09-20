"""A column added to the schema has to reach databases that already exist.

`init_database` runs `executescript(SCHEMA_SQL)`, and every statement in it is
`CREATE TABLE IF NOT EXISTS`. That never revisits a table that is already
there, so a column declared later only ever lands in a database created after
it — and every older install keeps being read for a column it does not have.
This repo has shipped that failure once already, when `prune_stale_files`
issued a DELETE against `contracts.file_a` and `file_b`, columns the schema
never had.
"""

import sqlite3

import pytest

from delta_cube.db.database import _ADDED_COLUMNS, _apply_additive_migrations
from delta_cube.db.schema import SCHEMA_SQL


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = _dict_factory
    return c


def test_every_added_column_is_in_the_schema_for_a_fresh_database(conn):
    """The two have to agree, or a new install and an upgraded one differ."""
    conn.executescript(SCHEMA_SQL)
    for table, column, _decl in _ADDED_COLUMNS:
        assert column in _columns(conn, table), (
            f"{table}.{column} is migrated onto old databases but absent from "
            f"the schema a new one is built with"
        )


def test_a_database_built_before_the_column_gains_it(conn):
    """The case the whole mechanism exists for."""
    conn.executescript(
        "CREATE TABLE tensions ("
        "  id TEXT PRIMARY KEY, contract_id TEXT, delta_id TEXT,"
        "  tension_magnitude REAL, status TEXT, suggested_action TEXT,"
        "  created_at TEXT, resolved_at TEXT)"
    )
    conn.execute(
        "INSERT INTO tensions (id, tension_magnitude, status) VALUES ('t1', 0.4, 'detected')"
    )
    assert "current_distance" not in _columns(conn, "tensions")

    _apply_additive_migrations(conn)

    assert "current_distance" in _columns(conn, "tensions")
    row = conn.execute("SELECT * FROM tensions WHERE id = 't1'").fetchone()
    assert row["current_distance"] is None, "an existing row keeps what it had"
    assert row["tension_magnitude"] == 0.4


def test_it_is_idempotent(conn):
    conn.executescript(SCHEMA_SQL)
    before = _columns(conn, "tensions")
    for _ in range(3):
        _apply_additive_migrations(conn)
    assert _columns(conn, "tensions") == before


def test_a_missing_table_is_skipped_rather_than_raising(conn):
    """A migration that crashes on a half-built file takes the server with it."""
    _apply_additive_migrations(conn)
