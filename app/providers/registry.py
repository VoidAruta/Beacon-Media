"""Provider registry and idempotent database loader for lightweight API media sources."""
from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

import httpx

from app.core.time_utils import now_iso
from app.db.connection import Database
from app.media.image_cache import ImageCacheService
from app.providers.anilist_provider import AniListCatalogProvider
from app.providers.base import BaseMediaProvider
from app.providers.custom_http_provider import CustomHttpProvider
from app.providers.kinopoisk_provider import KinopoiskCatalogProvider
from app.providers.lampac_bridge import LampacBridgeProvider
from app.providers.metadata_catalog import (
    ShikimoriCatalogProvider,
    TmdbCatalogProvider,
)
from app.providers.online_extractors import OnlineExtractorsProvider
from app.providers.playlist_provider import PlaylistProvider
from app.providers.seed_demo import (
    SEED_TV_CATEGORIES,
    SEED_TV_CHANNELS,
    SeedDemoProvider,
)
from app.providers.stremio_addon import StremioAddonProvider
from app.providers.torrents import (
    JacRedProvider,
    TorrentRssProvider,
    TorznabProvider,
)
from app.providers.tvmaze_provider import TVmazeCatalogProvider

PROVIDER_CATALOG_META: dict[str, dict[str, Any]] = {
    "tmdb_catalog": {
        "label": "TMDB (Фильмы, сериалы и дорамы)",
        "description": "Глобальный каталог метаданных The Movie Database с постерами, рейтингами и IMDb ID",
        "category": "metadata",
        "default_roles": ["metadata", "catalog"],
        "default_kinds": ["MOVIE", "SERIES", "DORAMA", "ANIME", "DONGHUA"],
        "requires_base_url": False,
    },
    "shikimori_catalog": {
        "label": "Shikimori (Аниме-каталог и онгоинги)",
        "description": "Русскоязычный каталог аниме, расписание выходов и MAL ID",
        "category": "metadata",
        "default_roles": ["metadata", "catalog", "schedule"],
        "default_kinds": ["ANIME", "DONGHUA", "MOVIE"],
        "requires_base_url": False,
    },
    "anilist_catalog": {
        "label": "AniList + Ani.zip (GraphQL + Кросс-ID)",
        "description": "Бесплатный GraphQL-каталог аниме + маппер Ani.zip (anilist_id, mal_id, imdb_id, tmdb_id, thetvdb_id, серии и сиквелы)",
        "category": "metadata",
        "default_roles": ["metadata", "catalog", "schedule"],
        "default_kinds": ["ANIME", "DONGHUA", "MOVIE"],
        "requires_base_url": False,
    },
    "tvmaze_catalog": {
        "label": "TVmaze (Сериалы и график серий)",
        "description": "Бесплатный REST API сериалов без ключа: расписание выхода серий, IMDb ID и TheTVDB ID",
        "category": "metadata",
        "default_roles": ["metadata", "catalog", "schedule"],
        "default_kinds": ["SERIES", "DORAMA", "ANIME"],
        "requires_base_url": False,
    },
    "kinopoisk_catalog": {
        "label": "Kinopoisk Unofficial (RU Каталог)",
        "description": "Русскоязычный каталог фильмов и сериалов по X-API-KEY с защитой суточного лимита (500 запр./сутки)",
        "category": "metadata",
        "default_roles": ["metadata", "catalog"],
        "default_kinds": ["MOVIE", "SERIES", "ANIME", "DORAMA"],
        "requires_base_url": False,
    },
    "online_extractors": {
        "label": "Онлайн-экстракторы (AniLiberty / Kodik / HDRezka)",
        "description": "Прямые ссылки на потоки AniLiberty API v1 (HLS + OP/ED) и адаптеры anime-dl-core / HdRezkaApi",
        "category": "video",
        "default_roles": ["catalog", "streams"],
        "default_kinds": ["ANIME", "DONGHUA", "MOVIE", "SERIES", "DORAMA"],
        "requires_base_url": False,
    },
    "stremio_addon": {
        "label": "Stremio Addon (manifest.json)",
        "description": "Лёгкий клиент аддонов Stremio с прямой выдачей H.264/AAC и точечным фильтром смешанных кодеков",
        "category": "video",
        "default_roles": ["catalog", "streams"],
        "default_kinds": ["MOVIE", "SERIES", "ANIME"],
        "requires_base_url": True,
    },
    "lampac_bridge": {
        "label": "Lampac NextGen Bridge",
        "description": "Тонкий HTTP-резолвер к внешнему инстансу Lampac (прямые ссылки + прокси-фильтр только для HEVC/4K master)",
        "category": "video",
        "default_roles": ["catalog", "streams"],
        "default_kinds": ["MOVIE", "SERIES", "ANIME", "DORAMA"],
        "requires_base_url": True,
    },
    "playlist_provider": {
        "label": "M3U / Xtream Codes (VOD, сериалы и ТВ)",
        "description": "Парсер M3U8-плейлистов и Xtream Codes API для VOD-фильмов, сериалов и телеканалов",
        "category": "playlist",
        "default_roles": ["catalog", "streams", "playlists"],
        "default_kinds": ["MOVIE", "SERIES", "ANIME", "DORAMA"],
        "requires_base_url": False,
    },
    "custom_http": {
        "label": "Generic HTTP JSON / RSS (No-Code)",
        "description": "Универсальный конструктор источников с URL-шаблонами ({query}, {imdb_id}, {year}), заголовками и JSONPath/XML-путями",
        "category": "playlist",
        "default_roles": ["catalog", "streams"],
        "default_kinds": ["MOVIE", "SERIES", "ANIME", "DORAMA"],
        "requires_base_url": False,
    },
    "torznab": {
        "label": "Torznab (Jackett / Prowlarr / TheRarBg)",
        "description": "Стандартный XML API торрент-индексаторов (поиск по IMDb/TMDB/серии, сиды, размер, magnet)",
        "category": "torrents",
        "default_roles": ["streams", "catalog"],
        "default_kinds": ["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"],
        "requires_base_url": True,
    },
    "jacred": {
        "label": "JacRed (Торрент-агрегатор)",
        "description": "Быстрый JSON-поиск раздач по IMDb, Кинопоиск ID и названию с качеством, озвучками и сидами",
        "category": "torrents",
        "default_roles": ["streams", "catalog"],
        "default_kinds": ["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"],
        "requires_base_url": True,
    },
    "torrent_rss": {
        "label": "Torrent RSS / Nyaa RSS",
        "description": "Парсер RSS-лент торрент-трекеров и зеркал Nyaa (включая Anime — Raw для оригинала без субтитров)",
        "category": "torrents",
        "default_roles": ["streams", "catalog"],
        "default_kinds": ["ANIME", "DONGHUA", "MOVIE", "SERIES", "DORAMA"],
        "requires_base_url": True,
    },
}


