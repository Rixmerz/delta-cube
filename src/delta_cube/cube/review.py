"""
Two one-call answers built on the engines that already exist.

- `review_changes`: did the change just made leave these files structurally
  worse than they were?
- `hotspots`: which few files of a project matter most and are in the worst
  shape?

Nothing here detects a smell, scores debt, ranks a graph or measures a tension.
Those are `smells.py`, `debt.py`, `graph.py` and `tension.py`; this module
reads what they stored, asks them to run again, and reports the difference in
as few tokens as it can.

What the engines can and cannot scope, which decides what "after" costs:

- Smell detection is a pass over **every indexed file in the database** — the
  database is machine-wide, so that is every project — and its snapshot is
  replaced wholesale. There is no per-file smell pass, so `review_changes`
  runs the whole one. The stored snapshot is therefore fresh for everything
  afterwards, not only for the files reviewed.
- Debt is a per-file formula over whole-database inputs (clones, smells,
  tensions). `review_changes` runs the shared inputs once and scores only the
  reviewed files; every other ``file_metrics`` row keeps the
  ``debt_computed_at`` of the pass that wrote it.
- Centrality is recomputed and stored for every file, because a reindex may
  have changed the import graph and the pass is cheap.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from delta_cube.cube.code_point import DimensionMismatch
from delta_cube.cube.cube import DeltaCodeCube
from delta_cube.db.analysis_store import indexed_projects, smells_computed_at
from delta_cube.db.projects import project_root
from delta_cube.utils.logger import get_logger

logger = get_logger(__name__)

#: Suffixes `index_directory` indexes by default. A changed file outside this
#: set is skipped, not indexed: a README is not a point in the cube.
INDEXABLE_SUFFIXES: frozenset[str] = frozenset(
    {".js", ".jsx", ".ts", ".tsx", ".py", ".go", ".java"}
)

_RANK = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
_GRADES = "ABCDF"
_GATING = ("high", "critical")
_GIT_TIMEOUT_S = 30


def _error(message: str, suggestion: str | None = None, **extra: Any) -> dict[str, Any]:
    """The error shape the other tools use: ``error`` plus an optional remedy."""
    payload: dict[str, Any] = {"error": message}
    if suggestion:
        payload["suggestion"] = suggestion
    payload.update(extra)
    return payload


# =============================================================================
# Project and path resolution
# =============================================================================


def _known_projects(conn: sqlite3.Connection) -> list[dict[str, str]]:
    """Indexed projects as ``{"name": <basename>, "root": <root>}``, largest first."""
    return [
        {"name": Path(p["project"]).name, "root": p["project"]}
        for p in indexed_projects(conn)
        if p["project"]
    ]


def _unknown_project(project: str, known: list[dict[str, str]], why: str) -> dict[str, Any]:
    """The error for a `project` that is neither an indexed name nor a directory.

    Lists what would have worked: a caller that typed the wrong name needs the
    right ones, not a reminder of the argument's type.
    """
    names = [k["name"] for k in known]
    listed = ", ".join(names[:20]) if names else "none indexed yet"
    return _error(
        f"{why} Known projects: {listed}.",
        "Pass the project's name as cube_list_projects reports it, or the repository root "
        "as an absolute path.",
        projects=known[:20],
    )


def _resolve_project(conn: sqlite3.Connection, project: str | None) -> tuple[str | None, dict | None]:
    """A project root as `code_points.project` stores it, or an error payload.

    `project` is an indexed project's name (the root's last path component, as
    cube_list_projects shows it) or its absolute path. A bare name wins over a
    relative directory of the same name — the server's working directory is not
    the tree being reviewed — and two indexed projects sharing a name are
    refused rather than guessed.

    With no `project`, a database holding exactly one project means that one.
    More than one is refused rather than guessed: the database is machine-wide
    and answering about the wrong repository looks exactly like a right answer.
    """
    known = _known_projects(conn)
    if project:
        looks_like_path = (
            os.sep in project or project.startswith(("~", ".")) or Path(project).is_absolute()
        )
        if not looks_like_path:
            matches = [k["root"] for k in known if k["name"] == project]
            if len(matches) == 1:
                return matches[0], None
            if len(matches) > 1:
                return None, _error(
                    f"{len(matches)} indexed projects are named {project!r}.",
                    "Pass the repository root as an absolute path.",
                    projects=matches,
                )
        try:
            root = Path(project).expanduser().resolve()
        except (OSError, ValueError) as e:
            return None, _error(f"Cannot resolve project path {project!r}: {e}")
        if not root.is_dir():
            return None, _unknown_project(
                project, known, f"No indexed project is named {project!r} and it is not a directory."
            )
        return str(root), None

    if len(known) == 1:
        return known[0]["root"], None
    if not known:
        return None, _error(
            "No project is indexed in this database.",
            "cube_index_directory(path='<repository root>')",
        )
    return None, _error(
        f"{len(known)} projects are indexed; say which one.",
        "Pass project='<name>' or project='<repository root>'.",
        projects=[k["root"] for k in known[:20]],
    )


def _rel(path: str, root: str | None) -> str:
    """Path relative to the project root; unchanged when it is not under it."""
    if root:
        try:
            return Path(path).relative_to(root).as_posix()
        except ValueError:
            pass
    return path


# =============================================================================
# Git: which files changed since a ref
# =============================================================================


def validate_base(base: str) -> str | None:
    """Why `base` cannot be used as a git ref, or None if it can.

    The ref reaches git as one element of an argument list — never through a
    shell — so the only way it could change what git does is by being read as
    an option. A leading ``-`` is refused outright, and the call also passes
    it after ``--end-of-options`` so git would not parse it as one either.
    Whitespace and control characters are refused because no ref name contains
    them and a value that does is not a ref.
    """
    if not isinstance(base, str) or not base:
        return "base is empty"
    if base.startswith("-"):
        return "base must not start with '-' (it would be read as a git option)"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in base):
        return "base must not contain whitespace or control characters"
    if len(base) > 256:
        return "base is too long to be a ref"
    return None


def _git(root: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git with an argument list. No shell, bounded time, no lock taken."""
    return subprocess.run(
        ["git", "-C", root, *args],
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_S,
        check=False,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )


