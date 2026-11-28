"""Three passes that made a Django-sized index take minutes, and what must not change.

Each of them was replaced by something faster that has to answer exactly what
the slow one answered: a process per file for git history, every pair of files
for clones, a regex scan per keyword for the semantic domains. These tests hold
the fast version against the slow one, not against a number.
"""

import os
import random
import re
import sqlite3
import subprocess
from pathlib import Path

import numpy as np
import pytest

from delta_cube.cube import clones as clones_module
from delta_cube.cube.clones import CloneDetector
from delta_cube.cube.features import temporal
from delta_cube.cube.features.semantic import extract_semantic_features, load_config
from delta_cube.db.schema import SCHEMA_SQL

# --- git history: one log, the same answers ---------------------------------

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Ann",
    "GIT_AUTHOR_EMAIL": "ann@example.com",
    "GIT_COMMITTER_NAME": "Ann",
    "GIT_COMMITTER_EMAIL": "ann@example.com",
}


def _git(root: Path, *args: str, author: str | None = None) -> None:
    env = {**os.environ, **_GIT_ENV}
    if author:
        env["GIT_AUTHOR_NAME"] = author
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)


@pytest.fixture
def history_repo(tmp_path):
    """`a.py` edited by two authors, then renamed to `b.py`; `c.py` edited once."""
    root = tmp_path / "r"
    root.mkdir()
    _git(root, "init", "-q")
    body = "".join(f"def f{i}(x):\n    return x + {i}\n\n" for i in range(30))
    (root / "a.py").write_text(body)
    (root / "c.py").write_text("x = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")
    (root / "a.py").write_text(body + "# more\n")
    _git(root, "commit", "-qam", "two", author="Bob")
    _git(root, "mv", "a.py", "b.py")
    _git(root, "commit", "-qm", "rename")
    (root / "b.py").write_text(body + "# more\n# again\n")
    _git(root, "commit", "-qam", "four")
    temporal._histories.clear()
    yield root.resolve()
    temporal._histories.clear()


def _shape(history):
    return (len(history["commits"]), history["commit_dates"], history["authors"])


def test_history_from_one_log_matches_git_log_follow_across_a_rename(history_repo):
    for name in ("b.py", "c.py"):
        assert _shape(temporal._get_git_history(history_repo, name)) == _shape(
            temporal._git_history_one_file(history_repo, name)
        ), name
    # The rename is followed: b.py carries a.py's four commits and both authors.
    b = temporal._get_git_history(history_repo, "b.py")
    assert len(b["commits"]) == 4 and b["authors"] == {"Ann", "Bob"}


def test_history_is_read_with_one_git_log_not_one_per_file(history_repo, monkeypatch):
    calls = []
    real = subprocess.run

    def counting(cmd, *a, **kw):
        calls.append(cmd)
        return real(cmd, *a, **kw)

    monkeypatch.setattr(temporal.subprocess, "run", counting)
    for name in ("b.py", "c.py", "b.py", "c.py"):
        temporal._get_git_history(history_repo, name)

    logs = [c for c in calls if "log" in c]
    assert len(logs) == 1, logs


def test_a_commit_made_after_the_history_was_cached_is_seen(history_repo, monkeypatch):
    assert len(temporal._get_git_history(history_repo, "c.py")["commits"]) == 1
    (history_repo / "c.py").write_text("x = 2\n")
    _git(history_repo, "commit", "-qam", "five")
    monkeypatch.setattr(temporal, "_HISTORY_TTL_S", 0.0)

    assert len(temporal._get_git_history(history_repo, "c.py")["commits"]) == 2


def test_an_untracked_file_has_no_history_and_costs_one_read_once(history_repo, monkeypatch):
    (history_repo / "new.py").write_text("y = 1\n")
    temporal._get_git_history(history_repo, "c.py")  # loads the one log
    calls = []
    real = subprocess.run
    monkeypatch.setattr(
        temporal.subprocess, "run", lambda cmd, *a, **kw: (calls.append(cmd), real(cmd, *a, **kw))[1]
    )

    for _ in range(3):
        assert temporal._get_git_history(history_repo, "new.py")["commits"] == []
    assert len(calls) == 1


# --- clones: the prefix filter finds the pairs the full comparison finds ----

def _detector(fingerprints: dict[str, set[int]]) -> CloneDetector:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = lambda cur, row: {c[0]: row[i] for i, c in enumerate(cur.description)}
    conn.executescript(SCHEMA_SQL)
    detector = CloneDetector(conn)
    detector._load_and_fingerprint_files = lambda: None  # type: ignore[method-assign]
    detector.file_fingerprints = fingerprints
    return detector