class ProviderRegistry:
    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        *,
        proxy_manager: Any | None = None,
        tmdb_api_base: str = "https://api.themoviedb.org/3",
        shikimori_api_base: str = "https://shikimori.io/api",
        shikimori_min_interval_sec: float = 0.35,
    ) -> None:
        self._http_client = http_client
        self._proxy_manager = proxy_manager
        self._providers: dict[str, BaseMediaProvider] = {}
        self.register(SeedDemoProvider())
        self.register(OnlineExtractorsProvider(http_client=http_client))
        self.register(StremioAddonProvider(http_client=http_client))
        self.register(LampacBridgeProvider(http_client=http_client))
        self.register(TmdbCatalogProvider(http_client=http_client, api_base=tmdb_api_base))
        self.register(
            ShikimoriCatalogProvider(
                http_client=http_client,
                api_base=shikimori_api_base,
                min_interval_sec=shikimori_min_interval_sec,
            )
        )
        self.register(AniListCatalogProvider(http_client=http_client))
        self.register(TVmazeCatalogProvider(http_client=http_client))
        self.register(KinopoiskCatalogProvider(http_client=http_client))
        self.register(PlaylistProvider(http_client=http_client))
        self.register(CustomHttpProvider(http_client=http_client))
        self.register(TorznabProvider(http_client=http_client))
        self.register(JacRedProvider(http_client=http_client))
        self.register(TorrentRssProvider(http_client=http_client))

    def register(self, provider: BaseMediaProvider) -> None:
        if getattr(provider, "http_client", None) is None and self._http_client is not None:
            provider.set_http_client(self._http_client)
        if getattr(provider, "proxy_manager", None) is None and self._proxy_manager is not None:
            provider.set_proxy_manager(self._proxy_manager)
        self._providers[provider.provider_key] = provider

    def get(self, provider_key: str) -> BaseMediaProvider | None:
        return self._providers.get(provider_key)

    def list_keys(self) -> list[str]:
        return list(self._providers.keys())

    def list_video_provider_keys(self) -> list[str]:
        return [k for k, p in self._providers.items() if not p.is_metadata_only]


