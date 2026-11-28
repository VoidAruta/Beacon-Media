-- Beacon Media 005: Hybrid 3-tier library (FTS5), split catalog/stream priorities, cross-ID matching metadata & harvester state

ALTER TABLE title_external_ids ADD COLUMN mal_id INTEGER;
ALTER TABLE title_external_ids ADD COLUMN match_source TEXT;
ALTER TABLE title_external_ids ADD COLUMN match_label TEXT;
ALTER TABLE title_external_ids ADD COLUMN match_confidence REAL;

CREATE INDEX IF NOT EXISTS idx_ext_ids_mal ON title_external_ids(mal_id);

ALTER TABLE sources ADD COLUMN catalog_priority INTEGER;
ALTER TABLE sources ADD COLUMN stream_priority INTEGER;

UPDATE sources
SET catalog_priority = COALESCE(catalog_priority, priority),
    stream_priority = COALESCE(stream_priority, priority);

CREATE VIRTUAL TABLE IF NOT EXISTS titles_fts USING fts5(
    title_id UNINDEXED,
    title,
    original_title,
    romaji_title,
    tokenize='unicode61 remove_diacritics 2'
);

DELETE FROM titles_fts;
INSERT INTO titles_fts (title_id, title, original_title, romaji_title)
SELECT title_id,
       COALESCE(title, ''),
       COALESCE(original_title, ''),
       COALESCE(romaji_title, '')
FROM titles;

CREATE TRIGGER IF NOT EXISTS trg_titles_fts_ai
AFTER INSERT ON titles
BEGIN
    DELETE FROM titles_fts WHERE title_id = NEW.title_id;
    INSERT INTO titles_fts (title_id, title, original_title, romaji_title)
    VALUES (
        NEW.title_id,
        COALESCE(NEW.title, ''),
        COALESCE(NEW.original_title, ''),
        COALESCE(NEW.romaji_title, '')
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_titles_fts_au
AFTER UPDATE OF title, original_title, romaji_title ON titles
BEGIN
    DELETE FROM titles_fts WHERE title_id = OLD.title_id;
    INSERT INTO titles_fts (title_id, title, original_title, romaji_title)
    VALUES (
        NEW.title_id,
        COALESCE(NEW.title, ''),
        COALESCE(NEW.original_title, ''),
        COALESCE(NEW.romaji_title, '')
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_titles_fts_ad
AFTER DELETE ON titles
BEGIN
    DELETE FROM titles_fts WHERE title_id = OLD.title_id;
END;

CREATE TABLE IF NOT EXISTS harvester_state (
    scope_key TEXT PRIMARY KEY,
    current_wave TEXT NOT NULL DEFAULT 'FRESH',
    current_year INTEGER NOT NULL DEFAULT 2026,
    current_page INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'IDLE',
    updated_at TEXT NOT NULL
);
