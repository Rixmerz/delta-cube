# Changelog

## [Unreleased]

## [0.6.0] — 2026-12-02

### Changed

- The read tools answer about one project (#7). `cube_export_html`, `cube_get_stats`,
  `cube_list_code_points`, `cube_search_by_domain`, `cube_export_positions`,
  `cube_find_by_criteria`, `cube_get_contracts`, `cube_detect_smells`, `cube_detect_clones`,
  `cube_get_debt`, `cube_cluster_files`, `cube_analyze_graph`, `cube_get_centrality`,
  `cube_get_suggestions`, `cube_analyze_surface`, `cube_detect_drift` and the four
  `cube_generate_*` views take `project` (a name or root as `cube_list_projects` reports it,
  or `'*'` for every project). Omitted, they default to the most recently indexed project and
  say so (`project`, and `scope_note` when others are indexed); before, they read every
  repository in the machine-wide database. Contracts and tensions join two files only when both
  are in the project, so cross-project lines are left out. The exported HTML names its project
  in the header. A scoped smell pass replaces only that project's stored smells.
- A branch is part of the scope. Every indexed row keeps the branch its checkout was on
  (`code_points.branch`, an additive column, read from `.git/HEAD` with no git process,
  worktrees included; a detached HEAD is its commit). The same tools take `branch` to read only
  the rows indexed on it; without it the answer names the branch the rows were read on and adds a
  `branch_note` when the checkout is on another branch now or when the rows mix branches.
  `cube_list_projects` lists each project's `branches`.

### Added

- `cube_purge(project= | path=, branch=, dry_run=)` forgets an index that went wrong: every row
  of a project, of one of its branches, or under a directory (rows with no project included),
  with their contracts, deltas, tensions and stored smells and metrics. Their history is lost;
  the answer counts what went. `cube_index_directory(path, rebuild=True)` purges `path` and
  indexes it from nothing in one call.
- A Claude Code plugin in `plugin/` (manifest, pinned `uvx delta-cube` MCP declaration and a `delta-cube` skill), installable from a marketplace via `git-subdir` path `plugin`.

## [0.5.0] — 2026-11-28

### Fixed

- `circular_dependency` smells no longer depend on indexing order. They were
  found by a depth-first traversal and stored against whichever file it reached
  first, so two indexes of one tree disagreed and `cube_review_changes` could
  report "worse" for a comment-only edit. A cycle is now the set of files in it,
  read from the edge list, and is stored once against its canonical member (the
  smallest path), with `metrics.paths` naming every member. One smell per cycle
  as before, so a file's smell count and debt rule are unchanged. The traversal
  also missed some mutual imports (Django: 41 found, 51 now, identical across
  shuffled indexes) and reported a file importing itself; the latter is gone.
  Debt of files in the newly found cycles rises accordingly.

### Added

- `cube_hotspots(path="django/forms")` ranks only the files under that
  directory (relative to the project root; an absolute path under it is
  accepted). Scores are the whole-project ones, so a file keeps its score
  whatever the scope; the result carries `path` and `files_in_path`. A scope
  with nothing under it is an error that says what `path` means.
- `cube_hotspots` leaves test files out by default (`excluded_tests`):
  `tests` / `__tests__` directories, Maven `src/test`, `test_*.py`,
  `*_test.py|go`, `*Test|Tests|IT.java`, `*.test|spec.js|ts`. `include_tests=True`
  ranks them. `package-info.java` joins the generated/non-code exclusions
  (`include_generated=True` ranks it).

### Changed

- `cube_review_changes`: a file that was indexed but never scored (no stored
  debt) is reported as a `new` finding on its own numbers instead of making the
  verdict `unknown`. `counts.unscored` counts them, and an `ok` verdict says how
  many files were reported without a comparison. The verdict rests on the files
  that had a baseline; a new file with a high/critical smell is still `unknown`.

### Performance

Django 5.1.4 (2,904 indexed files), unindexed project, 4 cores: the first
`cube_hotspots(refresh=True)` went from 155 s (index 53 s + refresh 103 s) to
24-29 s over two runs (index 15-17 s + refresh 9-12 s); `cube_review_changes` on a
three-file change from 61 s to 8.5-9 s.

- Git history (change frequency, staleness, authors) is read with one
  `git log --name-status -M` per repository, cached for a few seconds and
  reloaded when HEAD moves, instead of one `git log --follow` process per file
  per consumer (about 5,000 spawns on that index). Renames are followed as
  before; a copy is no longer credited with its source's history, which
  `--follow` did.
- Clone detection no longer compares every pair of files: a prefix filter
  over the rarest fingerprints finds the same pairs (checked against the
  brute-force comparison on Django: 8,020 clones, same order). Fingerprints of
  files unchanged since the last pass are reused, and `cube_review_changes`
  only counts clones of the files it scores.
- Semantic domain scoring tokenises a file once instead of scanning it once
  per keyword (identical scores).
- `cube_hotspots(refresh=True)` and `calculate_technical_debt(smells=...)` no
  longer run the smell pass twice.

### Fixed

- `cube_hotspots` and `cube_review_changes` take `project` as the indexed
  project's name (as `cube_list_projects` shows it) or its absolute path; a name
  used to fail with "not a directory". Two indexed projects with one name are
  refused, and the error for an unknown project lists the known project names.
- `cube_review_changes` called with neither `paths` nor `base` still returns an
  error, but now names both ways (the files you changed, or a git ref to compare
  against) with an example call of each.

- `cube_hotspots` no longer ranks generated or vendored files. Files below
  directories named `migrations`, `alembic`, `node_modules`, `vendor`, `dist`,
  `build` or `__generated__` (relative to the project root) are left out, the
  payload reports how many as `excluded_generated`, and `include_generated=True`
  turns the exclusion off. On a Flask app, six Alembic migrations were in the
  top ten as orphans.
- `cube_hotspots` on a project that was never indexed names one call,
  `cube_hotspots(project=..., refresh=True)`, and that call now works: with
  `refresh=True` it indexes the project first (`index_ms`) instead of failing,
  so the "index, then refresh" pair is gone.

- `cube_reindex` now brings the file's contracts in line with its current
  imports and reports what changed under `contracts`. It used to move the
  point and keep the imports the last `cube_index_directory` found, so an
  import added by an edit was never an edge: a cycle closed by that edit, or a
  new dependent, stayed invisible to every graph tool until the whole
  directory was indexed again.

### Added — two questions, one call each

An agent asking "did my change make this worse?" had to call `cube_reindex`,
`cube_detect_smells`, `cube_get_debt` and `cube_get_tensions`, read four full
payloads, and remember what the last three said before the edit. Asking "where
do I look first?" took `cube_analyze_graph`, `cube_get_debt` and
`cube_detect_smells` and a join done by hand.

- `cube_review_changes(paths | base, project, limit)` reads the stored snapshot
  for each changed file, reindexes it the way `cube_reindex` does, reruns the
  analysis and returns only the differences, under a verdict:
  **`worse`** for a new or escalated high/critical smell, a tension opened by
  the reindex, or a debt grade drop; **`unknown`** when there was no earlier
  snapshot to compare against (it is never reported as `ok`); **`ok`**
  otherwise. `base` takes a git ref and reviews what the branch changed plus
  the working tree; it reaches git as one element of an argument list after
  `--end-of-options`, and a value starting with `-` is refused before git runs.
- `cube_hotspots(project, limit, churn, refresh)` ranks a project's files by
  `100 * (0.40*central + 0.30*debt + 0.30*smells)` from the stored snapshot and
  says how old that snapshot is. With no snapshot it says so and names the call
  that produces one; it runs the analysis only with `refresh=True`. Churn walks
  git history, so it is opt-in and bounded to the top candidates.

What each one costs is in the payload rather than implied. Smell detection has
no per-file form — it is a pass over every indexed file in the database — so
`cube_review_changes` runs the whole pass and replaces the whole snapshot,
which leaves it current for every file rather than for the reviewed ones only.
Debt is recomputed for the reviewed files alone; every other row keeps the
`debt_computed_at` of the pass that wrote it. `scope` reports exactly that.

### Added — contracts can follow a reindex (inside `cube_review_changes` only)

`reindex_file` moves the point and leaves the contracts as the last
`index_directory` found them. An import added since then did not exist in the
graph, so the cycle it closed, or the dependent it added, was invisible to
every analysis until the directory was indexed again.
`DeltaCodeCube.refresh_contracts_for_file` writes the difference: new imports
are inserted, removed ones deleted, and a contract that still holds is left
untouched — re-saving it would `INSERT OR REPLACE`, and with foreign keys on
that deletes the old row first, cascading away its tensions and resetting its
baseline. `cube_review_changes` calls it for every file it reviews.
**`cube_reindex` itself is unchanged and still does not refresh contracts.**

### Added — an empty smell table can say whether it was ever filled

`code_smells` with no rows meant either "the detector found nothing" or "the
detector never ran", and nothing told them apart. Every smell pass now records
`smells_computed_at` (and `smells_count`) in a new `snapshot_meta` table, in
the same transaction as the replace. A database last analysed by an older build
falls back to the newest `detected_at`.

### Added — a read contract, and a version to check it against

`docs/snapshot-contract.md` states what a tool reading the database directly
may rely on: where the file is, which columns of `code_points`, `file_metrics`
and `code_smells` are promised, which timestamps say how fresh a row is (two
formats are in use — UTC with offset for the snapshot, naive local time for
`code_points`), and what must not be assumed. `snapshot_meta.contract_version`
is `1`; it is bumped only when a promise in that document changes. The table is
created by the schema like every other, so an existing database gains it the
next time a server opens it.

### Added — per-file debt without a pass per file

`calculate_files_debt(conn, paths, smells=None)` scores a chosen set of files
with the shared clone, smell and tension inputs computed once, and accepts the
result of a smell pass that has already run instead of running a second one.

### Not changed

No existing tool changed its signature or payload. No existing table or column
changed.

## [0.4.0] — 2026-09-21

### Added — the analysis outlives the process that computed it

Smells, debt and centrality were derived and discarded. Each one was recomputed
from `code_points` and `contracts` on every call, returned to whoever asked,
and never written down — so anything else holding this database file could read
what had been indexed and nothing at all about what the analysis concluded. The
verdict was reachable only by *being* delta-cube, which a tool that cannot call
another MCP server is not. That is not a small gap for a database that is
machine-wide by design: the whole reason it lives at a fixed path is that other
things are meant to read it.

Two tables now hold the latest result:

- `code_smells` — one row per finding, with its type, severity, description,
  suggestion and the detector's own metrics.
- `file_metrics` — one row per file carrying both debt (score, grade, the
  breakdown) and centrality (in/out degree, PageRank, hub, authority,
  betweenness), with **separate timestamps** for the two halves, because they
  are written by separate passes and a row whose debt is fresh and whose
  centrality is a week old has to be able to say so.

They hold a snapshot and never a history. An analysis is a statement about the
tree as it is now, so each smell run replaces the previous one wholesale rather
than appending — a snapshot that accumulates looks populated while describing a
tree that no longer exists, and a smell someone fixed keeps being reported. The
per-file metrics upsert instead of replacing, so running one pass cannot
silently drop the other pass's columns out of a row that still looks complete.

Persistence is wired at the module-level entry points the MCP tools call
(`detect_code_smells`, `get_smell_summary`, `calculate_technical_debt`,
`analyze_dependency_graph`), not inside the detectors, so which tool a caller
reached for cannot decide whether the snapshot is fresh. `calculate_technical_debt`
stores before `summary_only` drops `all_files`: the snapshot covers every file
whether or not this caller wanted to read them, and `analyze_dependency_graph`
stores from the graph's nodes rather than its result, because the result
carries only the top N per metric and a snapshot of the top ten is not one.

### Added — `code_points.project`, and the question it makes askable

Every row was keyed by an absolute path, and nothing recorded which project the
path belonged to. In a machine-wide database that made "the smells in this
repository" a prefix match each caller had to build itself, and "which projects
are in here" a question with no answer at all.

`project` is resolved at index time as the nearest ancestor holding a VCS
marker — `.git`, `.hg`, `.svn` — which is how every other tool on the machine
identifies a repository, and the nearest one wins so a checkout inside a
checkout is its own project. A file under no repository gets `NULL` rather than
a guess: a column that invented a root for a scratch file would make every
scoped query quietly wrong instead of quietly empty. Resolution is cached per
directory, never raises, and is arrived at through
`_ADDED_COLUMNS`, so a database created before this release gains the column
rather than being read for one it does not have.

`cube_list_projects` is the tool that asks. Rows written before the column
existed report under a null project rather than being dropped, because they are
still in `code_points` and omitting them would make the counts disagree with
`cube_get_stats`.

### Not changed

The GitHub repository *description* still says 63D where the code, the README
and the schema say 86D. It is a settings field rather than a file, so it cannot
be fixed from a commit.

## [0.3.0] — 2026-09-20

### Behaviour change — a point of the wrong length is refused, not padded

`CodePoint._normalize_vectors` zero-padded the shorter of two vectors so they
could be compared. A vector of the wrong length is not a short vector: it is a
row written by a different build of the feature extractor, and the count has
moved in this repo's own history — the schema comments described 50 lexical and
8 structural floats while the code wrote 65 and 16. Padding reads as "this file
has none of those features" when the truth is that nobody measured them, so
every distance across that boundary came back plausible and wrong, with nothing
raised and nothing logged. It is the same defect the contract metric had one
release ago, one layer down: two things that are not comparable, compared
anyway, producing a number a caller acts on.

It now raises `DimensionMismatch`, naming both sizes and the remedy
(`cube_index_directory`). `_cosine_distance` carried a second copy of the
padding and now goes through the same rule, because fixing one would have left
the axis comparisons still padding.

**Scans skip rather than fail.** `find_similar` and `find_by_criteria` walk
every point in the database, which is machine-wide and has no project column,
so one stale row left by an unrelated repo would otherwise take the whole query
down for every project on the box. They skip what they cannot compare, count
it, and `cube_find_similar` reports the count and the remedy in its result — a
partial answer that says it is partial. Pairwise calls still raise: there the
caller named two files, and an error beats a wrong number.

### Fixed — a tension no longer reports the wrong direction

`tension_magnitude` is `|current - baseline|`, which says how far a callee
moved and not which way. `get_tensions` reconstructed the current distance as
`baseline + magnitude`, so a change that pulled two files *together* was
reported as having pushed them apart, by twice the real amount — the best kind
of refactor read back as the worst kind of tension.

`tensions` gains a `current_distance` column, written at detection. It is
nullable and `Tension.current_distance` is now `float | None`: a row recorded
before the column existed reports `None` rather than a number nobody measured.
Severity is unaffected, deriving from the magnitude and the baseline, which
were always stored correctly.

### Added — additive schema migrations

The schema is applied with `executescript` over `CREATE TABLE IF NOT EXISTS`,
which never revisits a table that already exists, so a column added later only
ever reached databases created after it. Every older install would keep being
read for a column it does not have — the failure `prune_stale_files` already
shipped once, against `contracts.file_a` and `file_b`, columns the schema never
had. `db/database.py` now applies declared columns additively and idempotently
on open, checked against `PRAGMA table_info` rather than a `user_version`
counter that can drift from the table it describes.

### Fixed — the CI workflow had never run a test

Two failures stacked, and the first hid the second. `astral-sh/setup-uv` was
configured with `enable-cache: true`, whose default key globs `**/uv.lock`;
this repo commits no lockfile, so the *setup* step failed on every run the
workflow has ever had, before anything was installed. Behind it,
`uv pip install --system` was paired with `uv python install`, which downloads
a managed interpreter without making it the system one — so the install would
not have worked either. The cache now keys on `pyproject.toml`, and
`actions/setup-python` provides the interpreter, which is the pairing uv
documents for CI.

### Fixed — the lint rule set is the repo's choice again

`ruff>=0.6.0` with no `select` means the rule set is whatever the installed
ruff calls default, and that moved: 0.16.8 enables 415 rules and reported 114
findings against a tree that was clean when it was written. Nobody chose that
set; a linter upgrade did. `[tool.ruff.lint] select` now pins the four families
that are ruff's long-standing default, the same four the sibling repo pins,
with the excluded families and the reason for each written down — `BLE001`
because an MCP handler that raises takes the server down mid-session, `DTZ`
because every stored timestamp is a naive local string and half a migration is
worse than none, `S` because subprocess and file-reader findings deserve an
audit rather than a sweep. 45 findings under that set, all fixed; 42 of them by
`--fix`.

One was left deliberately: `_extract_coupling_metrics` computed a `loc` it
never used, which reads like an oversight. Normalising by file size instead of
the fixed constants around it would move every point already stored and
invalidate every baseline recorded against them — a reindex of every repo, not
a tidy-up. The dead line is gone and the reason is in its place.

### Fixed — the description said 63D

`pyproject.toml` still claimed 63 dimensions after the README, the skill and
the schema comments were corrected. The GitHub repository description says it
too and is not in this diff.

### Tests

21 before this line of work, 27 after the metric fix, **38 now**: the
dimension refusal and its scan-level skip, the tension direction, the null
`current_distance` of a legacy row, and the migration against a database built
without the column.

## [0.2.0] — 2026-09-19

### Behaviour change — a tension is measured on one scale

A contract's `baseline_distance` was Euclidean over the raw 86-D position and
`TensionDetector` measured the current distance as cosine. `tension_percent`
is the ratio of the two, so it compared two scales, and a callee that had not
moved could still cross the 15% threshold. Both sides now go through
`contracts.contract_distance` (cosine — the lexical two thirds of the position
are TF-IDF, and `CodePoint.distance_to` already defaulted to it).

Baselines recorded by an earlier build are Euclidean and do not compare with
the new current distance. Re-run `cube_index_directory` on each indexed repo to
record contracts again; tensions detected before that are not meaningful.

### Fixed — the documentation described an older cube

README, the skill and the schema comments said 63 dimensions and 35 tools. The
code has been 86 (65 lexical + 16 structural + 5 semantic) and 36 for some time.
`__version__` said 1.0.0 while `pyproject.toml` said 0.1.0; both now say 0.2.0.

### Added — tests for Delta and Tension

`tests/test_tension.py` pins the metric, the zero-movement case, a real move,
the save/read round trip, and the adaptive threshold (mean + 2σ over the last
20 movements, clamped to [0.05, 0.50], default below 3 samples). Before this
the suite covered pruning and payload caps only.

### Known

The database is one per machine (`$DCC_DATA_DIR/dcc.db`, default
`~/.local/share/jig/dcc.db`) with no project column; a reader scopes by
`file_path` prefix. Smells, debt and centrality are computed per call and never
persisted. `get_tensions` reconstructs `current_distance` as
`baseline + magnitude`, which is only right when the distance grew.
