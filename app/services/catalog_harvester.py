"""Smart 3-priority background CatalogHarvester with fresh-year waves, auto-pause & DB size cap."""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
import inspect
import json
import logging
from pathlib import Path
from typing import Any

from app.core.cache import ActiveStreamTracker, TTLLRUCache
from app.core.config import Settings
from app.core.content_filter import (
    get_harvester_content_filter,
    should_ingest_title,
)
from app.core.proxy_router import resolve_source_proxy_policy
from app.core.time_utils import now_iso
from app.db.connection import Database
from app.providers.base import PlaybackContextDTO
from app.providers.metadata_catalog import (
    get_title_external_ids,
    upsert_catalog_titles,
)
from app.providers.registry import ProviderRegistry

logger = logging.getLogger("beacon.harvester")

FRESH_WAVE_MIN_YEAR = 2010
ARCHIVE_WAVE_MIN_YEAR = 1970
DB_SOFT_LIMIT_RATIO = 0.90


def build_year_waves(current_year: int | None = None) -> list[tuple[str, int]]:
    """Build deterministic indexing waves: Wave 1 (current -> 2010), Wave 2 (2009 -> 1970)."""
    start_year = int(current_year or datetime.now(timezone.utc).year)
    if start_year < FRESH_WAVE_MIN_YEAR:
        start_year = FRESH_WAVE_MIN_YEAR
    waves: list[tuple[str, int]] = []
    for y in range(start_year, FRESH_WAVE_MIN_YEAR - 1, -1):
        waves.append(("FRESH", y))
    for y in range(FRESH_WAVE_MIN_YEAR - 1, ARCHIVE_WAVE_MIN_YEAR - 1, -1):
        waves.append(("ARCHIVE", y))
    return waves


def get_sqlite_db_size_bytes(db_path: Path) -> int:
    """Calculate actual SQLite storage footprint including WAL and SHM files."""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def is_db_over_soft_limit(
    db_path: Path,
    max_db_size_mb: int,
    *,
    ratio: float = DB_SOFT_LIMIT_RATIO,
) -> bool:
    cap_bytes = max(1, int(max_db_size_mb)) * 1024 * 1024
    return get_sqlite_db_size_bytes(db_path) >= int(cap_bytes * ratio)


