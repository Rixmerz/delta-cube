# Changelog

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
