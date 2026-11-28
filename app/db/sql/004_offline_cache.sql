-- Beacon Media runtime settings and offline episode cache tables

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_text TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cached_episodes (
    cache_id TEXT PRIMARY KEY,
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    episode_id TEXT NOT NULL UNIQUE,
    season_number INTEGER NOT NULL DEFAULT 1,
    episode_number INTEGER NOT NULL DEFAULT 1,
    voiceover TEXT,
    file_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'DOWNLOADING', 'READY', 'ERROR')),
    error_message TEXT,
    watched_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (title_id, episode_id) REFERENCES episodes(title_id, episode_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cached_episodes_title
    ON cached_episodes(title_id, season_number, episode_number);

CREATE INDEX IF NOT EXISTS idx_cached_episodes_status
    ON cached_episodes(status, watched_at);
