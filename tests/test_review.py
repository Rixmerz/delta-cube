"""Two questions, one call each — and the answer has to mean what it says.

`cube_review_changes` is a gate: an agent reads `verdict` and moves on. The
ways a gate like that goes wrong are all quiet. It says `ok` because there was
nothing to compare against. It says `ok` because the import that closed a cycle
was never turned into an edge. It says `worse` about a smell that was there all
along. It answers correctly and then leaves the stored snapshot describing a
tree that no longer exists, so the next reader is the one who is lied to.

`cube_hotspots` has the opposite failure available: being helpful by running a
multi-minute analysis nobody asked for, or ranking from a snapshot without
saying how old it is.
"""

import json
import shutil
import sqlite3
import subprocess

import pytest

from delta_cube.cube import review as review_module
from delta_cube.cube.cube import DeltaCodeCube
from delta_cube.cube.review import (
    _diff_smells,
    changed_files_since,
    hotspots,
    review_changes,
    validate_base,
)
from delta_cube.db.analysis_store import (
    SMELLS_COMPUTED_AT,
    get_meta,
    smells_computed_at,
    store_smells,
)
from delta_cube.db.projects import clear_cache
from delta_cube.db.schema import SCHEMA_SQL, SNAPSHOT_CONTRACT_VERSION


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = _dict_factory
    # On, as in production: the contract refresh is only correct because of
    # what a cascade does, so the tests have to run with cascades.
    c.execute("PRAGMA foreign_keys = ON")
    c.executescript(SCHEMA_SQL)
    return c


@pytest.fixture(autouse=True)
def _fresh_project_cache():
    clear_cache()
    yield
    clear_cache()


def _body(name: str, functions: int = 2) -> str:
    return "\n\n".join(
        f"def {name}_{i}(value):\n    total = value + {i}\n    return total * 2\n"
        for i in range(functions)
    )


@pytest.fixture
def repo(tmp_path):
    """A package with one shared module and nine files importing it.

    Nine, because the god-file detector needs eight dependents before it looks
    at size at all — the shape has to be one a single edit can tip over.
    """
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "core.py").write_text(_body("core"), encoding="utf-8")
    for i in range(9):
        (pkg / f"user{i}.py").write_text(
            f"from pkg.core import core_0\n\n\n{_body(f'user{i}')}", encoding="utf-8"
        )
    (pkg / "leaf.py").write_text(
        f"from pkg.user0 import user0_0\n\n\n{_body('leaf')}", encoding="utf-8"
    )
    return root.resolve()


def _baseline(conn, repo) -> None:
    """Index the project and store a full snapshot, as an agent would."""
    DeltaCodeCube(conn).index_directory(str(repo))
    result = hotspots(conn, project=str(repo), refresh=True)
    assert "error" not in result, result


def _all_files(repo) -> list[str]:
    return sorted(str(p) for p in (repo / "pkg").glob("*.py"))


# --- the verdict: unknown is not ok ----------------------------------------

def test_an_indexed_project_with_no_snapshot_is_unknown_not_ok(conn, repo):
    """The file is indexed, nothing changed, and there are no findings — which
    is exactly what a clean result looks like. It is not one: no analysis ever
    ran, so there is nothing the absence of findings is measured against."""
    DeltaCodeCube(conn).index_directory(str(repo))

    result = review_changes(conn, paths=[str(repo / "pkg" / "core.py")])

    assert result["verdict"] == "unknown"
    assert "no smell snapshot" in result["reason"]
    assert result["baseline_at"] is None
    assert "refresh=True" in result["suggestion"]


def test_a_project_that_was_never_indexed_is_unknown(conn, repo):
    result = review_changes(conn, paths=[str(repo / "pkg" / "core.py")])

    assert result["verdict"] == "unknown"
    assert "not indexed" in result["reason"]
    assert result["counts"]["new"] == 1
    assert "cube_index_directory" in result["suggestion"]


def test_an_empty_smell_snapshot_is_a_snapshot(conn):
    """A pass that found nothing has to be told apart from a pass that never
    ran, or every clean project reads as `unknown` forever."""
    assert smells_computed_at(conn) is None
    store_smells(conn, [])
    assert get_meta(conn, SMELLS_COMPUTED_AT)
    assert smells_computed_at(conn) is not None


def test_a_database_analysed_before_the_marker_existed_still_has_a_baseline(conn):
    store_smells(conn, [{"file_path": "/p/a.py", "type": "orphan", "severity": "medium"}])
    conn.execute("DELETE FROM snapshot_meta WHERE key = ?", (SMELLS_COMPUTED_AT,))
    assert smells_computed_at(conn) is not None


# --- the verdict: ok --------------------------------------------------------

def test_an_untouched_project_stays_ok(conn, repo):
    _baseline(conn, repo)

    result = review_changes(conn, paths=_all_files(repo))

    assert result["verdict"] == "ok", result
    counts = result["counts"]
    assert counts["files"] == counts["compared"] == counts["unchanged"] == 11
    assert counts["smells_new"] == counts["tensions_new"] == counts["grade_drops"] == 0
    assert not [f for f in result["findings"] if f.get("worse")]


def test_reviewing_twice_gives_the_same_answer(conn, repo):
    """The first call rewrites the snapshot the second one reads as `before`."""
    _baseline(conn, repo)
    first = review_changes(conn, paths=_all_files(repo))
    second = review_changes(conn, paths=_all_files(repo))
    assert first["verdict"] == second["verdict"] == "ok"
    assert first["counts"] == second["counts"]


