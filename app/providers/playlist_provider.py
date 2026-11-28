"""M3U / M3U8 and Xtream Codes API provider (VOD movies, series, and live channels)."""
from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from app.media.stream_proxy import validate_upstream_url
from app.providers.base import (
    AudioTrackDTO,
    BaseMediaProvider,
    EpisodeDTO,
    MAX_CATALOG_BATCH_LIMIT,
    MediaTitleDTO,
    PlaybackContextDTO,
    ProviderError,
    ResolvedStreamDTO,
    StreamNotFoundError,
    clamp_catalog_limit,
    extract_resolution_height,
    make_safe_title_id,
)

logger = logging.getLogger("beacon.provider.playlist")

MAX_PLAYLIST_BYTES = 4 * 1024 * 1024  # 4 MB cap for ARM64 1024 MB RAM safety
_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
_SEASON_EP_RE = re.compile(
    r"(?:S(\d{1,2})\s*E(\d{1,3})|(\d{1,2})x(\d{1,3})|Сезон\s*(\d{1,2}).*?Серия\s*(\d{1,3}))",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_VOD_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm")


def _extract_year(text: str | None, fallback: int = 2024) -> int:
    if not text:
        return fallback
    m = _YEAR_RE.search(str(text))
    return int(m.group(1)) if m else fallback


def _detect_stream_format(url: str) -> Literal["HLS", "MP4"]:
    low = (url or "").lower().split("?", 1)[0]
    if low.endswith(".m3u8") or "m3u8" in low or "/hls/" in low:
        return "HLS"
    return "MP4"


def _classify_m3u_entry(
    name: str,
    group_title: str,
    url: str,
) -> Literal["MOVIE", "SERIES", "LIVE"]:
    g = (group_title or "").casefold()
    n = (name or "").casefold()
    u = (url or "").lower().split("?", 1)[0]

    if _SEASON_EP_RE.search(name):
        return "SERIES"
    if any(k in g for k in ("series", "сериал", "dorama", "дорам", "anime", "аниме", "seasons")):
        return "SERIES"
    if any(k in g for k in ("vod", "movie", "film", "фильм", "кино", "cinema")):
        return "MOVIE"
    if u.endswith(_VOD_EXTENSIONS) or "/movie/" in u:
        return "MOVIE"
    if "/series/" in u:
        return "SERIES"
    if any(k in g for k in ("live", "tv", "тв", "канал", "news", "спорт", "sport")):
        return "LIVE"
    if any(k in n for k in ("hd", "tv", "канал")) and u.endswith(".m3u8"):
        return "LIVE"
    return "MOVIE" if u.endswith(_VOD_EXTENSIONS) else "LIVE"


def parse_m3u_entries(m3u_text: str) -> list[dict[str, Any]]:
    """Parse an M3U/M3U8 playlist into structured entries (VOD movies, series episodes, live channels)."""
    entries: list[dict[str, Any]] = []
    if not m3u_text:
        return entries

    current_meta: dict[str, Any] | None = None
    for raw_line in m3u_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            attrs = {k.lower(): v for k, v in _ATTR_RE.findall(line)}
            title_part = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            name = title_part or attrs.get("tvg-name") or "Без названия"
            group = attrs.get("group-title") or ""
            logo = attrs.get("tvg-logo") or None
            tvg_id = attrs.get("tvg-id") or None
            current_meta = {
                "name": name,
                "group_title": group,
                "logo": logo,
                "tvg_id": tvg_id,
                "attrs": attrs,
            }
            continue
        if line.startswith("#"):
            continue
        if line.startswith(("http://", "https://")) and current_meta is not None:
            kind = _classify_m3u_entry(
                current_meta["name"],
                current_meta["group_title"],
                line,
            )
            entries.append({**current_meta, "url": line, "entry_kind": kind})
            current_meta = None
    return entries


def build_titles_from_m3u(m3u_text: str) -> tuple[list[MediaTitleDTO], list[dict[str, Any]]]:
    """Convert M3U playlist text into (VOD/Series MediaTitleDTO list, Live TV channel dicts)."""
    parsed = parse_m3u_entries(m3u_text)
    movies: list[MediaTitleDTO] = []
    series_groups: dict[str, dict[str, Any]] = {}
    live_channels: list[dict[str, Any]] = []

    for item in parsed:
        ekind = item["entry_kind"]
        url = item["url"]
        name = item["name"]
        group = item["group_title"]
        logo = item["logo"]

        if ekind == "LIVE":
            live_channels.append(
                {
                    "name": name,
                    "group_title": group or "Общие",
                    "logo_url": logo,
                    "tvg_id": item.get("tvg_id"),
                    "stream_url": url,
                }
            )
            continue

        if ekind == "SERIES":
            m_se = _SEASON_EP_RE.search(name)
            s_num = 1
            e_num = 1
            base_name = name
            if m_se:
                s_raw = m_se.group(1) or m_se.group(3) or m_se.group(5) or "1"
                e_raw = m_se.group(2) or m_se.group(4) or m_se.group(6) or "1"
                s_num = max(1, int(s_raw))
                e_num = max(1, int(e_raw))
                base_name = _SEASON_EP_RE.sub("", name).strip(" -–—:|") or name
            key = base_name.casefold()
            grp = series_groups.setdefault(
                key,
                {
                    "name": base_name,
                    "group": group,
                    "logo": logo,
                    "year": _extract_year(base_name, 2024),
                    "episodes": [],
                },
            )
            grp["episodes"].append((s_num, e_num, name, url))
            continue

        # MOVIE
        ext_id = f"m3u:{hashlib.sha1(url.encode('utf-8')).hexdigest()[:12]}"
        tid = make_safe_title_id("ttl_m3u", ext_id)
        year = _extract_year(name, 2024)
        movies.append(
            MediaTitleDTO(
                title_id=tid,
                type="MOVIE",
                content_kind="MOVIE",
                title=name,
                original_title=name,
                year=year,
                duration_minutes=100,
                seasons_count=0,
                country_label=group or "Плейлист",
                genres_label=group or "VOD",
                rating=0.0,
                short_tagline="M3U VOD",
                short_description=f"Прямой VOD-поток из плейлиста ({group or 'M3U'}).",
                series_status="RELEASED",
                poster_source_url=logo,
                backdrop_source_url=logo,
                external_id=ext_id,
                playable_status="verified",
                episodes=[
                    EpisodeDTO(
                        episode_id=f"ep_{tid}_movie",
                        season_number=0,
                        episode_number=0,
                        title=name,
                        subtitle=None,
                        duration_sec=6000,
                        external_episode_id=url,
                        available_audio=[AudioTrackDTO("Плейлист", "M3U Stream", "DUB", "ru")],
                    )
                ],
            )
        )

    series_dtos: list[MediaTitleDTO] = []
    for _key, grp in series_groups.items():
        ext_id = f"m3u_s:{hashlib.sha1(grp['name'].encode('utf-8')).hexdigest()[:12]}"
        tid = make_safe_title_id("ttl_m3u", ext_id)
        g_low = (grp["group"] or "").casefold()
        ckind: Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"] = (
            "ANIME" if ("anime" in g_low or "аниме" in g_low)
            else ("DORAMA" if ("dorama" in g_low or "дорам" in g_low) else "SERIES")
        )
        eps: list[EpisodeDTO] = []
        seasons_seen: set[int] = set()
        for s_num, e_num, ep_name, ep_url in sorted(grp["episodes"], key=lambda x: (x[0], x[1])):
            seasons_seen.add(s_num)
            eps.append(
                EpisodeDTO(
                    episode_id=f"ep_{tid}_s{s_num:02d}_e{e_num:03d}",
                    season_number=s_num,
                    episode_number=e_num,
                    title=ep_name[:180],
                    subtitle=None,
                    duration_sec=2700,
                    external_episode_id=ep_url,
                    available_audio=[AudioTrackDTO("Плейлист", "M3U Stream", "DUB", "ru")],
                )
            )
        series_dtos.append(
            MediaTitleDTO(
                title_id=tid,
                type="SERIES",
                content_kind=ckind,
                title=grp["name"],
                original_title=grp["name"],
                year=grp["year"],
                duration_minutes=45,
                seasons_count=max(1, len(seasons_seen)),
                country_label=grp["group"] or "Плейлист",
                genres_label=grp["group"] or "Сериал",
                rating=0.0,
                short_tagline="M3U Сериал",
                short_description=f"Сериал из M3U плейлиста ({len(eps)} сер.).",
                series_status="COMPLETED",
                poster_source_url=grp["logo"],
                backdrop_source_url=grp["logo"],
                external_id=ext_id,
                playable_status="verified",
                episodes=eps,
            )
        )

    return [*movies, *series_dtos], live_channels


