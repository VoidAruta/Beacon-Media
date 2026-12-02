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
    re.compile(r"(?<![A-Za-z0-9])S0*(\d{1,2})\s*[.\-_ ]?E0*(\d{1,3})(?:[-–]E?0*\d{1,3})?(?![A-Za-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])(\d{1,2})x0*(\d{1,3})(?![A-Za-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])Season\s*0*(\d{1,2})\b.*?(?:Episode|Ep\.?)\s*0*(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9])Сезон\s*0*(\d{1,2})\b.*?(?:Серия|Эпизод)\s*0*(\d{1,3})\b", re.IGNORECASE),
)
_SEASON_DIR_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё0-9])(?:Season|Сезон|S)\s*0?(\d{1,2})(?![A-Za-zА-Яа-яЁё0-9])",
    re.IGNORECASE,
)
_TECH_BRACKET_NOISE_RE = re.compile(
    r"[\[\(](?:"
    r"(?:2160|1080|720|576|480|360)[pi]?|"
    r"x?26[45]|h\.?26[45]|hevc|avc|av1|vp9|"
    r"10\s*bit|8\s*bit|hi10p?|hdr10?\+?|dv|dovi|"
    r"aac|ac3|dts|flac|opus|mp3|web-?dl|webrip|bdrip|bdremux|remux|"
    r"[a-fA-F0-9]{8}|"
    r"(?:19|20)\d{2}"
    r")[\]\)]",
    re.IGNORECASE,
)
_TECH_NUMS: frozenset[int] = frozenset({264, 265, 360, 480, 576, 720, 1080, 2160})
_EP_ONLY_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Explicit E01 / Ep01 / Ep. 05 / E01v2
    re.compile(r"(?<![A-Za-z0-9])E[Pp]?[.\-_ ]?0*(\d{1,3})(?:v\d)?(?![A-Za-z0-9])", re.IGNORECASE),
    # Dorama / RuTracker "01 из 16", "05 of 16", "[01/16]", "(01/16)"
    re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9])0*(\d{1,3})\s*(?:из|of|/)\s*0*\d{1,3}(?![A-Za-zА-Яа-яЁё0-9])", re.IGNORECASE),
    # Explicit Russian/English episode labels
    re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9])(?:Episode|Ep\.?|Серия|Эпизод|Seriya)\s*#?0*(\d{1,3})(?![A-Za-zА-Яа-яЁё0-9])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9])0*(\d{1,3})(?:\s*-\s*[яй])?\s*(?:сери[яиюё]|эпизод|seriya)(?![A-Za-zА-Яа-яЁё0-9])", re.IGNORECASE),
    # Anime fan-sub dash style "Title - 05 [1080p]"
    re.compile(r"(?:^|[\s._])-\s*0*(\d{1,3})(?:v\d)?(?:\s*[\[\(]|[\s._\-]|$)"),
    # Bracketed episode number "[05]" (noise brackets already stripped)
    re.compile(r"\[0*(\d{1,3})(?:v\d)?\]"),
    # Hash-prefixed "#05"
    re.compile(r"(?<![A-Za-z0-9])#0*(\d{1,3})(?![A-Za-z0-9])"),
    # Bare leading episode number "01.mkv", "02 - Title.mkv", "12_Title.mp4"
    re.compile(r"^0*(\d{1,3})(?:[\s._\-]|$)"),
    # Bare trailing episode number "The Boys 01.mkv", "Princess 12.mkv"
    re.compile(r"(?:[\s._])0*(\d{1,3})(?:v\d)?$"),
)
_SAMPLE_RE = re.compile(r"(?:^|[/\\._\-\s])(sample|trailer|ncop|nced|pv\d*|cm\d*|menu)(?:[/\\._\-\s]|$)", re.IGNORECASE)
_NAT_SPLIT_RE = re.compile(r"(\d+)")