def test_a_change_touching_only_unindexable_files_is_ok_and_says_why(conn, repo):
    _baseline(conn, repo)
    (repo / "README.md").write_text("# hi\n", encoding="utf-8")

    result = review_changes(conn, paths=["README.md", "pkg/gone.py"], project=str(repo))

    assert result["verdict"] == "ok"
    assert result["reason"] == "no indexable file changed"
    assert result["skipped"] == {"not_indexable": 1, "missing": 1}


def test_a_new_clean_file_is_reported_with_absolute_numbers(conn, repo):
    _baseline(conn, repo)
    new = repo / "pkg" / "extra.py"
    new.write_text(f"from pkg.core import core_0\n\n\n{_body('extra')}", encoding="utf-8")

    result = review_changes(conn, paths=[str(new)])

    assert result["verdict"] == "ok", result
    assert result["counts"]["new"] == 1 and result["counts"]["compared"] == 0
    (finding,) = result["findings"]
    assert finding["kind"] == "new" and finding["file"] == "pkg/extra.py"
    assert isinstance(finding["debt"], float) and finding["grade"] in "ABCDF"
    assert "before" not in finding, "a file with no past has no delta to report"


# --- the verdict: worse -----------------------------------------------------

def test_turning_a_shared_module_into_a_god_file_is_worse(conn, repo):
    _baseline(conn, repo)
    core = repo / "pkg" / "core.py"
    core.write_text(_body("core", functions=160), encoding="utf-8")
    assert len(core.read_text(encoding="utf-8").splitlines()) >= 500

    result = review_changes(conn, paths=[str(core)])

    assert result["verdict"] == "worse", result
    assert result["counts"]["smells_new"] >= 1
    top = result["findings"][0]
    assert top["file"] == "pkg/core.py"
    assert top["kind"] == "smell_new" and top["severity"] in ("high", "critical")
    assert top["detail"].startswith("god_file") and top["worse"] is True


def test_closing_an_import_cycle_is_worse(conn, repo):
    """The edit is one import line. `reindex_file` alone moves the point and
    leaves the contracts as the last directory index found them, so the new
    edge would not exist and the cycle could not be seen."""
    _baseline(conn, repo)
    user0 = repo / "pkg" / "user0.py"
    user0.write_text(
        f"from pkg.core import core_0\nfrom pkg.leaf import leaf_0\n\n\n{_body('user0')}",
        encoding="utf-8",
    )

    result = review_changes(conn, paths=[str(user0)])

    assert result["verdict"] == "worse", result
    cycles = [
        f for f in result["findings"] if f.get("detail", "").startswith("circular_dependency")
    ]
    assert len(cycles) == 1 and cycles[0]["file"] == "pkg/user0.py"
    assert cycles[0]["severity"] == "high" and cycles[0]["worse"] is True


def test_breaking_the_cycle_again_reports_it_resolved(conn, repo):
    _baseline(conn, repo)
    user0 = repo / "pkg" / "user0.py"
    original = user0.read_text(encoding="utf-8")
    user0.write_text("from pkg.leaf import leaf_0\n" + original, encoding="utf-8")
    assert review_changes(conn, paths=[str(user0)])["verdict"] == "worse"

    user0.write_text(original, encoding="utf-8")
    result = review_changes(conn, paths=[str(user0)])

    assert result["verdict"] == "ok", result
    assert result["counts"]["smells_resolved"] == 1
    assert any(f["kind"] == "smell_resolved" for f in result["findings"])


def test_a_tension_opened_by_the_reindex_is_worse(conn, repo, monkeypatch):
    """Whether a real edit crosses the adaptive threshold is `tension.py`'s
    business and has its own tests; what is pinned here is that a tension the
    reindex reports reaches the verdict."""
    _baseline(conn, repo)
    real = DeltaCodeCube.reindex_file

    def reindex_with_a_tension(self, path):
        result = real(self, path)
        result["tensions"] = [
            {"id": "t1", "caller_name": "user3.py", "tension_percent": 0.4, "severity": "high"}
        ]
        return result

    monkeypatch.setattr(DeltaCodeCube, "reindex_file", reindex_with_a_tension)

    result = review_changes(conn, paths=[str(repo / "pkg" / "core.py")])

    assert result["verdict"] == "worse"
    assert result["counts"]["tensions_new"] == 1
    assert result["findings"][0]["kind"] == "tension_new"
    assert "user3.py" in result["findings"][0]["detail"]


def test_a_debt_grade_drop_is_worse_and_a_rise_within_the_grade_is_not(conn, repo):
    _baseline(conn, repo)
    core = str(repo / "pkg" / "core.py")
    now = conn.execute(
        "SELECT debt_score, debt_grade FROM file_metrics WHERE file_path = ?", (core,)
    ).fetchone()
    assert now["debt_score"] > 1, "fixture has no debt to compare"

    # Same grade, lower stored score: debt went up, the grade did not move.
    conn.execute(
        "UPDATE file_metrics SET debt_score = debt_score - 1 WHERE file_path = ?", (core,)
    )
    rose = review_changes(conn, paths=[core])
    assert rose["verdict"] == "ok", rose
    assert rose["counts"]["debt_up"] == 1 and rose["counts"]["grade_drops"] == 0

    # Pretend the stored grade was better than what the file scores now.
    assert now["debt_grade"] != "A", "fixture scores A; there is no better grade to drop from"
    conn.execute(
        "UPDATE file_metrics SET debt_score = 5.0, debt_grade = 'A' WHERE file_path = ?", (core,)
    )
    dropped = review_changes(conn, paths=[core])
    assert dropped["verdict"] == "worse"
    assert dropped["counts"]["grade_drops"] == 1
    finding = next(f for f in dropped["findings"] if f["kind"] == "debt")
    assert finding["before"] == 5.0 and finding["grade"] == f"A→{now['debt_grade']}"
    assert finding["worse"] is True


