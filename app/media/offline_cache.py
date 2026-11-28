"""Manual atomic disk caching for episodes, directory rescan & 24h watched eviction."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import os
from pathlib import Path
import re
import shutil
from typing import Any
from urllib.parse import urljoin
import uuid

import httpx

from app.core.config import Settings
from app.core.errors import ApiError
from app.core.time_utils import now_iso, parse_iso_utc, utc_now
from app.db.connection import Database
from app.providers.registry import ProviderRegistry
from app.services.playback_service import PlaybackService

logger = logging.getLogger("beacon.offline_cache")

KEY_CACHE_DIR = "cache.dir"
KEY_MIN_FREE_BYTES = "cache.min_free_bytes"
KEY_AUTO_CLEANUP_24H = "cache.auto_cleanup_24h"
VALID_VIDEO_EXTS = {".mp4", ".mkv", ".ts"}
SXXEXX_RE = re.compile(
    r"^(?P<name>.+?)\s+[Ss](?P<season>\d{1,3})[Ee](?P<ep>\d{1,4})(?:\b|$)"
)


def _norm_name(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"[^\wа-яё]+", "", str(text).casefold(), flags=re.UNICODE)


def canonical_cache_filename(
    title_name: str,
    season_number: int,
    episode_number: int,
    *,
    ext: str = ".mp4",
) -> str:
    safe = re.sub(r'[\\/:*?"<>|]+', " ", (title_name or "BeaconMedia")).strip()
    safe = re.sub(r"\s+", " ", safe).strip(" .")
    if not safe:
        safe = "BeaconMedia"
    if len(safe) > 72:
        safe = safe[:72].strip(" .")
    s_num = max(0, int(season_number))
    e_num = max(0, int(episode_number))
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    if clean_ext.lower() not in VALID_VIDEO_EXTS:
        clean_ext = ".mp4"
    return f"{safe} S{s_num:02d}E{e_num:02d}{clean_ext.lower()}"


def check_cache_dir_writable(path_str: str | Path) -> dict[str, Any]:
    """Validate directory path, test write permissions on disk/SD card, and return free space."""
    raw = str(path_str or "").strip()
    if not raw:
        return {
            "ok": False,
            "writable": False,
            "path": raw,
            "error": "Путь к папке кэша не указан",
            "free_bytes": 0,
            "total_bytes": 0,
            "free_gb": 0.0,
        }
    target = Path(raw).expanduser()
    probe_file: Path | None = None
    try:
        target.mkdir(parents=True, exist_ok=True)
        if not target.is_dir():
            return {
                "ok": False,
                "writable": False,
                "path": str(target),
                "error": "Указанный путь не является директорией",
                "free_bytes": 0,
                "total_bytes": 0,
                "free_gb": 0.0,
            }
        probe_file = target / f".beacon_probe_{uuid.uuid4().hex[:8]}"
        probe_file.write_bytes(b"beacon-ok")
        usage = shutil.disk_usage(target)
        return {
            "ok": True,
            "writable": True,
            "path": str(target),
            "error": None,
            "free_bytes": int(usage.free),
            "total_bytes": int(usage.total),
            "free_gb": round(usage.free / (1024**3), 2),
        }
    except Exception as exc:
        free_b = 0
        total_b = 0
        try:
            probe_usage_path = target if target.exists() else target.parent
            if probe_usage_path.exists():
                u = shutil.disk_usage(probe_usage_path)
                free_b = int(u.free)
                total_b = int(u.total)
        except Exception:
            pass
        return {
            "ok": False,
            "writable": False,
            "path": str(target),
            "error": f"Нет прав записи или путь недоступен: {exc}",
            "free_bytes": free_b,
            "total_bytes": total_b,
            "free_gb": round(free_b / (1024**3), 2),
        }
    finally:
        if probe_file is not None:
            try:
                probe_file.unlink(missing_ok=True)
            except Exception:
                pass


class OfflineCacheService:
    """Strict single-worker manual episode downloader + disk scanner + 24h cleanup."""

    def __init__(
        self,
        db: Database,
        registry: ProviderRegistry,
        settings: Settings,
        http_client: httpx.AsyncClient,
    ) -> None:
        self.db = db
        self.registry = registry
        self.settings = settings
        self.http_client = http_client
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._worker_task: asyncio.Task[None] | None = None
        self._active_episode_id: str | None = None
        self._cancel_requested: set[str] = set()

    def default_cache_dir(self) -> Path:
        if self.settings.media_cache_dir is not None:
            return self.settings.media_cache_dir
        return self.settings.data_dir / "media_cache"

    async def get_settings(self) -> dict[str, Any]:
        rows = await self.db.fetchall(
            "SELECT key, value_text FROM app_settings WHERE key IN (?, ?, ?)",
            (KEY_CACHE_DIR, KEY_MIN_FREE_BYTES, KEY_AUTO_CLEANUP_24H),
        )
        raw = {str(r["key"]): str(r["value_text"]) for r in rows}

        cache_dir_str = raw.get(KEY_CACHE_DIR) or str(self.default_cache_dir())
        try:
            min_free_bytes = int(
                raw.get(KEY_MIN_FREE_BYTES) or self.settings.media_cache_min_free_bytes
            )
        except ValueError:
            min_free_bytes = self.settings.media_cache_min_free_bytes
        min_free_bytes = max(100 * 1024 * 1024, min_free_bytes)

        if KEY_AUTO_CLEANUP_24H in raw:
            auto_cleanup = raw[KEY_AUTO_CLEANUP_24H].strip().lower() in ("1", "true", "yes", "on")
        else:
            auto_cleanup = bool(self.settings.media_cache_auto_cleanup_24h)

        probe = check_cache_dir_writable(cache_dir_str)
        return {
            "media_cache_dir": cache_dir_str,
            "min_free_bytes": min_free_bytes,
            "min_free_gb": round(min_free_bytes / (1024**3), 2),
            "auto_cleanup_24h": auto_cleanup,
            "dir_writable": bool(probe["writable"]),
            "dir_error": probe["error"],
            "disk_free_bytes": int(probe["free_bytes"]),
            "disk_total_bytes": int(probe["total_bytes"]),
            "disk_free_gb": float(probe["free_gb"]),
        }

    async def update_settings(
        self,
        *,
        media_cache_dir: str | None = None,
        min_free_gb: float | None = None,
        min_free_bytes: int | None = None,
        auto_cleanup_24h: bool | None = None,
    ) -> dict[str, Any]:
        now_str = now_iso()
        if media_cache_dir is not None:
            probe = check_cache_dir_writable(media_cache_dir)
            if not probe["ok"]:
                raise ApiError(
                    400,
                    "CACHE_DIR_NOT_WRITABLE",
                    str(probe["error"] or "Папка кэша недоступна для записи"),
                )
            await self.db.execute(
                """
                INSERT INTO app_settings (key, value_text, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_text = excluded.value_text, updated_at = excluded.updated_at
                """,
                (KEY_CACHE_DIR, str(probe["path"]), now_str),
            )

        resolved_min_bytes: int | None = None
        if min_free_bytes is not None:
            resolved_min_bytes = max(100 * 1024 * 1024, int(min_free_bytes))
        elif min_free_gb is not None:
            resolved_min_bytes = max(100 * 1024 * 1024, int(float(min_free_gb) * (1024**3)))

        if resolved_min_bytes is not None:
            await self.db.execute(
                """
                INSERT INTO app_settings (key, value_text, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_text = excluded.value_text, updated_at = excluded.updated_at
                """,
                (KEY_MIN_FREE_BYTES, str(resolved_min_bytes), now_str),
            )

        if auto_cleanup_24h is not None:
            await self.db.execute(
                """
                INSERT INTO app_settings (key, value_text, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_text = excluded.value_text, updated_at = excluded.updated_at
                """,
                (KEY_AUTO_CLEANUP_24H, "1" if auto_cleanup_24h else "0", now_str),
            )

        return await self.get_settings()

    def ensure_worker_running(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._worker_loop(), name="beacon-offline-cache-worker"
            )

    async def stop(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await asyncio.wait_for(self._worker_task, timeout=1.0)
            except (asyncio.CancelledError, Exception):
                pass
        self._worker_task = None

    async def _worker_loop(self) -> None:
        while True:
            episode_id = await self._queue.get()
            try:
                if episode_id in self._cancel_requested:
                    self._cancel_requested.discard(episode_id)
                    continue
                self._active_episode_id = episode_id
                await self._download_one(episode_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Offline cache worker error for %s: %s", episode_id, exc)
            finally:
                self._active_episode_id = None
                self._queue.task_done()

    async def enqueue_episode(
        self,
        title_id: str,
        episode_id: str,
        *,
        profile_id: str = "prof_main_web",
        voiceover: str | None = None,
    ) -> dict[str, Any]:
        ep = await self.db.fetchone(
            """
            SELECT e.*, t.title AS title_name
            FROM episodes e
            JOIN titles t ON t.title_id = e.title_id
            WHERE e.title_id = ? AND e.episode_id = ?
            """,
            (title_id, episode_id),
        )
        if ep is None:
            raise ApiError(404, "EPISODE_NOT_FOUND", f"Серия '{episode_id}' не найдена")

        cfg = await self.get_settings()
        if not cfg["dir_writable"]:
            raise ApiError(
                400,
                "CACHE_DIR_NOT_WRITABLE",
                str(cfg["dir_error"] or "Папка кэша недоступна для записи"),
            )
        if int(cfg["disk_free_bytes"]) < int(cfg["min_free_bytes"]):
            raise ApiError(
                507,
                "INSUFFICIENT_DISK_SPACE",
                f"Недостаточно свободного места: доступно {cfg['disk_free_gb']} ГБ, порог {cfg['min_free_gb']} ГБ",
            )

        existing = await self.db.fetchone(
            "SELECT * FROM cached_episodes WHERE episode_id = ?", (episode_id,)
        )
        if (
            existing is not None
            and str(existing["status"]) == "READY"
            and os.path.isfile(str(existing["file_path"]))
        ):
            return dict(existing)

        cache_dir = Path(str(cfg["media_cache_dir"]))
        fname = canonical_cache_filename(
            str(ep["title_name"]),
            int(ep["season_number"]),
            int(ep["episode_number"]),
            ext=".mp4",
        )
        target_path = cache_dir / fname
        now_str = now_iso()
        cache_id = f"cache_{uuid.uuid4().hex[:12]}"

        self._cancel_requested.discard(episode_id)
        await self.db.execute(
            """
            INSERT INTO cached_episodes (
                cache_id, title_id, episode_id, season_number, episode_number,
                voiceover, file_path, file_name, size_bytes, total_bytes,
                status, error_message, watched_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'QUEUED', NULL, NULL, ?, ?)
            ON CONFLICT(episode_id) DO UPDATE SET
                voiceover = COALESCE(excluded.voiceover, cached_episodes.voiceover),
                file_path = excluded.file_path,
                file_name = excluded.file_name,
                size_bytes = 0,
                total_bytes = 0,
                status = 'QUEUED',
                error_message = NULL,
                watched_at = NULL,
                updated_at = excluded.updated_at
            """,
            (
                cache_id,
                title_id,
                episode_id,
                int(ep["season_number"]),
                int(ep["episode_number"]),
                voiceover,
                str(target_path),
                fname,
                now_str,
                now_str,
            ),
        )
        self.ensure_worker_running()
        await self._queue.put(episode_id)
        row = await self.db.fetchone(
            "SELECT * FROM cached_episodes WHERE episode_id = ?", (episode_id,)
        )
        assert row is not None
        return dict(row)

    async def enqueue_season(
        self,
        title_id: str,
        season_number: int,
        *,
        profile_id: str = "prof_main_web",
        voiceover: str | None = None,
    ) -> list[dict[str, Any]]:
        eps = await self.db.fetchall(
            """
            SELECT episode_id FROM episodes
            WHERE title_id = ? AND season_number = ?
            ORDER BY episode_number ASC
            """,
            (title_id, season_number),
        )
        if not eps:
            raise ApiError(
                404,
                "SEASON_NOT_FOUND",
                f"Сезон {season_number} для тайтла '{title_id}' не найден",
            )
        queued: list[dict[str, Any]] = []
        for ep in eps:
            queued.append(
                await self.enqueue_episode(
                    title_id,
                    str(ep["episode_id"]),
                    profile_id=profile_id,
                    voiceover=voiceover,
                )
            )
        return queued

    async def delete_episode(self, episode_id: str) -> bool:
        self._cancel_requested.add(episode_id)
        row = await self.db.fetchone(
            "SELECT file_path FROM cached_episodes WHERE episode_id = ?", (episode_id,)
        )
        if row is None:
            return False
        fpath = Path(str(row["file_path"]))
        for p in (fpath, fpath.with_suffix(fpath.suffix + ".part")):
            try:
                if p.exists():
                    p.unlink()
            except Exception as exc:
                logger.warning("Failed to unlink %s: %s", p, exc)
        await self.db.execute(
            "DELETE FROM cached_episodes WHERE episode_id = ?", (episode_id,)
        )
        return True

    async def _download_one(self, episode_id: str) -> None:
        row = await self.db.fetchone(
            """
            SELECT ce.*, t.title AS title_name
            FROM cached_episodes ce
            JOIN titles t ON t.title_id = ce.title_id
            WHERE ce.episode_id = ?
            """,
            (episode_id,),
        )
        if row is None:
            return
        title_id = str(row["title_id"])
        season_num = int(row["season_number"])
        ep_num = int(row["episode_number"])
        title_name = str(row["title_name"])
        voiceover = str(row["voiceover"]) if row["voiceover"] else None

        cfg = await self.get_settings()
        min_free = int(cfg["min_free_bytes"])
        cache_dir = Path(str(cfg["media_cache_dir"]))
        probe = check_cache_dir_writable(cache_dir)
        if not probe["ok"] or int(probe["free_bytes"]) < min_free:
            await self._mark_error(
                episode_id,
                str(probe["error"] or f"Свободного места меньше порога ({cfg['min_free_gb']} ГБ)"),
            )
            return

        now_str = now_iso()
        await self.db.execute(
            "UPDATE cached_episodes SET status = 'DOWNLOADING', updated_at = ? WHERE episode_id = ?",
            (now_str, episode_id),
        )

        part_path: Path | None = None
        try:
            bundle = await PlaybackService.resolve_stream_chain(
                self.db,
                self.registry,
                self.settings,
                profile_id="prof_main_web",
                title_id=title_id,
                episode_id=episode_id,
                max_height=1080,
                capabilities={},
                preferred_voiceovers=[voiceover] if voiceover else None,
                force_refresh=True,
                bypass_offline_cache=True,
            )
            resolved = bundle["resolved"]
            upstream_url = str(resolved.upstream_url)
            headers = dict(resolved.http_headers or {})
            is_hls = (
                resolved.format == "HLS"
                or ".m3u8" in upstream_url.lower().split("?")[0]
            )
            ext = ".ts" if is_hls else ".mp4"
            fname = canonical_cache_filename(title_name, season_num, ep_num, ext=ext)
            final_path = cache_dir / fname
            part_path = final_path.with_suffix(final_path.suffix + ".part")

            await self.db.execute(
                "UPDATE cached_episodes SET file_path = ?, file_name = ?, voiceover = COALESCE(voiceover, ?), updated_at = ? WHERE episode_id = ?",
                (str(final_path), fname, resolved.studio_name, now_iso(), episode_id),
            )

            if is_hls:
                written = await self._download_hls_atomic(
                    episode_id, upstream_url, headers, part_path, cache_dir, min_free
                )
            else:
                written = await self._download_direct_atomic(
                    episode_id, upstream_url, headers, part_path, cache_dir, min_free
                )

            if episode_id in self._cancel_requested:
                raise RuntimeError("Загрузка отменена пользователем")

            os.replace(part_path, final_path)
            part_path = None
            await self.db.execute(
                """
                UPDATE cached_episodes
                SET status = 'READY',
                    file_path = ?,
                    file_name = ?,
                    size_bytes = ?,
                    total_bytes = ?,
                    error_message = NULL,
                    updated_at = ?
                WHERE episode_id = ?
                """,
                (str(final_path), fname, written, written, now_iso(), episode_id),
            )
        except Exception as exc:
            await self._mark_error(episode_id, str(exc))
        finally:
            if part_path is not None:
                try:
                    part_path.unlink(missing_ok=True)
                except Exception:
                    pass

    async def _download_direct_atomic(
        self,
        episode_id: str,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        cache_dir: Path,
        min_free_bytes: int,
    ) -> int:
        written = 0
        last_db_bytes = 0
        async with self.http_client.stream("GET", url, headers=headers, timeout=60.0) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"Источник вернул HTTP {resp.status_code}")
            cl_hdr = resp.headers.get("content-length")
            total_bytes = int(cl_hdr) if (cl_hdr and cl_hdr.isdigit()) else 0
            if total_bytes > 0:
                free_now = shutil.disk_usage(cache_dir).free
                if (free_now - total_bytes) < min_free_bytes:
                    raise RuntimeError("Файл превышает допустимый резерв свободного места")
            await self.db.execute(
                "UPDATE cached_episodes SET total_bytes = ?, updated_at = ? WHERE episode_id = ?",
                (total_bytes, now_iso(), episode_id),
            )

            with open(part_path, "wb") as fp:
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    if episode_id in self._cancel_requested:
                        raise RuntimeError("Загрузка отменена")
                    if not chunk:
                        continue
                    fp.write(chunk)
                    written += len(chunk)
                    if (written - last_db_bytes) >= 524288:
                        last_db_bytes = written
                        if shutil.disk_usage(cache_dir).free < min_free_bytes:
                            raise RuntimeError("Свободное место ниже порога безопасности")
                        await self.db.execute(
                            "UPDATE cached_episodes SET size_bytes = ?, updated_at = ? WHERE episode_id = ?",
                            (written, now_iso(), episode_id),
                        )
                fp.flush()
                os.fsync(fp.fileno())
        return written

    async def _download_hls_atomic(
        self,
        episode_id: str,
        playlist_url: str,
        headers: dict[str, str],
        part_path: Path,
        cache_dir: Path,
        min_free_bytes: int,
    ) -> int:
        text_resp = await self.http_client.get(playlist_url, headers=headers, timeout=15.0)
        if text_resp.status_code >= 400:
            raise RuntimeError(f"Плейлист HLS вернул HTTP {text_resp.status_code}")
        lines = [ln.strip() for ln in text_resp.text.splitlines() if ln.strip()]

        # If master playlist, pick first compatible media playlist
        if any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines):
            variant_rel = next((ln for ln in lines if not ln.startswith("#")), None)
            if not variant_rel:
                raise RuntimeError("Пустой мастер-плейлист HLS")
            variant_url = urljoin(str(text_resp.url), variant_rel)
            text_resp = await self.http_client.get(variant_url, headers=headers, timeout=15.0)
            if text_resp.status_code >= 400:
                raise RuntimeError(f"Вариант HLS вернул HTTP {text_resp.status_code}")
            lines = [ln.strip() for ln in text_resp.text.splitlines() if ln.strip()]

        base = str(text_resp.url)
        segments: list[str] = []
        for ln in lines:
            if ln.startswith("#EXT-X-MAP:"):
                m = re.search(r'URI="([^"]+)"', ln)
                if m:
                    segments.append(urljoin(base, m.group(1)))
            elif not ln.startswith("#"):
                segments.append(urljoin(base, ln))

        if not segments:
            raise RuntimeError("В плейлисте HLS не найдены видеосегменты")

        written = 0
        total_segs = len(segments)
        with open(part_path, "wb") as fp:
            for idx, seg_url in enumerate(segments, start=1):
                if episode_id in self._cancel_requested:
                    raise RuntimeError("Загрузка отменена")
                if shutil.disk_usage(cache_dir).free < min_free_bytes:
                    raise RuntimeError("Свободное место ниже порога безопасности")
                async with self.http_client.stream("GET", seg_url, headers=headers, timeout=25.0) as sresp:
                    if sresp.status_code >= 400:
                        raise RuntimeError(f"Сегмент {idx} вернул HTTP {sresp.status_code}")
                    async for chunk in sresp.aiter_bytes(chunk_size=65536):
                        if chunk:
                            fp.write(chunk)
                            written += len(chunk)
                est_total = int(written * (total_segs / idx)) if idx < total_segs else written
                await self.db.execute(
                    "UPDATE cached_episodes SET size_bytes = ?, total_bytes = ?, updated_at = ? WHERE episode_id = ?",
                    (written, est_total, now_iso(), episode_id),
                )
            fp.flush()
            os.fsync(fp.fileno())
        return written

    async def _mark_error(self, episode_id: str, reason: str) -> None:
        await self.db.execute(
            """
            UPDATE cached_episodes
            SET status = 'ERROR', error_message = ?, updated_at = ?
            WHERE episode_id = ?
            """,
            (reason[:300], now_iso(), episode_id),
        )

    async def scan_cache_directory(self) -> dict[str, Any]:
        """Reconcile DB entries with disk and adopt files matching <Title> S01E01.(mp4|mkv|ts)."""
        cfg = await self.get_settings()
        cache_dir = Path(str(cfg["media_cache_dir"]))
        if not cache_dir.exists() or not cache_dir.is_dir():
            return {"scanned_files": 0, "adopted": 0, "pruned_missing": 0, "ready_count": 0}

        # 1. Remove READY DB entries whose files disappeared on disk
        existing_rows = await self.db.fetchall("SELECT * FROM cached_episodes")
        pruned_missing = 0
        for row in existing_rows:
            if str(row["status"]) == "READY" and not os.path.isfile(str(row["file_path"])):
                await self.db.execute(
                    "DELETE FROM cached_episodes WHERE episode_id = ?",
                    (str(row["episode_id"]),),
                )
                pruned_missing += 1

        # 2. Index titles in SQLite by normalized titles
        title_rows = await self.db.fetchall(
            "SELECT title_id, type, title, original_title, romaji_title FROM titles"
        )
        title_idx: dict[str, tuple[str, str]] = {}
        for tr in title_rows:
            tid = str(tr["title_id"])
            ttype = str(tr["type"])
            for cand in (tr["title"], tr["original_title"], tr["romaji_title"]):
                nk = _norm_name(cand)
                if nk:
                    title_idx.setdefault(nk, (tid, ttype))

        adopted = 0
        scanned_files = 0
        now_str = now_iso()

        candidates: list[Path] = []
        for root, _dirs, files in os.walk(cache_dir):
            # Depth limit 2 levels inside cache_dir
            rel_parts = Path(root).relative_to(cache_dir).parts
            if len(rel_parts) > 2:
                continue
            for fn in files:
                p = Path(root) / fn
                if p.suffix.lower() in VALID_VIDEO_EXTS:
                    candidates.append(p)

        for file_path in candidates:
            scanned_files += 1
            stem = file_path.stem
            m = SXXEXX_RE.match(stem)
            matched_title_id: str | None = None
            season_num = 0
            ep_num = 0
            if m:
                nk = _norm_name(m.group("name"))
                hit = title_idx.get(nk)
                if hit:
                    matched_title_id = hit[0]
                    season_num = int(m.group("season"))
                    ep_num = int(m.group("ep"))
            else:
                nk = _norm_name(stem)
                hit = title_idx.get(nk)
                if hit:
                    matched_title_id = hit[0]
                    season_num = 0
                    ep_num = 0

            if not matched_title_id:
                continue

            ep_row = await self.db.fetchone(
                """
                SELECT episode_id, season_number, episode_number
                FROM episodes
                WHERE title_id = ? AND season_number = ? AND episode_number = ?
                """,
                (matched_title_id, season_num, ep_num),
            )
            if ep_row is None and season_num == 0 and ep_num == 0:
                ep_row = await self.db.fetchone(
                    """
                    SELECT episode_id, season_number, episode_number
                    FROM episodes WHERE title_id = ?
                    ORDER BY season_number ASC, episode_number ASC LIMIT 1
                    """,
                    (matched_title_id,),
                )
            if ep_row is None:
                continue

            ep_id = str(ep_row["episode_id"])
            fsize = int(file_path.stat().st_size)
            cache_id = f"cache_{uuid.uuid4().hex[:12]}"
            await self.db.execute(
                """
                INSERT INTO cached_episodes (
                    cache_id, title_id, episode_id, season_number, episode_number,
                    voiceover, file_path, file_name, size_bytes, total_bytes,
                    status, error_message, watched_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 'READY', NULL, NULL, ?, ?)
                ON CONFLICT(episode_id) DO UPDATE SET
                    file_path = excluded.file_path,
                    file_name = excluded.file_name,
                    size_bytes = excluded.size_bytes,
                    total_bytes = excluded.total_bytes,
                    status = 'READY',
                    error_message = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    cache_id,
                    matched_title_id,
                    ep_id,
                    int(ep_row["season_number"]),
                    int(ep_row["episode_number"]),
                    str(file_path),
                    file_path.name,
                    fsize,
                    fsize,
                    now_str,
                    now_str,
                ),
            )
            adopted += 1

        ready_row = await self.db.fetchone(
            "SELECT COUNT(*) AS cnt FROM cached_episodes WHERE status = 'READY'"
        )
        return {
            "scanned_files": scanned_files,
            "adopted": adopted,
            "pruned_missing": pruned_missing,
            "ready_count": int(ready_row["cnt"]) if ready_row else 0,
        }

    async def cleanup_watched_after_24h(self) -> int:
        """Delete READY cached episodes marked watched >= 24h ago when auto_cleanup_24h is on."""
        cfg = await self.get_settings()
        if not cfg["auto_cleanup_24h"]:
            return 0
        now_dt = utc_now()
        rows = await self.db.fetchall(
            """
            SELECT episode_id, file_path, watched_at
            FROM cached_episodes
            WHERE status = 'READY' AND watched_at IS NOT NULL
            """
        )
        removed = 0
        for row in rows:
            w_dt = parse_iso_utc(str(row["watched_at"]))
            if w_dt is None:
                continue
            if (now_dt - w_dt) >= timedelta(hours=24):
                try:
                    p = Path(str(row["file_path"]))
                    if p.exists():
                        p.unlink()
                except Exception as exc:
                    logger.warning("24h cleanup failed to unlink %s: %s", row["file_path"], exc)
                await self.db.execute(
                    "DELETE FROM cached_episodes WHERE episode_id = ?",
                    (str(row["episode_id"]),),
                )
                removed += 1
        return removed