def _parse_cfg(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


class CatalogHarvester:
    """Gentle ARM64-safe background catalog indexer with 3 priority tiers and automatic pause."""

    def __init__(
        self,
        db: Database,
        registry: ProviderRegistry,
        settings: Settings,
        *,
        ram_cache: TTLLRUCache | None = None,
        stream_tracker: ActiveStreamTracker | None = None,
        offline_cache: Any | None = None,
        current_year: int | None = None,
    ) -> None:
        self.db = db
        self.registry = registry
        self.settings = settings
        self.ram_cache = ram_cache
        self.stream_tracker = stream_tracker
        self.offline_cache = offline_cache

        self._waves = build_year_waves(current_year)
        self._wave_idx = 0
        self._current_page = 1
        self._max_pages_per_year = 3

        # Priority 1: Realtime (opened card / Continue Watching)
        self._realtime_queue: deque[str] = deque(maxlen=64)
        self._realtime_seen: set[str] = set()
        # Priority 2: Prefetch (pages N+1, N+2)
        self._prefetch_queue: deque[tuple[str, int]] = deque(maxlen=32)
        self._prefetch_seen: set[tuple[str, int]] = set()
        # Priority 2.5: Background playability verification for visible 'unknown' titles
        self._playable_queue: deque[str] = deque(maxlen=96)
        self._playable_seen: set[str] = set()

        self.state: str = "IDLE"
        self.paused_reason: str | None = None
        self.indexed_session: int = 0
        self.db_limit_reached: bool = False
        self.last_run_at: str | None = None
        self._wake_event = asyncio.Event()
        self._stop_requested = False

    def enqueue_realtime(self, title_id: str) -> None:
        tid = str(title_id or "").strip()
        if not tid or tid in self._realtime_seen:
            return
        self._realtime_seen.add(tid)
        self._realtime_queue.append(tid)
        self._wake_event.set()

    def enqueue_prefetch(self, kind: str, current_page: int) -> None:
        norm_kind = (kind or "ALL").strip().upper()
        base_page = max(1, int(current_page))
        for nxt in (base_page + 1, base_page + 2):
            key = (norm_kind, nxt)
            if key not in self._prefetch_seen:
                self._prefetch_seen.add(key)
                self._prefetch_queue.append(key)
        self._wake_event.set()

    def enqueue_playable_checks(self, title_ids: list[str]) -> int:
        added = 0
        for raw in title_ids[:36]:
            tid = str(raw or "").strip()
            if not tid or tid in self._playable_seen:
                continue
            self._playable_seen.add(tid)
            self._playable_queue.append(tid)
            added += 1
        if added > 0:
            self._wake_event.set()
        return added

    def stop(self) -> None:
        self._stop_requested = True
        self._wake_event.set()

    def _is_offline_download_active(self) -> bool:
        oc = self.offline_cache
        if oc is None:
            return False
        if getattr(oc, "_active_episode_id", None) is not None:
            return True
        q = getattr(oc, "_queue", None)
        if q is not None:
            try:
                if not q.empty():
                    return True
            except Exception:
                pass
        return False

    def check_pause_reason(self) -> str | None:
        if is_db_over_soft_limit(self.settings.db_path, self.settings.max_db_size_mb):
            self.db_limit_reached = True
            return "DB_LIMIT_90_PERCENT"
        self.db_limit_reached = False
        if self.stream_tracker is not None and self.stream_tracker.is_active():
            return "ACTIVE_STREAMING"
        if self._is_offline_download_active():
            return "OFFLINE_DOWNLOAD_ACTIVE"
        return None

    def get_status(self) -> dict[str, Any]:
        wave_name, wave_year = self._waves[min(self._wave_idx, len(self._waves) - 1)]
        return {
            "enabled": bool(self.settings.harvester_enabled),
            "state": self.state,
            "paused_reason": self.paused_reason,
            "wave": wave_name,
            "current_year": wave_year,
            "current_page": self._current_page,
            "indexed_session": self.indexed_session,
            "db_limit_reached": self.db_limit_reached,
            "queue_realtime": len(self._realtime_queue),
            "queue_prefetch": len(self._prefetch_queue),
            "queue_playable": len(self._playable_queue),
            "last_run_at": self.last_run_at,
        }

    async def _load_persisted_cursor(self) -> None:
        try:
            row = await self.db.fetchone(
                "SELECT current_wave, current_year, current_page FROM harvester_state WHERE scope_key = 'global'"
            )
            if row is None:
                return
            saved_wave = str(row["current_wave"])
            saved_year = int(row["current_year"])
            saved_page = max(1, int(row["current_page"]))
            for idx, (w_name, w_year) in enumerate(self._waves):
                if w_name == saved_wave and w_year == saved_year:
                    self._wave_idx = idx
                    self._current_page = saved_page
                    return
        except Exception:
            pass

    async def _save_persisted_cursor(self) -> None:
        try:
            wave_name, wave_year = self._waves[min(self._wave_idx, len(self._waves) - 1)]
            await self.db.execute(
                """
                INSERT INTO harvester_state (
                    scope_key, current_wave, current_year, current_page, status, updated_at
                ) VALUES ('global', ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    current_wave = excluded.current_wave,
                    current_year = excluded.current_year,
                    current_page = excluded.current_page,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (wave_name, wave_year, self._current_page, self.state, now_iso()),
            )
        except Exception:
            pass

    async def _backfill_poster_urls(self) -> None:
        """Ensure poster_url/backdrop_url fall back to remote source URLs for on-demand poster proxy."""
        try:
            await self.db.execute(
                """
                UPDATE titles
                SET poster_url = poster_source_url
                WHERE (poster_url IS NULL OR trim(poster_url) = '')
                  AND poster_source_url IS NOT NULL
                  AND trim(poster_source_url) != ''
                """
            )
            await self.db.execute(
                """
                UPDATE titles
                SET backdrop_url = backdrop_source_url
                WHERE (backdrop_url IS NULL OR trim(backdrop_url) = '')
                  AND backdrop_source_url IS NOT NULL
                  AND trim(backdrop_source_url) != ''
                """
            )
        except Exception:
            pass

    async def _get_catalog_sources(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """
            SELECT * FROM sources
            WHERE enabled = 1 AND provider_key != 'seed_demo'
            ORDER BY COALESCE(catalog_priority, priority) ASC, priority ASC, source_id ASC
            """
        )
        return [dict(r) for r in rows]

    async def _run_realtime_item(self, title_id: str) -> int:
        row = await self.db.fetchone(
            """
            SELECT t.title_id, t.source_id, t.external_id,
                   s.provider_key, s.config_json, s.proxy_mode, s.proxy_profile_id, s.proxy_media
            FROM titles t
            JOIN sources s ON s.source_id = t.source_id
            WHERE t.title_id = ?
            """,
            (title_id,),
        )
        if row is None:
            return 0
        provider = self.registry.get(str(row["provider_key"]))
        if provider is None:
            return 0
        cfg = _parse_cfg(row["config_json"])
        try:
            proxy_policy = await resolve_source_proxy_policy(self.db, row)
            cfg["_proxy_policy"] = proxy_policy.to_config_dict()
        except Exception:
            pass
        try:
            sig = inspect.signature(provider.get_title_details)
            accepts_cfg = "config" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            coro = (
                provider.get_title_details(str(row["external_id"]), config=cfg)
                if accepts_cfg
                else provider.get_title_details(str(row["external_id"]))
            )
            detail = await asyncio.wait_for(coro, timeout=6.0)
            if detail is not None:
                cnt = await upsert_catalog_titles(
                    self.db,
                    None,
                    [detail],
                    source_id=str(row["source_id"]),
                    cache_images=False,
                )
                if cnt > 0:
                    await self._backfill_poster_urls()
                return cnt
        except Exception as exc:
            logger.debug("Harvester realtime refresh skipped for %s: %s", title_id, exc)
        return 0

    async def _probe_playable_title(self, title_id: str) -> str:
        """Silently verify a real stream on enabled extractors/bridges (no fake 'verified' from mere addon presence)."""
        from app.providers.base import released_episodes_count_sql

        row = await self.db.fetchone(
            f"""
            SELECT t.*,
                   {released_episodes_count_sql("t")} AS episodes_count
            FROM titles t
            WHERE t.title_id = ?
            """,
            (title_id,),
        )
        if row is None:
            return "unknown"
        cur_status = str(row["playable_status"] or "unknown") if "playable_status" in row.keys() else "unknown"
        if cur_status == "verified":
            return "verified"

        ext_ids = await get_title_external_ids(self.db, title_id)
        playable_sources = await self.db.fetchall(
            """
            SELECT * FROM sources
            WHERE enabled = 1
              AND provider_key IN (
                  'online_extractors', 'stremio_addon', 'lampac_bridge',
                  'playlist_provider', 'torznab', 'jacred', 'torrent_rss'
              )
            ORDER BY COALESCE(stream_priority, priority) ASC, priority ASC
            """
        )
        if not playable_sources:
            return "unknown"

        found_playable = False
        probed_online = False
        has_torrent_indexers = False
        for src in playable_sources:
            pkey = str(src["provider_key"])
            if pkey in ("torznab", "jacred", "torrent_rss"):
                has_torrent_indexers = True
                continue
            provider = self.registry.get(pkey)
            if provider is None:
                continue
            cfg = _parse_cfg(src["config_json"])
            proxy_policy = await resolve_source_proxy_policy(self.db, src)
            cfg["_proxy_policy"] = proxy_policy.to_config_dict()
            base_url = str(src["base_url"]) if src["base_url"] else None
            if pkey == "online_extractors" and hasattr(provider, "probe_title_availability"):
                probed_online = True
                ctx = PlaybackContextDTO(
                    title_id=title_id,
                    episode_id="",
                    title=str(row["title"]),
                    original_title=row["original_title"],
                    romaji_title=row["romaji_title"],
                    year=int(row["year"] or 0),
                    content_type=str(row["type"]),  # type: ignore[arg-type]
                    content_kind=str(row["content_kind"]),
                    season_number=1,
                    episode_number=1,
                    episodes_count=int(row["episodes_count"] or 0),
                    external_ids=ext_ids,
                    source_id=str(src["source_id"]),
                    source_base_url=base_url,
                    source_config=cfg,
                )
                try:
                    if await asyncio.wait_for(provider.probe_title_availability(ctx), timeout=6.0):
                        found_playable = True
                        break
                except Exception:
                    continue
            elif pkey == "lampac_bridge" and ext_ids and ext_ids.imdb_id:
                found_playable = True
                break

        # Smart Showcase check: also probe live torrent indexers (seeders >= 1) when online extractors didn't match
        if not found_playable and has_torrent_indexers:
            probed_online = True
            try:
                from app.services.torrserver import TorrentResolverService

                found_playable = await asyncio.wait_for(
                    TorrentResolverService.probe_title_has_live_torrent(
                        self.db,
                        self.registry,
                        title_row=dict(row),
                        min_seeders=1,
                        timeout_sec=5.0,
                    ),
                    timeout=6.0,
                )
            except Exception:
                pass

        new_status = "verified" if found_playable else ("unavailable" if probed_online else "unknown")
        if new_status != "unknown":
            await self.db.execute(
                "UPDATE titles SET playable_status = ?, playable_checked_at = ? WHERE title_id = ?",
                (new_status, now_iso(), title_id),
            )
            if self.ram_cache is not None:
                self.ram_cache.invalidate_prefix("catalog:")
        return new_status

    async def _run_prefetch_item(self, kind: str, page: int) -> int:
        sources = await self._get_catalog_sources()
        content_filter = await get_harvester_content_filter(self.db)
        indexed = 0
        kind_arg = None if kind == "ALL" else kind
        for src in sources:
            if self.check_pause_reason() is not None:
                break
            provider = self.registry.get(str(src["provider_key"]))
            if provider is None:
                continue
            proxy_policy = await resolve_source_proxy_policy(self.db, src)
            cfg = {
                **_parse_cfg(src.get("config_json")),
                "content_filter": content_filter,
                "_proxy_policy": proxy_policy.to_config_dict(),
            }
            base_url = str(src["base_url"]) if src.get("base_url") else None
            try:
                batch = await asyncio.wait_for(
                    provider.fetch_catalog(
                        kind_arg,
                        20,
                        page=page,
                        base_url=base_url,
                        config=cfg,
                    ),
                    timeout=8.0,
                )
                if batch:
                    filtered = [
                        t
                        for t in batch
                        if should_ingest_title(
                            original_language=t.original_language,
                            title=t.title,
                            description=t.short_description,
                            original_title=t.original_title,
                            vote_count=t.vote_count,
                            popularity=t.popularity,
                            content_kind=t.content_kind,
                            country_label=t.country_label,
                            series_status=t.series_status,
                            release_date=t.release_date,
                            year=t.year,
                            content_filter=content_filter,
                        )
                    ]
                    if filtered:
                        count = await upsert_catalog_titles(
                            self.db,
                            None,
                            filtered,
                            source_id=str(src["source_id"]),
                            cache_images=False,
                        )
                        indexed += count
            except Exception as exc:
                logger.debug("Harvester prefetch (%s p.%d) on %s failed: %s", kind, page, src["source_id"], exc)
        if indexed > 0:
            await self._backfill_poster_urls()
            if self.ram_cache is not None:
                self.ram_cache.invalidate_prefix("catalog:")
        return indexed

    async def _run_wave_step(self) -> int:
        if self._wave_idx >= len(self._waves):
            self._wave_idx = 0
            self._current_page = 1

        wave_name, target_year = self._waves[self._wave_idx]
        sources = await self._get_catalog_sources()
        content_filter = await get_harvester_content_filter(self.db)
        indexed = 0

        for src in sources:
            if self.check_pause_reason() is not None:
                break
            pkey = str(src["provider_key"])
            provider = self.registry.get(pkey)
            if provider is None:
                continue
            cfg = _parse_cfg(src.get("config_json"))
            proxy_policy = await resolve_source_proxy_policy(self.db, src)
            cfg_with_year = {
                **cfg,
                "harvester_year": target_year,
                "content_filter": content_filter,
                "_proxy_policy": proxy_policy.to_config_dict(),
            }
            base_url = str(src["base_url"]) if src.get("base_url") else None

            kinds_to_crawl: list[str | None]
            if pkey == "tmdb_catalog":
                kinds_to_crawl = ["MOVIE", "SERIES"]
            elif pkey in ("shikimori_catalog", "online_extractors"):
                kinds_to_crawl = ["ANIME"]
            else:
                kinds_to_crawl = [None]

            for kind_arg in kinds_to_crawl:
                if self.check_pause_reason() is not None:
                    break
                try:
                    batch = await asyncio.wait_for(
                        provider.fetch_catalog(
                            kind_arg,
                            20,
                            page=self._current_page,
                            base_url=base_url,
                            config=cfg_with_year,
                        ),
                        timeout=8.0,
                    )
                    if batch:
                        filtered = [
                            t
                            for t in batch
                            if should_ingest_title(
                                original_language=t.original_language,
                                title=t.title,
                                description=t.short_description,
                                original_title=t.original_title,
                                vote_count=t.vote_count,
                                popularity=t.popularity,
                                content_kind=t.content_kind,
                                country_label=t.country_label,
                                series_status=t.series_status,
                                release_date=t.release_date,
                                year=t.year,
                                content_filter=content_filter,
                            )
                        ]
                        if filtered:
                            count = await upsert_catalog_titles(
                                self.db,
                                None,
                                filtered,
                                source_id=str(src["source_id"]),
                                cache_images=False,
                            )
                            indexed += count
                except Exception as exc:
                    logger.debug(
                        "Harvester wave %s/%d p.%d failed on %s: %s",
                        wave_name,
                        target_year,
                        self._current_page,
                        src["source_id"],
                        exc,
                    )

        # Advance cursor cleanly
        self._current_page += 1
        if self._current_page > self._max_pages_per_year:
            self._current_page = 1
            self._wave_idx = (self._wave_idx + 1) % len(self._waves)
        await self._save_persisted_cursor()

        if indexed > 0:
            await self._backfill_poster_urls()
            if self.ram_cache is not None:
                self.ram_cache.invalidate_prefix("catalog:")
        return indexed

    async def step_once(self) -> dict[str, Any]:
        """Execute a single prioritized step (Realtime > Prefetch > Year Wave). Used by loop & tests."""
        pause = self.check_pause_reason()
        if pause is not None:
            self.state = "PAUSED_DB_LIMIT" if pause == "DB_LIMIT_90_PERCENT" else "PAUSED"
            self.paused_reason = pause
            return {"action": "paused", "reason": pause, "indexed": 0}

        self.paused_reason = None
        self.last_run_at = now_iso()

        if self._realtime_queue:
            tid = self._realtime_queue.popleft()
            self._realtime_seen.discard(tid)
            self.state = "REALTIME"
            cnt = await self._run_realtime_item(tid)
            self.indexed_session += cnt
            self.state = "IDLE"
            return {"action": "realtime", "title_id": tid, "indexed": cnt}

        if self._prefetch_queue:
            kind, page = self._prefetch_queue.popleft()
            self._prefetch_seen.discard((kind, page))
            self.state = "PREFETCH"
            cnt = await self._run_prefetch_item(kind, page)
            self.indexed_session += cnt
            self.state = "IDLE"
            return {"action": "prefetch", "kind": kind, "page": page, "indexed": cnt}

        if self._playable_queue:
            tid = self._playable_queue.popleft()
            self._playable_seen.discard(tid)
            self.state = "PROBING_PLAYABLE"
            status = await self._probe_playable_title(tid)
            self.state = "IDLE"
            return {"action": "probe_playable", "title_id": tid, "playable_status": status, "indexed": 0}

        wave_name, wave_year = self._waves[min(self._wave_idx, len(self._waves) - 1)]
        self.state = f"HARVESTING_{wave_name}"
        cnt = await self._run_wave_step()
        self.indexed_session += cnt
        self.state = "IDLE"
        return {"action": "wave", "wave": wave_name, "year": wave_year, "indexed": cnt}

    async def run_startup_warmup(self) -> int:
        """Warm up the first 3 pages of fresh titles on cold start when SQLite has < 300 titles."""
        if self.check_pause_reason() is not None:
            return 0
        try:
            row = await self.db.fetchone("SELECT COUNT(*) AS cnt FROM titles")
            existing_count = int(row["cnt"]) if row else 0
        except Exception:
            return 0

        threshold = int(getattr(self.settings, "startup_warmup_threshold", 300))
        if existing_count >= threshold:
            return 0

        pages_to_warm = max(1, int(getattr(self.settings, "startup_warmup_pages", 3)))
        sources = await self._get_catalog_sources()
        if not sources:
            return 0

        content_filter = await get_harvester_content_filter(self.db)
        indexed = 0
        self.state = "STARTUP_WARMUP"
        self.last_run_at = now_iso()

        for page in range(1, pages_to_warm + 1):
            if self._stop_requested or self.check_pause_reason() is not None:
                break
            for src in sources:
                if self._stop_requested or self.check_pause_reason() is not None:
                    break
                pkey = str(src["provider_key"])
                provider = self.registry.get(pkey)
                if provider is None:
                    continue
                proxy_policy = await resolve_source_proxy_policy(self.db, src)
                cfg = {
                    **_parse_cfg(src.get("config_json")),
                    "content_filter": content_filter,
                    "_proxy_policy": proxy_policy.to_config_dict(),
                }
                base_url = str(src["base_url"]) if src.get("base_url") else None
                if pkey == "tmdb_catalog":
                    kinds_to_warm: list[str | None] = ["MOVIE", "SERIES"]
                elif pkey in ("shikimori_catalog", "online_extractors"):
                    kinds_to_warm = ["ANIME"]
                else:
                    kinds_to_warm = [None]

                for kind_arg in kinds_to_warm:
                    if self._stop_requested or self.check_pause_reason() is not None:
                        break
                    try:
                        batch = await asyncio.wait_for(
                            provider.fetch_catalog(
                                kind_arg,
                                20,
                                page=page,
                                base_url=base_url,
                                config=cfg,
                            ),
                            timeout=8.0,
                        )
                        if batch:
                            filtered = [
                                t
                                for t in batch
                                if should_ingest_title(
                                    original_language=t.original_language,
                                    title=t.title,
                                    description=t.short_description,
                                    original_title=t.original_title,
                                    vote_count=t.vote_count,
                                    popularity=t.popularity,
                                    content_kind=t.content_kind,
                                    country_label=t.country_label,
                                    series_status=t.series_status,
                                    release_date=t.release_date,
                                    year=t.year,
                                    content_filter=content_filter,
                                    enforce_thresholds=False,
                                )
                            ]
                            if filtered:
                                cnt = await upsert_catalog_titles(
                                    self.db,
                                    None,
                                    filtered,
                                    source_id=str(src["source_id"]),
                                    cache_images=False,
                                )
                                indexed += cnt
                    except Exception as exc:
                        logger.debug(
                            "Startup warmup p.%d (%s) on %s failed: %s",
                            page,
                            kind_arg or "ALL",
                            src["source_id"],
                            exc,
                        )

        self.indexed_session += indexed
        self.state = "IDLE"
        if indexed > 0:
            await self._backfill_poster_urls()
            if self.ram_cache is not None:
                self.ram_cache.invalidate_prefix("catalog:")
        return indexed

    async def run_loop(self) -> None:
        await self._load_persisted_cursor()
        if self.settings.harvester_enabled:
            try:
                await self.run_startup_warmup()
            except asyncio.CancelledError:
                self.state = "STOPPED"
                raise
            except Exception as exc:
                logger.debug("Startup warmup skipped: %s", exc)
        interval = max(1.5, float(self.settings.harvester_min_interval_sec))
        while not self._stop_requested:
            try:
                if not self.settings.harvester_enabled:
                    self.state = "DISABLED"
                    await asyncio.sleep(5.0)
                    continue

                result = await self.step_once()
                delay = interval if result.get("action") in ("realtime", "prefetch") else max(interval, 4.0)
                if result.get("action") == "paused":
                    delay = 10.0

                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                self.state = "STOPPED"
                raise
            except Exception as exc:
                self.state = "ERROR"
                logger.warning("CatalogHarvester loop error: %s", exc)
                await asyncio.sleep(5.0)