def _natural_sort_key(text: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.casefold() for tok in _NAT_SPLIT_RE.split(text or "")]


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
    # Detect season from parent folder or explicit token (word-bounded so 'Boys 01' != Season 1)
    season_dir: int | None = None
    m_dir = _SEASON_DIR_RE.search(name)
    if m_dir:
        season_dir = int(m_dir.group(1))
    basename = re.split(r"/(?![^\[\(]*[\]\)])", name)[-1]
    stem = basename.rsplit(".", 1)[0] if "." in basename else basename
    cleaned_stem = _TECH_BRACKET_NOISE_RE.sub(" ", stem).strip()
    for pat in _EP_ONLY_PATTERNS:
        m = pat.search(cleaned_stem)
        if m:
            val = int(m.group(1))
            if val in _TECH_NUMS or (1900 <= val <= 2099) or val <= 0:
                continue
            return season_dir, val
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
    """Backward-compatible wrapper delegating cross-ID enrichment to ensure_playback_ids."""
    from app.services.metadata_enricher import ensure_playback_ids

    updated_ext, _qs = await ensure_playback_ids(
        db,
        registry,
        title_id=title_id,
        title_row=title_row,
        ext_ids=ext_ids,
    )
    return updated_ext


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

    @staticmethod
    def parse_ffprobe_payload(data: Any) -> dict[str, Any]:
        """Parse TorrServer /ffp JSON payload into duration_sec, video_codecs and audio_codecs."""
        empty: dict[str, Any] = {
            "duration_sec": 0,
            "video_codecs": [],
            "audio_codecs": [],
        }
        if not isinstance(data, dict):
            return empty

        duration_sec = 0
        fmt = data.get("format")
        raw_dur: Any = fmt.get("duration") if isinstance(fmt, dict) else None
        streams = data.get("streams") if isinstance(data.get("streams"), list) else []

        if raw_dur is None:
            for st in streams:
                if isinstance(st, dict) and st.get("duration") is not None:
                    raw_dur = st.get("duration")
                    break
        if raw_dur is not None:
            try:
                dur_val = float(raw_dur)
                if math.isfinite(dur_val) and dur_val > 0:
                    duration_sec = int(round(dur_val))
            except (TypeError, ValueError):
                duration_sec = 0

        video_codecs: list[str] = []
        audio_codecs: list[str] = []
        image_codecs = {"mjpeg", "png", "bmp", "webp", "gif", "tiff"}

        for st in streams:
            if not isinstance(st, dict):
                continue
            ctype = str(st.get("codec_type") or "").strip().lower()
            cname = str(st.get("codec_name") or "").strip().lower()

            if ctype == "video":
                disp = st.get("disposition")
                if isinstance(disp, dict) and int(disp.get("attached_pic") or 0) == 1:
                    continue
                if cname in image_codecs:
                    continue
                if cname and cname not in video_codecs:
                    video_codecs.append(cname)

                pix_fmt = str(st.get("pix_fmt") or "").strip().lower()
                profile = str(st.get("profile") or "").strip().lower()
                bits_raw = str(st.get("bits_per_raw_sample") or "").strip()
                is_10bit = (
                    "10le" in pix_fmt
                    or "10be" in pix_fmt
                    or "p010" in pix_fmt
                    or "p210" in pix_fmt
                    or "10bit" in pix_fmt
                    or "main 10" in profile
                    or "high 10" in profile
                    or bits_raw == "10"
                )
                if is_10bit and "10bit" not in video_codecs:
                    video_codecs.append("10bit")

                side_data = st.get("side_data_list")
                if isinstance(side_data, list):
                    for sd in side_data:
                        if not isinstance(sd, dict):
                            continue
                        sd_type = str(sd.get("side_data_type") or "").lower()
                        if "dovi" in sd_type or "dolby vision" in sd_type:
                            if "dolby_vision" not in video_codecs:
                                video_codecs.append("dolby_vision")
                            break

            elif ctype == "audio":
                if cname and cname not in audio_codecs:
                    audio_codecs.append(cname)

        return {
            "duration_sec": duration_sec,
            "video_codecs": video_codecs,
            "audio_codecs": audio_codecs,
        }

    async def probe_ffprobe_info(
        self,
        info_hash: str,
        file_index: int = 1,
        *,
        timeout: float = 4.0,
    ) -> dict[str, Any]:
        """Query GET {torrserver_url}/ffp/{hash}/{file_id} for duration_sec, video_codecs & audio_codecs."""
        empty: dict[str, Any] = {
            "duration_sec": 0,
            "video_codecs": [],
            "audio_codecs": [],
        }
        ih = extract_info_hash(info_hash) or str(info_hash or "").strip().lower()
        if not ih:
            return empty
        idx = max(1, int(file_index))
        client, owns = self._client_ctx(timeout=timeout)
        try:
            resp = await client.get(
                f"{self.base_url}/ffp/{quote(ih, safe='')}/{idx}",
                auth=self._auth(),
                timeout=timeout,
            )
            if resp.status_code >= 400:
                return empty
            return self.parse_ffprobe_payload(resp.json())
        except Exception as exc:
            logger.debug("TorrServer /ffp probe skipped for %s/%s: %s", ih, idx, exc)
            return empty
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
        """Backward-compatible wrapper returning duration_sec from probe_ffprobe_info()."""
        info = await self.probe_ffprobe_info(info_hash, file_index=file_index, timeout=timeout)
        return int(info.get("duration_sec") or 0)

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
        absolute_episode: int | None = None,
        preferred_file_idx: int | None = None,
        file_idx_base: int = 0,
    ) -> TorrServerFileDTO | None:
        """Select the exact video file inside a torrent (explicit index > S/E match > natural sort > largest).

        `file_idx_base=0` (default) treats `preferred_file_idx` as 0-based (Stremio fileIdx -> TorrServer id = idx + 1).
        `file_idx_base=1` treats `preferred_file_idx` as TorrServer 1-based `file_stats[].id`.
        """
        video_files = [f for f in files if f.is_video]
        pool = video_files if video_files else files
        if not pool:
            return None

        if preferred_file_idx is not None:
            if int(file_idx_base) == 1:
                for f in pool:
                    if f.id == preferred_file_idx:
                        return f
                for f in files:
                    if f.id == preferred_file_idx:
                        return f
            else:
                # Stremio 0-based fileIdx maps to TorrServer 1-based id = fileIdx + 1
                target_id = preferred_file_idx + 1
                for f in pool:
                    if f.id == target_id:
                        return f
                if 0 <= preferred_file_idx < len(files):
                    cand = files[preferred_file_idx]
                    if cand.is_video or not video_files:
                        return cand

        non_sample = [f for f in pool if not _SAMPLE_RE.search(f.path)] or pool

        if episode is not None and episode > 0:
            has_target_season = season is not None and season > 0 and any(
                f.season == season for f in non_sample
            )
            # 1. Exact season + episode match
            if season is not None and season > 0:
                exact = [f for f in non_sample if f.season == season and f.episode == episode]
                if exact:
                    return max(exact, key=lambda x: x.length)
            # 1b. Multi-season anime/donghua pack using continuous absolute numbering (e.g. S02E01 -> Ep 13)
            if (
                not has_target_season
                and season is not None
                and season > 1
                and absolute_episode is not None
                and absolute_episode > episode
            ):
                abs_match = [
                    f
                    for f in non_sample
                    if f.episode == absolute_episode and (f.season is None or f.season <= 1)
                ]
                if abs_match:
                    return max(abs_match, key=lambda x: x.length)
            # 2. Episode match with unspecified season (single-season packs / doramas / anime)
            ep_only = [
                f
                for f in non_sample
                if f.episode == episode and (season is None or f.season is None or f.season == season)
            ]
            if ep_only:
                return max(ep_only, key=lambda x: x.length)
            # 3. Fallback: Nth naturally sorted video file in pack (using absolute_episode if single pack covers S2+)
            sorted_by_name = sorted(non_sample, key=lambda x: _natural_sort_key(x.path))
            target_ordinal = (
                absolute_episode
                if (
                    not has_target_season
                    and season is not None
                    and season > 1
                    and absolute_episode is not None
                    and absolute_episode > episode
                )
                else episode
            )
            if 1 <= target_ordinal <= len(sorted_by_name):
                return sorted_by_name[target_ordinal - 1]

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
    absolute_episode: int | None = None,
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
        picked = TorrServerClient.pick_episode_file(
            files,
            season=season,
            episode=episode,
            absolute_episode=absolute_episode,
            preferred_file_idx=selected_file_id,
            file_idx_base=1,
        )
    else:
        picked = TorrServerClient.pick_episode_file(
            files,
            season=season,
            episode=episode,
            absolute_episode=absolute_episode,
            preferred_file_idx=file_idx,
            file_idx_base=0,
        )

    file_index = picked.id if picked is not None else max(1, (file_idx or 0) + 1)
    file_name = picked.name if picked is not None else (title or f"{ih}.mkv")

    ffp_info = (
        await client.probe_ffprobe_info(ih, file_index=file_index, timeout=4.0)
        if probe_duration
        else {"duration_sec": 0, "video_codecs": [], "audio_codecs": []}
    )
    duration_sec = int(ffp_info.get("duration_sec") or 0)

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
        "video_codecs": list(ffp_info.get("video_codecs") or []),
        "audio_codecs": list(ffp_info.get("audio_codecs") or []),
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
        from app.services.metadata_enricher import ensure_playback_ids

        title_map = dict(title_row)
        title_id = str(title_map["title_id"])
        ext_ids = await get_title_external_ids(db, title_id)
        ext_ids, query_set = await ensure_playback_ids(
            db,
            registry,
            title_id=title_id,
            title_row=title_map,
            ext_ids=ext_ids,
            season=season,
            episode=episode,
            custom_query=custom_query,
        )
        imdb_id = query_set.imdb_id
        tmdb_id = query_set.tmdb_id
        kp_id = query_set.kp_id

        title_ru = query_set.ru_title or str(title_map.get("title") or "").strip()
        orig_title = query_set.en_title or query_set.romaji_title or None
        romaji_title = query_set.romaji_title or None
        year = query_set.year
        content_type = query_set.content_type
        content_kind = query_set.content_kind

        search_q = query_set.rss_query(raw_only=True) if raw_only else query_set.torznab_query()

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
                from app.services.stream_models import classify_indexer_script_target

                if pkey == "torznab" and hasattr(prov, "search_torrents"):
                    script_target = classify_indexer_script_target(sname, base_url, pkey)
                    tz_q = query_set.torznab_query(target=script_target)
                    if script_target == "international" and not tz_q and not imdb_id and not tmdb_id:
                        return sname, [], None
                    if not tz_q and not imdb_id and not tmdb_id:
                        return sname, [], None
                    items = await asyncio.wait_for(
                        prov.search_torrents(
                            query=tz_q,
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
                    jac_query, jac_orig = query_set.jacred_queries()
                    if not jac_query and not jac_orig and not imdb_id and not kp_id:
                        return sname, [], None
                    items = await asyncio.wait_for(
                        prov.search_torrents(
                            query=jac_query,
                            original_title=jac_orig,
                            imdb_id=imdb_id,
                            kp_id=kp_id,
                            year=year,
                            content_type=content_type,
                            season=season,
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
                    raw_target = classify_indexer_script_target(sname, base_url, pkey)
                    rss_target = "ru" if raw_target == "ru" else "international"
                    rss_q = query_set.rss_query(raw_only=raw_only, target=rss_target)
                    if not rss_q:
                        return sname, [], None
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