def test_smells_are_paired_by_type_and_severity():
    def smell(kind, severity):
        return {"type": kind, "severity": severity, "description": kind}

    diff = _diff_smells(
        before=[smell("god_file", "high"), smell("orphan", "medium")],
        after=[smell("god_file", "critical"), smell("hub_overload", "medium")],
    )
    assert [(o["severity"], n["severity"]) for o, n in diff["escalated"]] == [("high", "critical")]
    assert [s["type"] for s in diff["new"]] == ["hub_overload"]
    assert [s["type"] for s in diff["resolved"]] == ["orphan"]


def test_a_pre_existing_smell_is_not_reported_as_new(conn, repo):
    """`lonely.py` imports nothing and is imported by nothing, so it is an
    orphan before and after: present both times, mentioned neither time."""
    (repo / "pkg" / "lonely.py").write_text(_body("lonely"), encoding="utf-8")
    _baseline(conn, repo)
    lonely = str(repo / "pkg" / "lonely.py")
    assert conn.execute(
        "SELECT 1 FROM code_smells WHERE file_path = ? AND smell_type = 'orphan'", (lonely,)
    ).fetchone(), "fixture: expected an orphan to exist before the review"

    result = review_changes(conn, paths=[lonely])

    assert result["verdict"] == "ok"
    assert result["counts"]["smells_new"] == 0 and result["findings"] == []


# --- arguments --------------------------------------------------------------

def test_exactly_one_of_paths_and_base_is_required(conn, repo):
    assert "error" in review_changes(conn)
    assert "error" in review_changes(conn, paths=["a.py"], base="main", project=str(repo))


def test_a_relative_path_without_a_project_is_refused_not_guessed(conn):
    """It would resolve against the server's working directory, which is not
    the tree being reviewed."""
    result = review_changes(conn, paths=["pkg/core.py"])
    assert "error" in result and "project" in result["suggestion"]


@pytest.mark.parametrize(
    "hostile",
    ["-x", "--output=/tmp/owned", "--upload-pack=touch /tmp/owned", "-", "", " main",
     "ma in", "main\n", "main\x00", "a" * 300],
)
def test_base_that_could_be_read_as_an_option_never_reaches_git(conn, repo, monkeypatch, hostile):
    def no_git(*args, **kwargs):
        raise AssertionError(f"git was run with a refused base: {args}")

    monkeypatch.setattr(subprocess, "run", no_git)

    assert validate_base(hostile) is not None
    assert changed_files_since(str(repo), hostile)[1] is not None
    result = review_changes(conn, base=hostile, project=str(repo))
    assert result["error"].startswith("Invalid base")
    assert "verdict" not in result


def test_git_is_called_with_an_argument_list_and_end_of_options(repo, monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        out = str(repo) if "--show-toplevel" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    changed_files_since(str(repo), "main")

    assert calls
    for argv, kwargs in calls:
        assert isinstance(argv, list) and not kwargs.get("shell")
        for i, arg in enumerate(argv):
            if arg.startswith("main"):
                assert "--end-of-options" in argv[:i], argv


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True,
    )


@needs_git
def test_base_reviews_committed_modified_and_untracked_files(conn, repo):
    shutil.rmtree(repo / ".git")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _baseline(conn, repo)

    _git(repo, "checkout", "-q", "-b", "work")
    (repo / "pkg" / "user1.py").write_text(_body("user1", 3), encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "committed on the branch")
    (repo / "pkg" / "user2.py").write_text(_body("user2", 3), encoding="utf-8")   # modified
    (repo / "pkg" / "fresh.py").write_text(_body("fresh"), encoding="utf-8")       # untracked
    (repo / "notes.md").write_text("x\n", encoding="utf-8")                        # not code
    (repo / "pkg" / "user3.py").unlink()                                           # deleted

    listed, problem = changed_files_since(str(repo), "main")
    assert problem is None
    assert {p[len(str(repo)) + 1:] for p in listed} == {
        "pkg/user1.py", "pkg/user2.py", "pkg/fresh.py", "notes.md", "pkg/user3.py"
    }

    result = review_changes(conn, base="main", project=str(repo))

    assert "error" not in result, result
    assert result["counts"]["files"] == 3
    assert result["counts"]["new"] == 1 and result["counts"]["compared"] == 2
    assert result["skipped"] == {"not_indexable": 1, "missing": 1}


@needs_git
def test_a_base_that_is_not_a_commit_is_an_error_not_an_empty_review(conn, repo):
    shutil.rmtree(repo / ".git")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")

    result = review_changes(conn, base="no-such-branch", project=str(repo))

    assert "not a commit" in result["error"]
    assert "verdict" not in result, "an unreadable base must not read as nothing changed"


# --- the payload is bounded -------------------------------------------------

def test_limit_bounds_the_findings_and_never_the_counts(conn, repo):
    _baseline(conn, repo)
    for i in range(20):
        (repo / "pkg" / f"added{i}.py").write_text(_body(f"added{i}"), encoding="utf-8")
    added = [str(repo / "pkg" / f"added{i}.py") for i in range(20)]

    small = review_changes(conn, paths=added, limit=3)
    assert len(small["findings"]) == 3
    assert small["truncated"] == 17
    assert small["counts"]["new"] == 20 and small["counts"]["files"] == 20

    for path in added:
        conn.execute("DELETE FROM code_points WHERE file_path = ?", (path,))
    none = review_changes(conn, paths=added, limit=0)
    assert none["findings"] == [] and none["truncated"] == 20
    assert none["counts"]["new"] == 20

    # Twenty files reviewed; the payload is the size of three findings.
    assert len(json.dumps(small)) < 1400
    assert len(json.dumps(none)) < len(json.dumps(small))


