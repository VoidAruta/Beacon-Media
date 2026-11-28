"""Background scheduler for new-episode tracking (4h), IPTV refresh, and cache/TTL cleanup."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import timedelta

import httpx

from app.api.ws.manager import DeviceConnectionManager
from app.core.config import Settings
from app.core.time_utils import now_iso, parse_iso_utc, to_iso_utc, utc_now
from app.db.connection import Database
from app.media.image_cache import ImageCacheService
from app.providers.registry import ProviderRegistry
from app.services.sync_service import cleanup_expired_processed_events
from app.tv.epg_parser import sync_xmltv_from_url
from app.tv.m3u_parser import import_m3u_url

logger = logging.getLogger("beacon.watcher")


async def check_new_episodes_once(
    db: Database,
    registry: ProviderRegistry,
    ws_manager: DeviceConnectionManager,
) -> dict[str, int]:
    """Check providers for new episodes ONLY for titles tracked in user's active watching/waiting lists."""
    rows = await db.fetchall(
        """
        SELECT DISTINCT t.title_id, t.external_id, t.seasons_count, s.provider_key
        FROM titles t
        JOIN sources s ON s.source_id = t.source_id
        JOIN profile_title_state pts ON pts.title_id = t.title_id
        WHERE t.type = 'SERIES'
          AND s.enabled = 1
          AND (
              pts.web_list_status = 'WATCHING'
              OR pts.watch_state IN ('IN_PROGRESS', 'WAITING_NEW_SEASON', 'NEW_EPISODE_AVAILABLE')
          )
        """
    )

    new_episodes_added = 0
    profiles_notified = 0
    now_str = now_iso()

    for row in rows:
        title_id = str(row["title_id"])
        external_id = str(row["external_id"])
        provider_key = str(row["provider_key"])
        provider = registry.get(provider_key)
        if provider is None:
            continue

        # Determine existing episode IDs and highest season in DB
        existing_rows = await db.fetchall(
            "SELECT episode_id, season_number FROM episodes WHERE title_id = ?",
            (title_id,),
        )
        existing_ep_ids = {str(r["episode_id"]) for r in existing_rows}
        max_season = max((int(r["season_number"]) for r in existing_rows), default=1)

        # Query current latest season and potential next season
        seasons_to_check = sorted({max_season, max_season + 1})
        discovered = []
        for s_num in seasons_to_check:
            try:
                eps = await provider.get_episodes(external_id, s_num)
            except Exception as exc:
                logger.warning(
                    "Watcher get_episodes(%s, S%d) failed: %s",
                    external_id,
                    s_num,
                    exc,
                )
                continue
            for ep in eps:
                if ep.episode_id not in existing_ep_ids:
                    discovered.append(ep)

        if not discovered:
            continue

        discovered.sort(key=lambda e: (e.season_number, e.episode_number))
        first_new_ep = discovered[0]
        new_max_season = max(max_season, *(e.season_number for e in discovered))

        for ep in discovered:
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
                    title_id,
                    ep.episode_id,
                    ep.season_number,
                    ep.episode_number,
                    ep.title,
                    ep.subtitle,
                    ep.duration_sec,
                    ep.intro_start_sec,
                    ep.intro_end_sec,
                    ep.credits_start_sec,
                    ep.air_date,
                    ep.external_episode_id,
                    audio_json,
                    now_str,
                    now_str,
                ),
            )
            new_episodes_added += 1

        if new_max_season > int(row["seasons_count"] or 0):
            await db.execute(
                "UPDATE titles SET seasons_count = ?, updated_at = ? WHERE title_id = ?",
                (new_max_season, now_str, title_id),
            )

        # Transition watching/waiting profiles to NEW_EPISODE_AVAILABLE
        waiting_profiles = await db.fetchall(
            """
            SELECT profile_id, watch_state, current_episode_id
            FROM profile_title_state
            WHERE title_id = ?
              AND (
                  web_list_status = 'WATCHING'
                  OR watch_state IN ('IN_PROGRESS', 'WAITING_NEW_SEASON', 'WATCHED', 'NEW_EPISODE_AVAILABLE')
              )
            """,
            (title_id,),
        )
        for wp in waiting_profiles:
            pid = str(wp["profile_id"])
            cur_ep = (
                str(wp["current_episode_id"])
                if str(wp["watch_state"]) == "IN_PROGRESS" and wp["current_episode_id"]
                else first_new_ep.episode_id
            )
            await db.execute(
                """
                UPDATE profile_title_state
                SET watch_state = 'NEW_EPISODE_AVAILABLE',
                    new_episode_id = ?,
                    current_episode_id = ?,
                    updated_at = ?
                WHERE profile_id = ? AND title_id = ?
                """,
                (first_new_ep.episode_id, cur_ep, now_str, pid, title_id),
            )
            await ws_manager.send_sync_now(
                db,
                pid,
                scopes=["HOME", "WATCHED"],
            )
            profiles_notified += 1

    return {
        "new_episodes_added": new_episodes_added,
        "profiles_notified": profiles_notified,
    }