class PlaylistProvider(BaseMediaProvider):
    """Universal M3U8 playlist & Xtream Codes API provider for VOD movies, series, and live TV."""

    provider_key = "playlist_provider"
    display_name = "M3U / Xtream Codes (VOD и ТВ)"
    is_metadata_only = False

    def _mode(self, config: dict[str, Any] | None) -> Literal["m3u", "xtream"]:
        cfg = config or {}
        raw = str(cfg.get("mode") or cfg.get("playlist_mode") or "").strip().lower()
        if raw == "xtream":
            return "xtream"
        if cfg.get("username") and cfg.get("password") and raw != "m3u":
            return "xtream"
        return "m3u"

    def _candidate_urls(
        self,
        base_url: str | None,
        config: dict[str, Any] | None,
    ) -> list[str]:
        cfg = config or {}
        urls: list[str] = []
        primary = (base_url or cfg.get("playlist_url") or cfg.get("xtream_url") or "").strip()
        if primary:
            urls.append(primary)
        for fb in cfg.get("fallback_urls") or []:
            s = str(fb or "").strip()
            if s and s not in urls:
                urls.append(s)
        return urls

    async def _fetch_text_bounded(
        self,
        url: str,
        *,
        config: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> str:
        validate_upstream_url(url, allow_private=True)
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(url, timeout=timeout)
            resp.raise_for_status()
            raw = resp.content[:MAX_PLAYLIST_BYTES]
            return raw.decode("utf-8", errors="replace")
        finally:
            if owns:
                await client.aclose()

    async def _xtream_api(
        self,
        action: str,
        *,
        base_url: str | None,
        config: dict[str, Any] | None,
        extra_params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> Any:
        cfg = config or {}
        username = str(cfg.get("username") or "").strip()
        password = str(cfg.get("password") or "").strip()
        if not username or not password:
            raise ProviderError("Для Xtream Codes требуются username и password")
        candidates = self._candidate_urls(base_url, config)
        if not candidates:
            raise ProviderError("Укажите базовый URL сервера Xtream Codes")

        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        last_exc: Exception | None = None
        try:
            for root in candidates:
                api_url = f"{root.rstrip('/')}/player_api.php"
                validate_upstream_url(api_url, allow_private=True)
                params: dict[str, Any] = {
                    "username": username,
                    "password": password,
                }
                if action:
                    params["action"] = action
                if extra_params:
                    params.update(extra_params)
                try:
                    resp = await client.get(api_url, params=params, timeout=timeout)
                    resp.raise_for_status()
                    return resp.json()
                except Exception as exc:
                    last_exc = exc
                    continue
        finally:
            if owns:
                await client.aclose()
        if last_exc:
            raise ProviderError(f"Xtream API error: {last_exc}") from last_exc
        return None

    def _xtream_vod_dto(
        self,
        item: dict[str, Any],
        *,
        root_url: str,
        username: str,
        password: str,
    ) -> MediaTitleDTO | None:
        sid = item.get("stream_id")
        if sid is None:
            return None
        name = str(item.get("name") or f"VOD #{sid}").strip()
        ext = str(item.get("container_extension") or "mp4").strip().lstrip(".") or "mp4"
        stream_url = f"{root_url.rstrip('/')}/movie/{username}/{password}/{sid}.{ext}"
        ext_id = f"xtream:vod:{sid}:{ext}"
        tid = make_safe_title_id("ttl_xt", ext_id)
        rating_raw = item.get("rating_5based") or item.get("rating") or 0.0
        try:
            rating = round(float(rating_raw), 1)
        except (TypeError, ValueError):
            rating = 0.0
        ext_ids: dict[str, Any] = {}
        if item.get("tmdb_id") and str(item["tmdb_id"]).isdigit():
            ext_ids["tmdb_id"] = int(item["tmdb_id"])
            ext_ids["tmdb_media_type"] = "movie"
        return MediaTitleDTO(
            title_id=tid,
            type="MOVIE",
            content_kind="MOVIE",
            title=name,
            original_title=name,
            year=_extract_year(item.get("year") or name, 2024),
            duration_minutes=105,
            seasons_count=0,
            country_label="Xtream VOD",
            genres_label="Фильм",
            rating=rating,
            short_tagline="Xtream Codes VOD",
            short_description=str(item.get("plot") or "Фильм из Xtream Codes VOD.").strip()[:800],
            series_status="RELEASED",
            poster_source_url=item.get("stream_icon") or None,
            backdrop_source_url=item.get("stream_icon") or None,
            external_id=ext_id,
            external_ids=ext_ids,
            playable_status="verified",
            episodes=[
                EpisodeDTO(
                    episode_id=f"ep_{tid}_movie",
                    season_number=0,
                    episode_number=0,
                    title=name,
                    subtitle=None,
                    duration_sec=6300,
                    external_episode_id=stream_url,
                    available_audio=[AudioTrackDTO("Xtream", "Xtream VOD", "DUB", "ru")],
                )
            ],
        )

    def _xtream_series_dto(self, item: dict[str, Any]) -> MediaTitleDTO | None:
        sid = item.get("series_id")
        if sid is None:
            return None
        name = str(item.get("name") or f"Series #{sid}").strip()
        ext_id = f"xtream:series:{sid}"
        tid = make_safe_title_id("ttl_xt", ext_id)
        rating_raw = item.get("rating_5based") or item.get("rating") or 0.0
        try:
            rating = round(float(rating_raw), 1)
        except (TypeError, ValueError):
            rating = 0.0
        ext_ids: dict[str, Any] = {}
        if item.get("tmdb") and str(item["tmdb"]).isdigit():
            ext_ids["tmdb_id"] = int(item["tmdb"])
            ext_ids["tmdb_media_type"] = "tv"
        return MediaTitleDTO(
            title_id=tid,
            type="SERIES",
            content_kind="SERIES",
            title=name,
            original_title=name,
            year=_extract_year(item.get("releaseDate") or item.get("year") or name, 2024),
            duration_minutes=45,
            seasons_count=1,
            country_label="Xtream Series",
            genres_label=str(item.get("genre") or "Сериал"),
            rating=rating,
            short_tagline="Xtream Codes",
            short_description=str(item.get("plot") or "Сериал из Xtream Codes.").strip()[:800],
            series_status="COMPLETED",
            poster_source_url=item.get("cover") or None,
            backdrop_source_url=item.get("cover") or None,
            external_id=ext_id,
            external_ids=ext_ids,
            playable_status="verified",
        )

    async def fetch_live_channels(
        self,
        *,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Extract live TV channels from M3U playlist or Xtream get_live_streams."""
        cfg = config or {}
        if self._mode(cfg) == "xtream":
            rows = await self._xtream_api("get_live_streams", base_url=base_url, config=cfg)
            if not isinstance(rows, list):
                return []
            roots = self._candidate_urls(base_url, cfg)
            root = roots[0].rstrip("/")
            user = str(cfg.get("username") or "")
            pwd = str(cfg.get("password") or "")
            channels: list[dict[str, Any]] = []
            for ch in rows[:limit]:
                if not isinstance(ch, dict) or ch.get("stream_id") is None:
                    continue
                sid = ch["stream_id"]
                channels.append(
                    {
                        "name": str(ch.get("name") or f"Channel #{sid}"),
                        "group_title": str(ch.get("category_name") or "Xtream TV"),
                        "logo_url": ch.get("stream_icon") or None,
                        "tvg_id": ch.get("epg_channel_id") or None,
                        "stream_url": f"{root}/live/{user}/{pwd}/{sid}.m3u8",
                    }
                )
            return channels

        m3u_text = str(cfg.get("m3u_text") or "").strip()
        if not m3u_text:
            for url in self._candidate_urls(base_url, cfg):
                try:
                    m3u_text = await self._fetch_text_bounded(url, config=cfg)
                    if m3u_text:
                        break
                except Exception:
                    continue
        _, channels = build_titles_from_m3u(m3u_text)
        return channels[:limit]

    async def fetch_catalog(
        self,
        content_kind: str | None = None,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        *,
        page: int = 1,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        cfg = config or {}
        per_page = clamp_catalog_limit(limit)
        offset = max(0, (max(1, int(page)) - 1) * per_page)

        if self._mode(cfg) == "xtream":
            roots = self._candidate_urls(base_url, cfg)
            if not roots:
                return []
            root = roots[0]
            user = str(cfg.get("username") or "").strip()
            pwd = str(cfg.get("password") or "").strip()
            items: list[MediaTitleDTO] = []
            want = (content_kind or "ALL").upper()
            if want in ("ALL", "MOVIE"):
                vods = await self._xtream_api("get_vod_streams", base_url=base_url, config=cfg)
                if isinstance(vods, list):
                    for v in vods:
                        if isinstance(v, dict):
                            dto = self._xtream_vod_dto(v, root_url=root, username=user, password=pwd)
                            if dto is not None:
                                items.append(dto)
            if want in ("ALL", "SERIES", "ANIME", "DORAMA"):
                series = await self._xtream_api("get_series", base_url=base_url, config=cfg)
                if isinstance(series, list):
                    for s in series:
                        if isinstance(s, dict):
                            dto = self._xtream_series_dto(s)
                            if dto is not None:
                                items.append(dto)
            return items[offset : offset + per_page]

        # M3U mode
        m3u_text = str(cfg.get("m3u_text") or "").strip()
        if not m3u_text:
            for url in self._candidate_urls(base_url, cfg):
                try:
                    m3u_text = await self._fetch_text_bounded(url, config=cfg)
                    if m3u_text:
                        break
                except Exception:
                    continue
        if not m3u_text:
            return []
        dtos, _ = build_titles_from_m3u(m3u_text)
        if content_kind and content_kind.upper() != "ALL":
            want = content_kind.upper()
            dtos = [d for d in dtos if d.content_kind == want or d.type == want]
        return dtos[offset : offset + per_page]

    async def search_catalog(
        self,
        query: str,
        content_kind: str | None = None,
        *,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        q = (query or "").strip().casefold()
        if not q:
            return []
        # Pull first batch and filter by substring match
        all_items = await self.fetch_catalog(
            content_kind,
            limit=MAX_CATALOG_BATCH_LIMIT,
            page=1,
            base_url=base_url,
            config=config,
        )
        matched = [
            it
            for it in all_items
            if q in it.title.casefold() or (it.original_title and q in it.original_title.casefold())
        ]
        return matched[: clamp_catalog_limit(limit)]

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        url = (external_episode_id or "").strip()
        if not url.startswith(("http://", "https://")):
            raise StreamNotFoundError("Playlist episode has no direct HTTP(S) URL")
        validate_upstream_url(url, allow_private=True)
        fmt = _detect_stream_format(url)
        height = min(max_height, extract_resolution_height(url, default=1080))
        return ResolvedStreamDTO(
            upstream_url=url,
            fallback_upstream_url=None,
            format=fmt,
            resolution_height=height,
            audio_label="Плейлист (Прямой поток)",
            studio_name="Playlist",
            audio_type="DUB",
            use_proxy=False,
        )

    async def resolve_for_title(self, ctx: PlaybackContextDTO) -> ResolvedStreamDTO:
        if ctx.external_episode_id and ctx.external_episode_id.startswith(("http://", "https://")):
            return await self.resolve_stream(
                ctx.external_episode_id,
                max_height=ctx.max_height,
                preferred_voiceovers=ctx.preferred_voiceovers or None,
            )

        cfg = ctx.source_config or {}
        if self._mode(cfg) == "xtream" and ctx.external_id.startswith("xtream:series:"):
            series_id = ctx.external_id.split(":")[-1]
            info = await self._xtream_api(
                "get_series_info",
                base_url=ctx.source_base_url,
                config=cfg,
                extra_params={"series_id": series_id},
            )
            episodes_map = (info or {}).get("episodes") if isinstance(info, dict) else None
            if isinstance(episodes_map, dict):
                season_eps = episodes_map.get(str(max(1, ctx.season_number or 1))) or []
                for ep in season_eps:
                    if not isinstance(ep, dict):
                        continue
                    if int(ep.get("episode_num") or 0) == max(1, ctx.episode_number or 1):
                        ep_id = ep.get("id")
                        ext = str(ep.get("container_extension") or "mp4").lstrip(".") or "mp4"
                        roots = self._candidate_urls(ctx.source_base_url, cfg)
                        if ep_id and roots:
                            url = f"{roots[0].rstrip('/')}/series/{cfg.get('username')}/{cfg.get('password')}/{ep_id}.{ext}"
                            return await self.resolve_stream(url, max_height=ctx.max_height)

        # Fallback: search playlist catalog by title name
        matches = await self.search_catalog(
            ctx.title,
            ctx.content_kind,
            limit=5,
            base_url=ctx.source_base_url,
            config=cfg,
        )
        for cand in matches:
            for ep in cand.episodes:
                if ctx.content_type == "MOVIE" or (
                    ep.season_number == max(1, ctx.season_number or 1)
                    and ep.episode_number == max(1, ctx.episode_number or 1)
                ):
                    if ep.external_episode_id.startswith(("http://", "https://")):
                        return await self.resolve_stream(ep.external_episode_id, max_height=ctx.max_height)

        raise StreamNotFoundError(f"Поток для «{ctx.title}» не найден в плейлисте")

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        cfg = config or {}
        try:
            if self._mode(cfg) == "xtream":
                info = await self._xtream_api("", base_url=base_url, config=cfg)
                ping_ms = int(round((time.perf_counter() - started) * 1000))
                user_info = (info or {}).get("user_info") if isinstance(info, dict) else None
                status = str((user_info or {}).get("status") or "OK")
                return {
                    "ok": True,
                    "ping_ms": ping_ms,
                    "message": f"Xtream Codes подключён ({ping_ms} мс, статус: {status})",
                }
            m3u_text = str(cfg.get("m3u_text") or "").strip()
            if not m3u_text:
                urls = self._candidate_urls(base_url, cfg)
                if not urls:
                    return {"ok": False, "ping_ms": 0, "message": "Укажите URL плейлиста M3U или текст M3U"}
                m3u_text = await self._fetch_text_bounded(urls[0], config=cfg)
            dtos, channels = build_titles_from_m3u(m3u_text)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "message": f"M3U прочитан ({ping_ms} мс): VOD/сериалов — {len(dtos)}, ТВ-каналов — {len(channels)}",
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "ping_ms": ping_ms,
                "message": f"Ошибка проверки M3U/Xtream: {exc}",
            }