def test_a_typical_clean_review_fits_in_a_few_hundred_tokens(conn, repo):
    _baseline(conn, repo)
    result = review_changes(conn, paths=_all_files(repo)[:5])
    assert result["verdict"] == "ok"
    assert len(json.dumps(result)) < 1200   # ~300 tokens


# --- what the review leaves behind ------------------------------------------

def test_the_stored_snapshot_is_whole_after_a_review_of_one_file(conn, repo):
    """The smell snapshot is replaced wholesale, so a review of one file has
    to leave every file's smells current — and the debt it did not recompute
    has to keep saying when it was computed."""
    (repo / "pkg" / "lonely.py").write_text(_body("lonely"), encoding="utf-8")
    _baseline(conn, repo)
    conn.execute("UPDATE file_metrics SET debt_computed_at = '2001-01-01T00:00:00+00:00'")
    conn.execute("UPDATE code_smells SET detected_at = '2001-01-01T00:00:00+00:00'")
    before = conn.execute("SELECT COUNT(*) AS n FROM code_smells").fetchone()["n"]
    assert before >= 1
    core = str(repo / "pkg" / "core.py")

    result = review_changes(conn, paths=[core])

    assert result["scope"] == {
        "smells": "database", "centrality": "database", "debt": "files", "indexed_files": 12
    }
    smells = conn.execute("SELECT file_path, detected_at FROM code_smells").fetchall()
    assert len(smells) == before, "smells of files that were not reviewed were dropped"
    assert all(not s["detected_at"].startswith("2001") for s in smells)

    debt = {
        r["file_path"]: r["debt_computed_at"]
        for r in conn.execute("SELECT file_path, debt_computed_at FROM file_metrics")
    }
    assert not debt[core].startswith("2001")
    others = [stamp for path, stamp in debt.items() if path != core]
    assert others and all(stamp.startswith("2001") for stamp in others), (
        "a row this call did not recompute must not claim it was"
    )


def test_refreshing_contracts_keeps_the_ones_that_still_hold(conn, repo):
    """`save_contract` is INSERT OR REPLACE. Re-saving a contract that already
    exists deletes the old row first, and the cascade takes its tensions and
    its baseline with it."""
    _baseline(conn, repo)
    cube = DeltaCodeCube(conn)
    leaf = str(repo / "pkg" / "leaf.py")
    contract = conn.execute(
        """
        SELECT c.id FROM contracts c JOIN code_points cp ON cp.id = c.caller_id
         WHERE cp.file_path = ?
        """,
        (leaf,),
    ).fetchone()
    assert contract, "fixture: leaf.py should import user0.py"
    conn.execute("UPDATE contracts SET baseline_distance = 0.123 WHERE id = ?", (contract["id"],))
    point = conn.execute("SELECT id FROM code_points WHERE file_path = ?", (leaf,)).fetchone()
    conn.execute(
        "INSERT INTO deltas (id, code_point_id, old_position, new_position, movement_magnitude,"
        " lexical_change, structural_change, semantic_change, dominant_change)"
        " VALUES ('d1', ?, '[]', '[]', 0.5, 0.5, 0, 0, 'lexical')",
        (point["id"],),
    )
    conn.execute(
        "INSERT INTO tensions (id, contract_id, delta_id, tension_magnitude) VALUES ('t1', ?, 'd1', 0.3)",
        (contract["id"],),
    )
    conn.commit()

    assert cube.refresh_contracts_for_file(leaf) == {"added": 0, "removed": 0}
    kept = conn.execute("SELECT baseline_distance FROM contracts WHERE id = ?", (contract["id"],))
    assert kept.fetchone()["baseline_distance"] == pytest.approx(0.123)
    assert conn.execute("SELECT 1 FROM tensions WHERE id = 't1'").fetchone()

    (repo / "pkg" / "leaf.py").write_text(
        f"from pkg.core import core_0\n\n\n{_body('leaf')}", encoding="utf-8"
    )
    assert cube.refresh_contracts_for_file(leaf) == {"added": 1, "removed": 1}
    assert not conn.execute("SELECT 1 FROM contracts WHERE id = ?", (contract["id"],)).fetchone()


# --- hotspots ---------------------------------------------------------------

def test_hotspots_without_a_snapshot_says_so_and_names_the_call(conn, repo, monkeypatch):
    """It must not quietly run the analysis: on a large index that is minutes."""
    DeltaCodeCube(conn).index_directory(str(repo))

    def must_not_run(*args, **kwargs):
        raise AssertionError("hotspots ran an analysis without refresh=True")

    monkeypatch.setattr("delta_cube.cube.smells.detect_code_smells", must_not_run)
    monkeypatch.setattr("delta_cube.cube.debt.calculate_technical_debt", must_not_run)
    monkeypatch.setattr("delta_cube.cube.graph.analyze_dependency_graph", must_not_run)

    result = hotspots(conn, project=str(repo))

    assert result["error"].startswith("No analysis snapshot")
    assert result["missing"] == ["debt", "centrality", "smells"]
    assert result["suggestion"] == f"cube_hotspots(project='{repo}', refresh=True)"
    assert "hotspots" not in result


def test_hotspots_on_an_unindexed_project_names_one_call_and_it_is_enough(conn, repo):
    result = hotspots(conn, project=str(repo))
    assert result["error"].startswith("Project is not indexed")
    assert result["suggestion"] == f"cube_hotspots(project='{repo}', refresh=True)"
    assert "cube_index_directory" not in result["suggestion"]
    assert "only" in result["note"].lower() or "no other step" in result["note"]

    # Following that one suggestion really does produce a ranking.
    answer = hotspots(conn, project=str(repo), refresh=True)
    assert "error" not in answer, answer
    assert answer["hotspots"] and answer["index_ms"] >= 0
    assert answer["files"] == 11


