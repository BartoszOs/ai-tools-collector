-- AI Tools Collector — schemat bazy SQLite.
-- Pola list (use_cases, tech_stack, tags) są zapisane jako tablice JSON w TEXT.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS tools (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_url        TEXT NOT NULL UNIQUE,
    slug                 TEXT NOT NULL UNIQUE,
    name                 TEXT NOT NULL,
    category             TEXT,
    summary_short        TEXT,
    description_detailed TEXT,
    use_cases            TEXT NOT NULL DEFAULT '[]',
    tech_stack           TEXT NOT NULL DEFAULT '[]',
    deployment_type      TEXT,
    tags                 TEXT NOT NULL DEFAULT '[]',
    github_stars         INTEGER,
    github_last_push     TEXT,
    -- active | alternative (w bazie jest lepszy odpowiednik) | archived
    status               TEXT NOT NULL DEFAULT 'active',
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_tools_category ON tools(category);
CREATE INDEX IF NOT EXISTS idx_tools_status ON tools(status);

CREATE TABLE IF NOT EXISTS sources (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_url      TEXT NOT NULL UNIQUE,
    platform        TEXT NOT NULL,
    title           TEXT,
    author_handle   TEXT,
    raw_description TEXT,
    transcript      TEXT,
    processed_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS tool_sources (
    tool_id           INTEGER NOT NULL REFERENCES tools(id) ON DELETE CASCADE,
    source_id         INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    extracted_context TEXT,
    found_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (tool_id, source_id)
);

CREATE TABLE IF NOT EXISTS tool_links (
    tool_id   INTEGER NOT NULL REFERENCES tools(id) ON DELETE CASCADE,
    url       TEXT NOT NULL,
    -- github | homepage | docs | source | other
    link_type TEXT NOT NULL DEFAULT 'other',
    PRIMARY KEY (tool_id, url)
);

CREATE TABLE IF NOT EXISTS ingest_queue (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    url                 TEXT NOT NULL,
    chat_id             INTEGER,
    reply_to_message_id INTEGER,
    -- pending | processing | done | failed
    status              TEXT NOT NULL DEFAULT 'pending',
    attempts            INTEGER NOT NULL DEFAULT 0,
    error_message       TEXT,
    result_summary      TEXT,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    started_at          TEXT,
    finished_at         TEXT,
    next_attempt_at     TEXT,
    transient_retries   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_queue_status ON ingest_queue(status, id);
