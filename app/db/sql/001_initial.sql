-- Beacon Media SQLite Schema v1 (001_initial.sql)
-- Strict WAL mode + foreign keys enforced on every connection.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profiles (
    profile_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    ui_mode TEXT NOT NULL CHECK (ui_mode IN ('senior_tv', 'web_full')),
    allowed_kinds_json TEXT NOT NULL,
    onboarding_completed INTEGER NOT NULL DEFAULT 0,
    onboarding_version TEXT,
    profile_confidence REAL NOT NULL DEFAULT 0.15 CHECK (profile_confidence >= 0.0 AND profile_confidence <= 1.0),
    completed_since_last_survey INTEGER NOT NULL DEFAULT 0,
    content_filters_summary TEXT NOT NULL DEFAULT '',
    remote_config_json TEXT NOT NULL,
    home_version INTEGER NOT NULL DEFAULT 1,
    catalog_version INTEGER NOT NULL DEFAULT 1,
    tv_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    device_name TEXT NOT NULL,
    device_token TEXT NOT NULL UNIQUE,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE RESTRICT,
    hardware_json TEXT NOT NULL DEFAULT '{}',
    client_version TEXT,
    client_capabilities TEXT,
    ws_connected INTEGER NOT NULL DEFAULT 0,
    live_state_json TEXT,
    last_seen_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_devices_profile ON devices(profile_id);

CREATE TABLE IF NOT EXISTS onboarding_submissions (
    submission_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    quiz_version TEXT NOT NULL,
    answers_json TEXT NOT NULL,
    client_timestamp TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profile_stop_filters (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    filter_code TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, filter_code)
);

CREATE TABLE IF NOT EXISTS profile_tag_weights (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    tag_type TEXT NOT NULL CHECK (tag_type IN ('TOPIC', 'PACE', 'FORMAT', 'ORIGIN', 'ERA', 'PERSON')),
    tag_code TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, tag_type, tag_code)
);

CREATE TABLE IF NOT EXISTS profile_voiceover_prefs (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    content_kind TEXT NOT NULL CHECK (content_kind IN ('ALL', 'MOVIE', 'SERIES', 'ANIME', 'DONGHUA', 'DORAMA')),
    studio_name TEXT NOT NULL,
    audio_type TEXT NOT NULL CHECK (audio_type IN ('DUB', 'SUB', 'ORIGINAL')),
    priority_score REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, content_kind, studio_name, audio_type)
);

CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    provider_key TEXT NOT NULL,
    base_url TEXT,
    content_kinds_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 100,
    sync_interval_min INTEGER NOT NULL DEFAULT 240,
    config_json TEXT NOT NULL DEFAULT '{}',
    cookies_status TEXT NOT NULL DEFAULT 'OK' CHECK (cookies_status IN ('OK', 'EXPIRED', 'MISSING')),
    last_sync_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS titles (
    title_id TEXT PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('MOVIE', 'SERIES')),
    content_kind TEXT NOT NULL CHECK (content_kind IN ('MOVIE', 'SERIES', 'ANIME', 'DONGHUA', 'DORAMA')),
    title TEXT NOT NULL,
    original_title TEXT,
    romaji_title TEXT,
    search_text TEXT NOT NULL,
    year INTEGER NOT NULL,
    duration_minutes INTEGER NOT NULL,
    seasons_count INTEGER NOT NULL DEFAULT 0,
    country_label TEXT NOT NULL,
    genres_label TEXT NOT NULL,
    rating REAL NOT NULL DEFAULT 0.0,
    short_tagline TEXT NOT NULL,
    short_description TEXT NOT NULL,
    cast_text TEXT NOT NULL DEFAULT '',
    series_status TEXT NOT NULL DEFAULT 'COMPLETED' CHECK (series_status IN ('RELEASED', 'ONGOING', 'COMPLETED', 'ANNOUNCED')),
    air_day_of_week INTEGER,
    next_episode_at TEXT,
    poster_url TEXT,
    backdrop_url TEXT,
    poster_source_url TEXT,
    backdrop_source_url TEXT,
    is_calibration_blitz INTEGER NOT NULL DEFAULT 0,
    blitz_short_line TEXT,
    source_id TEXT NOT NULL REFERENCES sources(source_id) ON DELETE RESTRICT,
    external_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source_id, external_id)
);
CREATE INDEX IF NOT EXISTS idx_titles_kind_year ON titles(content_kind, year DESC);
CREATE INDEX IF NOT EXISTS idx_titles_status ON titles(series_status);
CREATE INDEX IF NOT EXISTS idx_titles_rating ON titles(rating DESC);

