"""TorrServer HTTP API client, settings store, episode file picker & unified torrent resolver."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import ipaddress
import json
import logging
import math
import re
import shutil
import time
from typing import Any, Mapping
from urllib.parse import quote, urlencode, urlparse

import httpx

from app.core.beacon_bridge import beacon_bridge
from app.core.errors import ApiError
from app.core.proxy_router import (
    create_http_client,
    resolve_default_proxy_url,
    resolve_source_proxy_policy,
)
from app.core.time_utils import now_iso
from app.db.connection import Database
from app.providers.base import PlaybackContextDTO, TitleExternalIdsDTO
from app.providers.metadata_catalog import get_title_external_ids, upsert_title_external_ids
from app.providers.registry import ProviderRegistry
from app.providers.torrents.models import (
    TorrentCandidateDTO,
    build_magnet_uri,
    extract_info_hash,
    format_bytes_human,
)

logger = logging.getLogger("beacon.torrserver")

TORRSERVER_SETTINGS_KEY = "torrserver_config"
TORRSERVER_MASKED_PASSWORD = "***MASKED***"

VIDEO_EXTENSIONS = (
    ".mkv",
    ".mp4",
    ".m4v",
    ".avi",
    ".webm",
    ".mov",
    ".ts",
    ".m2ts",
    ".flv",
    ".wmv",
)

_EP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"S(\d{1,2})\s*[.\-_ ]?E(\d{1,3})", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})x(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"Season\s*(\d{1,2}).*?Episode\s*(\d{1,3})", re.IGNORECASE),
    re.compile(r"Сезон\s*(\d{1,2}).*?Серия\s*(\d{1,3})", re.IGNORECASE),
)
_EP_ONLY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9])E[Pp]?[.\-_ ]?0*(\d{1,3})(?:v\d)?(?![A-Za-z0-9])", re.IGNORECASE),
    re.compile(r"(?:^|[\s._\-])-\s*(\d{1,3})(?:v\d)?(?:[\s._\-\[\(]|$)"),
    re.compile(r"(?:Episode|Ep\.?|Серия|Seriya)\s*0*(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\b0*(\d{1,3})(?:\s*-\s*[яй])?\s*(?:сери[яиюё]|seriya)\b", re.IGNORECASE),
    re.compile(r"\[0*(\d{1,3})(?:v\d)?\]"),
)
_SAMPLE_RE = re.compile(r"(?:^|[/\\._\-\s])(sample|trailer|ncop|nced|pv\d*|cm\d*|menu)(?:[/\\._\-\s]|$)", re.IGNORECASE)


def validate_torrserver_url(raw_url: str) -> str:
    """Validate TorrServer URL: require http/https and block cloud metadata link-local addresses."""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ApiError(400, "INVALID_TORRSERVER_URL", "URL TorrServer должен начинаться с http:// или https://")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ApiError(400, "INVALID_TORRSERVER_URL", "Укажите хост TorrServer")
    if host in ("169.254.169.254", "metadata.google.internal", "metadata"):
        raise ApiError(403, "TORRSERVER_HOST_BLOCKED", "Недопустимый адрес хоста")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ApiError(403, "TORRSERVER_HOST_BLOCKED", "Link-local / multicast адрес запрещён")
    except ValueError:
        pass
    return cleaned


def default_torrserver_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "url": "",
        "username": "",
        "password": "",
        "max_torrents": 10,
        "auto_cleanup": True,
        "prefer_remux_for_mkv": False,
    }


def mask_torrserver_config(cfg: Mapping[str, Any]) -> dict[str, Any]:
    has_pw = bool(str(cfg.get("password") or "").strip())
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "url": str(cfg.get("url") or "").strip(),
        "username": str(cfg.get("username") or "").strip(),
        "password": TORRSERVER_MASKED_PASSWORD if has_pw else "",
        "has_password": has_pw,
        "max_torrents": max(1, min(200, int(cfg.get("max_torrents") or 10))),
        "auto_cleanup": bool(cfg.get("auto_cleanup", True)),
        "prefer_remux_for_mkv": bool(cfg.get("prefer_remux_for_mkv", False)),
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
    }


async def get_torrserver_config(db: Database) -> dict[str, Any]:
    base = default_torrserver_config()
    try:
        row = await db.fetchone(
            "SELECT value_json FROM app_settings WHERE key = ?",
            (TORRSERVER_SETTINGS_KEY,),
        )
        if row and row["value_json"]:
            parsed = json.loads(str(row["value_json"]))
            if isinstance(parsed, dict):
                base.update(parsed)
    except Exception:
        pass
    return base


async def save_torrserver_config(
    db: Database,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    existing = await get_torrserver_config(db)
    url_raw = str(payload.get("url") if "url" in payload else existing.get("url") or "").strip()
    clean_url = validate_torrserver_url(url_raw) if url_raw else ""

    username = str(payload.get("username") if "username" in payload else existing.get("username") or "").strip()
    if "password" in payload:
        raw_pw = str(payload.get("password") or "")
        if raw_pw == TORRSERVER_MASKED_PASSWORD:
            password = str(existing.get("password") or "")
        else:
            password = raw_pw
    else:
        password = str(existing.get("password") or "")

    try:
        max_t = max(1, min(200, int(payload.get("max_torrents", existing.get("max_torrents", 10)))))
    except (TypeError, ValueError):
        max_t = 10

    merged = {
        "enabled": bool(payload.get("enabled", bool(clean_url))) and bool(clean_url),
        "url": clean_url,
        "username": username,
        "password": password,
        "max_torrents": max_t,
        "auto_cleanup": bool(payload.get("auto_cleanup", existing.get("auto_cleanup", True))),
        "prefer_remux_for_mkv": bool(
            payload.get("prefer_remux_for_mkv", existing.get("prefer_remux_for_mkv", False))
        ),
    }
    now = now_iso()
    await db.execute(
        """
        INSERT INTO app_settings (key, value_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value_json = excluded.value_json,
            updated_at = excluded.updated_at
        """,
        (TORRSERVER_SETTINGS_KEY, json.dumps(merged, ensure_ascii=False), now),
    )
    return merged


def _parse_file_season_episode(path: str) -> tuple[int | None, int | None]:
    name = (path or "").replace("\\", "/")
    for pat in _EP_PATTERNS:
        m = pat.search(name)
        if m:
            return int(m.group(1)), int(m.group(2))
    # Detect season from parent folder if present (e.g. 'Season 02/05.mkv')
    season_dir: int | None = None
    m_dir = re.search(r"(?:Season|S|Сезон)\s*0?(\d{1,2})\b", name, re.IGNORECASE)
    if m_dir:
        season_dir = int(m_dir.group(1))
    basename = name.rsplit("/", 1)[-1]
    for pat in _EP_ONLY_PATTERNS:
        m = pat.search(basename)
        if m:
            return season_dir, int(m.group(1))
    return season_dir, None


def is_video_filename(path: str) -> bool:
    low = (path or "").strip().lower()
    return any(low.endswith(ext) for ext in VIDEO_EXTENSIONS)


@dataclass
class TorrServerFileDTO:
    id: int
    path: str
    name: str
    length: int
    is_video: bool
    season: int | None = None
    episode: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["size_label"] = format_bytes_human(self.length)
        return d


def build_external_player_links(stream_http_url: str, title: str | None = None) -> dict[str, str]:
    """Generate external player deep links (vlc://, Android intent://, raw HTTP) for complex MKV codecs."""
    clean = (stream_http_url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return {"http": clean, "vlc": "", "intent": ""}
    parsed = urlparse(clean)
    scheme = parsed.scheme
    without_scheme = clean[len(f"{scheme}://") :]
    safe_title = quote((title or "Beacon Media").strip()[:120], safe="")
    intent_url = (
        f"intent://{without_scheme}#Intent;scheme={scheme};type=video/*;"
        f"S.title={safe_title};end"
    )
    return {
        "http": clean,
        "vlc": f"vlc://{clean}",
        "intent": intent_url,
    }


async def ensure_imdb_id_for_title(
    db: Database,
    registry: ProviderRegistry | None,
    *,
    title_id: str,
    title_row: Mapping[str, Any],
    ext_ids: TitleExternalIdsDTO | None,
) -> TitleExternalIdsDTO | None:
    """Enrich missing imdb_id from TMDB /movie|/tv/{id}/external_ids or TVmaze (with proxy support)."""
    if ext_ids and ext_ids.imdb_id:
        return ext_ids

    tmdb_id = ext_ids.tmdb_id if ext_ids else None
    tmdb_media_type = ext_ids.tmdb_media_type if ext_ids else None
    tvmaze_id = ext_ids.tvmaze_id if ext_ids else None

    if tmdb_id is None:
        ext_ref = str(title_row.get("external_id") or "").strip()
        m_ref = re.match(r"^(movie|tv):(\d+)$", ext_ref, re.IGNORECASE)
        if m_ref:
            tmdb_media_type = tmdb_media_type or m_ref.group(1).lower()
            tmdb_id = int(m_ref.group(2))
        else:
            m_tid = re.match(r"^ttl_tmdb_(movie|tv)_(\d+)$", title_id, re.IGNORECASE)
            if m_tid:
                tmdb_media_type = tmdb_media_type or m_tid.group(1).lower()
                tmdb_id = int(m_tid.group(2))

    if not tmdb_id and not tvmaze_id:
        return ext_ids

    resolved_imdb: str | None = None

    # 1. Try TMDB external_ids endpoint (using source proxy or default proxy)
    if tmdb_id:
        api_key: str | None = None
        if registry is not None:
            tmdb_prov = registry.get("tmdb_catalog")
            if tmdb_prov is not None and hasattr(tmdb_prov, "_get_api_key"):
                try:
                    api_key = tmdb_prov._get_api_key()
                except Exception:
                    api_key = None
        if not api_key:
            raw_k = beacon_bridge.get_secret("TMDB_API_KEY")
            api_key = raw_k.strip() if raw_k and raw_k.strip() else None

        if api_key:
            media_type = (
                tmdb_media_type
                if tmdb_media_type in ("movie", "tv")
                else ("movie" if str(title_row.get("type") or "") == "MOVIE" else "tv")
            )
            proxy_url: str | None = None
            try:
                tmdb_src = await db.fetchone(
                    "SELECT proxy_mode, proxy_profile_id, proxy_media FROM sources WHERE provider_key = 'tmdb_catalog' AND enabled = 1 LIMIT 1"
                )
                if tmdb_src is not None:
                    pol = await resolve_source_proxy_policy(db, tmdb_src)
                    proxy_url = pol.proxy_url
                if not proxy_url:
                    proxy_url = await resolve_default_proxy_url(db)
            except Exception:
                proxy_url = None

            url = f"https://api.themoviedb.org/3/{media_type}/{int(tmdb_id)}/external_ids"
            headers = {"Accept": "application/json"}
            params: dict[str, Any] = {}
            if api_key.startswith("eyJ") or len(api_key) > 45:
                headers["Authorization"] = f"Bearer {api_key}"
            else:
                params["api_key"] = api_key

            for p_url in ([proxy_url] if proxy_url else [None]):
                hc = create_http_client(
                    proxy_url=p_url,
                    timeout=httpx.Timeout(4.5, connect=2.5),
                )
                try:
                    resp = await hc.get(url, params=params, headers=headers)
                    if resp.status_code == 200:
                        data = resp.json()
                        cand_imdb = str((data or {}).get("imdb_id") or "").strip()
                        if cand_imdb.startswith("tt"):
                            resolved_imdb = cand_imdb
                            break
                except Exception as exc:
                    logger.debug("TMDB external_ids lookup failed for %s: %s", title_id, exc)
                finally:
                    await hc.aclose()

    # 2. Fallback: TVmaze show details carry externals.imdb without needing an API key
    if not resolved_imdb and tvmaze_id:
        proxy_url = None
        try:
            proxy_url = await resolve_default_proxy_url(db)
        except Exception:
            proxy_url = None
        hc = create_http_client(
            proxy_url=proxy_url,
            timeout=httpx.Timeout(4.0, connect=2.0),
        )
        try:
            resp = await hc.get(f"https://api.tvmaze.com/shows/{int(tvmaze_id)}")
            if resp.status_code == 200:
                data = resp.json()
                ext_obj = (data or {}).get("externals") or {}
                cand_imdb = str(ext_obj.get("imdb") or "").strip()
                if cand_imdb.startswith("tt"):
                    resolved_imdb = cand_imdb
        except Exception as exc:
            logger.debug("TVmaze imdb lookup failed for %s: %s", title_id, exc)
        finally:
            await hc.aclose()

    if resolved_imdb:
        try:
            await upsert_title_external_ids(
                db,
                title_id,
                tmdb_id=tmdb_id,
                tmdb_media_type=tmdb_media_type,
                imdb_id=resolved_imdb,
            )
            refreshed = await get_title_external_ids(db, title_id)
            if refreshed is not None:
                return refreshed
        except Exception as exc:
            logger.debug("Persist enriched imdb_id failed for %s: %s", title_id, exc)

    return ext_ids


class TorrServerClient:
    """Async HTTP client for TorrServer MatriX API (/echo, /torrents, /ffp, /stream)."""

    def __init__(
        self,
        base_url: str,
        *,
        username: str | None = None,
        password: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = validate_torrserver_url(base_url)
        if not self.base_url:
            raise ApiError(400, "TORRSERVER_NOT_CONFIGURED", "TorrServer не настроен — укажите URL в Настройках")
        self.username = (username or "").strip()
        self.password = password or ""
        self._http_client = http_client

    def _auth(self) -> tuple[str, str] | None:
        if self.username or self.password:
            return (self.username, self.password)
        return None

    def _client_ctx(self, timeout: float = 12.0) -> tuple[httpx.AsyncClient, bool]:
        if self._http_client is not None:
            return self._http_client, False
        return (
            httpx.AsyncClient(
                timeout=httpx.Timeout(timeout, connect=4.0),
                follow_redirects=True,
                trust_env=False,
            ),
            True,
        )

    async def ping_echo(self) -> dict[str, Any]:
        client, owns = self._client_ctx(timeout=5.0)
        started = time.perf_counter()
        try:
            resp = await client.get(f"{self.base_url}/echo", auth=self._auth(), timeout=5.0)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            if resp.status_code in (401, 403):
                return {
                    "ok": False,
                    "ping_ms": ping_ms,
                    "version": None,
                    "message": "Ошибка Basic Auth (401/403) — проверьте логин и пароль TorrServer",
                }
            resp.raise_for_status()
            version_text = resp.text.strip()[:80] or "TorrServer"
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "version": version_text,
                "message": f"TorrServer доступен: {version_text} ({ping_ms} мс)",
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "ping_ms": ping_ms,
                "version": None,
                "message": f"TorrServer недоступен: {exc}",
            }
        finally:
            if owns:
                await client.aclose()

    async def add_torrent(
        self,
        link: str,
        *,
        title: str | None = None,
        poster: str | None = None,
        save_to_db: bool = True,
    ) -> dict[str, Any]:
        clean_link = (link or "").strip()
        if not clean_link:
            raise ApiError(400, "INVALID_TORRENT_LINK", "Пустая magnet-ссылка или infoHash")
        if not clean_link.lower().startswith(("magnet:", "http://", "https://")):
            ih = extract_info_hash(clean_link)
            if not ih:
                raise ApiError(400, "INVALID_TORRENT_LINK", "Некорректный infoHash или magnet-ссылка")
            clean_link = build_magnet_uri(ih, display_name=title)

        body = {
            "action": "add",
            "link": clean_link,
            "title": (title or "")[:180],
            "poster": poster or "",
            "save_to_db": bool(save_to_db),
        }
        client, owns = self._client_ctx(timeout=18.0)
        try:
            resp = await client.post(
                f"{self.base_url}/torrents",
                json=body,
                auth=self._auth(),
                timeout=18.0,
            )
            if resp.status_code in (401, 403):
                raise ApiError(502, "TORRSERVER_AUTH_FAILED", "TorrServer отклонил Basic Auth")
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(502, "TORRSERVER_ERROR", f"Ошибка добавления торрента в TorrServer: {exc}") from exc
        finally:
            if owns:
                await client.aclose()

    async def get_torrent_info(self, info_hash: str) -> dict[str, Any]:
        ih = extract_info_hash(info_hash) or str(info_hash or "").strip().lower()
        if not ih:
            raise ApiError(400, "INVALID_INFO_HASH", "Некорректный infoHash")
        client, owns = self._client_ctx(timeout=15.0)
        try:
            resp = await client.post(
                f"{self.base_url}/torrents",
                json={"action": "get", "hash": ih},
                auth=self._auth(),
                timeout=15.0,
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            raise ApiError(502, "TORRSERVER_ERROR", f"Не удалось получить файлы торрента: {exc}") from exc
        finally:
            if owns:
                await client.aclose()

    async def probe_ffprobe_duration(
        self,
        info_hash: str,
        file_index: int = 1,
        *,
        timeout: float = 4.0,
    ) -> int:
        """Query GET {torrserver_url}/ffp/{hash}/{file_id} for real format.duration in seconds."""
        ih = extract_info_hash(info_hash) or str(info_hash or "").strip().lower()
        if not ih:
            return 0
        idx = max(1, int(file_index))
        client, owns = self._client_ctx(timeout=timeout)
        try:
            resp = await client.get(
                f"{self.base_url}/ffp/{quote(ih, safe='')}/{idx}",
                auth=self._auth(),
                timeout=timeout,
            )
            if resp.status_code >= 400:
                return 0
            data = resp.json()
            if not isinstance(data, dict):
                return 0
            fmt = data.get("format")
            raw_dur: Any = fmt.get("duration") if isinstance(fmt, dict) else None
            if raw_dur is None and isinstance(data.get("streams"), list):
                for st in data["streams"]:
                    if isinstance(st, dict) and st.get("duration") is not None:
                        raw_dur = st.get("duration")
                        break
            if raw_dur is None:
                return 0
            dur_val = float(raw_dur)
            if not math.isfinite(dur_val) or dur_val <= 0:
                return 0
            return int(round(dur_val))
        except Exception as exc:
            logger.debug("TorrServer /ffp probe skipped for %s/%s: %s", ih, idx, exc)
            return 0
        finally:
            if owns:
                await client.aclose()

    async def list_torrents(self) -> list[dict[str, Any]]:
        client, owns = self._client_ctx(timeout=8.0)
        try:
            resp = await client.post(
                f"{self.base_url}/torrents",
                json={"action": "list"},
                auth=self._auth(),
                timeout=8.0,
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else []
        except Exception as exc:
            raise ApiError(502, "TORRSERVER_ERROR", f"Ошибка получения списка торрентов: {exc}") from exc
        finally:
            if owns:
                await client.aclose()

    async def remove_torrent(self, info_hash: str) -> bool:
        ih = extract_info_hash(info_hash) or str(info_hash or "").strip().lower()
        if not ih:
            return False
        client, owns = self._client_ctx(timeout=8.0)
        try:
            resp = await client.post(
                f"{self.base_url}/torrents",
                json={"action": "rem", "hash": ih},
                auth=self._auth(),
                timeout=8.0,
            )
            return resp.status_code < 400
        finally:
            if owns:
                await client.aclose()

    async def cleanup_old_torrents(self, max_torrents: int, *, keep_hash: str | None = None) -> int:
        """Delete oldest torrents in TorrServer when total count exceeds max_torrents."""
        limit = max(1, int(max_torrents))
        try:
            torrents = await self.list_torrents()
        except Exception:
            return 0
        if len(torrents) <= limit:
            return 0
        keep_norm = (extract_info_hash(keep_hash) or (keep_hash or "").strip().lower()) if keep_hash else ""
        # Sort oldest first by timestamp
        ordered = sorted(
            [t for t in torrents if isinstance(t, dict) and t.get("hash")],
            key=lambda t: int(t.get("timestamp") or 0),
        )
        to_remove = len(ordered) - limit
        removed = 0
        for t in ordered:
            if removed >= to_remove:
                break
            th = str(t.get("hash") or "").strip().lower()
            if not th or th == keep_norm:
                continue
            if await self.remove_torrent(th):
                removed += 1
        return removed

    @staticmethod
    def parse_file_stats(torrent_payload: dict[str, Any]) -> list[TorrServerFileDTO]:
        raw_stats = torrent_payload.get("file_stats")
        if not isinstance(raw_stats, list):
            # Some TorrServer versions nest file_stats inside 'data' JSON string
            raw_data = torrent_payload.get("data")
            if isinstance(raw_data, str) and raw_data.strip().startswith("{"):
                try:
                    parsed = json.loads(raw_data)
                    raw_stats = parsed.get("file_stats") or []
                except Exception:
                    raw_stats = []
            else:
                raw_stats = []

        files: list[TorrServerFileDTO] = []
        for idx, item in enumerate(raw_stats, start=1):
            if not isinstance(item, dict):
                continue
            fid = int(item.get("id") or idx)
            path = str(item.get("path") or f"file_{fid}").strip()
            name = path.replace("\\", "/").rsplit("/", 1)[-1]
            length = max(0, int(item.get("length") or 0))
            is_vid = is_video_filename(path)
            s_num, e_num = _parse_file_season_episode(path) if is_vid else (None, None)
            files.append(
                TorrServerFileDTO(
                    id=fid,
                    path=path,
                    name=name,
                    length=length,
                    is_video=is_vid,
                    season=s_num,
                    episode=e_num,
                )
            )
        return files

    @staticmethod
    def pick_episode_file(
        files: list[TorrServerFileDTO],
        *,
        season: int | None = None,
        episode: int | None = None,
        preferred_file_idx: int | None = None,
    ) -> TorrServerFileDTO | None:
        """Select the exact video file inside a torrent (explicit index > S/E match > largest non-sample video)."""
        video_files = [f for f in files if f.is_video]
        pool = video_files if video_files else files
        if not pool:
            return None

        if preferred_file_idx is not None:
            # Support both TorrServer 1-based file id and Stremio 0-based fileIdx
            for f in pool:
                if f.id == preferred_file_idx:
                    return f
            for f in pool:
                if f.id == preferred_file_idx + 1:
                    return f
            if 0 <= preferred_file_idx < len(files):
                return files[preferred_file_idx]

        non_sample = [f for f in pool if not _SAMPLE_RE.search(f.path)] or pool

        if episode is not None and episode > 0:
            # 1. Exact season + episode match
            if season is not None and season > 0:
                exact = [f for f in non_sample if f.season == season and f.episode == episode]
                if exact:
                    return max(exact, key=lambda x: x.length)
            # 2. Episode match with unspecified season (single-season packs / anime)
            ep_only = [
                f
                for f in non_sample
                if f.episode == episode and (season is None or f.season is None or f.season == season)
            ]
            if ep_only:
                return max(ep_only, key=lambda x: x.length)
            # 3. Fallback: Nth sorted video file in pack if pack has >= episode video files
            sorted_by_name = sorted(non_sample, key=lambda x: x.path.casefold())
            if 1 <= episode <= len(sorted_by_name):
                return sorted_by_name[episode - 1]

        # Movie or single-file default: largest non-sample video file
        return max(non_sample, key=lambda x: x.length)

    def build_stream_url(
        self,
        link_or_hash: str,
        file_index: int = 1,
        *,
        play: bool = True,
    ) -> str:
        ih = extract_info_hash(link_or_hash) or str(link_or_hash or "").strip()
        params: dict[str, Any] = {"link": ih, "index": max(1, int(file_index))}
        q = urlencode(params)
        return f"{self.base_url}/stream?{q}&play" if play else f"{self.base_url}/stream?{q}"


async def resolve_torrent_with_torrserver(
    db: Database,
    *,
    link: str,
    title: str | None = None,
    poster: str | None = None,
    season: int | None = None,
    episode: int | None = None,
    file_idx: int | None = None,
    selected_file_id: int | None = None,
    http_client: httpx.AsyncClient | None = None,
    probe_duration: bool = True,
) -> dict[str, Any]:
    """Add magnet/infoHash to TorrServer, pick episode file, probe duration & build stream URLs."""
    ts_cfg = await get_torrserver_config(db)
    ts_url = str(ts_cfg.get("url") or "").strip()
    if not ts_url:
        raise ApiError(
            400,
            "TORRSERVER_NOT_CONFIGURED",
            "TorrServer не настроен. Укажите адрес TorrServer в Настройках → Торрент-движок.",
        )

    client = TorrServerClient(
        ts_url,
        username=str(ts_cfg.get("username") or ""),
        password=str(ts_cfg.get("password") or ""),
        http_client=http_client,
    )

    added = await client.add_torrent(
        link,
        title=title,
        poster=poster,
        save_to_db=True,
    )
    ih = (
        extract_info_hash(str(added.get("hash") or ""))
        or extract_info_hash(link)
        or str(added.get("hash") or "").strip().lower()
    )
    if not ih:
        raise ApiError(502, "TORRSERVER_NO_HASH", "TorrServer не вернул infoHash раздачи")

    files = TorrServerClient.parse_file_stats(added)
    if not files:
        # Poll briefly while TorrServer fetches torrent metadata
        for _ in range(3):
            await asyncio.sleep(0.5)
            info = await client.get_torrent_info(ih)
            files = TorrServerClient.parse_file_stats(info)
            if files:
                break

    if selected_file_id is not None:
        picked = next((f for f in files if f.id == selected_file_id), None)
        if picked is None:
            picked = TorrServerClient.pick_episode_file(
                files,
                season=season,
                episode=episode,
                preferred_file_idx=file_idx,
            )
    else:
        picked = TorrServerClient.pick_episode_file(
            files,
            season=season,
            episode=episode,
            preferred_file_idx=file_idx,
        )

    file_index = picked.id if picked is not None else max(1, (file_idx or 0) + 1)
    file_name = picked.name if picked is not None else (title or f"{ih}.mkv")

    duration_sec = (
        await client.probe_ffprobe_duration(ih, file_index=file_index, timeout=4.0)
        if probe_duration
        else 0
    )

    if bool(ts_cfg.get("auto_cleanup", True)):
        await client.cleanup_old_torrents(
            int(ts_cfg.get("max_torrents") or 10),
            keep_hash=ih,
        )

    direct_url = client.build_stream_url(ih, file_index=file_index, play=True)
    has_auth = bool(str(ts_cfg.get("username") or "").strip() or str(ts_cfg.get("password") or "").strip())
    proxy_url = f"/api/web/v1/torrents/stream?hash={quote(ih)}&index={file_index}"
    ffmpeg_ok = bool(shutil.which("ffmpeg"))
    remux_url = f"/api/web/v1/torrents/remux?hash={quote(ih)}&index={file_index}" if ffmpeg_ok else None

    is_mkv = file_name.lower().endswith((".mkv", ".avi", ".ts", ".m2ts"))
    # Prefer authenticated Beacon stream wrapper when Basic Auth is set or browser plays MKV remux
    player_url = proxy_url if has_auth else direct_url
    if is_mkv and ffmpeg_ok and bool(ts_cfg.get("prefer_remux_for_mkv", False)):
        player_url = remux_url or player_url

    ext_links = build_external_player_links(direct_url, title=file_name)
    return {
        "ok": True,
        "info_hash": ih,
        "selected_file_id": file_index,
        "selected_file": picked.to_dict() if picked else None,
        "files": [f.to_dict() for f in files if f.is_video] or [f.to_dict() for f in files],
        "stream_url": player_url,
        "torrserver_url": direct_url,
        "proxy_stream_url": proxy_url,
        "remux_url": remux_url,
        "ffmpeg_available": ffmpeg_ok,
        "is_mkv": is_mkv,
        "duration_sec": duration_sec,
        "external_links": ext_links,
    }


class TorrentResolverService:
    """Unified torrent search, availability probe & TorrServer playback resolver."""

    TORRENT_PROVIDER_KEYS = ("torznab", "jacred", "torrent_rss")

    @staticmethod
    def _parse_cfg(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return dict(raw)
        if not raw:
            return {}
        try:
            parsed = json.loads(str(raw))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    @staticmethod
    async def search_for_title(
        db: Database,
        registry: ProviderRegistry,
        *,
        title_row: Mapping[str, Any],
        season: int | None = None,
        episode: int | None = None,
        custom_query: str | None = None,
        raw_only: bool = False,
        timeout_sec: float = 8.0,
        limit: int = 60,
    ) -> dict[str, Any]:
        title_id = str(title_row["title_id"])
        ext_ids = await get_title_external_ids(db, title_id)
        ext_ids = await ensure_imdb_id_for_title(
            db,
            registry,
            title_id=title_id,
            title_row=title_row,
            ext_ids=ext_ids,
        )
        imdb_id = ext_ids.imdb_id if ext_ids else None
        tmdb_id = ext_ids.tmdb_id if ext_ids else None
        kp_id = ext_ids.kp_id if ext_ids else None

        title_ru = str(title_row["title"] or "").strip()
        orig_title = str(title_row.get("original_title") or "").strip() or None
        romaji_title = str(title_row.get("romaji_title") or "").strip() or None
        year = int(title_row.get("year") or 0) or None
        content_type = str(title_row.get("type") or "MOVIE")
        content_kind = str(title_row.get("content_kind") or "MOVIE")

        search_q = (custom_query or "").strip() or (orig_title or romaji_title or title_ru)
        if raw_only and romaji_title:
            search_q = (custom_query or "").strip() or romaji_title

        sources = await db.fetchall(
            """
            SELECT * FROM sources
            WHERE enabled = 1
              AND provider_key IN ('torznab', 'jacred', 'torrent_rss', 'stremio_addon')
            ORDER BY COALESCE(stream_priority, priority) ASC, priority ASC
            """
        )

        async def _query_source(src: Any) -> tuple[str, list[TorrentCandidateDTO], str | None]:
            sid = str(src["source_id"])
            sname = str(src["name"])
            pkey = str(src["provider_key"])
            prov = registry.get(pkey)
            if prov is None:
                return sname, [], None
            cfg = TorrentResolverService._parse_cfg(src["config_json"])
            proxy_policy = await resolve_source_proxy_policy(db, src)
            cfg["_proxy_policy"] = proxy_policy.to_config_dict()
            base_url = str(src["base_url"]) if src["base_url"] else None

            try:
                if pkey == "torznab" and hasattr(prov, "search_torrents"):
                    items = await asyncio.wait_for(
                        prov.search_torrents(
                            query=search_q,
                            imdb_id=imdb_id,
                            tmdb_id=tmdb_id,
                            content_type=content_type,
                            season=season,
                            episode=episode,
                            base_url=base_url,
                            config=cfg,
                            source_id=sid,
                            source_name=sname,
                            limit=30,
                        ),
                        timeout=timeout_sec,
                    )
                    return sname, items, None

                if pkey == "jacred" and hasattr(prov, "search_torrents"):
                    jac_query = (custom_query or "").strip() or title_ru
                    jac_orig = None if (custom_query or "").strip() else (orig_title or romaji_title)
                    items = await asyncio.wait_for(
                        prov.search_torrents(
                            query=jac_query,
                            original_title=jac_orig,
                            imdb_id=imdb_id,
                            kp_id=kp_id,
                            year=year,
                            content_type=content_type,
                            base_url=base_url,
                            config=cfg,
                            source_id=sid,
                            source_name=sname,
                            limit=30,
                        ),
                        timeout=timeout_sec,
                    )
                    return sname, items, None

                if pkey == "torrent_rss" and hasattr(prov, "search_torrents"):
                    rss_q = (custom_query or "").strip() or (romaji_title or orig_title or title_ru)
                    items = await asyncio.wait_for(
                        prov.search_torrents(
                            query=rss_q,
                            raw_only=raw_only,
                            base_url=base_url,
                            config=cfg,
                            source_id=sid,
                            source_name=sname,
                            limit=30,
                        ),
                        timeout=timeout_sec,
                    )
                    return sname, items, None

                if pkey == "stremio_addon" and hasattr(prov, "fetch_torrent_candidates"):
                    ctx = PlaybackContextDTO(
                        title_id=title_id,
                        episode_id="",
                        title=title_ru,
                        original_title=orig_title,
                        romaji_title=romaji_title,
                        year=year or 2024,
                        content_type=content_type,  # type: ignore[arg-type]
                        content_kind=content_kind,
                        season_number=season or 1,
                        episode_number=episode or 1,
                        external_id=str(title_row.get("external_id") or ""),
                        external_ids=ext_ids,
                        source_id=sid,
                        source_base_url=base_url,
                        source_config=cfg,
                    )
                    items = await asyncio.wait_for(
                        prov.fetch_torrent_candidates(ctx, source_name=sname),
                        timeout=timeout_sec,
                    )
                    return sname, items, None
            except Exception as exc:
                logger.debug("Torrent search failed on %s (%s): %s", sid, pkey, exc)
                return sname, [], str(exc)
            return sname, [], None

        tasks = [_query_source(src) for src in sources]
        results_raw = await asyncio.gather(*tasks) if tasks else []

        deduped: dict[str, TorrentCandidateDTO] = {}
        source_statuses: list[dict[str, Any]] = []
        for sname, items, err in results_raw:
            source_statuses.append({"source": sname, "count": len(items), "error": err})
            for cand in items:
                if raw_only and not cand.is_raw_original:
                    continue
                key = cand.info_hash or cand.normalized_link() or f"{cand.source_id}:{cand.title.casefold()}"
                existing = deduped.get(key)
                if existing is None or cand.seeders > existing.seeders:
                    deduped[key] = cand

        merged = sorted(
            deduped.values(),
            key=lambda c: (c.seeders, c.resolution_height, c.size_bytes),
            reverse=True,
        )[:limit]

        ts_cfg = await get_torrserver_config(db)
        return {
            "title_id": title_id,
            "query": search_q,
            "total": len(merged),
            "torrserver_configured": bool(ts_cfg.get("url")),
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
            "sources": source_statuses,
            "items": [c.to_dict() for c in merged],
        }

    @staticmethod
    async def probe_title_has_live_torrent(
        db: Database,
        registry: ProviderRegistry,
        *,
        title_row: Mapping[str, Any],
        min_seeders: int = 1,
        timeout_sec: float = 5.0,
    ) -> bool:
        """Quick check for Smart Showcase mode: returns True if any enabled indexer has a live torrent (seeders >= 1)."""
        res = await TorrentResolverService.search_for_title(
            db,
            registry,
            title_row=title_row,
            timeout_sec=timeout_sec,
            limit=10,
        )
        return any(int(it.get("seeders") or 0) >= min_seeders for it in res.get("items") or [])

    @staticmethod
    async def fetch_fresh_torrent_releases(
        db: Database,
        registry: ProviderRegistry,
        *,
        timeout_sec: float = 5.0,
        limit: int = 24,
    ) -> list[TorrentCandidateDTO]:
        """Pull recent releases from enabled Torznab, JacRed & Torrent RSS feeds for Video-First shelf."""
        sources = await db.fetchall(
            """
            SELECT * FROM sources
            WHERE enabled = 1 AND provider_key IN ('torznab', 'jacred', 'torrent_rss')
            ORDER BY COALESCE(stream_priority, priority) ASC
            LIMIT 6
            """
        )
        if not sources:
            return []

        async def _pull(src: Any) -> list[TorrentCandidateDTO]:
            pkey = str(src["provider_key"])
            prov = registry.get(pkey)
            if prov is None or not hasattr(prov, "fetch_recent_releases"):
                return []
            cfg = TorrentResolverService._parse_cfg(src["config_json"])
            proxy_policy = await resolve_source_proxy_policy(db, src)
            cfg["_proxy_policy"] = proxy_policy.to_config_dict()
            base_url = str(src["base_url"]) if src["base_url"] else None
            try:
                return await asyncio.wait_for(
                    prov.fetch_recent_releases(
                        base_url=base_url,
                        config=cfg,
                        source_id=str(src["source_id"]),
                        source_name=str(src["name"]),
                        limit=12,
                    ),
                    timeout=timeout_sec,
                )
            except Exception as exc:
                logger.debug("Fresh torrent fetch failed on %s: %s", src["source_id"], exc)
                return []

        batches = await asyncio.gather(*(_pull(s) for s in sources))
        out: list[TorrentCandidateDTO] = []
        seen: set[str] = set()
        for batch in batches:
            for item in batch:
                if item.seeders < 1:
                    continue
                key = item.info_hash or item.title.casefold()
                if key not in seen:
                    seen.add(key)
                    out.append(item)
        out.sort(key=lambda x: (x.seeders, x.resolution_height), reverse=True)
        return out[:limit]
