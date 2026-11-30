"""Versioned SQLite migration runner and default profiles bootstrapper."""
from __future__ import annotations

import json
from pathlib import Path

from app.core.config import default_remote_config
from app.core.time_utils import now_iso
from app.db.connection import Database


SQL_DIR = Path(__file__).resolve().parent / "sql"


async def ensure_app_settings_schema(db: Database) -> None:
    """Ensure app_settings supports both value_text and value_json with defaults."""
    cols_info = await db.fetchall("PRAGMA table_info(app_settings)")
    if not cols_info:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value_text TEXT NOT NULL DEFAULT '',
                value_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
    else:
        cols = {str(r["name"]): r for r in cols_info}
        needs_rebuild = (
            "value_text" not in cols
            or "value_json" not in cols
            or "updated_at" not in cols
            or (int(cols["value_text"]["notnull"] or 0) == 1 and cols["value_text"]["dflt_value"] is None)
            or (int(cols["value_json"]["notnull"] or 0) == 1 and cols["value_json"]["dflt_value"] is None)
        )
        if needs_rebuild:
            vt_expr = "COALESCE(value_text, '')" if "value_text" in cols else "''"
            vj_expr = "COALESCE(value_json, '{}')" if "value_json" in cols else "'{}'"
            ua_expr = "COALESCE(updated_at, '')" if "updated_at" in cols else "''"
            async with db.transaction() as conn:
                await conn.execute("DROP TABLE IF EXISTS app_settings__migrating")
                await conn.execute(
                    """
                    CREATE TABLE app_settings__migrating (
                        key TEXT PRIMARY KEY,
                        value_text TEXT NOT NULL DEFAULT '',
                        value_json TEXT NOT NULL DEFAULT '{}',
                        updated_at TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                await conn.execute(
                    f"""
                    INSERT OR REPLACE INTO app_settings__migrating (key, value_text, value_json, updated_at)
                    SELECT key, {vt_expr}, {vj_expr}, {ua_expr}
                    FROM app_settings
                    """
                )
                await conn.execute("DROP TABLE app_settings")
                await conn.execute("ALTER TABLE app_settings__migrating RENAME TO app_settings")

    prof_info = await db.fetchall("PRAGMA table_info(profiles)")
    if prof_info:
        prof_cols = {str(r["name"]) for r in prof_info}
        if "preferred_languages_json" not in prof_cols:
            await db.execute(
                """ALTER TABLE profiles ADD COLUMN preferred_languages_json TEXT NOT NULL DEFAULT '["ru","en","ja","ko","fr","de","es","it"]'"""
            )
        if "require_ru_en_metadata" not in prof_cols:
            await db.execute(
                "ALTER TABLE profiles ADD COLUMN require_ru_en_metadata INTEGER NOT NULL DEFAULT 0"
            )
        if "prefer_anime_original_no_subs" not in prof_cols:
            await db.execute(
                "ALTER TABLE profiles ADD COLUMN prefer_anime_original_no_subs INTEGER NOT NULL DEFAULT 0"
            )
        if "catalog_mode" not in prof_cols:
            await db.execute(
                "ALTER TABLE profiles ADD COLUMN catalog_mode TEXT NOT NULL DEFAULT 'smart'"
            )

    pref_info = await db.fetchall("PRAGMA table_info(profile_title_prefs)")
    if pref_info:
        pref_cols = {str(r["name"]) for r in pref_info}
        if "preferred_transport" not in pref_cols:
            await db.execute(
                "ALTER TABLE profile_title_prefs ADD COLUMN preferred_transport TEXT CHECK (preferred_transport IN ('torrent', 'http') OR preferred_transport IS NULL)"
            )
        if "preferred_source_id" not in pref_cols:
            await db.execute(
                "ALTER TABLE profile_title_prefs ADD COLUMN preferred_source_id TEXT"
            )
        if "preferred_info_hash" not in pref_cols:
            await db.execute(
                "ALTER TABLE profile_title_prefs ADD COLUMN preferred_info_hash TEXT"
            )
        if "prefer_transcode" not in pref_cols:
            await db.execute(
                "ALTER TABLE profile_title_prefs ADD COLUMN prefer_transcode INTEGER NOT NULL DEFAULT 0 CHECK (prefer_transcode IN (0, 1))"
            )

    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS title_episode_mappings (
            title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
            season_number INTEGER NOT NULL CHECK (season_number >= 0),
            episode_number INTEGER NOT NULL CHECK (episode_number >= 0),
            absolute_episode INTEGER CHECK (absolute_episode IS NULL OR absolute_episode >= 0),
            anidb_episode_id TEXT,
            tvdb_episode_id INTEGER,
            air_date TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE (title_id, season_number, episode_number)
        )
        """
    )
    await db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_title_episode_mappings_abs
            ON title_episode_mappings(title_id, absolute_episode)
        """
    )

    # Backfill poster_url/backdrop_url from source URLs when harvester persisted titles with image_cache=None
    await db.execute(
        """
        UPDATE titles
        SET poster_url = poster_source_url
        WHERE (poster_url IS NULL OR trim(poster_url) = '')
          AND poster_source_url IS NOT NULL
          AND trim(poster_source_url) != ''
        """
    )
    await db.execute(
        """
        UPDATE titles
        SET backdrop_url = backdrop_source_url
        WHERE (backdrop_url IS NULL OR trim(backdrop_url) = '')
          AND backdrop_source_url IS NOT NULL
          AND trim(backdrop_source_url) != ''
        """
    )

    # Replace tiny (<1500B / <2000B) generated seed-placeholder WebPs with real remote poster_source_url
    data_dir = db.db_path.parent
    stub_rows = await db.fetchall(
        """
        SELECT title_id, poster_url, poster_source_url, backdrop_url, backdrop_source_url
        FROM titles
        WHERE source_id != 'src_seed_demo'
          AND (
              (poster_url LIKE '/media/posters/%' AND poster_source_url LIKE 'http%')
              OR (backdrop_url LIKE '/media/backdrops/%' AND backdrop_source_url LIKE 'http%')
          )
        """
    )
    for row in stub_rows:
        tid = str(row["title_id"])
        p_url = str(row["poster_url"] or "")
        p_src = str(row["poster_source_url"] or "")
        if p_url.startswith("/media/posters/") and p_src.startswith("http"):
            fp = data_dir / p_url.lstrip("/")
            if not fp.is_file() or fp.stat().st_size < 1500:
                await db.execute(
                    "UPDATE titles SET poster_url = ? WHERE title_id = ?",
                    (p_src, tid),
                )
        b_url = str(row["backdrop_url"] or "")
        b_src = str(row["backdrop_source_url"] or "")
        if b_url.startswith("/media/backdrops/") and b_src.startswith("http"):
            fb = data_dir / b_url.lstrip("/")
            if not fb.is_file() or fb.stat().st_size < 2000:
                await db.execute(
                    "UPDATE titles SET backdrop_url = ? WHERE title_id = ?",
                    (b_src, tid),
                )


async def run_migrations(db: Database) -> list[int]:
    """Apply all pending SQL migration scripts from app/db/sql/."""
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        );
        """
    )
    rows = await db.fetchall("SELECT version FROM schema_migrations")
    applied = {int(r["version"]) for r in rows}

    migration_files = sorted(SQL_DIR.glob("*.sql"))
    newly_applied: list[int] = []
    for path in migration_files:
        prefix = path.stem.split("_", 1)[0]
        version = int(prefix)
        if version in applied:
            continue
        sql_text = path.read_text(encoding="utf-8")
        await db.executescript(sql_text)
        await db.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (version, path.name, now_iso()),
        )
        newly_applied.append(version)

    await ensure_app_settings_schema(db)
    await ensure_default_profiles(db)
    return newly_applied