def changed_files_since(root: str, base: str) -> tuple[list[str], str | None]:
    """Absolute paths changed since `base`, plus working-tree changes.

    The union of three listings: what the current branch changed since its
    merge base with `base` (``git diff --name-only <base>...``), what differs
    from HEAD in the index or the working tree, and untracked files that are
    not ignored. Deleted files are in the first two; the caller drops what no
    longer exists.

    Returns:
        ``(paths, None)`` on success, ``([], reason)`` when git could not answer.
    """
    problem = validate_base(base)
    if problem:
        return [], problem

    try:
        top = _git(root, "rev-parse", "--show-toplevel")
        if top.returncode != 0:
            return [], f"not a git repository: {root}"
        toplevel = top.stdout.strip()

        verify = _git(
            root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}"
        )
        if verify.returncode != 0:
            return [], f"base {base!r} is not a commit in this repository"

        listings = (
            ("diff", "--name-only", "-z", "--end-of-options", f"{base}...", "--"),
            ("diff", "--name-only", "-z", "HEAD", "--"),
            ("ls-files", "--others", "--exclude-standard", "-z", "--full-name"),
        )
        names: list[str] = []
        for args in listings:
            out = _git(toplevel, *args)
            if out.returncode != 0:
                # `diff HEAD` fails in a repository with no commit yet; that is
                # not a reason to lose the other two listings.
                if args[:3] == ("diff", "--name-only", "-z") and "HEAD" in args:
                    continue
                detail = (out.stderr.strip().splitlines() or ["no output"])[0]
                return [], f"git {args[0]} failed: {detail}"
            names.extend(n for n in out.stdout.split("\0") if n)
    except FileNotFoundError:
        return [], "git is not installed or not on PATH"
    except subprocess.TimeoutExpired:
        return [], f"git did not answer within {_GIT_TIMEOUT_S}s"

    root_path = Path(root)
    seen: set[str] = set()
    paths: list[str] = []
    for name in names:
        absolute = str(Path(toplevel) / name)
        if absolute in seen:
            continue
        seen.add(absolute)
        # `project` may be a subdirectory of the git toplevel.
        try:
            Path(absolute).relative_to(root_path)
        except ValueError:
            continue
        paths.append(absolute)
    return paths, None


# =============================================================================
# Reading the stored snapshot
# =============================================================================


def _load_stored_smells(conn: sqlite3.Connection, root: str | None, paths: list[str]) -> list[dict]:
    """Stored smells for the project, in the shape the detector emits them."""
    if root is not None:
        rows = conn.execute(
            "SELECT file_path, smell_type, severity, description, metrics "
            "FROM code_smells WHERE project = ?",
            (root,),
        ).fetchall()
    else:
        rows = []
        for path in paths:
            rows.extend(
                conn.execute(
                    "SELECT file_path, smell_type, severity, description, metrics "
                    "FROM code_smells WHERE file_path = ?",
                    (path,),
                ).fetchall()
            )
    smells = []
    for row in rows:
        try:
            metrics = json.loads(row["metrics"] or "{}")
        except (TypeError, ValueError):
            metrics = {}
        smells.append(
            {
                "file_path": row["file_path"],
                "type": row["smell_type"],
                "severity": row["severity"],
                "description": row["description"],
                "metrics": metrics if isinstance(metrics, dict) else {},
            }
        )
    return smells


