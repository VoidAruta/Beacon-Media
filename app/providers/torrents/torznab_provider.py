"""Torznab XML API torrent indexer provider (Jackett, Prowlarr, TheRarBg, Newznab-compatible)."""
from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urlencode

import httpx

from app.media.stream_proxy import validate_upstream_url
from app.providers.base import (
    BaseMediaProvider,
    EpisodeDTO,
    MediaTitleDTO,
    ProviderError,
    ResolvedStreamDTO,
    StreamNotFoundError,
)
from app.providers.torrents.models import (
    FORBIDDEN_XML_RE,
    MAX_TORRENT_PAYLOAD_BYTES,
    TorrentCandidateDTO,
    build_magnet_uri,
    extract_info_hash,
    parse_size_to_bytes,
    parse_torrent_metadata,
)

logger = logging.getLogger("beacon.provider.torznab")


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child_text(elem: ET.Element, name: str) -> str:
    target = name.casefold()
    for ch in list(elem):
        if _strip_ns(ch.tag).casefold() == target:
            return (ch.text or "").strip()
    return ""


def parse_torznab_xml(
    xml_text: str,
    *,
    source_id: str = "src_torznab",
    source_name: str = "Torznab",
) -> list[TorrentCandidateDTO]:
    """Parse standard Torznab RSS/XML response (blocking DOCTYPE/ENTITY) into TorrentCandidateDTO list."""
    if not xml_text or not xml_text.strip():
        return []
    if FORBIDDEN_XML_RE.search(xml_text):
        raise ProviderError("Torznab XML содержит запрещённые объявления DOCTYPE/ENTITY")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ProviderError(f"Ошибка разбора Torznab XML: {exc}") from exc

    results: list[TorrentCandidateDTO] = []
    for item in root.iter():
        if _strip_ns(item.tag).casefold() != "item":
            continue
        title = _child_text(item, "title")
        if not title:
            continue

        link = _child_text(item, "link")
        guid = _child_text(item, "guid")
        pub_date = _child_text(item, "pubDate") or None
        size_bytes = parse_size_to_bytes(_child_text(item, "size"))
        category_txt = _child_text(item, "category") or None

        enclosure_url: str | None = None
        enclosure_len = 0
        attrs: dict[str, str] = {}
        tracker_name: str | None = None

        for ch in list(item):
            cname = _strip_ns(ch.tag).casefold()
            if cname == "enclosure":
                enc_u = str(ch.attrib.get("url") or "").strip()
                if enc_u:
                    enclosure_url = enc_u
                enclosure_len = parse_size_to_bytes(ch.attrib.get("length"))
            elif cname == "attr":
                k = str(ch.attrib.get("name") or "").strip().casefold()
                v = str(ch.attrib.get("value") or "").strip()
                if k and v:
                    attrs[k] = v
            elif cname == "jackettindexer" or cname == "prowlarrindexer":
                tracker_name = (ch.text or "").strip() or str(ch.attrib.get("id") or "").strip() or None

        if size_bytes <= 0:
            size_bytes = parse_size_to_bytes(attrs.get("size")) or enclosure_len

        seeders = 0
        peers = 0
        try:
            seeders = max(0, int(float(attrs.get("seeders") or 0)))
        except ValueError:
            seeders = 0
        try:
            peers = max(0, int(float(attrs.get("peers") or attrs.get("leechers") or 0)))
        except ValueError:
            peers = 0

        magnet: str | None = None
        torrent_url: str | None = None
        for cand_url in (attrs.get("magneturl"), enclosure_url, link, guid):
            u = str(cand_url or "").strip()
            if not u:
                continue
            if u.lower().startswith("magnet:") and not magnet:
                magnet = u
            elif u.lower().startswith(("http://", "https://")) and not torrent_url:
                torrent_url = u

        info_hash = (
            extract_info_hash(attrs.get("infohash"))
            or extract_info_hash(magnet)
            or extract_info_hash(guid)
        )
        if not magnet and info_hash:
            magnet = build_magnet_uri(info_hash, display_name=title)

        if not magnet and not torrent_url and not info_hash:
            continue

        meta = parse_torrent_metadata(title, category=category_txt)
        imdb_attr = attrs.get("imdbid") or attrs.get("imdb")
        if imdb_attr and not imdb_attr.startswith("tt") and imdb_attr.isdigit():
            imdb_attr = f"tt{imdb_attr.zfill(7)}"
        tmdb_raw = attrs.get("tmdbid")
        tmdb_id = int(tmdb_raw) if tmdb_raw and tmdb_raw.isdigit() else None

        results.append(
            TorrentCandidateDTO(
                title=title,
                source_id=source_id,
                source_name=source_name,
                provider_key="torznab",
                magnet=magnet,
                info_hash=info_hash,
                torrent_url=torrent_url,
                size_bytes=size_bytes,
                seeders=seeders,
                peers=peers,
                quality=meta["quality"],
                resolution_height=meta["resolution_height"],
                audio_tags=meta["audio_tags"],
                video_codecs=meta.get("video_codecs") or [],
                is_raw_original=meta["is_raw_original"],
                season=meta["season"],
                episode=meta["episode"],
                published_at=pub_date,
                tracker=tracker_name or source_name,
                category=category_txt,
                imdb_id=imdb_attr,
                tmdb_id=tmdb_id,
            )
        )

    results.sort(key=lambda r: (r.seeders, r.resolution_height, r.size_bytes), reverse=True)
    return results