def build_search_text(
    title: str,
    original_title: str | None,
    romaji_title: str | None,
    cast_text: str,
    short_tagline: str,
    short_description: str,
    genres_label: str,
) -> str:
    parts = [
        title,
        original_title or "",
        romaji_title or "",
        cast_text or "",
        short_tagline or "",
        short_description or "",
        genres_label or "",
    ]
    return " ".join(p.strip() for p in parts if p and p.strip()).casefold()


async def ensure_online_extractors_source(db: Database, registry: ProviderRegistry) -> None:
    """Idempotently ensure the real AniLiberty / online_extractors source and TV categories exist."""
    now = now_iso()
    online_prov = registry.get("online_extractors")
    if online_prov is not None:
        await db.execute(
            """
            INSERT OR IGNORE INTO sources (
                source_id, name, provider_key, base_url, content_kinds_json,
                enabled, priority, sync_interval_min, config_json, cookies_status,
                last_sync_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1, 110, 720, ?, 'OK', NULL, ?, ?)
            """,
            (
                "src_online_extractors",
                "AniLiberty + Онлайн-экстракторы",
                online_prov.provider_key,
                "https://aniliberty.top/api/v1",
                json.dumps(["ANIME", "DONGHUA", "MOVIE", "SERIES", "DORAMA"]),
                json.dumps(
                    {
                        "aniliberty_url": "https://aniliberty.top/api/v1",
                        "rezka_url": "",
                        "enable_aniliberty": True,
                        "enable_anime_dl_core": True,
                        "enable_rezka": True,
                    }
                ),
                now,
                now,
            ),
        )
        existing_online = await db.fetchone(
            "SELECT config_json FROM sources WHERE source_id = 'src_online_extractors'"
        )
        if existing_online is not None:
            try:
                existing_cfg = json.loads(str(existing_online["config_json"] or "{}"))
                if not isinstance(existing_cfg, dict):
                    existing_cfg = {}
            except Exception:
                existing_cfg = {}
            if "rezka_url" not in existing_cfg:
                existing_cfg["rezka_url"] = str(existing_cfg.get("rezka_mirror") or "").strip()
                existing_cfg.setdefault("aniliberty_url", "https://aniliberty.top/api/v1")
                await db.execute(
                    "UPDATE sources SET config_json = ?, updated_at = ? WHERE source_id = 'src_online_extractors'",
                    (json.dumps(existing_cfg, ensure_ascii=False), now),
                )

    shiki_prov = registry.get("shikimori_catalog")
    if shiki_prov is not None:
        await db.execute(
            """
            INSERT OR IGNORE INTO sources (
                source_id, name, provider_key, base_url, content_kinds_json,
                enabled, priority, sync_interval_min, config_json, cookies_status,
                last_sync_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1, 950, 720, '{}', 'OK', NULL, ?, ?)
            """,
            (
                "src_shikimori_catalog",
                shiki_prov.display_name,
                shiki_prov.provider_key,
                "https://shikimori.io/api",
                json.dumps(["ANIME", "DONGHUA", "MOVIE"]),
                now,
                now,
            ),
        )
        # Auto-heal legacy shikimori.one domain (301 Moved Permanently -> shikimori.io) on every startup
        await db.execute(
            """
            UPDATE sources
            SET base_url = REPLACE(COALESCE(base_url, ''), 'https://shikimori.one', 'https://shikimori.io'),
                config_json = REPLACE(COALESCE(config_json, '{}'), 'https://shikimori.one', 'https://shikimori.io'),
                updated_at = ?
            WHERE base_url LIKE '%shikimori.one%' OR config_json LIKE '%shikimori.one%'
            """,
            (now,),
        )
        await db.execute(
            """
            UPDATE sources
            SET base_url = 'https://shikimori.io/api', updated_at = ?
            WHERE provider_key = 'shikimori_catalog' AND (base_url IS NULL OR trim(base_url) = '')
            """,
            (now,),
        )

    tmdb_prov = registry.get("tmdb_catalog")
    if tmdb_prov is not None:
        await db.execute(
            """
            INSERT OR IGNORE INTO sources (
                source_id, name, provider_key, base_url, content_kinds_json,
                enabled, priority, sync_interval_min, config_json, cookies_status,
                last_sync_at, created_at, updated_at
            ) VALUES (?, ?, ?, NULL, ?, 1, 960, 720, '{}', 'OK', NULL, ?, ?)
            """,
            (
                "src_tmdb_catalog",
                tmdb_prov.display_name,
                tmdb_prov.provider_key,
                json.dumps(["MOVIE", "SERIES", "DORAMA", "ANIME", "DONGHUA"]),
                now,
                now,
            ),
        )

    for cat_id, label, sort_order in SEED_TV_CATEGORIES:
        await db.execute(
            """
            INSERT OR IGNORE INTO tv_categories (category_id, label, sort_order)
            VALUES (?, ?, ?)
            """,
            (cat_id, label, sort_order),
        )


