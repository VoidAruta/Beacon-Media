-- 008: Proxy profiles, per-source split-routing fields, and fast composite catalog index.

CREATE TABLE IF NOT EXISTS proxy_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    proxy_url TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_proxy_profiles_default
    ON proxy_profiles(is_default DESC, created_at ASC);

ALTER TABLE sources
    ADD COLUMN proxy_mode TEXT NOT NULL DEFAULT 'direct'
    CHECK (proxy_mode IN ('direct', 'proxy', 'auto_fallback'));

ALTER TABLE sources
    ADD COLUMN proxy_profile_id TEXT REFERENCES proxy_profiles(id) ON DELETE SET NULL;

ALTER TABLE sources
    ADD COLUMN proxy_media INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_titles_catalog_fast
    ON titles(content_kind, playable_status, original_language, year DESC);