class TorznabProvider(BaseMediaProvider):
    """Standard Torznab XML torrent indexer (Jackett, Prowlarr, TheRarBg)."""

    provider_key = "torznab"
    display_name = "Torznab (Jackett / Prowlarr)"
    is_metadata_only = True  # Does not return direct HTTP streams without TorrServer

    async def fetch_collections(self) -> list[MediaTitleDTO]:
        return []

    async def search(self, query: str) -> list[MediaTitleDTO]:
        return []

    async def get_title_details(self, external_id: str) -> MediaTitleDTO | None:
        return None

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        return []

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        raise StreamNotFoundError("Torznab возвращает торренты — используйте TorrServer")

    @staticmethod
    def _build_api_url(base_url: str, params: dict[str, Any]) -> str:
        clean_base = (base_url or "").strip().rstrip("/")
        if not clean_base:
            raise ProviderError("Не указан URL Torznab API (Jackett / Prowlarr)")
        validate_upstream_url(clean_base, allow_private=True)
        # Preserve existing query params if user pasted full endpoint URL
        sep = "&" if "?" in clean_base else "?"
        filtered = {k: str(v) for k, v in params.items() if v is not None and str(v).strip() != ""}
        return f"{clean_base}{sep}{urlencode(filtered)}"

    async def _fetch_xml(
        self,
        url: str,
        *,
        config: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> str:
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(url, timeout=timeout, headers={"User-Agent": "BeaconMedia/1.0"})
            if resp.status_code in (401, 403):
                raise ProviderError(
                    f"Torznab отклонил API-ключ (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                    retryable=False,
                )
            resp.raise_for_status()
            raw = resp.content
            if len(raw) > MAX_TORRENT_PAYLOAD_BYTES:
                raise ProviderError("Ответ Torznab превышает лимит 4 МБ")
            return raw.decode("utf-8", errors="replace")
        finally:
            if owns:
                await client.aclose()

    async def search_torrents(
        self,
        *,
        query: str | None = None,
        imdb_id: str | None = None,
        tmdb_id: int | str | None = None,
        content_type: str = "MOVIE",
        season: int | None = None,
        episode: int | None = None,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        source_id: str = "src_torznab",
        source_name: str = "Torznab",
        limit: int = 40,
    ) -> list[TorrentCandidateDTO]:
        cfg = config or {}
        root = (base_url or str(cfg.get("base_url") or "")).strip()
        api_key = str(cfg.get("api_key") or "").strip()
        categories = str(cfg.get("categories") or "").strip()

        is_series = str(content_type or "").upper() == "SERIES"
        params: dict[str, Any] = {
            "t": "tvsearch" if (is_series and (imdb_id or tmdb_id or season is not None)) else (
                "movie" if (not is_series and (imdb_id or tmdb_id)) else "search"
            ),
            "limit": max(5, min(int(limit), 100)),
        }
        if api_key:
            params["apikey"] = api_key
        if categories:
            params["cat"] = categories
        if imdb_id:
            clean_imdb = str(imdb_id).strip()
            params["imdbid"] = clean_imdb if clean_imdb.startswith("tt") else f"tt{clean_imdb}"
        if tmdb_id is not None and str(tmdb_id).strip().isdigit():
            params["tmdbid"] = str(tmdb_id).strip()
        if query and query.strip():
            params["q"] = query.strip()
        if is_series and season is not None and season > 0:
            params["season"] = int(season)
            if episode is not None and episode > 0:
                params["ep"] = int(episode)

        url = self._build_api_url(root, params)
        xml_text = await self._fetch_xml(url, config=cfg)
        items = parse_torznab_xml(xml_text, source_id=source_id, source_name=source_name)

        # Fallback to plain text search if strict imdbid/tmdbid tvsearch/movie returned nothing
        if not items and query and query.strip() and (imdb_id or tmdb_id):
            fallback_params: dict[str, Any] = {
                "t": "search",
                "q": query.strip(),
                "limit": max(5, min(int(limit), 100)),
            }
            if api_key:
                fallback_params["apikey"] = api_key
            if categories:
                fallback_params["cat"] = categories
            fb_url = self._build_api_url(root, fallback_params)
            try:
                fb_xml = await self._fetch_xml(fb_url, config=cfg)
                items = parse_torznab_xml(fb_xml, source_id=source_id, source_name=source_name)
            except Exception:
                pass
        return items[:limit]

    async def collect_variants(self, ctx: Any) -> list[Any]:
        """Search Torznab indexer and return normalized torrent StreamVariantDTOs."""
        from app.providers.audio_parser import parse_audio_and_codecs
        from app.services.metadata_enricher import build_search_query_set
        from app.services.stream_models import (
            StreamVariantDTO,
            classify_indexer_script_target,
            make_variant_id,
        )

        qs = build_search_query_set(
            {
                "title": ctx.title,
                "original_title": ctx.original_title,
                "romaji_title": ctx.romaji_title,
                "year": ctx.year,
                "type": ctx.content_type,
                "content_kind": ctx.content_kind,
            },
            ctx.external_ids,
            season=ctx.season_number or None,
            episode=ctx.episode_number or None,
        )
        sid = ctx.source_id or "src_torznab"
        sname = str(ctx.source_config.get("source_name") or self.display_name)
        script_target = classify_indexer_script_target(sname, ctx.source_base_url, self.provider_key)
        tz_query = qs.torznab_query(target=script_target)
        if script_target == "international" and not tz_query and not qs.imdb_id and not qs.tmdb_id:
            return []
        if not tz_query and not qs.imdb_id and not qs.tmdb_id:
            return []
        items = await self.search_torrents(
            query=tz_query,
            imdb_id=qs.imdb_id,
            tmdb_id=qs.tmdb_id,
            content_type=qs.content_type,
            season=qs.season,
            episode=qs.episode,
            base_url=ctx.source_base_url,
            config=ctx.source_config,
            source_id=sid,
            source_name=sname,
            limit=25,
        )
        variants: list[StreamVariantDTO] = []
        for tc in items:
            parsed_audio = parse_audio_and_codecs(
                tc.title,
                voices=tc.audio_tags,
                category=tc.category,
                preferred=ctx.preferred_voiceovers,
                default_studio="Оригинал" if tc.is_raw_original else "Русская озвучка",
            )
            low_t = tc.title.lower()
            container = "mp4" if ".mp4" in low_t else ("mkv" if ".mkv" in low_t else "unknown")
            variants.append(
                StreamVariantDTO(
                    variant_id=make_variant_id(
                        "torrent", sid, tc.info_hash or tc.normalized_link() or tc.title
                    ),
                    transport="torrent",
                    source_id=sid,
                    source_name=tc.tracker or sname,
                    provider_key=self.provider_key,
                    studio_key=parsed_audio.studio_key,
                    studio_name=parsed_audio.studio_name,
                    audio_type=parsed_audio.audio_type,
                    language=parsed_audio.language,
                    resolution_height=tc.resolution_height,
                    quality_label=tc.quality,
                    video_codecs=tuple(tc.video_codecs) or parsed_audio.video_codecs,
                    container=container,
                    source_type=parsed_audio.source_type,
                    video_codec=parsed_audio.video_codec,
                    bit_depth=parsed_audio.bit_depth,
                    hdr_formats=parsed_audio.hdr_formats,
                    audio_mode=parsed_audio.audio_mode,
                    is_hi10p=parsed_audio.is_hi10p,
                    is_dv_p5=parsed_audio.is_dv_p5,
                    tracker=str(tc.tracker or sname),
                    magnet_or_link=tc.normalized_link(),
                    info_hash=tc.info_hash,
                    file_idx=tc.file_idx,
                    file_idx_base=0,
                    seeders=tc.seeders,
                    size_bytes=tc.size_bytes,
                    raw_title=tc.title,
                )
            )
        return variants

    async def fetch_recent_releases(
        self,
        *,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        source_id: str = "src_torznab",
        source_name: str = "Torznab",
        limit: int = 20,
    ) -> list[TorrentCandidateDTO]:
        cfg = config or {}
        root = (base_url or str(cfg.get("base_url") or "")).strip()
        if not root:
            return []
        params: dict[str, Any] = {"t": "search", "limit": max(5, min(int(limit), 50))}
        if cfg.get("api_key"):
            params["apikey"] = str(cfg["api_key"]).strip()
        if cfg.get("categories"):
            params["cat"] = str(cfg["categories"]).strip()
        url = self._build_api_url(root, params)
        xml_text = await self._fetch_xml(url, config=cfg, timeout=7.0)
        return parse_torznab_xml(xml_text, source_id=source_id, source_name=source_name)[:limit]

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = config or {}
        root = (base_url or str(cfg.get("base_url") or "")).strip()
        if not root:
            return {"ok": False, "message": "Укажите URL Torznab API (например Jackett/Prowlarr)"}
        started = time.perf_counter()
        try:
            params: dict[str, Any] = {"t": "caps"}
            if cfg.get("api_key"):
                params["apikey"] = str(cfg["api_key"]).strip()
            url = self._build_api_url(root, params)
            xml_text = await self._fetch_xml(url, config=cfg, timeout=6.0)
            if FORBIDDEN_XML_RE.search(xml_text):
                return {"ok": False, "message": "Запрещённый XML ответ (DOCTYPE/ENTITY)"}
            ET.fromstring(xml_text)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "message": f"Torznab API отвечает ({ping_ms} мс)",
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {"ok": False, "ping_ms": ping_ms, "message": f"Ошибка Torznab: {exc}"}