CREATE TABLE IF NOT EXISTS title_tags (
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    tag_type TEXT NOT NULL CHECK (tag_type IN ('TOPIC', 'PACE', 'FORMAT', 'ORIGIN', 'ERA', 'STOP_FLAG', 'PERSON')),
    tag_code TEXT NOT NULL,
    PRIMARY KEY (title_id, tag_type, tag_code)
);
CREATE INDEX IF NOT EXISTS idx_title_tags_lookup ON title_tags(tag_type, tag_code, title_id);

CREATE TABLE IF NOT EXISTS episodes (
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    episode_id TEXT NOT NULL CHECK (length(episode_id) > 0),
    season_number INTEGER NOT NULL DEFAULT 0,
    episode_number INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    subtitle TEXT,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    intro_start_sec INTEGER,
    intro_end_sec INTEGER,
    credits_start_sec INTEGER,
    air_date TEXT,
    external_episode_id TEXT NOT NULL,
    available_audio_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (title_id, episode_id),
    UNIQUE (title_id, season_number, episode_number)
);

CREATE TABLE IF NOT EXISTS stream_cache (
    stream_id TEXT PRIMARY KEY,
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    episode_id TEXT NOT NULL CHECK (length(episode_id) > 0),
    profile_id TEXT REFERENCES profiles(profile_id) ON DELETE SET NULL,
    source_id TEXT NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    external_episode_id TEXT NOT NULL,
    audio_label TEXT NOT NULL,
    studio_name TEXT NOT NULL,
    audio_type TEXT NOT NULL DEFAULT 'DUB',
    format TEXT NOT NULL DEFAULT 'HLS',
    resolution_height INTEGER NOT NULL,
    upstream_url TEXT NOT NULL,
    fallback_upstream_url TEXT,
    upstream_headers_json TEXT NOT NULL DEFAULT '{}',
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stream_cache_expires ON stream_cache(expires_at);

CREATE TABLE IF NOT EXISTS watch_progress (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    episode_id TEXT NOT NULL CHECK (length(episode_id) > 0),
    season_number INTEGER NOT NULL DEFAULT 0,
    episode_number INTEGER NOT NULL DEFAULT 0,
    position_sec INTEGER NOT NULL DEFAULT 0,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    is_completed INTEGER NOT NULL DEFAULT 0,
    is_rewatch INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'TV_CLIENT' CHECK (source IN ('TV_CLIENT', 'WEB_CLIENT', 'CURATOR_ADMIN')),
    updated_at TEXT NOT NULL,
    server_received_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, title_id, episode_id),
    FOREIGN KEY (title_id, episode_id) REFERENCES episodes(title_id, episode_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_progress_profile_updated ON watch_progress(profile_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS profile_title_state (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    watch_state TEXT NOT NULL DEFAULT 'UNWATCHED'
        CHECK (watch_state IN ('UNWATCHED', 'IN_PROGRESS', 'WATCHED', 'WAITING_NEW_SEASON', 'NEW_EPISODE_AVAILABLE', 'DROPPED', 'HIDDEN')),
    web_list_status TEXT NOT NULL DEFAULT 'NONE'
        CHECK (web_list_status IN ('NONE', 'WATCHING', 'PLANNED', 'COMPLETED', 'ON_HOLD', 'DROPPED')),
    current_episode_id TEXT,
    new_episode_id TEXT,
    user_rating TEXT CHECK (user_rating IN ('LIKED', 'DISLIKED', 'NEUTRAL') OR user_rating IS NULL),
    want_to_watch_boost REAL NOT NULL DEFAULT 0.0,
    dismissed_until TEXT,
    completed_at TEXT,
    last_watched_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, title_id)
);
CREATE INDEX IF NOT EXISTS idx_pts_profile_state ON profile_title_state(profile_id, watch_state, updated_at DESC);

CREATE TABLE IF NOT EXISTS pinned_items (
    pin_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    badge_text TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pins_profile_active ON pinned_items(profile_id, is_active, expires_at DESC);

CREATE TABLE IF NOT EXISTS survey_responses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    trigger TEXT NOT NULL CHECK (trigger IN ('MOVIE_END', 'SEASON_END', 'SERIES_END', 'CURATOR_MARK')),
    step1_choice TEXT NOT NULL CHECK (step1_choice IN ('LIKED', 'DISLIKED', 'SKIPPED')),
    step2_reason_code TEXT,
    studio_name TEXT,
    auto_dismissed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_survey_profile_created ON survey_responses(profile_id, created_at DESC);

CREATE TABLE IF NOT EXISTS processed_events (
    event_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    processed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_processed_events_at ON processed_events(processed_at);

CREATE TABLE IF NOT EXISTS device_commands (
    command_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    command_type TEXT NOT NULL CHECK (command_type IN ('REMOTE_PLAY', 'PIN_TO_TOP', 'SYNC_NOW')),
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'SENT', 'EXECUTED', 'REJECTED', 'DEFERRED', 'EXPIRED')),
    ack_reason TEXT,
    issued_at TEXT NOT NULL,
    expires_at TEXT,
    acked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_commands_device_status ON device_commands(device_id, status, issued_at DESC);

CREATE TABLE IF NOT EXISTS playback_diagnostics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('PLAYBACK_RECOVERY', 'PLAYBACK_ERROR')),
    title_id TEXT,
    episode_id TEXT,
    reason_or_code TEXT,
    http_status INTEGER,
    attempt INTEGER,
    resolution_height INTEGER,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_diag_created ON playback_diagnostics(created_at DESC);

CREATE TABLE IF NOT EXISTS tv_playlists (
    playlist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('URL', 'UPLOAD')),
    source_url TEXT,
    epg_url TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    sync_interval_min INTEGER NOT NULL DEFAULT 360,
    last_sync_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tv_categories (
    category_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tv_channels (
    channel_id TEXT PRIMARY KEY,
    playlist_id TEXT REFERENCES tv_playlists(playlist_id) ON DELETE SET NULL,
    number INTEGER NOT NULL,
    name TEXT NOT NULL,
    tvg_id TEXT,
    category_id TEXT NOT NULL REFERENCES tv_categories(category_id) ON DELETE RESTRICT,
    logo_source_url TEXT,
    logo_url TEXT,
    stream_url_upstream TEXT NOT NULL,
    fallback_url_upstream TEXT,
    use_proxy INTEGER NOT NULL DEFAULT 1,
    http_headers_json TEXT NOT NULL DEFAULT '{}',
    current_program TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tv_channels_cat ON tv_channels(category_id, sort_order, number);

CREATE TABLE IF NOT EXISTS tv_channel_stats (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    channel_id TEXT NOT NULL REFERENCES tv_channels(channel_id) ON DELETE CASCADE,
    total_watched_sec INTEGER NOT NULL DEFAULT 0,
    watch_count INTEGER NOT NULL DEFAULT 0,
    last_watched_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, channel_id)
);

CREATE TABLE IF NOT EXISTS media_cache_entries (
    rel_path TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('poster', 'backdrop', 'channel')),
    source_url TEXT,
    content_hash TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    last_accessed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_lru ON media_cache_entries(last_accessed_at ASC);
