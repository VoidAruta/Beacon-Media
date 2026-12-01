"""Generic Torrent RSS & Nyaa RSS provider (supports nyaa.si mirrors & 'Anime - Raw' category)."""
from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote, urlencode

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

logger = logging.getLogger("beacon.provider.torrent_rss")

NYAA_CATEGORIES: dict[str, str] = {
    "0_0": "Все категории",
    "1_0": "Anime — Все",
    "1_2": "Anime — English-translated",
    "1_3": "Anime — Non-English-translated",
    "1_4": "Anime — Raw (японский оригинал без субтитров)",
    "4_0": "Live Action — Все",
    "4_4": "Live Action — Raw",
}


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child_text(elem: ET.Element, name: str) -> str:
    target = name.casefold()
    for ch in list(elem):
        if _strip_ns(ch.tag).casefold() == target:
            return (ch.text or "").strip()
    return ""


def parse_torrent_rss_xml(
    xml_text: str,
    *,
    source_id: str = "src_torrent_rss",
    source_name: str = "Torrent RSS",
    force_raw_original: bool = False,
) -> list[TorrentCandidateDTO]:
    """Parse generic Torrent RSS & Nyaa RSS XML (blocking DOCTYPE/ENTITY) into TorrentCandidateDTO list."""
    if not xml_text or not xml_text.strip():
        return []
    if FORBIDDEN_XML_RE.search(xml_text):
        raise ProviderError("Torrent RSS содержит запрещённые объявления DOCTYPE/ENTITY")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ProviderError(f"Ошибка разбора Torrent RSS: {exc}") from exc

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
        category = _child_text(item, "category") or None
        desc = _child_text(item, "description")

        # Nyaa namespace fields (<nyaa:seeders>, <nyaa:leechers>, <nyaa:infoHash>, <nyaa:size>, <nyaa:category>)
        seeders_raw = _child_text(item, "seeders") or _child_text(item, "seeds")
        peers_raw = _child_text(item, "leechers") or _child_text(item, "peers")
        size_raw = _child_text(item, "size") or _child_text(item, "contentLength")
        infohash_raw = _child_text(item, "infoHash") or _child_text(item, "infohash")
        magnet_raw = _child_text(item, "magnetURI") or _child_text(item, "magnet")

        enclosure_url: str | None = None
        enclosure_len = 0
        for ch in list(item):
            if _strip_ns(ch.tag).casefold() == "enclosure":
                enc_u = str(ch.attrib.get("url") or "").strip()
                if enc_u:
                    enclosure_url = enc_u
                enclosure_len = parse_size_to_bytes(ch.attrib.get("length"))

        size_bytes = parse_size_to_bytes(size_raw) or enclosure_len
        try:
            seeders = max(0, int(float(seeders_raw or 0)))
        except ValueError:
            seeders = 0
        try:
            peers = max(0, int(float(peers_raw or 0)))
        except ValueError:
            peers = 0

        magnet: str | None = None
        torrent_url: str | None = None
        for cand in (magnet_raw, enclosure_url, link, guid):
            u = str(cand or "").strip()
            if not u:
                continue
            if u.lower().startswith("magnet:") and not magnet:
                magnet = u
            elif u.lower().startswith(("http://", "https://")) and not torrent_url:
                torrent_url = u

        info_hash = (
            extract_info_hash(infohash_raw)
            or extract_info_hash(magnet)
            or extract_info_hash(desc)
        )
        if not magnet and info_hash:
            magnet = build_magnet_uri(info_hash, display_name=title)
        if not magnet and not torrent_url and not info_hash:
            continue

        meta = parse_torrent_metadata(title, category=category, extra_text=desc)
        is_raw = bool(
            force_raw_original
            or meta["is_raw_original"]
            or (category and "raw" in category.casefold())
        )
        audio_tags = list(meta["audio_tags"])
        if is_raw and "RAW / Original" not in audio_tags:
            audio_tags.insert(0, "RAW / Original")

        results.append(
            TorrentCandidateDTO(
                title=title,
                source_id=source_id,
                source_name=source_name,
                provider_key="torrent_rss",
                magnet=magnet,
                info_hash=info_hash,
                torrent_url=torrent_url,
                size_bytes=size_bytes,
                seeders=seeders,
                peers=peers,
                quality=meta["quality"],
                resolution_height=meta["resolution_height"],
                audio_tags=audio_tags[:6],
                video_codecs=meta.get("video_codecs") or [],
                is_raw_original=is_raw,
                season=meta["season"],
                episode=meta["episode"],
                published_at=pub_date,
                tracker=source_name,
                category=category,
            )
        )

    results.sort(key=lambda r: (r.seeders, r.resolution_height, r.size_bytes), reverse=True)
    return results