async def cleanup_seed_demo_from_db(
    db: Database,
    registry: ProviderRegistry,
) -> dict[str, int]:
    """Remove all src_seed_demo titles/episodes and disable src_seed_demo on production startup."""
    now = now_iso()
    cur_ep = await db.execute(
        """
        DELETE FROM episodes
        WHERE title_id IN (SELECT title_id FROM titles WHERE source_id = 'src_seed_demo')
        """
    )
    deleted_episodes = cur_ep.rowcount if cur_ep.rowcount and cur_ep.rowcount > 0 else 0

    cur_t = await db.execute("DELETE FROM titles WHERE source_id = 'src_seed_demo'")
    deleted_titles = cur_t.rowcount if cur_t.rowcount and cur_t.rowcount > 0 else 0

    await db.execute(
        """
        UPDATE sources
        SET enabled = 0, updated_at = ?
        WHERE source_id = 'src_seed_demo' OR provider_key = 'seed_demo'
        """,
        (now,),
    )
    await ensure_online_extractors_source(db, registry)
    if deleted_titles > 0:
        await db.execute(
            "UPDATE profiles SET home_version = home_version + 1, catalog_version = catalog_version + 1"
        )
    return {
        "deleted_titles": deleted_titles,
        "deleted_episodes": deleted_episodes,
    }