async def run_maintenance_once(
    db: Database,
    image_cache: ImageCacheService,
    settings: Settings,
    offline_cache: Any | None = None,
) -> dict[str, int]:
    """Prune expired stream_cache, 30-day processed_events, 24h watched disk cache, and enforce LRU quota."""
    now_str = now_iso()
    cur = await db.execute(
        "DELETE FROM stream_cache WHERE expires_at < ?",
        (now_str,),
    )
    streams_pruned = cur.rowcount if cur.rowcount else 0
    events_pruned = await cleanup_expired_processed_events(
        db, ttl_days=settings.outbox_dedup_ttl_days
    )
    media_evicted = await image_cache.enforce_lru_quota(db)
    disk_evicted = 0
    if offline_cache is not None:
        try:
            disk_evicted = await offline_cache.cleanup_watched_after_24h()
        except Exception as exc:
            logger.warning("24h offline cache cleanup failed: %s", exc)
    return {
        "streams_pruned": streams_pruned,
        "events_pruned": events_pruned,
        "media_evicted": media_evicted,
        "disk_evicted": disk_evicted,
    }


async def sync_due_iptv_playlists_once(
    db: Database,
    http_client: httpx.AsyncClient,
    image_cache: ImageCacheService,
    settings: Settings,
) -> int:
    """Refresh URL-based enabled IPTV playlists and XMLTV EPGs whose sync_interval_min elapsed."""
    now_dt = utc_now()
    rows = await db.fetchall(
        """
        SELECT * FROM tv_playlists
        WHERE enabled = 1 AND source_type = 'URL' AND source_url IS NOT NULL
        """
    )
    synced = 0
    for row in rows:
        interval_min = int(row["sync_interval_min"] or 360)
        last_dt = parse_iso_utc(row["last_sync_at"])
        if last_dt is not None and (now_dt - last_dt) < timedelta(minutes=interval_min):
            continue
        pid = str(row["playlist_id"])
        try:
            await import_m3u_url(
                db,
                playlist_id=pid,
                playlist_name=str(row["name"]),
                url=str(row["source_url"]),
                http_client=http_client,
                settings=settings,
                image_cache=image_cache,
                epg_url=row["epg_url"],
            )
            if row["epg_url"]:
                await sync_xmltv_from_url(
                    db, str(row["epg_url"]), http_client, settings, now=now_dt
                )
            synced += 1
        except Exception as exc:
            logger.warning("IPTV playlist sync failed for %s: %s", pid, exc)
            await db.execute(
                "UPDATE tv_playlists SET last_error = ?, updated_at = ? WHERE playlist_id = ?",
                (str(exc)[:300], to_iso_utc(now_dt), pid),
            )
    return synced


async def watcher_loop(
    db: Database,
    registry: ProviderRegistry,
    ws_manager: DeviceConnectionManager,
    http_client: httpx.AsyncClient,
    image_cache: ImageCacheService,
    settings: Settings,
) -> None:
    """Periodic 4-hour new-episode & IPTV sync loop with instant cancellation on SIGTERM."""
    while True:
        try:
            await asyncio.sleep(settings.watcher_interval_sec)
            await check_new_episodes_once(db, registry, ws_manager)
            await sync_due_iptv_playlists_once(db, http_client, image_cache, settings)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Watcher loop error: %s", exc)


async def maintenance_loop(
    db: Database,
    image_cache: ImageCacheService,
    settings: Settings,
    offline_cache: Any | None = None,
) -> None:
    """Periodic stream_cache, processed_events, 24h watched disk cache, and LRU cleanup loop."""
    while True:
        try:
            await asyncio.sleep(settings.lru_cleanup_interval_sec)
            await run_maintenance_once(db, image_cache, settings, offline_cache=offline_cache)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Maintenance loop error: %s", exc)