class TorrentRssProvider(BaseMediaProvider):
    """Torrent RSS / Nyaa RSS provider (supports nyaa.si mirrors and Anime - Raw category)."""

    provider_key = "torrent_rss"
    display_name = "Torrent RSS / Nyaa RSS"
    is_metadata_only = True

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
        raise StreamNotFoundError("Torrent RSS возвращает торренты — используйте TorrServer")

    @staticmethod
    def _build_rss_url(
        base_url: str,
        *,
        query: str | None = None,
        category: str | None = None,
        filter_code: str | None = None,
    ) -> str:
        raw = (base_url or "https://nyaa.si").strip()
        if "{query}" in raw:
            rendered = raw.replace("{query}", quote((query or "").strip(), safe=""))
            if "{category}" in rendered:
                rendered = rendered.replace("{category}", quote((category or "0_0").strip(), safe=""))
            validate_upstream_url(rendered, allow_private=True)
            return rendered

        clean = raw.rstrip("/")
        validate_upstream_url(clean, allow_private=True)
        # Nyaa-compatible RSS builder when base_url is nyaa.si / nyaa mirror or has ?page=rss
        low = clean.lower()
        is_nyaa_style = "nyaa" in low or "page=rss" in low or (category and "_" in category)
        if is_nyaa_style:
            params: dict[str, str] = {}
            if "page=rss" not in low:
                params["page"] = "rss"
            if category and category.strip():
                params["c"] = category.strip()
            if filter_code and filter_code.strip():
                params["f"] = filter_code.strip()
            if query and query.strip():
                params["q"] = query.strip()
            sep = "&" if "?" in clean else "?"
            return f"{clean}{sep}{urlencode(params)}" if params else clean

        if query and query.strip():
            sep = "&" if "?" in clean else "?"
            return f"{clean}{sep}{urlencode({'q': query.strip()})}"
        return clean

    async def _fetch_rss(
        self,
        url: str,
        *,
        config: dict[str, Any] | None = None,
        timeout: float = 9.0,
    ) -> str:
        validate_upstream_url(url, allow_private=True)
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(url, timeout=timeout, headers={"User-Agent": "BeaconMedia/1.0"})
            resp.raise_for_status()
            if len(resp.content) > MAX_TORRENT_PAYLOAD_BYTES:
                raise ProviderError("Torrent RSS лента превышает лимит 4 МБ")
            return resp.content.decode("utf-8", errors="replace")
        finally:
            if owns:
                await client.aclose()

    async def search_torrents(
        self,
        *,
        query: str | None = None,
        raw_only: bool = False,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        source_id: str = "src_torrent_rss",
        source_name: str = "Nyaa RSS",
        limit: int = 40,
    ) -> list[TorrentCandidateDTO]:
        cfg = config or {}
        root = (base_url or str(cfg.get("base_url") or "https://nyaa.si")).strip()
        cat = "1_4" if raw_only else str(cfg.get("nyaa_category") or cfg.get("category") or "1_0").strip()
        filter_code = str(cfg.get("nyaa_filter") or "0").strip()

        url = self._build_rss_url(root, query=query, category=cat, filter_code=filter_code)
        xml_text = await self._fetch_rss(url, config=cfg)
        items = parse_torrent_rss_xml(
            xml_text,
            source_id=source_id,
            source_name=source_name,
            force_raw_original=(cat in ("1_4", "4_4") or raw_only),
        )
        # For static RSS feeds that ignore ?q=, apply client-side substring filter when query is given
        if query and query.strip() and "{query}" not in root and "nyaa" not in root.lower():
            q_low = query.strip().casefold()
            filtered = [it for it in items if q_low in it.title.casefold()]
            if filtered:
                items = filtered
        return items[:limit]

    async def collect_variants(self, ctx: Any) -> list[Any]:
        """Search Torrent RSS / Nyaa RSS and return normalized torrent StreamVariantDTOs."""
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
        sid = ctx.source_id or "src_torrent_rss"
        sname = str(ctx.source_config.get("source_name") or self.display_name)
        raw_target = classify_indexer_script_target(sname, ctx.source_base_url, self.provider_key)
        rss_target = "ru" if raw_target == "ru" else "international"
        rss_q = qs.rss_query(target=rss_target)
        if not rss_q:
            return []
        items = await self.search_torrents(
            query=rss_q,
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
                default_studio="Оригинал (Японский)" if tc.is_raw_original else "Русская озвучка",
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
                    source_name=sname,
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
        source_id: str = "src_torrent_rss",
        source_name: str = "Nyaa RSS",
        limit: int = 20,
    ) -> list[TorrentCandidateDTO]:
        return await self.search_torrents(
            query=None,
            base_url=base_url,
            config=config,
            source_id=source_id,
            source_name=source_name,
            limit=limit,
        )

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = config or {}
        root = (base_url or str(cfg.get("base_url") or "https://nyaa.si")).strip()
        started = time.perf_counter()
        try:
            items = await self.fetch_recent_releases(base_url=root, config=cfg, limit=5)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "message": f"Torrent RSS отвечает ({ping_ms} мс, раздач в ленте: {len(items)})",
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {"ok": False, "ping_ms": ping_ms, "message": f"Ошибка Torrent RSS: {exc}"}