async def ensure_default_profiles(db: Database) -> None:
    """Create the default senior_tv and web_full profiles if they do not exist."""
    now = now_iso()
    remote_cfg = json.dumps(default_remote_config(), ensure_ascii=False)

    defaults = [
        (
            "prof_grandma_01",
            "Бабушка (Гостиная)",
            "senior_tv",
            json.dumps(["MOVIE", "SERIES"]),
            0,
            None,
            0.20,
            "Фильмы и сериалы, без аниме и ужасов",
        ),
        (
            "prof_main_web",
            "Основной (ПК)",
            "web_full",
            json.dumps(["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]),
            1,
            "onb-v1",
            0.65,
            "Все категории, включая аниме, донхуа и дорамы",
        ),
    ]

    for (
        profile_id,
        display_name,
        ui_mode,
        allowed_kinds_json,
        onboarding_completed,
        onboarding_version,
        confidence,
        summary,
    ) in defaults:
        await db.execute(
            """
            INSERT OR IGNORE INTO profiles (
                profile_id, display_name, ui_mode, allowed_kinds_json,
                onboarding_completed, onboarding_version, profile_confidence,
                completed_since_last_survey, content_filters_summary,
                remote_config_json, home_version, catalog_version, tv_version,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 1, 1, 1, ?, ?)
            """,
            (
                profile_id,
                display_name,
                ui_mode,
                allowed_kinds_json,
                onboarding_completed,
                onboarding_version,
                confidence,
                summary,
                remote_cfg,
                now,
                now,
            ),
        )

    # Default stop filters for senior_tv profile so scary/gore content is never shown out of the box
    for code in ("GORE_VIOLENCE", "HORROR_MYSTIC"):
        await db.execute(
            """
            INSERT OR IGNORE INTO profile_stop_filters (profile_id, filter_code, created_at)
            VALUES ('prof_grandma_01', ?, ?)
            """,
            (code, now),
        )
