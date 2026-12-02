"""Database schema definition for DeltaCodeCube."""

#: Version of the read contract in docs/snapshot-contract.md. Bump it only when
#: a promise that document makes changes; adding a column or a table does not.
SNAPSHOT_CONTRACT_VERSION = 1

SCHEMA_SQL = """
-- =============================================================================
-- DeltaCodeCube Tables
-- =============================================================================

-- Code points: Representation of code files in 86D feature space
CREATE TABLE IF NOT EXISTS code_points (
    id TEXT PRIMARY KEY,
    file_path TEXT NOT NULL UNIQUE,
    function_name TEXT,

    -- Features stored as JSON arrays
    lexical_features TEXT NOT NULL,      -- JSON array [65 floats]
    structural_features TEXT NOT NULL,   -- JSON array [16 floats]
    semantic_features TEXT NOT NULL,     -- JSON array [5 floats]

    -- Metadata
    content_hash TEXT NOT NULL,
    line_count INTEGER NOT NULL DEFAULT 0,
    dominant_domain TEXT,

    -- The repository root this file sits under, resolved at index time. The
    -- database is machine-wide, so without this the only way to ask "which
    -- rows belong to this project" was a prefix match the caller had to build
    -- itself, and "which projects are in here" could not be asked at all.
    -- Nullable: a file under no repository gets NULL rather than a guess, and
    -- so does every row written before this column existed.
    project TEXT,

    -- The branch the project's checkout was on when this row was written: two
    -- branches of one repository hold different code, so a row says what the
    -- file was on that branch. NULL outside git and for rows written before it.
    branch TEXT,

    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

-- Contracts: Dependencies between code points
CREATE TABLE IF NOT EXISTS contracts (
    id TEXT PRIMARY KEY,
    caller_id TEXT NOT NULL REFERENCES code_points(id) ON DELETE CASCADE,
    callee_id TEXT NOT NULL REFERENCES code_points(id) ON DELETE CASCADE,
    contract_type TEXT NOT NULL CHECK (contract_type IN ('import', 'call', 'inherit')),

    baseline_distance REAL NOT NULL,

    created_at TEXT DEFAULT (datetime('now')),

    UNIQUE(caller_id, callee_id)
);

-- Deltas: History of code point movements
CREATE TABLE IF NOT EXISTS deltas (
    id TEXT PRIMARY KEY,
    code_point_id TEXT NOT NULL REFERENCES code_points(id) ON DELETE CASCADE,

    old_position TEXT NOT NULL,          -- JSON array [86 floats]
    new_position TEXT NOT NULL,          -- JSON array [86 floats]

    movement_magnitude REAL NOT NULL,
    lexical_change REAL NOT NULL,
    structural_change REAL NOT NULL,
    semantic_change REAL NOT NULL,
    dominant_change TEXT NOT NULL,

    created_at TEXT DEFAULT (datetime('now'))
);

-- Tensions: Detected contract violations
CREATE TABLE IF NOT EXISTS tensions (
    id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL REFERENCES contracts(id) ON DELETE CASCADE,
    delta_id TEXT NOT NULL REFERENCES deltas(id) ON DELETE CASCADE,

    tension_magnitude REAL NOT NULL,
    -- |current - baseline|, which loses the sign. Readers reconstructed the
    -- current distance as baseline + magnitude, so a change that moved a file
    -- CLOSER to its caller was reported as having moved it away, by twice the
    -- real amount. Nullable because rows written before this column existed
    -- cannot have it, and inventing one is the bug this column fixes.
    current_distance REAL,
    status TEXT NOT NULL DEFAULT 'detected'
        CHECK (status IN ('detected', 'reviewed', 'resolved', 'ignored')),

    suggested_action TEXT,

    created_at TEXT DEFAULT (datetime('now')),
    resolved_at TEXT
);

-- Analysis snapshots
-- =============================================================================
--
-- Smells, debt and centrality are derived: recomputed from code_points and
-- contracts on every call, and until now they existed only inside a running
-- process. Anything else holding this file could read what had been indexed
-- and nothing about what the analysis concluded, so the verdict was reachable
-- only by being delta-cube — which a tool that cannot call another MCP server
-- is not.
--
-- These hold the LATEST result and no history. An analysis is a statement
-- about the tree as it is now; a stale row that looks current is worse than
-- an absent one, so every write replaces the snapshot it supersedes and
-- carries the timestamp that says when it was taken.

-- Code smells: one row per detected smell, replaced wholesale per run
CREATE TABLE IF NOT EXISTS code_smells (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    project TEXT,
    smell_type TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('low', 'medium', 'high', 'critical')),
    description TEXT NOT NULL,
    suggestion TEXT,
    metrics TEXT,                        -- JSON object, as the detector emitted it

    detected_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-file metrics: debt and centrality, upserted per file
--
-- One table rather than two because both are per-file scalars keyed the same
-- way, and a reader almost always wants them together — "this file is central
-- AND carries debt" is the sentence that decides a refactor. They keep
-- separate timestamps because they are computed by separate passes, and a row
-- whose debt is fresh and whose centrality is a week old has to be able to
-- say so.
CREATE TABLE IF NOT EXISTS file_metrics (
    file_path TEXT PRIMARY KEY,
    project TEXT,

    debt_score REAL,
    debt_grade TEXT,
    debt_breakdown TEXT,                 -- JSON object
    debt_computed_at TEXT,

    in_degree INTEGER,
    out_degree INTEGER,
    pagerank REAL,
    hub_score REAL,
    authority_score REAL,
    betweenness REAL,
    centrality_computed_at TEXT
);

-- Snapshot metadata: what a reader needs to know about the snapshot itself
--
-- Two questions the snapshot tables could not answer on their own. Which
-- layout is this -- `contract_version`, documented in docs/snapshot-contract.md
-- and bumped only when something that document promises changes. And whether
-- an empty `code_smells` means "the detector ran and found nothing" or "the
-- detector never ran": `smells_computed_at` is written by every smell pass,
-- including one that found nothing, so the two stop looking the same.
--
-- A key/value table rather than `PRAGMA user_version`: this is not migration
-- bookkeeping (columns are still discovered through `PRAGMA table_info`), it
-- is data about the snapshot, and it has to hold more than one integer.
CREATE TABLE IF NOT EXISTS snapshot_meta (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

INSERT INTO snapshot_meta (key, value) VALUES ('contract_version', '1')
    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
    WHERE snapshot_meta.value IS NOT excluded.value;

-- Performance indexes
CREATE INDEX IF NOT EXISTS idx_code_points_path ON code_points(file_path);
CREATE INDEX IF NOT EXISTS idx_code_points_domain ON code_points(dominant_domain);
CREATE INDEX IF NOT EXISTS idx_contracts_caller ON contracts(caller_id);
CREATE INDEX IF NOT EXISTS idx_contracts_callee ON contracts(callee_id);
CREATE INDEX IF NOT EXISTS idx_deltas_code_point ON deltas(code_point_id);
CREATE INDEX IF NOT EXISTS idx_tensions_status ON tensions(status);
CREATE INDEX IF NOT EXISTS idx_tensions_contract ON tensions(contract_id);
CREATE INDEX IF NOT EXISTS idx_code_points_project ON code_points(project);
CREATE INDEX IF NOT EXISTS idx_code_smells_path ON code_smells(file_path);
CREATE INDEX IF NOT EXISTS idx_code_smells_project ON code_smells(project);
CREATE INDEX IF NOT EXISTS idx_code_smells_severity ON code_smells(severity);
CREATE INDEX IF NOT EXISTS idx_file_metrics_project ON file_metrics(project);
"""
