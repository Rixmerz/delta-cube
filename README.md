# Delta Cube

Multi-dimensional code indexing — represent code as points in **86D feature space** (lexical, structural, semantic) for similarity search, impact analysis, and change detection.

> Originally `DeltaCodeCube` (DCC). The previous standalone repo was abandoned and the code lived inside [jig](https://github.com/Rixmerz/jig) and AgentCockpit. This repo is the extracted, standalone successor.

## What it does

Delta Cube indexes a codebase and places every file as a point in a high-dimensional feature space. From that representation it derives:

- **Similarity & clones** — find files that look alike (lexical, structural, or semantic axes); detect duplicates with Winnowing fingerprinting.
- **Contracts & tensions** — track import/dependency relationships and flag when a change moves a file too far from its dependents (a *tension*).
- **Deltas** — every reindex records the movement of a file in 86D space, with breakdown by axis.
- **Centrality** — PageRank, hub/authority, betweenness over the dependency graph.
- **Smells** — god files, orphans, circular deps, feature envy, hub overload, unstable interfaces, dead code candidates.
- **Refactoring suggestions** — split / merge / move / extract / stabilize / remove / decouple, with steps and supporting metrics.
- **Technical debt** — composite score (0–100) with grades A–F.
- **Drift detection** — semantic, contract, and temporal drift across modules.
- **Wave simulation** — propagate the impact of a change through dependents with attenuation.
- **Visualizations** — interactive HTML for architecture diagram, dependency matrix, heatmap, timeline, and a 3D scatter of the cube.

Smells, debt and centrality are **written back into the database** as a snapshot of the latest run, so a tool that only holds the file can read the verdict without running Delta Cube. The database is machine-wide, and `code_points.project` records which repository each file came from — `cube_list_projects` says what is in there and how much of it.

Two tools answer a whole question in one compact call, so an agent does not have to chain four and read their full payloads:

- **`cube_review_changes(paths=[...])`** or **`(base="main", project=...)`** — after an edit. Reindexes the changed files and returns only what got worse: new or escalated smells, new tensions, debt before→after. `verdict` is `worse` for a new/escalated high or critical smell, a new tension or a debt grade drop; `unknown` when there was no earlier snapshot to compare against; `ok` otherwise.
- **`cube_hotspots(project=...)`** — on first contact with a repository. The top N files by a documented score over centrality, debt and smells (git churn is opt-in), read from the stored snapshot, with how old that snapshot is. It never runs the analysis unless `refresh=True`, which is also the only call needed on a project never indexed (it indexes first). `project` is the indexed project's name or its absolute path (here and in `cube_review_changes`). Generated and vendored directories (`migrations`, `alembic`, `node_modules`, `vendor`, `dist`, `build`, `__generated__`) are skipped and counted in `excluded_generated`; `include_generated=True` ranks them. Test files are skipped too (`excluded_tests`; `include_tests=True` ranks them), and `package-info.java` counts as non-code. `path="django/forms"` ranks only the files under that directory, with the scores they have repo-wide.

The tables another tool may read directly, and what it must not assume about them, are in [docs/snapshot-contract.md](docs/snapshot-contract.md).

## Install

```bash
pip install delta-cube
# or with uv
uv tool install delta-cube
```

Run the MCP server:

```bash
delta-cube
# or
python -m delta_cube
# or
uvx delta-cube
```

## Use as an MCP server

Add to your MCP client config (Claude Code, Cursor, etc.):

```json
{
  "mcpServers": {
    "delta-cube": {
      "command": "uvx",
      "args": ["delta-cube"]
    }
  }
}
```

## Use as a Claude Code plugin

The `plugin/` directory is a Claude Code plugin: it declares this server
(`uvx delta-cube@<version>`, pinned to the package version) and ships a skill
that tells an agent which single call answers which question. List it in a
plugin marketplace with source `git-subdir`, path `plugin`. See
[plugin/README.md](plugin/README.md).

## Tools (selection)

| Group | Tools |
|-------|-------|
| One-call answers | `cube_review_changes` (did this change leave these files worse? `ok` / `worse` / `unknown`), `cube_hotspots` (the few files that matter most and are in the worst shape) |
| Indexing | `cube_index_file`, `cube_index_directory`, `cube_reindex`, `cube_prune_stale` |
| Position & similarity | `cube_get_position`, `cube_find_similar`, `cube_compare`, `cube_search_by_domain`, `cube_find_by_criteria` |
| Contracts | `cube_get_contracts`, `cube_get_contract_stats` |
| Deltas & tensions | `cube_get_deltas`, `cube_get_tensions`, `cube_resolve_tension`, `cube_suggest_fix` |
| Analysis | `cube_analyze_graph`, `cube_get_centrality`, `cube_detect_smells`, `cube_cluster_files`, `cube_get_suggestions`, `cube_detect_clones`, `cube_get_debt`, `cube_analyze_surface`, `cube_detect_drift` |
| Impact | `cube_analyze_impact`, `cube_simulate_wave`, `cube_predict_impact` |
| Temporal | `cube_get_temporal` |
| Projects | `cube_list_projects` |
| Visualizations | `cube_export_html`, `cube_export_positions`, `cube_generate_timeline`, `cube_generate_matrix`, `cube_generate_heatmap`, `cube_generate_architecture` |

## Layout

```
src/delta_cube/
├── server.py            # FastMCP entry point
├── __main__.py          # `python -m delta_cube`
├── config.py
├── cube/                # Core engine
│   ├── cube.py, code_point.py, contracts.py
│   ├── delta.py, tension.py, drift.py, waves.py
│   ├── graph.py, smells.py, advisor.py, suggestions.py
│   ├── clones.py, clustering.py, debt.py, surface.py
│   ├── review.py        # cube_review_changes / cube_hotspots
│   ├── features/        # Feature extractors (lexical/structural/semantic/temporal)
│   └── visualizations/  # HTML generators
├── db/                  # SQLite persistence
│   ├── schema.py, database.py
│   ├── analysis_store.py # smell/debt/centrality snapshots
│   └── projects.py      # which repository a path belongs to
├── tools/               # MCP tool registrations
├── utils/
└── visualization/
docs/
├── agent.md             # Agent guide
├── snapshot-contract.md # What a read-only reader of the database may rely on
└── skill/               # Claude Code skill
tests/
```

## Development

```bash
git clone https://github.com/Rixmerz/delta-cube
cd delta-cube
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
pytest
```

## License

MIT — see [LICENSE](LICENSE).