def _add_generated(repo) -> list[str]:
    paths = [
        "migrations/versions/aaa_users.py",
        "alembic/env.py",
        "vendor/lib.py",
        "pkg/__generated__/api.py",
    ]
    for rel in paths:
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(_body("gen"), encoding="utf-8")
    return paths


def test_hotspots_skip_generated_and_vendored_directories_and_count_them(conn, repo):
    generated = _add_generated(repo)
    _baseline(conn, repo)

    result = hotspots(conn, project=str(repo), limit=50)

    paths = [r["path"] for r in result["hotspots"]]
    assert not [p for p in paths if p in generated], paths
    assert result["excluded_generated"] == len(generated)
    assert result["files"] == 11 + len(generated), "files stays the indexed total"
    assert len(paths) == 11
    assert result["fresh"] is True


def test_include_generated_turns_the_exclusion_off(conn, repo):
    generated = _add_generated(repo)
    _baseline(conn, repo)

    result = hotspots(conn, project=str(repo), limit=50, include_generated=True)

    assert result["excluded_generated"] == 0
    assert set(generated) <= {r["path"] for r in result["hotspots"]}


@pytest.mark.parametrize(
    "path, generated",
    [
        ("/r/web/node_modules/p/i.py", True),
        ("/r/dist/o.py", True),
        ("/r/build/g.py", True),
        ("/r/app/migrations/versions/x.py", True),
        ("/r/app/api.py", False),
        ("/r/app/build.py", False),
        ("/elsewhere/build/x.py", False),
    ],
)
def test_is_generated_looks_at_directories_below_the_root_only(path, generated):
    assert review_module._is_generated(path, "/r") is generated


def test_only_directories_under_the_project_root_make_a_file_generated(conn, tmp_path):
    root = tmp_path / "vendor" / "api"  # the project itself lives under a `vendor` dir
    (root / ".git").mkdir(parents=True)
    (root / "pkg").mkdir()
    (root / "pkg" / "dist.py").write_text(_body("a"), encoding="utf-8")  # file name, not a dir
    (root / "pkg" / "build.py").write_text(_body("b"), encoding="utf-8")
    root = root.resolve()
    _baseline(conn, root)

    result = hotspots(conn, project=str(root), limit=50)

    assert result["excluded_generated"] == 0
    assert {r["path"] for r in result["hotspots"]} == {"pkg/dist.py", "pkg/build.py"}


def test_hotspots_ranks_by_the_documented_score(conn, repo):
    _baseline(conn, repo)

    result = hotspots(conn, project=str(repo))

    rows = result["hotspots"]
    assert [r["score"] for r in rows] == sorted((r["score"] for r in rows), reverse=True)
    assert rows[0]["path"] == "pkg/core.py", "nine files import it and it is not first"
    assert rows[0]["in_degree"] == 9 and "central" in rows[0]["why"]
    assert all(not r["path"].startswith("/") for r in rows)
    assert result["files"] == 11 and result["fresh"] is True
    assert result["computed_at"] and result["age_s"] >= 0

    # The score is the documented formula over the returned components.
    weights = review_module.HOTSPOT_WEIGHTS
    top_rank = max(r["pagerank"] for r in rows)
    for row in rows:
        smell_part = 0.0
        if row["smells"]:
            for stored in conn.execute(
                "SELECT severity FROM code_smells WHERE file_path = ?",
                (str(repo / row["path"]),),
            ):
                smell_part += review_module.SMELL_WEIGHTS[stored["severity"]]
        expected = 100 * (
            weights["central"] * row["pagerank"] / top_rank
            + weights["debt"] * row["debt"] / 100
            + weights["smells"] * min(smell_part, 1.0)
        )
        assert row["score"] == pytest.approx(expected, abs=0.6)


def test_a_smelly_file_outranks_an_equally_central_clean_one(conn, repo):
    _baseline(conn, repo)
    target = str(repo / "pkg" / "user7.py")
    store_smells(
        conn, [{"file_path": target, "type": "god_file", "severity": "critical",
                "description": "x"}]
    )

    rows = hotspots(conn, project=str(repo))["hotspots"]

    by_path = {r["path"]: r for r in rows}
    assert by_path["pkg/user7.py"]["worst_smell"] == "god_file(critical)"
    assert by_path["pkg/user7.py"]["score"] > by_path["pkg/user6.py"]["score"]
    assert "smells" in by_path["pkg/user7.py"]["why"]


def test_hotspots_limit_bounds_the_payload(conn, repo):
    _baseline(conn, repo)
    three = hotspots(conn, project=str(repo), limit=3)
    assert len(three["hotspots"]) == 3
    assert three["files"] == 11
    assert len(json.dumps(three)) < 900
    assert hotspots(conn, project=str(repo), limit=0)["hotspots"] == []


def test_hotspots_says_when_files_were_indexed_after_the_snapshot(conn, repo):
    _baseline(conn, repo)
    conn.execute(
        "UPDATE file_metrics SET debt_computed_at = '2001-01-01T00:00:00+00:00',"
        " centrality_computed_at = '2001-01-01T00:00:00+00:00'"
    )
    (repo / "pkg" / "later.py").write_text(_body("later"), encoding="utf-8")
    DeltaCodeCube(conn).index_file(str(repo / "pkg" / "later.py"))

    result = hotspots(conn, project=str(repo))

    assert result["fresh"] is False
    assert result["stale_files"] == 12
    assert result["computed_at"].startswith("2001")
    assert result["age_s"] > 86400
    assert "refresh=True" in result["suggestion"]
    assert "pkg/later.py" not in {r["path"] for r in result["hotspots"]}, (
        "a file with no metrics has no score to rank it by"
    )

    again = hotspots(conn, project=str(repo), refresh=True)
    assert again["fresh"] is True and "stale_files" not in again
    assert "refresh_ms" in again