def _assign_smells(
    smells: list[dict], targets: list[str], prefer: set[str], root: str | None
) -> dict[str, list[dict]]:
    """Give each smell to at most one reviewed file.

    A smell belongs to the file it is stored against. A circular dependency is
    the exception: the detector stores the pair once, against its canonical
    member (smallest path), so the file that *introduced* the cycle may be the
    other one. Its ``metrics.paths`` names both, so a reviewed file named there
    owns it too (``metrics.files``, basenames, in snapshots that predate it). Files with a baseline (`prefer`) are tried first, so a
    cycle between an existing file and a brand-new one is compared rather than
    reported as an absolute number.
    """
    by_path = set(targets)
    by_name: dict[str, list[str]] = {}
    for path in sorted(targets, key=lambda p: (p not in prefer, p)):
        by_name.setdefault(Path(path).name, []).append(path)

    assigned: dict[str, list[dict]] = {path: [] for path in targets}
    for smell in smells:
        owner = smell.get("file_path")
        if root is not None and owner and not str(owner).startswith(root + os.sep):
            continue
        candidates: list[str] = [owner] if owner in by_path else []
        if smell.get("type") == "circular_dependency":
            metrics = smell.get("metrics") or {}
            named = [str(p) for p in metrics.get("paths") or [] if p in by_path]
            if named:  # exact members, so equal basenames cannot mix files up
                candidates.extend(named)
            else:  # snapshots stored before `paths` existed
                for name in metrics.get("files") or []:
                    candidates.extend(by_name.get(str(name), []))
        if not candidates:
            continue
        candidates.sort(key=lambda p: p not in prefer)
        assigned[candidates[0]].append(smell)
    return assigned


def _diff_smells(before: list[dict], after: list[dict]) -> dict[str, list]:
    """New, escalated and resolved smells for one file.

    Smells carry no stable identity (the description embeds live numbers), so
    they are paired per type by severity, worst first: the surplus after is
    new, the surplus before is resolved, and a pair whose severity rose is
    escalated.
    """
    result: dict[str, list] = {"new": [], "escalated": [], "resolved": []}
    types = {s["type"] for s in before} | {s["type"] for s in after}
    for kind in sorted(types):
        old = sorted(
            (s for s in before if s["type"] == kind), key=lambda s: -_RANK.get(s["severity"], 0)
        )
        new = sorted(
            (s for s in after if s["type"] == kind), key=lambda s: -_RANK.get(s["severity"], 0)
        )
        for i in range(max(len(old), len(new))):
            if i >= len(old):
                result["new"].append(new[i])
            elif i >= len(new):
                result["resolved"].append(old[i])
            elif _RANK.get(new[i]["severity"], 0) > _RANK.get(old[i]["severity"], 0):
                result["escalated"].append((old[i], new[i]))
    return result


def _short(text: str, width: int = 110) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _smell_tag(smell: dict) -> str:
    return f"{smell['type']}({smell['severity']})"


# =============================================================================
# review_changes
# =============================================================================


