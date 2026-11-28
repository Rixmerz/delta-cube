# Snapshot read contract

What another tool may rely on when it opens Delta Cube's database **read-only**
and reads the analysis snapshot directly, without going through the MCP server.

Contract version: **1** (`snapshot_meta.contract_version`).

Everything under "Promised" keeps its name, type and meaning for as long as the
version stays 1. Columns, tables and `snapshot_meta` keys may be **added**
without a bump. Anything not listed here is internal and can change in any
release.

## Where the database is

| | |
|---|---|
| File | `<data dir>/dcc.db` |
| Data dir | `$DCC_DATA_DIR` if set, otherwise `~/.local/share/jig` |
| Resolved in | `src/delta_cube/config.py` (`DATA_DIR`, `DB_PATH`), once, at import |
| Scope | Machine-wide: one file holds every repository indexed on this machine |

The directory name is `jig` for historical reasons; it is not a promise that
jig is installed.

The server opens it in WAL mode and keeps one connection for its lifetime.
A reader should open it with `file:<path>?mode=ro` (URI mode) and must not use
`immutable=1`: the file changes underneath, and `dcc.db-wal` holds rows that
are not yet in `dcc.db`. Copying `dcc.db` alone can lose recent writes.

## Checking the version

```sql
SELECT value FROM snapshot_meta WHERE key = 'contract_version';
```

- `'1'` — this document applies.
- A larger number — a promise below changed; do not guess.
- **The table does not exist** — the database was last opened by delta-cube
  0.4.0 or older. The three tables below have the same columns, but there is no
  `smells_computed_at` marker (see "Freshness").

The row is written every time a server starts, so it describes the build that
last opened the file. `snapshot_meta` is `(key TEXT PRIMARY KEY, value TEXT,
updated_at TEXT)`; `value` is always text.

## Promised

### Paths and projects

- Every `file_path` is **absolute**, with symlinks resolved
  (`Path.resolve()`), in the platform's native form. There are no relative
  paths in the database. To get a project-relative path, strip `project`.
- `project` is the **nearest ancestor directory containing `.git`, `.hg` or
  `.svn`**, absolute and resolved, with no trailing separator. A nested
  checkout is its own project. It is resolved by `db/projects.py:project_root`
  when the row is written.
- `project` is `NULL` for a file under no repository, and for rows written
  before the column existed (0.3.0 and older) that have not been reindexed.
  `NULL` means "not recorded", never "the current directory".
- The same file has the same `file_path` in `code_points`, `file_metrics` and
  `code_smells`; join on it.

### `code_points` — what is indexed

| Column | Type | Meaning |
|---|---|---|
| `file_path` | TEXT, unique | The indexed file |
| `project` | TEXT, nullable | Its repository root |
| `line_count` | INTEGER | Lines at the last index |
| `content_hash` | TEXT | First 16 hex chars of the SHA-256 of the content at the last index |
| `updated_at` | TEXT | When the file was last indexed (see "Timestamps") |

One row per indexed file. A row is the definition of "this file is in the
index". Other columns (`id`, the feature vectors, `dominant_domain`,
`created_at`) are internal.

### `file_metrics` — debt and centrality, one row per file

| Column | Type | Meaning |
|---|---|---|
| `file_path` | TEXT, primary key | |
| `project` | TEXT, nullable | |
| `debt_score` | REAL, nullable | 0–100, higher is worse |
| `debt_grade` | TEXT, nullable | `A` (0–20) `B` (–40) `C` (–60) `D` (–80) `F` (–100) |
| `debt_computed_at` | TEXT, nullable | When the debt half of this row was computed |
| `in_degree` | INTEGER, nullable | Indexed files that import this one |
| `out_degree` | INTEGER, nullable | Indexed files this one imports |
| `pagerank` | REAL, nullable | PageRank over the import graph |
| `centrality_computed_at` | TEXT, nullable | When the centrality half was computed |

The two halves are written by separate passes and have separate timestamps.
Either half can be `NULL` while the other is populated. `hub_score`,
`authority_score`, `betweenness` and `debt_breakdown` (JSON) exist and are not
promised.

### `code_smells` — one row per finding

| Column | Type | Meaning |
|---|---|---|
| `file_path` | TEXT | The file the finding is stored against |
| `project` | TEXT, nullable | |
| `smell_type` | TEXT | e.g. `god_file`, `orphan`, `circular_dependency`, `feature_envy`, `hub_overload`, `unstable_interface`, `dead_code_candidate`. An open set: tolerate unknown values |
| `severity` | TEXT | Exactly one of `low`, `medium`, `high`, `critical` |
| `description` | TEXT | One human-readable sentence |
| `detected_at` | TEXT | When the pass that wrote this row ran |

