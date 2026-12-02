---
name: delta-cube
description: >-
  Find where the structural debt of a codebase is and check whether a change made
  it worse, using the delta-cube MCP server (cube_* tools). Use when the user asks
  where the hotspots are, which files to refactor first, whether an edit or branch
  left files worse, which files are duplicated clones, which are in an import
  cycle, god files, coupling, or technical debt and its grade.
---

# delta-cube

Structural analysis of a codebase kept in a local database. Scores say where to
look, never that code is wrong: read the file before judging it.

Tools are the `cube_*` ones of the `deltacodecube` MCP server. In Claude Code
they appear as `mcp__plugin_delta-cube_deltacodecube__cube_*`.

## Two calls cover most questions

**Where is the debt?**

```
cube_hotspots(project, limit=10, churn=False, refresh=False,
              include_generated=False, include_tests=False, path=None)
```

- `project`: the project's name or its absolute root path (as `cube_list_projects`
  reports them). Optional only when exactly one project is indexed.
- A project never indexed is indexed by its absolute path:
  `cube_hotspots(project="/abs/repo", refresh=True)`. That one call indexes it
  and ranks it. There is no step before it.
- `refresh=True` recomputes centrality, smells and debt over the whole index
  (minutes on a large one). Leave it off to read the stored snapshot; check
  `fresh` and `age_s` in the result.
- `path="src/api"` ranks only files under that directory. Scores stay
  repo-wide (centrality is normalised over the whole project), so a file's score
  does not change with the scope.
- Test, generated, vendored, migration and `package-info.java` files are left out
  by default and counted in `excluded_tests` / `excluded_generated`. Pass
  `include_tests=True` / `include_generated=True` to rank them.
- `churn=True` adds 90 days of git history to the score; costs one `git log`.
- Each row: `path`, `score` (0-100, look first when high), `why` (which of
  central, debt, smells, churn dominate), `grade`, `worst_smell`.

**Did my change make it worse?**

```
cube_review_changes(paths=[...] | base="main", project=None, limit=10)
```

- Give exactly one of `paths` (absolute, or relative to `project`) or `base`
  (a git ref: reviews the branch since its merge base plus working-tree changes).
  `project` is required with `base` unless only one project is indexed.
- It reindexes the files, so no separate reindex call is needed.
- Verdict: `worse` (new or escalated high/critical smell, new tension, or a
  debt grade drop), `ok`, or `unknown`. `unknown` means the evidence is
  incomplete (see `reason`); never read it as `ok`.
- A new file has no baseline: it is reported as kind `new` on its own numbers
  (debt, grade, smells) and the verdict rests on the files that had one.
- Findings come worst first; `counts` are exact even when `limit` truncates.

## Other questions

| Question | Call |
|---|---|
| What projects are indexed? | `cube_list_projects()` |
| Index or re-index a directory | `cube_index_directory(path, extra_excludes=None)` (absolute path) |
| Debt score and grade, per file | `cube_get_debt(summary_only=True, limit=50)` |
| Smells (god file, cycles, ...) | `cube_detect_smells(min_severity=None, smell_type=None, summary_only=False, limit=50)` |
| Duplicated code | `cube_detect_clones()` |
| How central is one file | `cube_get_centrality(path)` |
| What breaks if I change this file | `cube_analyze_impact(path)` |
| Estimated blast radius of a change | `cube_predict_impact(path)` |
| Open tensions (dependents that drifted) | `cube_get_tensions(status=None, limit=50)` |
| Close a tension | `cube_resolve_tension(tension_id, status="resolved")` |
| Files like this one | `cube_find_similar(path, limit=5)` |
| Import contracts of a file | `cube_get_contracts(path=None, direction="both")` |
| Suggested refactors | `cube_get_suggestions(summary_only=False, limit=50)` |
| Remove deleted files from the index | `cube_prune_stale(dry_run=False)` |
| An index that went wrong (wrong root, a folder that should be excluded, a gone branch) | `cube_index_directory(path, rebuild=True)`, or `cube_purge(project=…, dry_run=True)` first |
| One project or branch only | pass `project=` (and `branch=`) to any read tool; omitted, the latest indexed project; `"*"` for all |

These tools work on the whole database, not one project: `cube_detect_smells`,
`cube_detect_clones`, `cube_get_debt`. With several projects indexed, prefer
`cube_hotspots(project=...)`, which is scoped.

## Habits that save tokens

- Start with `cube_hotspots(limit=5)`, read those files, and stop. Do not walk the
  tool list.
- After editing, one `cube_review_changes(paths=[...])` replaces reindex + smells +
  debt + tensions.
- Use `summary_only=True` on `cube_get_debt` and `cube_detect_smells` for big
  repos.
- Do not call the `cube_export_*` / `cube_generate_*` tools to answer a question;
  they write visualisations.