def review_changes(
    conn: sqlite3.Connection,
    paths: list[str] | None = None,
    base: str | None = None,
    project: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Reindex the changed files and report only what got structurally worse.

    See `cube_review_changes` in ``tools/review.py`` for the contract; this is
    the implementation it calls.
    """
    started = time.monotonic()

    if (paths is None) == (base is None):
        return _error(
            "Pass exactly one of `paths` (the files you changed) or `base` (a git ref to "
            "compare the branch against).",
            "cube_review_changes(paths=['src/db.py'], project='api') or "
            "cube_review_changes(base='main', project='api')",
        )
    limit = max(0, int(limit))

    # --- which project, which files -------------------------------------
    root: str | None
    if base is not None:
        problem = validate_base(base)
        if problem:
            return _error(f"Invalid base: {problem}", "Pass a branch, tag or commit id.")
        root, err = _resolve_project(conn, project)
        if err:
            return err
        candidates, problem = changed_files_since(root, base)  # type: ignore[arg-type]
        if problem:
            return _error(f"Cannot list changes since {base!r}: {problem}")
    else:
        root = None
        if project:
            root, err = _resolve_project(conn, project)
            if err:
                return err
        candidates = []
        for raw in paths or []:
            candidate = Path(str(raw)).expanduser()
            if not candidate.is_absolute():
                if root is None:
                    return _error(
                        f"Relative path {raw!r} needs a project root to resolve against.",
                        "Pass absolute paths, or project='<name>' / project='<repository root>'.",
                    )
                candidate = Path(root) / candidate
            candidates.append(str(candidate))
        if root is None and candidates:
            root = project_root(candidates[0])

    cube = DeltaCodeCube(conn)
    skipped: dict[str, int] = {}
    targets: list[str] = []
    for candidate in candidates:
        try:
            resolved = Path(candidate).resolve()
        except (OSError, ValueError):
            skipped["unreadable"] = skipped.get("unreadable", 0) + 1
            continue
        if not resolved.is_file():
            skipped["missing"] = skipped.get("missing", 0) + 1
        elif resolved.suffix.lower() not in INDEXABLE_SUFFIXES:
            skipped["not_indexable"] = skipped.get("not_indexable", 0) + 1
        elif cube._should_skip(resolved):
            skipped["excluded_dir"] = skipped.get("excluded_dir", 0) + 1
        elif str(resolved) not in targets:
            targets.append(str(resolved))

    # --- BEFORE: what the stored snapshot says --------------------------
    smells_at = smells_computed_at(conn)
    project_files_before = (
        conn.execute("SELECT COUNT(*) AS n FROM code_points WHERE project = ?", (root,)).fetchone()[
            "n"
        ]
        if root is not None
        else None
    )

    indexed_before: set[str] = set()
    debt_before: dict[str, dict] = {}
    for path in targets:
        if conn.execute("SELECT 1 FROM code_points WHERE file_path = ?", (path,)).fetchone():
            indexed_before.add(path)
        row = conn.execute(
            "SELECT debt_score, debt_grade, debt_computed_at FROM file_metrics "
            "WHERE file_path = ?",
            (path,),
        ).fetchone()
        if row and row["debt_score"] is not None:
            debt_before[path] = row

    smell_baseline = {p for p in indexed_before if smells_at is not None}
    smells_before = _assign_smells(
        _load_stored_smells(conn, root, targets), targets, smell_baseline, root
    )

    # --- reindex: the path cube_reindex takes, then the contracts -------
    tensions: dict[str, list[dict]] = {}
    errors: dict[str, str] = {}
    unchanged = 0
    for path in targets:
        try:
            result = cube.reindex_file(path)
        except (OSError, UnicodeDecodeError, ValueError) as e:
            errors[path] = _short(f"{type(e).__name__}: {e}", 90)
            continue
        if result.get("status") == "unchanged":
            unchanged += 1
        if result.get("tensions"):
            tensions[path] = result["tensions"]

    reviewed = [p for p in targets if p not in errors]
    for path in reviewed:
        try:
            cube.refresh_contracts_for_file(path)
        except DimensionMismatch as e:
            errors[path] = _short(f"contracts not refreshed: {e}", 90)
    reviewed = [p for p in targets if p not in errors]

    # --- AFTER: the same engines, run again -----------------------------
    smells_after: dict[str, list[dict]] = {p: [] for p in reviewed}
    debt_after: dict[str, dict] = {}
    if reviewed:
        from delta_cube.cube.debt import calculate_files_debt
        from delta_cube.cube.graph import analyze_dependency_graph
        from delta_cube.cube.smells import detect_code_smells

        analyze_dependency_graph(conn, top_n=1)
        all_smells = detect_code_smells(conn)
        smells_after = _assign_smells(all_smells, reviewed, smell_baseline, root)
        debt_after = {
            d["file_path"]: d for d in calculate_files_debt(conn, reviewed, smells=all_smells)
        }

    # --- the differences -------------------------------------------------
    findings: list[dict[str, Any]] = []
    counts = {
        "files": len(targets),
        "compared": 0,
        "new": 0,
        "unchanged": unchanged,
        "skipped": sum(skipped.values()),
        "errors": len(errors),
        "smells_new": 0,
        "smells_escalated": 0,
        "smells_resolved": 0,
        "tensions_new": 0,
        "grade_drops": 0,
        "debt_up": 0,
        "debt_down": 0,
        "unscored": 0,
    }
    new_with_gating_smell = 0

    for path in reviewed:
        label = _rel(path, root)
        after_smells = smells_after.get(path, [])
        debt = debt_after.get(path)

        if path not in indexed_before:
            counts["new"] += 1
            worst = max(
                (s["severity"] for s in after_smells), key=lambda s: _RANK.get(s, 0), default="info"
            )
            if worst in _GATING and smells_at is not None:
                new_with_gating_smell += 1
            entry: dict[str, Any] = {"file": label, "kind": "new", "severity": worst}
            if debt:
                entry["debt"] = debt["score"]
                entry["grade"] = debt["grade"]
            if after_smells:
                entry["smells"] = [_smell_tag(s) for s in after_smells[:3]]
            findings.append(entry)
            continue

        counts["compared"] += 1

        if path in smell_baseline:
            diff = _diff_smells(smells_before.get(path, []), after_smells)
            for smell in diff["new"]:
                counts["smells_new"] += 1
                entry = {
                    "file": label,
                    "kind": "smell_new",
                    "severity": smell["severity"],
                    "detail": _short(f"{smell['type']}: {smell['description']}"),
                }
                if smell["severity"] in _GATING:
                    entry["worse"] = True
                findings.append(entry)
            for old, new in diff["escalated"]:
                counts["smells_escalated"] += 1
                entry = {
                    "file": label,
                    "kind": "smell_escalated",
                    "severity": new["severity"],
                    "detail": f"{new['type']}: {old['severity']}→{new['severity']}",
                }
                if new["severity"] in _GATING:
                    entry["worse"] = True
                findings.append(entry)
            for smell in diff["resolved"]:
                counts["smells_resolved"] += 1
                findings.append(
                    {
                        "file": label,
                        "kind": "smell_resolved",
                        "severity": "info",
                        "detail": _smell_tag(smell),
                    }
                )

        opened = sorted(
            tensions.get(path, []), key=lambda t: -float(t.get("tension_percent") or 0.0)
        )
        if opened:
            # One finding per changed file, not one per dependent: a shared
            # module that moved opens a tension with every caller at once, and
            # nine near-identical rows would push everything else off the list.
            counts["tensions_new"] += len(opened)
            worst = max(
                (t.get("severity") or "medium" for t in opened), key=lambda v: _RANK.get(v, 0)
            )
            names = ", ".join(str(t.get("caller_name")) for t in opened[:3])
            more = f" +{len(opened) - 3}" if len(opened) > 3 else ""
            peak = float(opened[0].get("tension_percent") or 0.0) * 100
            findings.append(
                {
                    "file": label,
                    "kind": "tension_new",
                    "severity": worst,
                    "detail": _short(
                        f"{len(opened)} dependent(s) now up to {peak:.0f}% off their baseline "
                        f"distance: {names}{more}"
                    ),
                    "worse": True,
                }
            )

        before = debt_before.get(path)
        if before is None:
            if debt:
                # Indexed before but never scored (e.g. created and reindexed
                # between two analysis passes): as new as a new file, so it is
                # reported on its own numbers. There is nothing to subtract.
                counts["unscored"] += 1
                findings.append(
                    {
                        "file": label,
                        "kind": "new",
                        "severity": "info",
                        "debt": debt["score"],
                        "grade": debt["grade"],
                        "note": "no stored debt before this call",
                    }
                )
        elif debt:
            old_score = round(float(before["debt_score"]), 1)
            new_score = round(float(debt["score"]), 1)
            old_grade, new_grade = before["debt_grade"], debt["grade"]
            dropped = (
                old_grade in _GRADES
                and new_grade in _GRADES
                and _GRADES.index(new_grade) > _GRADES.index(old_grade)
            )
            if new_score > old_score:
                counts["debt_up"] += 1
            elif new_score < old_score:
                counts["debt_down"] += 1
            if dropped:
                counts["grade_drops"] += 1
            if dropped or abs(new_score - old_score) >= 0.1 or old_grade != new_grade:
                entry = {
                    "file": label,
                    "kind": "debt",
                    "severity": "high" if dropped else "info",
                    "before": old_score,
                    "after": new_score,
                    "grade": new_grade if old_grade == new_grade else f"{old_grade}→{new_grade}",
                }
                if dropped:
                    entry["worse"] = True
                findings.append(entry)

    for path, message in errors.items():
        findings.append(
            {"file": _rel(path, root), "kind": "error", "severity": "info", "detail": message}
        )

    # Worst first; within a severity, the findings that decide the verdict.
    findings.sort(
        key=lambda f: (-_RANK.get(f["severity"], 0), not f.get("worse", False), f["file"])
    )

    # --- the verdict ------------------------------------------------------
    worse_reasons = []
    gating_smells = sum(
        1 for f in findings if f.get("worse") and f["kind"] in ("smell_new", "smell_escalated")
    )
    if gating_smells:
        worse_reasons.append(f"{gating_smells} new or escalated high/critical smell(s)")
    if counts["tensions_new"]:
        worse_reasons.append(f"{counts['tensions_new']} new tension(s)")
    if counts["grade_drops"]:
        worse_reasons.append(f"{counts['grade_drops']} debt grade drop(s)")

    unknown_reasons = []
    if reviewed and smells_at is None:
        unknown_reasons.append("no smell snapshot existed before this call")
    if reviewed and project_files_before == 0:
        unknown_reasons.append("the project was not indexed before this call")
    if new_with_gating_smell:
        unknown_reasons.append(
            f"{new_with_gating_smell} never-indexed file(s) carry a high/critical smell "
            f"with nothing to compare it against"
        )
    if errors:
        unknown_reasons.append(f"{len(errors)} file(s) could not be reindexed")

    payload: dict[str, Any] = {}
    if worse_reasons:
        payload["verdict"] = "worse"
        payload["reason"] = "; ".join(worse_reasons)
    elif unknown_reasons:
        payload["verdict"] = "unknown"
        payload["reason"] = "; ".join(unknown_reasons)
        if smells_at is None or project_files_before == 0:
            where = root or "<repository root>"
            refresh_call = f"cube_hotspots(project='{where}', refresh=True)"
            payload["suggestion"] = (
                f"cube_index_directory(path='{where}') then {refresh_call} to record a baseline"
                if project_files_before == 0
                else f"{refresh_call} records a full baseline; this call recorded one for "
                f"the reviewed files only"
            )
    else:
        payload["verdict"] = "ok"
        if not reviewed:
            payload["reason"] = "no indexable file changed"
        elif counts["new"] or counts["unscored"]:
            payload["reason"] = (
                f"{counts['new'] + counts['unscored']} new file(s) are reported on their own "
                f"numbers, not compared; the verdict covers the {counts['compared'] - counts['unscored']} "
                f"file(s) that had a baseline"
            )

    payload["project"] = root
    payload["counts"] = counts
    if skipped:
        payload["skipped"] = skipped
    payload["findings"] = findings[:limit]
    if len(findings) > limit:
        payload["truncated"] = len(findings) - limit
    payload["baseline_at"] = smells_at
    payload["scope"] = {
        "smells": "database",
        "centrality": "database",
        "debt": "files",
        "indexed_files": conn.execute("SELECT COUNT(*) AS n FROM code_points").fetchone()["n"],
    }
    payload["ms"] = int((time.monotonic() - started) * 1000)
    return payload


# =============================================================================
# hotspots
# =============================================================================

#: Smell weight by severity; a file's smell component is the capped sum.
SMELL_WEIGHTS = {"critical": 1.0, "high": 0.6, "medium": 0.3, "low": 0.1}

#: Component weights without and with churn. Each row sums to 1.
HOTSPOT_WEIGHTS = {"central": 0.40, "debt": 0.30, "smells": 0.30}
HOTSPOT_WEIGHTS_CHURN = {"central": 0.30, "debt": 0.25, "smells": 0.25, "churn": 0.20}

#: A component at or above its threshold is named in `why`.
_WHY_THRESHOLDS = {"central": 0.5, "debt": 0.4, "smells": 0.3, "churn": 0.3}


#: Directories whose files are written by a tool or vendored, not by the
#: developer: a hotspot ranking points a person at code to read, and these are
#: never it. `versions` is not listed: it only occurs under `migrations` /
#: `alembic`, which already exclude it.
GENERATED_DIRS = frozenset(
    {"migrations", "alembic", "node_modules", "vendor", "dist", "build", "__generated__"}
)


def _is_generated(path: str, root: str | None) -> bool:
    """True when a directory of `path` below the project root is in GENERATED_DIRS.

    Only directories count, never the file name, and only the part under the
    root: a project that itself lives in `/srv/build/api` is not excluded.
    """
    rel = _rel(path, root)
    if rel == path and root:  # not under the root
        return False
    return any(part in GENERATED_DIRS for part in Path(rel).parts[:-1])


#: Directories that hold tests. `test` alone is not listed: it is also a
#: library's own package (`django/test`); the Maven/Gradle `src/test` pair is
#: handled in `_is_test`.
TEST_DIRS = frozenset({"tests", "__tests__"})

_TEST_NAME = re.compile(
    r"^(test_.*\.py|.*_test\.py|conftest\.py|.*_test\.go|.*(Test|Tests|IT)\.java"
    r"|.*\.(test|spec)\.(js|jsx|ts|tsx))$"
)


def _is_test(path: str, root: str | None) -> bool:
    """True for a test file: a test directory below the root, or a test file name."""
    rel = _rel(path, root)
    if rel == path and root:  # not under the root
        return False
    parts = Path(rel).parts
    if any(part in TEST_DIRS for part in parts[:-1]):
        return True
    if any(a == "src" and b == "test" for a, b in zip(parts, parts[1:-1])):
        return True
    return bool(_TEST_NAME.match(parts[-1]))


def _is_package_info(path: str) -> bool:
    """`package-info.java` holds a package's docs and annotations, not code."""
    return Path(path).name == "package-info.java"


def _scope_prefix(path: str, root: str) -> tuple[str | None, str | None]:
    """`path` as a directory prefix relative to the root (``a/b``), or an error message."""
    raw = path.strip().replace("\\", "/")
    candidate = Path(raw)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(root)
        except ValueError:
            return None, f"path {path!r} is not under the project root {root}"
    parts = [p for p in candidate.as_posix().split("/") if p not in ("", ".")]
    if ".." in parts:
        return None, "path must not contain '..'"
    return "/".join(parts), None


def _as_utc(stamp: str | None) -> datetime | None:
    """Parse a stored timestamp. A naive one is local time — see the contract."""
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc)


