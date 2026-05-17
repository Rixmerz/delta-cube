"""Tests for three DCC bug fixes:

Bug 1 — contracts schema mismatch: prune_stale_files used `file_a`/`file_b` columns
         that don't exist; the schema uses caller_id/callee_id with ON DELETE CASCADE.

Bug 2 — chunked output too large: cube_get_debt and cube_get_suggestions lacked
         summary_only / limit parameters.

Bug 3 — worktree pollution: index_directory included .claude/worktrees and .jig paths.
"""

import sqlite3
import tempfile
from pathlib import Path

import pytest

from delta_cube.db.schema import SCHEMA_SQL


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    """Return rows as plain dicts (mirrors production db.database.dict_factory)."""
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


def _make_db() -> sqlite3.Connection:
    """Create an in-memory SQLite database initialised with the full schema."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = _dict_factory
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL)
    return conn


def _insert_code_point(conn: sqlite3.Connection, cp_id: str, file_path: str) -> None:
    """Insert a minimal code_point row."""
    import json
    conn.execute(
        """
        INSERT INTO code_points (
            id, file_path, lexical_features, structural_features, semantic_features,
            content_hash, line_count
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cp_id,
            file_path,
            json.dumps([0.0] * 50),
            json.dumps([0.0] * 16),
            json.dumps([0.0] * 5),
            "abc123",
            10,
        ),
    )
    conn.commit()