async def seed_demo_data(
    db: Database,
    registry: ProviderRegistry,
    image_cache: ImageCacheService,
) -> None:
    """Populate SeedDemoProvider catalog, OnlineExtractors preset, WebP assets, and demo TV channels (tests only)."""
    now = now_iso()
    source_id = "src_seed_demo"
    provider = registry.get("seed_demo")
    if provider is None:
        return

    await db.execute(
        """
        INSERT INTO sources (
            source_id, name, provider_key, base_url, content_kinds_json,
            enabled, priority, sync_interval_min, config_json, cookies_status,
            last_sync_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 1, 100, 1440, '{}', 'OK', ?, ?, ?)
        ON CONFLICT(source_id) DO UPDATE SET
            enabled = 1,
            updated_at = excluded.updated_at
        """,
        (
            source_id,
            provider.display_name,
            provider.provider_key,
            None,
            json.dumps(["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]),
            now,
            now,
            now,
        ),
    )

    await ensure_online_extractors_source(db, registry)

    titles = await provider.fetch_collections()
    for t in titles:
        poster_url = await image_cache.ensure_seed_asset(
            db, t.title_id, "poster", t.palette_rgb
        )
        backdrop_url = await image_cache.ensure_seed_asset(
            db, t.title_id, "backdrop", t.palette_rgb
        )
        search_text = build_search_text(
            t.title,
            t.original_title,
            t.romaji_title,
            t.cast_text,
            t.short_tagline,
            t.short_description,
            t.genres_label,
        )

        await db.execute(
            """
            INSERT INTO titles (
                title_id, type, content_kind, title, original_title, romaji_title,
                search_text, year, duration_minutes, seasons_count, country_label,
                genres_label, rating, short_tagline, short_description, cast_text,
                series_status, air_day_of_week, next_episode_at,
                poster_url, backdrop_url, poster_source_url, backdrop_source_url,
                is_calibration_blitz, blitz_short_line, source_id, external_id,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(title_id) DO UPDATE SET
                poster_url = excluded.poster_url,
                backdrop_url = excluded.backdrop_url,
                search_text = excluded.search_text,
                updated_at = excluded.updated_at
            """,
            (
                t.title_id,
                t.type,
                t.content_kind,
                t.title,
                t.original_title,
                t.romaji_title,
                search_text,
                t.year,
                t.duration_minutes,
                t.seasons_count,
                t.country_label,
                t.genres_label,
                t.rating,
                t.short_tagline,
                t.short_description,
                t.cast_text,
                t.series_status,
                t.air_day_of_week,
                t.next_episode_at,
                poster_url,
                backdrop_url,
                t.poster_source_url,
                t.backdrop_source_url,
                1 if t.is_calibration_blitz else 0,
                t.blitz_short_line,
                source_id,
                t.external_id,
                now,
                now,
            ),
        )

        for tag_type, tag_code in t.tags:
            await db.execute(
                """
                INSERT OR IGNORE INTO title_tags (title_id, tag_type, tag_code)
                VALUES (?, ?, ?)
                """,
                (t.title_id, tag_type, tag_code),
            )

        for ep in t.episodes:
            expected_ep_id = (
                f"ep_{t.title_id}_movie" if t.type == "MOVIE" else ep.episode_id
            )
            audio_json = json.dumps(
                [asdict(a) for a in ep.available_audio], ensure_ascii=False
            )
            await db.execute(
                """
                INSERT OR IGNORE INTO episodes (
                    title_id, episode_id, season_number, episode_number,
                    title, subtitle, duration_sec, intro_start_sec, intro_end_sec,
                    credits_start_sec, air_date, external_episode_id,
                    available_audio_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    t.title_id,
                    expected_ep_id,
                    0 if t.type == "MOVIE" else ep.season_number,
                    0 if t.type == "MOVIE" else ep.episode_number,
                    ep.title,
                    ep.subtitle,
                    ep.duration_sec,
                    ep.intro_start_sec,
                    ep.intro_end_sec,
                    ep.credits_start_sec,
                    ep.air_date,
                    ep.external_episode_id,
                    audio_json,
                    now,
                    now,
                ),
            )

    for cat_id, label, sort_order in SEED_TV_CATEGORIES:
        await db.execute(
            """
            INSERT OR IGNORE INTO tv_categories (category_id, label, sort_order)
            VALUES (?, ?, ?)
            """,
            (cat_id, label, sort_order),
        )

    for ch in SEED_TV_CHANNELS:
        logo_url = await image_cache.ensure_seed_asset(
            db, ch.channel_id, "channel", ch.palette_rgb
        )
        await db.execute(
            """
            INSERT OR IGNORE INTO tv_channels (
                channel_id, playlist_id, number, name, tvg_id, category_id,
                logo_source_url, logo_url, stream_url_upstream, fallback_url_upstream,
                use_proxy, http_headers_json, current_program, enabled, sort_order, updated_at
            ) VALUES (?, NULL, ?, ?, ?, ?, NULL, ?, ?, ?, 1, ?, ?, 1, ?, ?)
            """,
            (
                ch.channel_id,
                ch.number,
                ch.name,
                ch.channel_id,
                ch.category_id,
                logo_url,
                ch.stream_url_upstream,
                ch.fallback_url_upstream,
                json.dumps({"User-Agent": "BeaconTV/1.0"}),
                ch.current_program,
                ch.number,
                now,
            ),
        )