def test_churn_is_opt_in(conn, repo, monkeypatch):
    """One `git log` per file is not something a default should do."""
    _baseline(conn, repo)
    asked = []

    def fake_temporal(path):
        asked.append(path)
        return [0.0, 1.0 if path.endswith("user5.py") else 0.0, 0.0, 0.0, 0.0]

    monkeypatch.setattr(
        "delta_cube.cube.features.temporal.extract_temporal_features", fake_temporal
    )

    plain = hotspots(conn, project=str(repo))
    assert asked == [] and "churn" not in plain["hotspots"][0]

    with_churn = hotspots(conn, project=str(repo), churn=True)
    assert len(asked) == 11 and with_churn["churn_pool"] == 11
    by_path = {r["path"]: r for r in with_churn["hotspots"]}
    assert by_path["pkg/user5.py"]["churn"] == 1.0
    assert "churn" in by_path["pkg/user5.py"]["why"]
    assert by_path["pkg/user5.py"]["score"] > by_path["pkg/user6.py"]["score"]


def test_two_projects_and_no_project_argument_is_refused_not_guessed(conn, repo, tmp_path):
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    (other / "m.py").write_text(_body("m"), encoding="utf-8")
    cube = DeltaCodeCube(conn)
    cube.index_directory(str(repo))
    cube.index_directory(str(other))

    result = hotspots(conn)

    assert "2 projects" in result["error"]
    assert sorted(result["projects"]) == sorted([str(repo), str(other.resolve())])


def test_one_project_needs_no_project_argument_and_others_do_not_leak_in(conn, repo, tmp_path):
    _baseline(conn, repo)
    assert hotspots(conn)["project"] == str(repo)

    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    (other / "m.py").write_text(_body("m"), encoding="utf-8")
    DeltaCodeCube(conn).index_directory(str(other))
    hotspots(conn, project=str(other), refresh=True)

    paths = {r["path"] for r in hotspots(conn, project=str(repo), limit=50)["hotspots"]}
    assert "m.py" not in paths and len(paths) == 11


# --- the read contract ------------------------------------------------------

def test_the_database_says_which_contract_version_it_follows(conn):
    assert get_meta(conn, "contract_version") == str(SNAPSHOT_CONTRACT_VERSION)
    conn.executescript(SCHEMA_SQL)   # every start re-runs the schema
    rows = conn.execute("SELECT * FROM snapshot_meta WHERE key = 'contract_version'").fetchall()
    assert len(rows) == 1


def test_both_tools_are_registered():
    names = []

    class Collector:
        def tool(self):
            def decorate(fn):
                names.append(fn.__name__)
                return fn
            return decorate

    from delta_cube.tools import register_all_tools

    register_all_tools(Collector())
    assert {"cube_review_changes", "cube_hotspots"} <= set(names)
    assert len(names) == len(set(names))


# --- cube_reindex keeps the graph current ------------------------------------

def test_cube_reindex_turns_an_import_added_since_indexing_into_an_edge(repo, monkeypatch):
    """It used to move the point and keep the imports the last directory index
    found. The hook that runs after every edit calls this tool, so a cycle
    closed by an edit never reached the graph until someone re-indexed
    everything."""
    import asyncio
    from contextlib import contextmanager

    from fastmcp import Client, FastMCP

    from delta_cube.tools import deltas

    # FastMCP runs a sync tool on a worker thread, so this connection has to
    # be usable from one.
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = _dict_factory
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL)
    DeltaCodeCube(conn).index_directory(str(repo))

    @contextmanager
    def same_connection():
        yield conn

    monkeypatch.setattr(deltas, "get_connection", same_connection)
    mcp = FastMCP("test")
    deltas.register_delta_tools(mcp)

    core = repo / "pkg" / "core.py"
    core.write_text(f"from pkg.leaf import leaf_0\n\n\n{_body('core', 6)}", encoding="utf-8")

    async def call():
        async with Client(mcp) as client:
            return (await client.call_tool("cube_reindex", {"path": str(core)})).data

    result = asyncio.run(call())

    assert result["contracts"] == {"added": 1, "removed": 0}, result
    edges = conn.execute(
        """SELECT COUNT(*) AS n FROM contracts c
           JOIN code_points a ON a.id = c.caller_id
           JOIN code_points b ON b.id = c.callee_id
           WHERE a.file_path = ? AND b.file_path = ?""",
        (str(core), str(repo / "pkg" / "leaf.py")),
    ).fetchone()["n"]
    assert edges == 1, "the new import must be an edge in the stored graph"


# --- project: name or absolute path -----------------------------------------

def test_project_accepts_the_indexed_name_or_the_absolute_path(conn, repo):
    DeltaCodeCube(conn).index_directory(str(repo))
    by_path = hotspots(conn, project=str(repo), refresh=True)
    by_name = hotspots(conn, project=repo.name)
    assert "error" not in by_name, by_name
    assert by_name["project"] == by_path["project"] == str(repo)
    assert by_name["hotspots"] == by_path["hotspots"]


def test_review_changes_accepts_the_project_name_for_relative_paths(conn, repo):
    DeltaCodeCube(conn).index_directory(str(repo))
    result = review_changes(conn, paths=["pkg/core.py"], project=repo.name)
    assert "error" not in result, result
    assert result["project"] == str(repo)


