"""Read tools answer about one project, not every project on the machine (issue #7).

The database is machine-wide. Before scoping, a ten-file project's HTML export
reported four hundred files: every repository indexed before it, with nothing
in the tool's parameters to leave them out.
"""

import sqlite3
import subprocess

import pytest

from delta_cube.cube.cube import DeltaCodeCube
from delta_cube.db import database, scope
from delta_cube.db.projects import clear_cache
from delta_cube.db.schema import SCHEMA_SQL
from delta_cube.tools.analysis import register_analysis_tools
from delta_cube.tools.contracts import register_contract_tools
from delta_cube.tools.core import register_core_tools
from delta_cube.tools.search import register_search_tools


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


class _Tools:
    """Stands in for the MCP server: keeps every registered tool by name."""

    def __init__(self):
        self.fns = {}

    def tool(self):
        def keep(fn):
            self.fns[fn.__name__] = fn
            return fn

        return keep


def _repo(root, name, files):
    path = root / name
    (path / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for i in range(files):
        (path / "src" / f"m{i}.py").write_text(
            f"from src import m0\n\ndef f{i}(x):\n    if x:\n        return x + {i}\n    return {i}\n"
        )
    return path


@pytest.fixture
def tools(tmp_path, monkeypatch):
    clear_cache()
    c = sqlite3.connect(":memory:")
    c.row_factory = _dict_factory
    c.execute("PRAGMA foreign_keys = ON")
    c.executescript(SCHEMA_SQL)
    monkeypatch.setattr(database, "_connection", c)
    big = _repo(tmp_path, "big", 6)
    small = _repo(tmp_path, "small", 2)
    cube = DeltaCodeCube(c)
    cube.index_directory(str(big))
    cube.index_directory(str(small))
    # `small` is the most recently indexed.
    c.execute("UPDATE code_points SET updated_at = '2000-01-01' WHERE project = ?", (str(big.resolve()),))
    t = _Tools()
    for register in (register_core_tools, register_search_tools, register_contract_tools, register_analysis_tools):
        register(t)
    yield t.fns, c, big.resolve(), small.resolve()
    clear_cache()


def test_default_is_the_most_recently_indexed_project_and_says_so(tools):
    fns, _, _, small = tools
    stats = fns["cube_get_stats"]()
    assert stats["total_files"] == 2
    assert stats["project"] == str(small)
    assert "1 other project" in stats["scope_note"]


def test_a_named_project_and_the_global_view(tools):
    fns, _, big, _ = tools
    assert fns["cube_get_stats"](project="big")["total_files"] == 6
    assert fns["cube_get_stats"](project=str(big))["total_files"] == 6
    everything = fns["cube_get_stats"](project="*")
    assert everything["total_files"] == 8 and everything["project"] == "*"


def test_an_unknown_project_is_refused_with_the_known_ones(tools):
    fns, *_ = tools
    answer = fns["cube_get_stats"](project="nope")
    assert answer.get("isError") or "error" in answer


def test_export_html_holds_only_the_project(tools, tmp_path):
    fns, _, big, _ = tools
    out = tmp_path / "cube.html"
    answer = fns["cube_export_html"](output_path=str(out), project="big")
    assert answer["stats"]["files"] == 6
    html = out.read_text()
    assert f"Project: {big}" in html
    assert "/small/" not in html
    for c in fns["cube_get_contracts"](project="big")["contracts"]:
        assert c["caller_path"].startswith(str(big)) and c["callee_path"].startswith(str(big))


def test_the_view_is_gone_after_the_tool_and_writes_still_reach_the_table(tools):
    fns, c, _, _ = tools
    fns["cube_detect_smells"](project="big")
    assert scope.active() is None
    assert c.execute("SELECT name FROM sqlite_temp_master WHERE name = 'code_points'").fetchone() is None
    assert c.execute("SELECT COUNT(*) AS n FROM code_points").fetchone()["n"] == 8


def test_a_scoped_smell_pass_keeps_the_other_projects_rows(tools):
    fns, c, big, small = tools
    fns["cube_detect_smells"](project="*")
    before = c.execute("SELECT COUNT(*) AS n FROM code_smells WHERE project = ?", (str(small),)).fetchone()["n"]
    fns["cube_detect_smells"](project="big")
    after = c.execute("SELECT COUNT(*) AS n FROM code_smells WHERE project = ?", (str(small),)).fetchone()["n"]
    assert after == before
