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


def _checkout(repo, branch):
    (repo / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n")


def test_rows_keep_the_branch_they_were_read_on(tools):
    fns, c, big, _ = tools
    head = (big / ".git" / "HEAD").read_text().split("refs/heads/")[1].strip()
    answer = fns["cube_get_stats"](project="big")
    assert answer["branch"] == head and "branch_note" not in answer
    listed = {p["project"]: p["branches"] for p in fns["cube_list_projects"]()["projects"]}
    assert listed[str(big)] == [head]


def test_a_checkout_on_another_branch_is_warned(tools):
    fns, _, big, _ = tools
    _checkout(big, "feature")
    answer = fns["cube_get_stats"](project="big")
    assert "'feature'" in answer["branch_note"]


def test_branch_narrows_to_the_rows_read_on_it(tools):
    fns, _, big, _ = tools
    head = (big / ".git" / "HEAD").read_text().split("refs/heads/")[1].strip()
    _checkout(big, "feature")
    (big / "src" / "only_on_feature.py").write_text("def g(x):\n    return x\n")
    DeltaCodeCube(tools[1]).index_file(str(big / "src" / "only_on_feature.py"))
    mixed = fns["cube_get_stats"](project="big")
    assert mixed["total_files"] == 7 and "mixes rows" in mixed["branch_note"]
    assert fns["cube_get_stats"](project="big", branch="feature")["total_files"] == 1
    assert fns["cube_get_stats"](project="big", branch=head)["total_files"] == 6
    refused = fns["cube_get_stats"](project="big", branch="nope")
    assert refused["isError"] and set(refused["branches"]) == {head, "feature"}


def test_a_worktree_reads_its_own_branch(tmp_path):
    from delta_cube.db.projects import current_branch

    gitdir = tmp_path / "main" / ".git" / "worktrees" / "wt"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/topic\n")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {gitdir}\n")
    assert current_branch(wt) == "topic"
    (gitdir / "HEAD").write_text("0123456789abcdef0123\n")
    assert current_branch(wt) == "0123456789ab"
    assert current_branch(tmp_path) is None


def test_purge_forgets_one_project_and_keeps_the_others(tools):
    fns, c, big, small = tools
    fns["cube_detect_smells"](project="*")
    dry = fns["cube_purge"](project="big", dry_run=True)
    assert dry["would_purge"]["files"] == 6
    assert c.execute("SELECT COUNT(*) AS n FROM code_points").fetchone()["n"] == 8
    done = fns["cube_purge"](project="big")
    assert done["purged"]["files"] == 6
    left = c.execute("SELECT DISTINCT project FROM code_points").fetchall()
    assert [r["project"] for r in left] == [str(small)]
    assert c.execute(
        "SELECT COUNT(*) AS n FROM contracts c JOIN code_points p ON p.id IN (c.caller_id, c.callee_id) "
        "WHERE p.project = ?", (str(big),)
    ).fetchone()["n"] == 0
    assert c.execute(
        "SELECT COUNT(*) AS n FROM code_smells WHERE project = ?", (str(big),)
    ).fetchone()["n"] == 0


def test_purge_by_path_and_by_branch(tools):
    fns, c, big, _ = tools
    assert fns["cube_purge"](path=str(big / "src"), branch="nope")["purged"]["files"] == 0
    assert fns["cube_purge"](path=str(big / "src"))["purged"]["files"] == 6
    assert fns["cube_purge"](project="*")["isError"]
    assert fns["cube_purge"]()["isError"]


def test_rebuild_purges_then_indexes_again(tools):
    fns, c, big, _ = tools
    (big / "src" / "m5.py").unlink()
    (big / "vendor").mkdir()
    (big / "vendor" / "lib.py").write_text("def v(x):\n    return x\n")
    DeltaCodeCube(c).index_directory(str(big))
    answer = fns["cube_index_directory"](str(big), extra_excludes=["vendor"], rebuild=True)
    assert answer["purged"]["files"] >= 6
    rows = [r["file_path"] for r in c.execute("SELECT file_path FROM code_points WHERE project = ?", (str(big),))]
    assert len(rows) == 5 and not any("/vendor/" in r for r in rows)