def test_an_unknown_project_lists_the_known_names(conn, repo):
    DeltaCodeCube(conn).index_directory(str(repo))
    for call in (
        lambda: hotspots(conn, project="nope"),
        lambda: review_changes(conn, base="main", project="nope"),
    ):
        result = call()
        assert "nope" in result["error"]
        assert repo.name in result["error"], result["error"]
        assert [p["name"] for p in result["projects"]] == [repo.name]


def test_two_projects_with_one_name_are_refused_not_guessed(conn, repo, tmp_path):
    other = tmp_path / "elsewhere" / repo.name
    (other / ".git").mkdir(parents=True)
    (other / "m.py").write_text(_body("m"), encoding="utf-8")
    cube = DeltaCodeCube(conn)
    cube.index_directory(str(repo))
    cube.index_directory(str(other))
    result = hotspots(conn, project=repo.name)
    assert "error" in result and len(result["projects"]) == 2
    assert "error" not in hotspots(conn, project=str(other), refresh=True)


def test_missing_paths_and_base_names_both_ways_with_an_example(conn):
    result = review_changes(conn)
    assert "error" in result
    assert "`paths`" in result["error"] and "`base`" in result["error"]
    assert "paths=[" in result["suggestion"] and "base='main'" in result["suggestion"]


# --- scoped hotspots, test files, package-info -------------------------------

def _scoped_repo(repo):
    """`repo` plus a second directory `svc/` of three files."""
    svc = repo / "svc"
    svc.mkdir()
    for name in ("a", "b", "c"):
        (svc / f"{name}.py").write_text(f"from pkg.core import core_0\n\n\n{_body(name)}", encoding="utf-8")
    return repo


def test_path_ranks_only_files_under_it_with_their_repo_wide_scores(conn, repo):
    _scoped_repo(repo)
    _baseline(conn, repo)
    whole = {r["path"]: r for r in hotspots(conn, project=str(repo), limit=100)["hotspots"]}

    scoped = hotspots(conn, project=str(repo), limit=100, path="svc")

    assert {r["path"] for r in scoped["hotspots"]} == {"svc/a.py", "svc/b.py", "svc/c.py"}
    assert scoped["path"] == "svc" and scoped["files_in_path"] == 3
    assert scoped["files"] == 14, "files stays the project total"
    for row in scoped["hotspots"]:
        assert row["score"] == whole[row["path"]]["score"], "a scope must not rescale scores"


@pytest.mark.parametrize("spelling", ["svc/", "./svc", "svc//"])
def test_path_spellings_that_mean_the_same_directory(conn, repo, spelling):
    _scoped_repo(repo)
    _baseline(conn, repo)

    assert hotspots(conn, project=str(repo), path=spelling)["files_in_path"] == 3


def test_path_accepts_an_absolute_path_under_the_root(conn, repo):
    _scoped_repo(repo)
    _baseline(conn, repo)

    assert hotspots(conn, project=str(repo), path=str(repo / "svc"))["files_in_path"] == 3


def test_path_is_a_directory_prefix_not_a_string_prefix(conn, repo):
    _scoped_repo(repo)
    (repo / "svc2").mkdir()
    (repo / "svc2" / "x.py").write_text(_body("x"), encoding="utf-8")
    _baseline(conn, repo)

    result = hotspots(conn, project=str(repo), limit=100, path="svc")

    assert all(r["path"].startswith("svc/") for r in result["hotspots"])


def test_a_path_with_nothing_under_it_is_an_error_that_says_what_path_means(conn, repo):
    _baseline(conn, repo)

    nothing = hotspots(conn, project=str(repo), path="nope")
    assert "error" in nothing and "relative to the project root" in nothing["suggestion"]
    assert "error" in hotspots(conn, project=str(repo), path="../outside")
    assert "error" in hotspots(conn, project=str(repo), path="/somewhere/else")


def _add_tests_and_package_info(repo):
    (repo / "tests").mkdir()
    (repo / "tests" / "test_core.py").write_text(_body("t"), encoding="utf-8")
    (repo / "pkg" / "util_test.py").write_text(_body("u"), encoding="utf-8")
    (repo / "pkg" / "package-info.java").write_text("package pkg;\n", encoding="utf-8")
    (repo / "src" / "test" / "java").mkdir(parents=True)
    (repo / "src" / "test" / "java" / "FooTest.java").write_text("class FooTest {}\n", encoding="utf-8")
    (repo / "src" / "main" / "java").mkdir(parents=True)
    (repo / "src" / "main" / "java" / "Foo.java").write_text("class Foo {}\n", encoding="utf-8")
    return {"tests/test_core.py", "pkg/util_test.py", "src/test/java/FooTest.java"}


def test_test_files_and_package_info_are_left_out_and_counted(conn, repo):
    (repo / "src").mkdir()
    tests = _add_tests_and_package_info(repo)
    _baseline(conn, repo)

    result = hotspots(conn, project=str(repo), limit=100)

    paths = {r["path"] for r in result["hotspots"]}
    assert not paths & tests and "pkg/package-info.java" not in paths
    assert "src/main/java/Foo.java" in paths
    assert result["excluded_tests"] == len(tests)
    assert result["excluded_generated"] == 1, "package-info.java counts with the non-code files"


def test_include_tests_and_include_generated_bring_them_back(conn, repo):
    (repo / "src").mkdir()
    tests = _add_tests_and_package_info(repo)
    _baseline(conn, repo)

    result = hotspots(conn, project=str(repo), limit=100, include_tests=True, include_generated=True)

    paths = {r["path"] for r in result["hotspots"]}
    assert tests <= paths and "pkg/package-info.java" in paths
    assert result["excluded_tests"] == 0 and result["excluded_generated"] == 0