def _brute_force(detector: CloneDetector):
    paths = list(detector.file_fingerprints)
    found = []
    for i, a in enumerate(paths):
        for b in paths[i + 1:]:
            clone = detector._compare_files(a, b)
            if clone:
                found.append(clone)
    found.sort(key=lambda c: c.similarity, reverse=True)
    return [(c.file_a, c.file_b, c.similarity) for c in found]


def test_prefix_filtering_finds_exactly_the_clones_of_the_full_comparison():
    rng = random.Random(7)
    vocabulary = list(range(400))
    shared = set(rng.sample(vocabulary, 40))
    fingerprints = {}
    for i in range(80):
        base = set(rng.sample(vocabulary, rng.randint(0, 60)))
        if i % 3 == 0:  # some files really do overlap
            base |= set(rng.sample(sorted(shared), rng.randint(10, 40)))
        fingerprints[f"/f{i}.py"] = base
    fingerprints["/dup.py"] = set(fingerprints["/f0.py"])
    detector = _detector(fingerprints)

    fast = [(c.file_a, c.file_b, c.similarity) for c in detector.analyze()]

    assert fast == _brute_force(detector)
    assert len(fast) > 5, "the fixture must contain clones or the comparison proves nothing"


def test_analyze_only_reports_pairs_that_include_a_requested_file():
    detector = _detector(
        {
            "/a.py": set(range(40)),
            "/b.py": set(range(40)),
            "/c.py": set(range(100, 140)),
            "/d.py": set(range(100, 140)),
        }
    )

    scoped = detector.analyze(only={"/a.py"})

    assert [(c.file_a, c.file_b) for c in scoped] == [("/a.py", "/b.py")]
    assert len(detector.analyze()) == 2


def test_unchanged_files_are_not_fingerprinted_again(tmp_path, monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = lambda cur, row: {c[0]: row[i] for i, c in enumerate(cur.description)}
    conn.executescript(SCHEMA_SQL)
    from delta_cube.cube.cube import DeltaCodeCube

    path = tmp_path / "m.py"
    path.write_text("def f(a, b):\n    return a + b + 1\n" * 4)
    DeltaCodeCube(conn).index_file(str(path))
    clones_module._FINGERPRINT_CACHE.clear()
    calls = []
    real = CloneDetector._compute_fingerprints
    monkeypatch.setattr(
        CloneDetector, "_compute_fingerprints", lambda self, t: (calls.append(1), real(self, t))[1]
    )

    CloneDetector(conn).analyze()
    CloneDetector(conn).analyze()
    assert len(calls) == 1

    path.write_text(path.read_text() + "x = 1\n")
    CloneDetector(conn).analyze()
    assert len(calls) == 2


# --- semantic domains: one tokenisation, the same counts --------------------

def _regex_features(content: str) -> np.ndarray:
    config = load_config(None)
    lowered = content.lower()
    scores = {
        d: sum(len(re.findall(r"\b" + re.escape(k) + r"\b", lowered)) for k in config["domains"][d])
        for d in config["domain_order"]
    }
    total = sum(scores.values())
    n = len(scores)
    if total == 0:
        return np.ones(n) / n
    return np.array([scores[d] / total for d in config["domain_order"]])


@pytest.mark.parametrize(
    "content",
    [
        "",
        "def login(user, password):\n    token = hash(password)  # auth_token, userID\n",
        "SELECT * FROM table WHERE row_id = 1; insert into model values (user.id)",
        "router.get('/api/users', handler); fetch(url).then(response => response.body)",
        "login-login login_login Login LOGINé token2fa 2fa mfa sso",
        "nothing to see here but plain words",
    ],
)
def test_semantic_features_match_the_per_keyword_regex(content):
    assert np.array_equal(extract_semantic_features(content), _regex_features(content))


def test_keywords_that_are_not_plain_words_still_match_by_regex(tmp_path):
    (tmp_path / ".deltacodecube.json").write_text(
        '{"domains": {"pay": ["pay-ment", "stripe", "c++"], "other": ["zzz"]}}'
    )
    from delta_cube.cube.features.semantic import clear_config_cache

    clear_config_cache()
    try:
        features = extract_semantic_features("a pay-ment b stripe stripe", str(tmp_path))
        assert list(features) == [1.0, 0.0]
    finally:
        clear_config_cache()
