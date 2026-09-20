# Changelog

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