def hotspots(
    conn: sqlite3.Connection,
    project: str | None = None,
    limit: int = 10,
    churn: bool = False,
    refresh: bool = False,
    include_generated: bool = False,
    path: str | None = None,
    include_tests: bool = False,
) -> dict[str, Any]:
    """Rank a project's files by importance and condition, from the snapshot.

    See `cube_hotspots` in ``tools/review.py`` for the contract.
    """
    started = time.monotonic()
    limit = max(0, int(limit))

    root, err = _resolve_project(conn, project)
    if err:
        return err

    indexed = conn.execute(
        "SELECT COUNT(*) AS n FROM code_points WHERE project = ?", (root,)
    ).fetchone()["n"]
    index_ms = None
    if not indexed and refresh:
        # `refresh` means "build what the ranking reads": for a project that was
        # never indexed that starts with the index, so one call is enough.
        t0 = time.monotonic()
        DeltaCodeCube(conn).index_directory(root)
        index_ms = int((time.monotonic() - t0) * 1000)
        indexed = conn.execute(
            "SELECT COUNT(*) AS n FROM code_points WHERE project = ?", (root,)
        ).fetchone()["n"]
    if not indexed:
        return _error(
            f"Project is not indexed: {root}" + (" (no indexable files found)" if refresh else ""),
            None if refresh else f"cube_hotspots(project='{root}', refresh=True)",
            **(
                {}
                if refresh
                else {"note": "That one call indexes the project and builds the snapshot; there is no other step."}
            ),
        )

    refresh_ms = None
    if refresh:
        from delta_cube.cube.debt import calculate_technical_debt
        from delta_cube.cube.graph import analyze_dependency_graph
        from delta_cube.cube.smells import detect_code_smells

        t0 = time.monotonic()
        analyze_dependency_graph(conn, top_n=1)
        found = detect_code_smells(conn)
        calculate_technical_debt(conn, summary_only=True, limit=1, smells=found)
        refresh_ms = int((time.monotonic() - t0) * 1000)

    rows = conn.execute(
        """
        SELECT cp.file_path, cp.updated_at,
               fm.debt_score, fm.debt_grade, fm.debt_computed_at,
               fm.in_degree, fm.pagerank, fm.centrality_computed_at
          FROM code_points cp
          LEFT JOIN file_metrics fm ON fm.file_path = cp.file_path
         WHERE cp.project = ?
        """,
        (root,),
    ).fetchall()
    smells_at = smells_computed_at(conn)
    total_files = len(rows)
    excluded = 0
    excluded_tests = 0
    if not include_generated:
        kept = [
            r
            for r in rows
            if not _is_generated(r["file_path"], root) and not _is_package_info(r["file_path"])
        ]
        excluded = len(rows) - len(kept)
        rows = kept
    if not include_tests:
        kept = [r for r in rows if not _is_test(r["file_path"], root)]
        excluded_tests = len(rows) - len(kept)
        rows = kept

    # Scores are normalised over the whole project, then the scope picks rows:
    # a scoped score is the number the repo-wide ranking would have shown.
    project_rows = rows
    prefix = None
    if path is not None:
        prefix, problem = _scope_prefix(path, root)  # type: ignore[arg-type]
        if problem:
            return _error(f"Invalid path: {problem}", "Pass a directory relative to the project root, e.g. 'src/api'.")
        if prefix:
            rows = [r for r in rows if _rel(r["file_path"], root).startswith(prefix + "/")]
            if not rows:
                return _error(
                    f"No ranked file under {prefix!r} in {root}.",
                    "path is a directory relative to the project root, e.g. 'src/api'; "
                    "tests and generated directories are left out unless include_tests / "
                    "include_generated is set.",
                    files=total_files,
                )

    missing = []
    if not any(r["debt_computed_at"] for r in rows):
        missing.append("debt")
    if not any(r["centrality_computed_at"] for r in rows):
        missing.append("centrality")
    if smells_at is None:
        missing.append("smells")
    if missing:
        return _error(
            f"No analysis snapshot for {root} (missing: {', '.join(missing)}).",
            f"cube_hotspots(project='{root}', refresh=True)",
            missing=missing,
        )

    smells_by_file: dict[str, list[dict]] = {}
    for row in conn.execute(
        "SELECT file_path, smell_type, severity FROM code_smells WHERE project = ?", (root,)
    ).fetchall():
        smells_by_file.setdefault(row["file_path"], []).append(row)

    smells_time = _as_utc(smells_at)
    scored = [r for r in rows if r["debt_computed_at"] and r["centrality_computed_at"]]
    max_pagerank = max(
        (
            r["pagerank"] or 0.0
            for r in project_rows
            if r["debt_computed_at"] and r["centrality_computed_at"]
        ),
        default=0.0,
    )

    oldest: datetime | None = None
    stale = len(rows) - len(scored)
    candidates = []
    for row in scored:
        stamps = [
            t
            for t in (
                _as_utc(row["debt_computed_at"]),
                _as_utc(row["centrality_computed_at"]),
                smells_time,
            )
            if t is not None
        ]
        row_oldest = min(stamps) if stamps else None
        if row_oldest and (oldest is None or row_oldest < oldest):
            oldest = row_oldest
        indexed_at = _as_utc(row["updated_at"])
        # Snapshot stamps are truncated to the second and index stamps are
        # not, so an analysis run in the same second as the index would
        # otherwise always look older than the file it just read.
        if row_oldest and indexed_at and indexed_at.replace(microsecond=0) > row_oldest:
            stale += 1

        file_smells = smells_by_file.get(row["file_path"], [])
        components = {
            "central": (row["pagerank"] or 0.0) / max_pagerank if max_pagerank > 0 else 0.0,
            "debt": min(max((row["debt_score"] or 0.0) / 100.0, 0.0), 1.0),
            "smells": min(sum(SMELL_WEIGHTS.get(s["severity"], 0.0) for s in file_smells), 1.0),
        }
        candidates.append((row, file_smells, components))

    def _score(components: dict[str, float], weights: dict[str, float]) -> float:
        return 100.0 * sum(weights[k] * components.get(k, 0.0) for k in weights)

    weights = HOTSPOT_WEIGHTS
    candidates.sort(key=lambda c: -_score(c[2], HOTSPOT_WEIGHTS))
    churn_pool = None
    if churn:
        from delta_cube.cube.features.temporal import extract_temporal_features

        # Churn is read from one `git log` per repository, but only the files that
        # could reach the answer are scored with it.
        churn_pool = min(len(candidates), max(3 * limit, 30))
        for _row, _smells, components in candidates[:churn_pool]:
            try:
                components["churn"] = float(extract_temporal_features(_row["file_path"])[1])
            except Exception:  # git missing, unreadable history: no churn signal
                components["churn"] = 0.0
        weights = HOTSPOT_WEIGHTS_CHURN
        candidates = candidates[:churn_pool]
        candidates.sort(key=lambda c: -_score(c[2], weights))

    result_rows = []
    for row, file_smells, components in candidates[:limit]:
        named = [k for k in weights if components.get(k, 0.0) >= _WHY_THRESHOLDS[k]]
        if not named:
            named = [max(weights, key=lambda k: weights[k] * components.get(k, 0.0))]
        entry: dict[str, Any] = {
            "path": _rel(row["file_path"], root),
            "score": round(_score(components, weights), 1),
            "why": "+".join(named),
            "pagerank": round(row["pagerank"] or 0.0, 4),
            "in_degree": row["in_degree"] or 0,
            "debt": round(row["debt_score"] or 0.0, 1),
            "grade": row["debt_grade"],
            "smells": len(file_smells),
        }
        if file_smells:
            worst = max(file_smells, key=lambda s: _RANK.get(s["severity"], 0))
            entry["worst_smell"] = f"{worst['smell_type']}({worst['severity']})"
        if churn:
            entry["churn"] = round(components.get("churn", 0.0), 2)
        result_rows.append(entry)

    payload: dict[str, Any] = {
        "project": root,
        "files": total_files,
        "excluded_generated": excluded,
        "excluded_tests": excluded_tests,
        "computed_at": oldest.isoformat(timespec="seconds") if oldest else None,
        "age_s": int((datetime.now(timezone.utc) - oldest).total_seconds()) if oldest else None,
        "fresh": stale == 0,
    }
    if prefix:
        payload["path"] = prefix
        payload["files_in_path"] = len(rows)
    if stale:
        payload["stale_files"] = stale
        payload["suggestion"] = f"cube_hotspots(project='{root}', refresh=True)"
    if index_ms is not None:
        payload["index_ms"] = index_ms
    if refresh_ms is not None:
        payload["refresh_ms"] = refresh_ms
    if churn_pool is not None:
        payload["churn_pool"] = churn_pool
    payload["hotspots"] = result_rows
    payload["ms"] = int((time.monotonic() - started) * 1000)
    return payload
