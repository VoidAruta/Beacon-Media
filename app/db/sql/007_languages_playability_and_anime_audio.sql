-- 007: Language filtering, playability verification status, release dates, and anime original audio preference.

ALTER TABLE titles ADD COLUMN original_language TEXT;
ALTER TABLE titles ADD COLUMN release_date TEXT;
ALTER TABLE titles ADD COLUMN vote_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE titles ADD COLUMN popularity REAL NOT NULL DEFAULT 0.0;
ALTER TABLE titles ADD COLUMN playable_status TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE titles ADD COLUMN playable_checked_at TEXT;

CREATE INDEX IF NOT EXISTS idx_titles_playable
    ON titles(playable_status, series_status, year);

CREATE INDEX IF NOT EXISTS idx_titles_orig_lang
    ON titles(original_language);

ALTER TABLE profiles ADD COLUMN preferred_languages_json TEXT NOT NULL DEFAULT '["ru","en","ja","ko","fr","de","es","it"]';
ALTER TABLE profiles ADD COLUMN require_ru_en_metadata INTEGER NOT NULL DEFAULT 0;
ALTER TABLE profiles ADD COLUMN prefer_anime_original_no_subs INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
