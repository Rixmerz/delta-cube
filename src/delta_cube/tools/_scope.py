"""`project` on a read tool: resolve it, run the tool scoped, say the scope in the answer."""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from delta_cube.db import scope
from delta_cube.db.database import get_connection

#: The words every scoped tool's `project` parameter is documented with.
PROJECT_DOC = (
    "project: The indexed project's name or root as cube_list_projects reports it, or '*' "
    "for every project in the database. Omitted, the most recently indexed project, named "
    "in the answer's `project`."
)


def scoped_tool(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Run `fn` with `code_points` narrowed to the project its `project` argument names.

    `fn` declares `project: str | None = None` and `branch: str | None = None` itself, so the tool's schema shows it;
    the wrapper takes it, and the answer carries `project` (and `scope_note` when the
    default chose among several).
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        project = kwargs.get("project")
        branch = kwargs.get("branch")
        with get_connection() as conn:
            root, said, err = scope.resolve(conn, project, branch)
            if err:
                return err
            with scope.scoped(conn, root, branch):
                result = fn(*args, **kwargs)
        if isinstance(result, dict) and "error" not in result:
            return {**result, **said}
        return result

    return wrapper