def _insert_contract(conn: sqlite3.Connection, caller_id: str, callee_id: str) -> None:
    """Insert a minimal contract row."""
    import hashlib
    contract_id = hashlib.md5(f"{caller_id}:{callee_id}".encode()).hexdigest()[:12]
    conn.execute(
        """
        INSERT INTO contracts (id, caller_id, callee_id, contract_type, baseline_distance)
        VALUES (?, ?, ?, 'import', 0.5)
        """,
        (contract_id, caller_id, callee_id),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Bug 1 — prune_stale_files must not reference file_a / file_b
# ---------------------------------------------------------------------------

class TestPruneStaleFiles:
    """prune_stale_files should not raise sqlite3.OperationalError for missing columns."""

    def test_prune_nonexistent_file_succeeds(self, tmp_path):
        """Deleting a code_point for a missing file must not error."""
        from delta_cube.cube import DeltaCodeCube

        conn = _make_db()
        ghost_path = str(tmp_path / "ghost.py")
        _insert_code_point(conn, "cp_ghost", ghost_path)

        cube = DeltaCodeCube(conn)
        # File does not exist on disk — should be pruned without SQL error.
        pruned = cube.prune_stale_files()

        assert ghost_path in pruned
        # Verify row is gone.
        cursor = conn.execute("SELECT id FROM code_points WHERE id = 'cp_ghost'")
        assert cursor.fetchone() is None

    def test_prune_cascades_contracts(self, tmp_path):
        """Contracts referencing pruned code_points are removed via CASCADE."""
        from delta_cube.cube import DeltaCodeCube

        conn = _make_db()
        ghost_path = str(tmp_path / "ghost.py")
        live_path = str(tmp_path / "live.py")

        # Create live file on disk so it is not pruned.
        Path(live_path).write_text("x = 1\n")

        _insert_code_point(conn, "cp_ghost", ghost_path)
        _insert_code_point(conn, "cp_live", live_path)
        _insert_contract(conn, "cp_ghost", "cp_live")

        cursor = conn.execute("SELECT COUNT(*) as cnt FROM contracts")
        assert cursor.fetchone()["cnt"] == 1

        cube = DeltaCodeCube(conn)
        pruned = cube.prune_stale_files()

        assert ghost_path in pruned
        # Contract must be gone (CASCADE).
        cursor = conn.execute("SELECT COUNT(*) as cnt FROM contracts")
        assert cursor.fetchone()["cnt"] == 0

    def test_prune_stale_does_not_touch_existing_files(self, tmp_path):
        """Files that exist on disk must not be pruned."""
        from delta_cube.cube import DeltaCodeCube

        conn = _make_db()
        live_path = str(tmp_path / "alive.py")
        Path(live_path).write_text("pass\n")
        _insert_code_point(conn, "cp_alive", live_path)

        cube = DeltaCodeCube(conn)
        pruned = cube.prune_stale_files()

        assert pruned == []
        cursor = conn.execute("SELECT id FROM code_points WHERE id = 'cp_alive'")
        assert cursor.fetchone() is not None


# ---------------------------------------------------------------------------
# Bug 2 — summary_only / limit for cube_get_debt and cube_get_suggestions
# ---------------------------------------------------------------------------

class TestDebtSummaryOnly:
    """calculate_technical_debt(summary_only=True) returns compact payload."""

    def test_summary_only_omits_all_files(self, tmp_path):
        from delta_cube.cube.debt import calculate_technical_debt

        conn = _make_db()
        # Index a real file so there is at least one code_point.
        live = tmp_path / "sample.py"
        live.write_text("def foo():\n    pass\n")
        _insert_code_point(conn, "cp1", str(live))

        result = calculate_technical_debt(conn, summary_only=True)

        assert "all_files" not in result
        assert result.get("truncated") is True

    def test_summary_only_caps_top_debt_files(self, tmp_path):
        from delta_cube.cube.debt import calculate_technical_debt

        conn = _make_db()
        for i in range(15):
            p = tmp_path / f"file_{i}.py"
            p.write_text("x = 1\n")
            _insert_code_point(conn, f"cp{i}", str(p))

        result = calculate_technical_debt(conn, summary_only=True, limit=5)

        assert len(result.get("top_debt_files", [])) <= 5
        assert result.get("truncated") is True

    def test_default_mode_includes_all_files(self, tmp_path):
        from delta_cube.cube.debt import calculate_technical_debt

        conn = _make_db()
        live = tmp_path / "sample.py"
        live.write_text("def foo():\n    pass\n")
        _insert_code_point(conn, "cp_def", str(live))

        result = calculate_technical_debt(conn)

        # summary_only=False by default — all_files must be present.
        assert "all_files" in result
        assert "truncated" not in result


class TestSuggestionsSummaryOnly:
    """get_refactoring_suggestions(summary_only=True) returns compact payload."""

    def test_summary_only_omits_suggestions_list(self):
        from delta_cube.cube.advisor import get_refactoring_suggestions

        conn = _make_db()
        result = get_refactoring_suggestions(conn, summary_only=True)

        assert "suggestions" not in result
        assert "total_suggestions" in result
        assert result.get("truncated") is True

    def test_limit_caps_suggestions(self):
        """limit parameter is honoured: suggestions list never exceeds limit."""
        from delta_cube.cube.advisor import get_refactoring_suggestions

        conn = _make_db()
        # Empty DB — advisor returns 0 suggestions.
        result = get_refactoring_suggestions(conn, summary_only=False, limit=3)

        suggestions = result.get("suggestions", [])
        assert len(suggestions) <= 3
        assert "suggestions" in result

    def test_default_includes_suggestions_key(self):
        from delta_cube.cube.advisor import get_refactoring_suggestions

        conn = _make_db()
        result = get_refactoring_suggestions(conn)

        assert "suggestions" in result


# ---------------------------------------------------------------------------
# Bug 3 — worktree and .jig exclusion in index_directory / _should_skip
# ---------------------------------------------------------------------------

class TestWorktreeExclusion:
    """Files inside worktrees/ or .jig/ must be skipped by _should_skip."""

    def _make_cube(self):
        from delta_cube.cube import DeltaCodeCube
        conn = _make_db()
        return DeltaCodeCube(conn)

    def test_worktrees_dir_is_skipped(self, tmp_path):
        cube = self._make_cube()
        path = tmp_path / ".claude" / "worktrees" / "abc" / "foo.py"
        assert cube._should_skip(path) is True

    def test_jig_dir_is_skipped(self, tmp_path):
        cube = self._make_cube()
        path = tmp_path / ".jig" / "cache" / "bar.py"
        assert cube._should_skip(path) is True

    def test_node_modules_is_skipped(self, tmp_path):
        cube = self._make_cube()
        path = tmp_path / "node_modules" / "express" / "index.js"
        assert cube._should_skip(path) is True

    def test_regular_source_file_is_not_skipped(self, tmp_path):
        cube = self._make_cube()
        path = tmp_path / "src" / "app.py"
        assert cube._should_skip(path) is False

    def test_extra_excludes_respected(self, tmp_path):
        cube = self._make_cube()
        path = tmp_path / "vendor" / "lib.py"
        assert cube._should_skip(path, extra_excludes=["vendor"]) is True
        # Without extra_excludes, it should NOT be skipped.
        assert cube._should_skip(path) is False

    def test_index_directory_skips_worktrees(self, tmp_path):
        """Files inside worktrees/ are not indexed."""
        from delta_cube.cube import DeltaCodeCube

        # Create a legitimate source file.
        src = tmp_path / "src" / "main.py"
        src.parent.mkdir()
        src.write_text("x = 1\n")

        # Create a worktree file that must be excluded.
        worktree_file = tmp_path / ".claude" / "worktrees" / "snap1" / "main.py"
        worktree_file.parent.mkdir(parents=True)
        worktree_file.write_text("x = 1\n")

        conn = _make_db()
        cube = DeltaCodeCube(conn)
        code_points = cube.index_directory(str(tmp_path), patterns=["*.py"], recursive=True)

        indexed_paths = [cp.file_path for cp in code_points]
        assert str(src) in indexed_paths
        assert str(worktree_file) not in indexed_paths


class TestPruneExcludedFiles:
    """prune_excluded_files removes entries matching DEFAULT_SKIP_DIRS."""

    def test_prune_excluded_removes_worktree_entry(self, tmp_path):
        from delta_cube.cube import DeltaCodeCube

        conn = _make_db()
        worktree_path = str(tmp_path / ".claude" / "worktrees" / "snap" / "foo.py")
        _insert_code_point(conn, "cp_wt", worktree_path)

        cube = DeltaCodeCube(conn)
        pruned = cube.prune_excluded_files()

        assert worktree_path in pruned
        cursor = conn.execute("SELECT id FROM code_points WHERE id = 'cp_wt'")
        assert cursor.fetchone() is None

    def test_prune_excluded_dry_run_does_not_delete(self, tmp_path):
        from delta_cube.cube import DeltaCodeCube

        conn = _make_db()
        worktree_path = str(tmp_path / "worktrees" / "foo.py")
        _insert_code_point(conn, "cp_dry", worktree_path)

        cube = DeltaCodeCube(conn)
        pruned = cube.prune_excluded_files(dry_run=True)

        assert worktree_path in pruned
        # Row must still be present after dry_run.
        cursor = conn.execute("SELECT id FROM code_points WHERE id = 'cp_dry'")
        assert cursor.fetchone() is not None

    def test_prune_excluded_leaves_normal_files(self, tmp_path):
        from delta_cube.cube import DeltaCodeCube

        conn = _make_db()
        normal_path = str(tmp_path / "src" / "utils.py")
        _insert_code_point(conn, "cp_norm", normal_path)

        cube = DeltaCodeCube(conn)
        pruned = cube.prune_excluded_files()

        assert normal_path not in pruned
        cursor = conn.execute("SELECT id FROM code_points WHERE id = 'cp_norm'")
        assert cursor.fetchone() is not None
