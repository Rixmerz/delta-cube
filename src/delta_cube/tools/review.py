"""One-call answers: the per-change quality gate and the hotspot ranking."""

from typing import Any

from delta_cube.db.database import get_connection
from delta_cube.utils import convert_numpy_types


def register_review_tools(mcp):
    """Register the compact review tools with MCP server."""

    @mcp.tool()
    def cube_review_changes(
        paths: list[str] | None = None,
        base: str | None = None,
        project: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """
        Did the change I just made leave these files structurally worse?

        One call instead of cube_reindex + cube_detect_smells + cube_get_debt +
        cube_get_tensions. Reads the stored snapshot for each file, reindexes
        it exactly as cube_reindex does (the Delta and any Tensions are
        recorded), refreshes the file's import contracts, reruns the analysis
        and returns ONLY what differs.

        Verdict rule:
            worse   — at least one of:
                      * a smell that is new, or more severe than before, and
                        is now high or critical, on a file that had a baseline
                      * a tension opened by this reindex
                      * a debt grade that dropped (e.g. B→C)
            unknown — not worse, and the evidence is incomplete: no smell
                      snapshot existed before this call, the project was not
                      indexed, a never-indexed file carries a
                      high/critical smell that
                      cannot be compared, or a file could not be reindexed.
                      `reason` says which. Never read `unknown` as `ok`.
            ok      — none of the above. New medium/low smells and debt that
                      rose without changing grade are listed but do not flip
                      the verdict.

        A new file (never indexed, or indexed but never scored) has nothing to
        subtract: it is listed as kind `new` with its own debt, grade and
        smells, and the verdict rests on the files that had a baseline. The
        one absolute threshold is the smell gate: a new file carrying a
        high/critical smell makes the verdict `unknown`, not `ok`.

        Cost, reported in `scope`: smells and centrality are recomputed for
        every indexed file in the database (there is no per-file pass) and
        their snapshots are replaced; debt is recomputed for the reviewed
        files only.

        Args:
            paths: Files that changed. Absolute, or relative to `project`.
            base: A git ref instead of `paths`: reviews what the branch
                changed since its merge base with it, plus modified and
                untracked working-tree files. Exactly one of paths/base.
            project: The indexed project's name or its repository root as an
                absolute path (both as cube_list_projects reports them).
                Required with `base` unless only one project is indexed;
                with `paths` it is derived from the first path.
            limit: Maximum findings returned (default 10). Counts are exact
                regardless; `truncated` says how many were left out.

        Returns:
            verdict, reason, exact counts, and findings ordered worst first.
            Each finding has file, kind (smell_new, smell_escalated,
            smell_resolved, tension_new, debt, new, error), severity, and
            `worse: true` when it is one that decided the verdict. A `new`
            finding is a file with no earlier snapshot: it carries absolute
            numbers (debt, grade, smells), not a difference.
            `counts.new` counts files never indexed, `counts.unscored` files
            indexed but never scored; an `ok` verdict says how many were
            reported without a comparison.
            Tensions are one finding per changed file however many
            dependents drifted; `counts.tensions_new` is the exact number.

        Example:
            cube_review_changes(base="main", project="/home/me/api")
            → {"verdict": "worse", "reason": "1 debt grade drop(s)",
               "counts": {"files": 5, "compared": 4, "new": 1, ...},
               "findings": [{"file": "src/db.py", "kind": "debt",
                             "severity": "high", "before": 38.2,
                             "after": 44.0, "grade": "B→C", "worse": true}],
               "scope": {"smells": "database", "debt": "files", ...}}
        """
        from delta_cube.cube.review import review_changes

        with get_connection() as conn:
            return convert_numpy_types(
                review_changes(conn, paths=paths, base=base, project=project, limit=limit)
            )

    @mcp.tool()
    def cube_hotspots(
        project: str | None = None,
        limit: int = 10,
        churn: bool = False,
        refresh: bool = False,
        include_generated: bool = False,
        path: str | None = None,
        include_tests: bool = False,
    ) -> dict[str, Any]:
        """
        Which few files of a project matter most and are in the worst shape?

        One call instead of cube_analyze_graph + cube_get_debt +
        cube_detect_smells. Reads the persisted snapshot; it does not run the
        analysis unless `refresh=True`. With no snapshot it returns an error
        whose `suggestion` is the exact call that produces one — a single call,
        `cube_hotspots(project=<root>, refresh=True)`, which also indexes a
        project that was never indexed. There is no step before it.

        Files under directories named migrations, alembic, node_modules,
        vendor, dist, build or __generated__ (below the project root), and
        `package-info.java`, are left out of the ranking: they are generated,
        vendored or not code, and an unimported migration reads as an orphan.
        `excluded_generated` says how many. Test files (a `tests` or
        `__tests__` directory, `src/test`, `test_*.py`, `*_test.py|go`,
        `*Test(s)|IT.java`, `*.test|spec.js|ts`) are left out too, counted in
        `excluded_tests`.

        Score (0-100), higher = look here first:
            score = 100 * (0.40*central + 0.30*debt + 0.30*smells)
              central = pagerank / highest pagerank in the project
              debt    = debt_score / 100
              smells  = min(1, sum of critical 1.0, high 0.6, medium 0.3, low 0.1)
            with churn=True:
            score = 100 * (0.30*central + 0.25*debt + 0.25*smells + 0.20*churn)
              churn   = commits in the last 90 days / 30, capped at 1

        `why` names the components at or above their threshold (central 0.5,
        debt 0.4, smells 0.3, churn 0.3) joined by "+", or the single largest
        one when none is.

        Args:
            project: The indexed project's name or its repository root as an
                absolute path (both as cube_list_projects reports them).
                Optional when exactly one project is indexed.
            limit: Rows returned (default 10).
            churn: Add git churn to the score. Off by default because it
                reads history: one `git log` over the repository (cached for
                a few seconds), for the top max(3*limit, 30) files by the
                churn-free score.
            refresh: Recompute centrality, smells and debt first. A full pass
                over every indexed file in the database; can take minutes on
                a large index. `refresh_ms` reports what it cost. On a project
                that was never indexed it indexes it first (`index_ms`).
            include_generated: Rank the generated / vendored files too
                (default False).
            path: Rank only files under this directory, given relative to
                the project root (`django/forms`; an absolute path under the
                root is accepted). Scores stay the ones the whole-project
                ranking gives (centrality is normalised over the project),
                so a file's score does not change with the scope. The result
                carries `path` and `files_in_path`.
            include_tests: Rank test files too (default False).

        Returns:
            project, files (indexed in the project, excluded ones included),
            excluded_generated and excluded_tests (how many of them the ranking left out), computed_at (the oldest
            timestamp behind any ranked row), age_s, fresh (false when files
            were indexed after their metrics were computed — `stale_files`
            says how many), and hotspots: path (relative to the project
            root), score, why, pagerank, in_degree, debt, grade, smells
            (count), worst_smell.

        Example:
            cube_hotspots(project="/home/me/api", limit=3)
            → {"project": "/home/me/api", "files": 214, "excluded_generated": 9,
               "computed_at": "2026-09-21T10:02:11+00:00", "age_s": 5400,
               "fresh": true,
               "hotspots": [{"path": "src/db.py", "score": 71.3,
                             "why": "central+debt+smells", "pagerank": 0.0912,
                             "in_degree": 14, "debt": 58.1, "grade": "C",
                             "smells": 1, "worst_smell": "god_file(critical)"}]}
        """
        from delta_cube.cube.review import hotspots

        with get_connection() as conn:
            return convert_numpy_types(
                hotspots(
                    conn,
                    project=project,
                    limit=limit,
                    churn=churn,
                    refresh=refresh,
                    include_generated=include_generated,
                    path=path,
                    include_tests=include_tests,
                )
            )