@pytest.mark.parametrize(
    "path, is_test",
    [
        ("/r/tests/a.py", True),
        ("/r/web/__tests__/a.js", True),
        ("/r/src/test/java/A.java", True),
        ("/r/a/test_x.py", True),
        ("/r/a/x_test.go", True),
        ("/r/a/OwnerControllerTests.java", True),
        ("/r/a/FooIT.java", True),
        ("/r/a/x.spec.ts", True),
        ("/r/django/test/utils.py", False),  # a library's own `test` package
        ("/r/a/latest.py", False),
        ("/r/a/Contest.java", False),
        ("/r/a/attests.py", False),
        ("/elsewhere/tests/x.py", False),  # above the root, not below it
    ],
)
def test_is_test_looks_at_directories_below_the_root_and_at_file_names(path, is_test):
    assert review_module._is_test(path, "/r") is is_test


# --- new files are reviewed on their own numbers ----------------------------

def test_a_file_indexed_but_never_scored_is_new_not_unknown(conn, repo):
    """The case from a real trial: the file was reindexed between two analysis
    passes, so it had a row in `code_points` and none in the debt snapshot. The
    gate answered `unknown` for it forever; it had nothing to compare, which is
    what `new` already says."""
    _baseline(conn, repo)
    fresh = repo / "pkg" / "extra.py"
    fresh.write_text(f"from pkg.core import core_0\n\n\n{_body('extra')}", encoding="utf-8")
    DeltaCodeCube(conn).index_file(str(fresh))  # indexed, no debt row

    result = review_changes(conn, paths=[str(fresh), str(repo / "pkg" / "user1.py")])

    assert result["verdict"] == "ok", result
    assert result["counts"]["unscored"] == 1
    (new,) = [f for f in result["findings"] if f["kind"] == "new"]
    assert new["file"] == "pkg/extra.py" and new["grade"] in "ABCDF" and "before" not in new
    assert "not compared" in result["reason"]


def test_a_new_file_does_not_hide_a_regression_in_an_old_one(conn, repo):
    _baseline(conn, repo)
    fresh = repo / "pkg" / "extra.py"
    fresh.write_text(f"from pkg.core import core_0\n\n\n{_body('extra')}", encoding="utf-8")
    core = repo / "pkg" / "core.py"
    core.write_text(core.read_text(encoding="utf-8") + "\nfrom pkg.leaf import leaf_0\n", encoding="utf-8")

    result = review_changes(conn, paths=[str(fresh), str(core)])

    assert result["verdict"] == "worse", result
    assert any(f["kind"] == "new" for f in result["findings"])


# --- cycles: attribution does not depend on indexing order ---------------------

def _cycle_repo(root, order):
    """Five files with two direct cycles; `order` is the order they are indexed in."""
    pkg = root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    imports = {
        "a": ["b", "c"], "b": ["a"], "c": ["a", "d"], "d": ["c"], "e": ["a"],
    }
    for name in order:
        lines = "".join(f"from pkg.{o} import {o}_0\n" for o in imports[name])
        (pkg / f"{name}.py").write_text(f"{lines}\n\n{_body(name)}", encoding="utf-8")
    return root.resolve()


def _index_cycle_repo(tmp_path, name, order):
    root = _cycle_repo(tmp_path / name, order)
    c = sqlite3.connect(":memory:")
    c.row_factory = _dict_factory
    c.execute("PRAGMA foreign_keys = ON")
    c.executescript(SCHEMA_SQL)
    cube = DeltaCodeCube(c)
    points = [cube.index_file(str(root / "pkg" / f"{n}.py")) for n in order]  # order = row ids
    cube._detect_and_save_contracts(points)
    return c, root


def _cycle_smells(c, root):
    from delta_cube.cube.smells import detect_code_smells

    return sorted(
        (s["file_path"].replace(str(root), ""), s["description"])
        for s in detect_code_smells(c)
        if s["type"] == "circular_dependency"
    )


def test_cycle_smells_do_not_depend_on_indexing_order(tmp_path):
    runs = []
    for i, order in enumerate(
        (["a", "b", "c", "d", "e"], ["e", "d", "c", "b", "a"], ["c", "e", "a", "d", "b"])
    ):
        c, root = _index_cycle_repo(tmp_path, f"r{i}", order)
        runs.append(_cycle_smells(c, root))

    assert runs[0] == runs[1] == runs[2]
    assert runs[0] == [
        ("/pkg/a.py", "Circular dependency: a.py and b.py depend on each other"),
        ("/pkg/a.py", "Circular dependency: a.py and c.py depend on each other"),
        ("/pkg/c.py", "Circular dependency: c.py and d.py depend on each other"),
    ], "one smell per cycle, stored against its smallest path"


def test_a_comment_only_edit_to_a_file_in_a_cycle_is_not_worse(tmp_path):
    for i, order in enumerate((["a", "b", "c", "d", "e"], ["e", "d", "c", "b", "a"])):
        c, root = _index_cycle_repo(tmp_path, f"s{i}", order)
        _ = hotspots(c, project=str(root), refresh=True)
        for name in ("a", "b", "d"):  # owner, non-owner, and a member of the other cycle
            path = root / "pkg" / f"{name}.py"
            path.write_text(path.read_text(encoding="utf-8") + "\n# touched\n", encoding="utf-8")

            result = review_changes(c, paths=[str(path)])

            assert result["verdict"] == "ok", (order, name, result)
            assert result["counts"]["smells_new"] == 0
