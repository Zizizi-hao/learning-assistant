PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    started_at TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_session ON sessions ((1))
    WHERE state IN ('recording', 'stopping');

CREATE TABLE IF NOT EXISTS segments (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS segment_position ON segments (session_id, start_ms, id);

CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS gap_position ON gaps (session_id, start_ms, id);

CREATE TABLE IF NOT EXISTS captures (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    at_ms INTEGER,
    state TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS capture_position ON captures (session_id, at_ms, id);
CREATE UNIQUE INDEX IF NOT EXISTS active_capture ON captures ((1)) WHERE state = 'selecting';

CREATE TABLE IF NOT EXISTS auto_capture_region (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notes (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wiki_target (
    id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    node_token TEXT NOT NULL,
    current INTEGER NOT NULL CHECK (current IN (0, 1)),
    payload TEXT NOT NULL,
    UNIQUE (space_id, node_token)
);
CREATE UNIQUE INDEX IF NOT EXISTS current_target ON wiki_target (current) WHERE current = 1;

CREATE TABLE IF NOT EXISTS syncs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL REFERENCES wiki_target(id),
    note_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    document_id TEXT,
    create_url TEXT,
    create_warnings INTEGER NOT NULL DEFAULT 0,
    whiteboard_token TEXT,
    payload TEXT NOT NULL,
    UNIQUE (session_id, target_id, note_hash)
);

CREATE TABLE IF NOT EXISTS events (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (session_id, seq)
);

CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    status INTEGER NOT NULL,
    response TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idempotency_expiry ON idempotency (created_at);
