"""Core indexing tools for DeltaCodeCube."""

from typing import Any

from delta_cube.tools._scope import scoped_tool

from delta_cube.db.database import get_connection
from delta_cube.cube import DeltaCodeCube
from delta_cube.utils import convert_numpy_types


def register_core_tools(mcp):
    """Register core indexing tools with MCP server."""

    @mcp.tool()
    def cube_index_file(path: str) -> dict[str, Any]:
        """
        Index a code file into the DeltaCodeCube.

        Extracts lexical, structural, and semantic features and stores
        the file as a point in 63-dimensional feature space.

        Args:
            path: Absolute path to the code file.

        Returns:
            CodePoint information including position in cube.
        """
        with get_connection() as conn:
            cube = DeltaCodeCube(conn)
            code_point = cube.index_file(path)
            return convert_numpy_types(code_point.to_dict())

    @mcp.tool()
    def cube_index_directory(
        path: str,
        patterns: list[str] | None = None,
        recursive: bool = True,
        extra_excludes: list[str] | None = None,
        rebuild: bool = False,
    ) -> dict[str, Any]:
        """
        Index all code files in a directory.

        Automatically prunes stale files (deleted from disk) before indexing
        to keep the index in sync with the filesystem.

        The following directories are always excluded by default:
        node_modules, .git, .next, __pycache__, .venv, venv, dist, build,
        .cache, coverage, worktrees, .jig

        Args:
            path: Absolute path to directory.
            patterns: Glob patterns for files (default: js, ts, py, go, java).
            recursive: Whether to search recursively (default: True).
            extra_excludes: Additional directory names to exclude beyond the
                defaults (e.g. ["vendor", "third_party"]).
            rebuild: Forget every row under `path` first (its contracts, deltas,
                tensions and stored analysis too) and index it from nothing. For an
                index that went wrong: files that should have been excluded, the
                wrong root, an older build. The history of those files is lost.

        Returns:
            Summary of indexed files and pruned stale entries (and `purged`, with
            rebuild).
        """
        with get_connection() as conn:
            cube = DeltaCodeCube(conn)
            purged = None
            if rebuild:
                from delta_cube.db.purge import purge

                purged = purge(conn, path=path)["purged"]

            # Prune files that no longer exist on disk
            pruned = cube.prune_stale_files()

            code_points = cube.index_directory(path, patterns, recursive, extra_excludes)

            return convert_numpy_types({
                **({"purged": purged} if purged is not None else {}),
                "indexed_count": len(code_points),
                "pruned_count": len(pruned),
                "pruned_files": pruned,
                "files": [
                    {
                        "path": cp.file_path,
                        "domain": cp.dominant_domain,
                        "lines": cp.line_count,
                    }
                    for cp in code_points
                ],
            })

    @mcp.tool()
    def cube_prune_stale(
        extra_excludes: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """
        Remove indexed files that no longer exist on disk or match exclusion patterns.

        Runs two passes:
        1. Stale pruning: deletes entries whose files are gone from the filesystem.
        2. Exclusion pruning: deletes entries whose paths fall inside excluded
           directories (e.g. .claude/worktrees, .jig, node_modules). This catches
           files that were indexed before the default exclusion patterns were added.

        Args:
            extra_excludes: Additional directory names to treat as excluded beyond
                the built-in defaults (node_modules, .git, worktrees, .jig, etc.).
            dry_run: If True, return counts and paths without deleting anything.
                Only applies to exclusion pruning; stale pruning always deletes.

        Returns:
            Counts and lists of pruned file paths, split by reason.
        """
        with get_connection() as conn:
            cube = DeltaCodeCube(conn)
            stale = cube.prune_stale_files() if not dry_run else []
            excluded = cube.prune_excluded_files(extra_excludes=extra_excludes, dry_run=dry_run)
            return {
                "stale_pruned_count": len(stale),
                "stale_pruned_files": stale,
                "excluded_pruned_count": len(excluded),
                "excluded_pruned_files": excluded,
                "total_pruned": len(stale) + len(excluded),
                "dry_run": dry_run,
            }

    @mcp.tool()
    def cube_purge(
        project: str | None = None,
        path: str | None = None,
        branch: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """
        Forget what was indexed for a project, a branch of it, or a directory.

        For an index that went wrong in a way re-indexing does not repair: a
        directory that should have been excluded, a tree indexed under the wrong
        root, rows of a branch that is gone. Deletes the files' rows with their
        contracts, deltas, tensions and stored smells and metrics: their history
        is lost. To purge and index again in one call, use
        cube_index_directory(path, rebuild=True).

        Args:
            project: The indexed project's name or root (cube_list_projects).
            path: Every row under this directory, whatever project it names
                (rows indexed before projects were recorded have none).
            branch: Only the rows indexed on this branch.
            dry_run: Count what would go without deleting.

        Returns:
            What was purged (or would be): files, contracts, deltas, smells,
            file_metrics.
        """
        from delta_cube.cube.review import _resolve_project
        from delta_cube.db.purge import purge

        if (project is None) == (path is None):
            return {"error": "Pass exactly one of project or path.", "isError": True}
        if project == "*":
            return {
                "error": "cube_purge forgets one project at a time.",
                "isError": True,
                "hint": "Name it, or delete the database file to start over.",
            }
        with get_connection() as conn:
            root = None
            if project is not None:
                root, err = _resolve_project(conn, project)
                if err:
                    return err
            return purge(conn, root=root, path=path, branch=branch, dry_run=dry_run)

    @mcp.tool()
    def cube_get_position(path: str) -> dict[str, Any]:
        """
        Get the position of a code file in the DeltaCodeCube.

        Returns the file's coordinates in the 63-dimensional feature space,
        broken down by lexical, structural, and semantic components.

        Args:
            path: Absolute path to the code file.

        Returns:
            Position information including feature vectors and dominant domain.
        """
        with get_connection() as conn:
            cube = DeltaCodeCube(conn)
            position = cube.get_position(path)

            if not position:
                return {"error": f"File not indexed: {path}"}

            return convert_numpy_types(position)

    @mcp.tool()
    def cube_find_similar(
        path: str,
        limit: int = 5,
        axis: str | None = None,
    ) -> dict[str, Any]:
        """
        Find code files similar to a given file.

        Searches for files with closest positions in the feature space.
        Can optionally search in a specific axis only.

        Args:
            path: Absolute path to reference file.
            limit: Maximum results to return (default: 5).
            axis: Specific axis to compare ('lexical', 'structural', 'semantic', or None for all).

        Returns:
            List of similar files with distances and similarity scores.
        """
        with get_connection() as conn:
            cube = DeltaCodeCube(conn)
            results = cube.find_similar(path, limit, axis)

            if not results and not cube.last_skipped_points:
                return {"error": f"File not indexed or no similar files found: {path}"}

            payload: dict[str, Any] = {"similar_files": results}
            if cube.last_skipped_points:
                # The scan covers every point on the machine, so a stale row
                # from another project would otherwise silently shrink this
                # answer. Naming the count is what makes it a partial result
                # rather than a short one.
                payload["skipped_points"] = cube.last_skipped_points
                payload["note"] = (
                    f"{cube.last_skipped_points} indexed point(s) were written by a "
                    f"different build of the feature extractor and could not be "
                    f"compared. Re-run cube_index_directory on their projects."
                )
            return convert_numpy_types(payload)

    @mcp.tool()
    @scoped_tool
    def cube_search_by_domain(domain: str, limit: int = 10, project: str | None = None, branch: str | None = None) -> dict[str, Any]:
        """
        Find code files by semantic domain.

        Searches for files classified in a specific functional domain.

        Args:
            project: The indexed project's name or root (cube_list_projects), or
                '*' for every project. Omitted: the most recently indexed one.
            branch: Only the rows indexed on this branch of the project. Omitted, the
                answer says the branch the rows were read on and warns when the
                checkout is on another.
            domain: Domain name ('auth', 'db', 'api', 'ui', 'util').
            limit: Maximum results (default: 10).

        Returns:
            List of files in the specified domain.
        """
        with get_connection() as conn:
            cube = DeltaCodeCube(conn)
            results = cube.search_by_domain(domain, limit)
            return convert_numpy_types({"files": results, "domain": domain, "count": len(results)})

    @mcp.tool()
    @scoped_tool
    def cube_get_stats(project: str | None = None, branch: str | None = None) -> dict[str, Any]:
        """
        Get statistics about the DeltaCodeCube.

        Returns counts of indexed files, lines of code, and distribution by domain.

        Returns:
            Cube statistics.
        
        Args:
            project: The indexed project's name or root (cube_list_projects), or
                '*' for every project. Omitted: the most recently indexed one.
            branch: Only the rows indexed on this branch of the project. Omitted, the
                answer says the branch the rows were read on and warns when the
                checkout is on another.
        """
        with get_connection() as conn:
            cube = DeltaCodeCube(conn)
            return convert_numpy_types(cube.get_stats())

    @mcp.tool()
    def cube_list_projects() -> dict[str, Any]:
        """
        List every project indexed in this database.

        The database is machine-wide — one file for every repository indexed on
        this machine — so "how much of this project is indexed" and "what else
        is in here" were previously answerable only by matching path prefixes
        by hand.

        Files indexed before the project column existed, and files that sit
        under no repository at all, are reported under a null project rather
        than dropped: they are still in `code_points`, and omitting them would
        make these counts disagree with `cube_get_stats`.

        Returns:
            One entry per project with its file count, total lines, and the
            most recent index time.

        Example:
            cube_list_projects()
            → {"projects": [{"project": "/home/me/api", "files": 214,
                             "lines": 31002, "last_indexed": "..."}],
               "count": 1}
        """
        from delta_cube.db.analysis_store import indexed_projects

        with get_connection() as conn:
            projects = indexed_projects(conn)
            return convert_numpy_types({"projects": projects, "count": len(projects)})

    @mcp.tool()
    @scoped_tool
    def cube_list_code_points(limit: int = 100, offset: int = 0, project: str | None = None, branch: str | None = None) -> dict[str, Any]:
        """
        List all indexed code points.

        Args:
            project: The indexed project's name or root (cube_list_projects), or
                '*' for every project. Omitted: the most recently indexed one.
            branch: Only the rows indexed on this branch of the project. Omitted, the
                answer says the branch the rows were read on and warns when the
                checkout is on another.
            limit: Maximum results (default: 100).
            offset: Offset for pagination (default: 0).

        Returns:
            List of code point summaries.
        """
        with get_connection() as conn:
            cube = DeltaCodeCube(conn)
            code_points = cube.list_code_points(limit, offset)
            return convert_numpy_types({"code_points": code_points, "count": len(code_points)})