`suggestion` and `metrics` (JSON, as the detector emitted it) exist and are not
promised. `id` is not stable across passes.

### `snapshot_meta` keys

| Key | Value |
|---|---|
| `contract_version` | The integer above, as text |
| `smells_computed_at` | When the last smell pass ran — **including a pass that found nothing** |
| `smells_count` | Rows that pass wrote, as text |

## Freshness

These tables hold the **latest result and no history**. Nothing recomputes them
when a file is reindexed; they change only when an analysis runs.

| To know how fresh… | Read |
|---|---|
| a file's debt | `file_metrics.debt_computed_at` |
| a file's centrality | `file_metrics.centrality_computed_at` |
| the smells (all of them) | `snapshot_meta.smells_computed_at`; on a pre-contract database, `MAX(code_smells.detected_at)` |
| whether a file changed since | `code_points.updated_at` newer than the above |

Smells are replaced **wholesale, for the entire database**, in one transaction,
by every smell pass. So all rows share one `detected_at`, and a file with no
row had no smell at `smells_computed_at` — provided that key exists.

Debt and centrality are upserted per file. `cube_get_debt` and
`cube_analyze_graph` rewrite every row; `cube_review_changes` rewrites
centrality for every row but debt only for the files it reviewed. Within one
project, `debt_computed_at` therefore **differs from row to row**. The age of a
project's snapshot is its oldest row, not its newest.

### Timestamps

Two formats are in use, and they are not comparable as strings:

- `file_metrics.*_computed_at`, `code_smells.detected_at` and
  `snapshot_meta.smells_computed_at` are **UTC, ISO-8601 with offset, to the
  second**: `2026-09-21T10:02:11+00:00`.
- `code_points.updated_at` (and `created_at`) are **local time with no
  offset**, with microseconds: `2026-09-21T12:02:11.482913`. Interpret them in
  the timezone of the machine that wrote them.

Parse both before comparing. `snapshot_meta.updated_at` is not promised.

## What a reader must not assume

- **Empty is not clean.** No `code_smells` rows and no `smells_computed_at`
  means no smell pass ever ran. No `file_metrics` row, or a `NULL`
  `debt_score`, means debt was never computed for that file — not that it is 0.
- **A `file_metrics` row does not mean the file is still indexed.** Rows are
  never deleted when a file is pruned or removed. Inner-join `code_points` on
  `file_path` (or check the file exists) before trusting one.
- **A smell row may describe more than the file it is stored against.** A
  `circular_dependency` is stored once per pair, against whichever of the two
  files the traversal reached first. The other file has no row.
- **`pagerank` is not per-project.** The graph covers every indexed file in the
  database, so values are relative to the whole machine-wide index. Compare
  files within a project by rank or by ratio to the project's maximum, not by
  absolute value.
- **Degrees count indexed files only**, and only imports the resolver could
  match to an indexed file. They are a lower bound on real dependencies.
- **The snapshot does not follow the working tree.** An edited file keeps its
  old metrics until something reindexes it *and* an analysis runs.
- **Projects are not isolated.** One pass rewrites rows for every project in
  the file. A project's rows can change because someone analysed another one.
- **Nothing here is a history.** The previous value is gone after each pass.
- **Do not write.** Not even `PRAGMA` statements that change the file. The
  server assumes it is the only writer.
- **`contracts`, `deltas`, `tensions` and the feature-vector columns are not
  part of this contract.** Read them through the MCP tools.

## A query that respects all of the above

```sql
SELECT cp.file_path, cp.updated_at,
       fm.debt_score, fm.debt_grade, fm.debt_computed_at,
       fm.pagerank, fm.in_degree, fm.centrality_computed_at
  FROM code_points cp
  LEFT JOIN file_metrics fm ON fm.file_path = cp.file_path
 WHERE cp.project = :repository_root;
```

`cube_hotspots` is this query plus the smell rows and a documented score; if
the MCP server is reachable, call it instead. Note that `cube_hotspots` leaves
out files below directories named `migrations`, `alembic`, `node_modules`,
`vendor`, `dist`, `build` or `__generated__` (relative to the repository root);
the query above does not, so filter them the same way before ranking.
