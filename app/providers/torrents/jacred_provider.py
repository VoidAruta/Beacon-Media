"""JacRed JSON API torrent indexer provider (IMDb, Kinopoisk ID & title search)."""
from __future__ import annotations

import asyncio
import logging
import time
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
    MAX_TORRENT_PAYLOAD_BYTES,
    TorrentCandidateDTO,
    build_magnet_uri,
    extract_info_hash,
    parse_size_to_bytes,
    parse_torrent_metadata,
)

logger = logging.getLogger("beacon.provider.jacred")


def parse_jacred_items(
    payload: Any,
    *,
    source_id: str = "src_jacred",
    source_name: str = "JacRed",
) -> list[TorrentCandidateDTO]:
    """Parse JacRed v1.0 / v2.0 JSON results into normalized TorrentCandidateDTO items."""
    raw_list: list[Any]
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        raw_list = (
            payload.get("Results")
            or payload.get("results")
            or payload.get("torrents")
            or payload.get("items")
            or []
        )
    else:
        return []

    out: list[TorrentCandidateDTO] = []
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or row.get("Title") or row.get("name") or "").strip()
        if not title:
            continue

        magnet = str(row.get("magnet") or row.get("MagnetUri") or "").strip() or None
        torrent_url = str(row.get("link") or row.get("Link") or row.get("url") or "").strip() or None
        info_hash = (
            extract_info_hash(row.get("hash") or row.get("infoHash") or row.get("InfoHash"))
            or extract_info_hash(magnet)
        )
        if not magnet and info_hash:
            magnet = build_magnet_uri(info_hash, display_name=title)
        if not magnet and not torrent_url and not info_hash:
            continue

        size_bytes = parse_size_to_bytes(
            row.get("size") if row.get("size") is not None else (row.get("Size") or row.get("sizeName"))
        )
        try:
            seeders = max(0, int(row.get("sid") if row.get("sid") is not None else (row.get("seeders") or row.get("Seeders") or 0)))
        except (TypeError, ValueError):
            seeders = 0
        try:
            peers = max(0, int(row.get("pir") if row.get("pir") is not None else (row.get("peers") or row.get("Peers") or 0)))
        except (TypeError, ValueError):
            peers = 0

        voices_raw = row.get("voices") or row.get("audio") or []
        voices = [str(v).strip() for v in voices_raw if str(v).strip()] if isinstance(voices_raw, list) else []
        extra_blob = " ".join(
            [
                str(row.get("quality") or ""),
                str(row.get("videotype") or ""),
            ]
        )
        meta = parse_torrent_metadata(title, extra_text=extra_blob, voices=voices)

        # Merge explicit JacRed quality metadata
        q_raw = row.get("quality")
        height = meta["resolution_height"]
        quality = meta["quality"]
        if isinstance(q_raw, (int, float)) and int(q_raw) >= 480:
            height = int(q_raw)
            quality = "4K" if height >= 2160 else f"{height}p"
        elif isinstance(q_raw, str) and q_raw.strip():
            qs = q_raw.strip()
            if "2160" in qs or "4k" in qs.lower():
                height, quality = 2160, "4K"
            elif "1080" in qs:
                height, quality = 1080, "1080p"
            elif "720" in qs:
                height, quality = 720, "720p"

        audio_tags = list(meta["audio_tags"])[:6]
        video_codecs = list(meta.get("video_codecs") or [])
        tracker = str(row.get("tracker") or row.get("Tracker") or source_name).strip()
        pub_at = str(row.get("createTime") or row.get("PublishDate") or "").strip() or None
        year_raw = row.get("relased") or row.get("released") or row.get("year")
        year_val = int(year_raw) if str(year_raw or "").isdigit() else None

        out.append(
            TorrentCandidateDTO(
                title=title,
                source_id=source_id,
                source_name=source_name,
                provider_key="jacred",
                magnet=magnet,
                info_hash=info_hash,
                torrent_url=torrent_url,
                size_bytes=size_bytes,
                seeders=seeders,
                peers=peers,
                quality=quality,
                resolution_height=height,
                audio_tags=audio_tags,
                video_codecs=video_codecs,
                is_raw_original=meta["is_raw_original"],
                season=meta["season"],
                episode=meta["episode"],
                published_at=pub_at,
                tracker=tracker,
                imdb_id=str(row.get("imdb") or row.get("imdb_id") or "").strip() or None,
                year=year_val,
            )
        )

    out.sort(key=lambda r: (r.seeders, r.resolution_height, r.size_bytes), reverse=True)
    return out


class JacRedProvider(BaseMediaProvider):
    """JacRed JSON torrent aggregator (search by imdb_id, kp_id, title & year)."""

    provider_key = "jacred"
    display_name = "JacRed (Торрент-агрегатор)"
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
        raise StreamNotFoundError("JacRed возвращает торренты — используйте TorrServer")

    async def _get_json(
        self,
        url: str,
        *,
        config: dict[str, Any] | None = None,
        timeout: float = 9.0,
    ) -> Any:
        validate_upstream_url(url, allow_private=True)
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        headers = {"User-Agent": "BeaconMedia/1.0", "Accept": "application/json"}
        api_key = str((config or {}).get("api_key") or "").strip()
        if api_key:
            headers["X-API-KEY"] = api_key
        try:
            resp = await client.get(url, timeout=timeout, headers=headers)
            resp.raise_for_status()
            if len(resp.content) > MAX_TORRENT_PAYLOAD_BYTES:
                raise ProviderError("Ответ JacRed превышает лимит 4 МБ")
            return resp.json()
        finally:
            if owns:
                await client.aclose()

    async def _fetch_jacred_json(
        self, url: str, cfg: dict[str, Any], timeout: float = 10.0
    ) -> Any:
        # Strictly honor configured proxy policy (e.g. 127.0.0.1:34979) and TLS certificate verification
        return await self._get_json(url, config=cfg, timeout=timeout)

    async def search_torrents(
        self,
        *,
        query: str | None = None,
        original_title: str | None = None,
        imdb_id: str | None = None,
        kp_id: int | str | None = None,
        year: int | None = None,
        content_type: str | None = None,
        season: int | None = None,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        source_id: str = "src_jacred",
        source_name: str = "JacRed",
        limit: int = 40,
    ) -> list[TorrentCandidateDTO]:
        cfg = config or {}
        root = (base_url or str(cfg.get("base_url") or "https://jacred.xyz")).strip().rstrip("/")
        api_key = str(cfg.get("api_key") or "").strip()

        from app.services.stream_models import _contains_non_latin_asian

        q_ru = (query or "").strip()
        q_orig = (original_title or "").strip()
        if _contains_non_latin_asian(q_ru):
            q_ru = ""
        if _contains_non_latin_asian(q_orig):
            q_orig = ""
        clean_imdb = ""
        if imdb_id and str(imdb_id).strip():
            raw_imdb = str(imdb_id).strip()
            clean_imdb = raw_imdb if raw_imdb.startswith("tt") else f"tt{raw_imdb}"
        clean_kp = str(kp_id).strip() if kp_id is not None and str(kp_id).strip().isdigit() else ""
        is_series = str(content_type or "").upper() == "SERIES"
        season_num = int(season) if (is_series and season is not None and int(season) > 0) else None

        def _base_ids() -> dict[str, Any]:
            p: dict[str, Any] = {}
            if clean_imdb:
                p["imdb"] = clean_imdb
            if clean_kp:
                p["kp"] = clean_kp
            if api_key:
                p["apikey"] = api_key
            if season_num is not None:
                p["season"] = season_num
            return p

        param_batches: list[dict[str, Any]] = []
        if q_ru:
            p1 = _base_ids()
            p1["search"] = f"{q_ru} {season_num} сезон" if season_num is not None else q_ru
            p1["title"] = q_ru
            # Omit strict release year for series/doramas so multi-season packs are preserved
            if year and int(year) > 1900 and not is_series:
                p1["year"] = int(year)
            param_batches.append(p1)

        if q_orig and q_orig.casefold() != q_ru.casefold():
            p2 = _base_ids()
            p2["search"] = f"{q_orig} S{season_num:02d}" if season_num is not None else q_orig
            p2["title_original"] = q_orig
            if year and int(year) > 1900 and not is_series:
                p2["year"] = int(year)
            param_batches.append(p2)

        if not param_batches and (clean_imdb or clean_kp):
            p3 = _base_ids()
            if year and int(year) > 1900 and not is_series:
                p3["year"] = int(year)
            param_batches.append(p3)

        if not param_batches:
            return []

        endpoint = root if "/api/" in root else f"{root}/api/v1.0/torrents"
        sep = "&" if "?" in endpoint else "?"

        async def _run_batch(params: dict[str, Any]) -> list[TorrentCandidateDTO]:
            url = f"{endpoint}{sep}{urlencode(params)}"
            payload = await self._fetch_jacred_json(url, cfg)
            return parse_jacred_items(payload, source_id=source_id, source_name=source_name)

        results = await asyncio.gather(*(_run_batch(p) for p in param_batches), return_exceptions=True)

        merged: list[TorrentCandidateDTO] = []
        first_exc: Exception | None = None
        for res in results:
            if isinstance(res, Exception):
                if first_exc is None:
                    first_exc = res
                continue
            merged.extend(res)

        if not merged and first_exc is not None and not clean_imdb and not clean_kp:
            raise first_exc

        # If combined text+imdb/year returned nothing for series/movies, try looser search queries
        if not merged:
            fallback_batches: list[dict[str, Any]] = []
            if q_orig:
                fp_orig: dict[str, Any] = {"search": q_orig}
                if api_key:
                    fp_orig["apikey"] = api_key
                fallback_batches.append(fp_orig)
            if q_ru:
                fp_ru: dict[str, Any] = {"search": q_ru}
                if api_key:
                    fp_ru["apikey"] = api_key
                fallback_batches.append(fp_ru)
            if clean_imdb and (q_ru or q_orig):
                fp_imdb: dict[str, Any] = {"imdb": clean_imdb}
                if api_key:
                    fp_imdb["apikey"] = api_key
                fallback_batches.append(fp_imdb)
            if fallback_batches:
                fb_results = await asyncio.gather(
                    *(_run_batch(p) for p in fallback_batches), return_exceptions=True
                )
                for res in fb_results:
                    if not isinstance(res, Exception):
                        merged.extend(res)

        if not merged and first_exc is not None:
            raise first_exc

        deduped: dict[str, TorrentCandidateDTO] = {}
        for cand in merged:
            key = cand.info_hash or cand.normalized_link() or f"{cand.source_id}:{cand.title.casefold()}"
            existing = deduped.get(key)
            if existing is None or cand.seeders > existing.seeders:
                deduped[key] = cand

        final_items = sorted(
            deduped.values(),
            key=lambda r: (r.seeders, r.resolution_height, r.size_bytes),
            reverse=True,
        )
        return final_items[:limit]

    async def collect_variants(self, ctx: Any) -> list[Any]:
        """Search JacRed and return normalized torrent StreamVariantDTOs."""
        from app.providers.audio_parser import parse_audio_and_codecs
        from app.services.metadata_enricher import build_search_query_set
        from app.services.stream_models import StreamVariantDTO, make_variant_id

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
        q_ru, q_orig = qs.jacred_queries()
        sid = ctx.source_id or "src_jacred"
        sname = str(ctx.source_config.get("source_name") or self.display_name)
        items = await self.search_torrents(
            query=q_ru,
            original_title=q_orig,
            imdb_id=qs.imdb_id,
            kp_id=qs.kp_id,
            year=qs.year,
            content_type=qs.content_type,
            season=qs.season,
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
                    source_name=f"{sname} ({tc.tracker})" if tc.tracker and tc.tracker != sname else sname,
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
                    tracker=str(tc.tracker or ""),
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
        source_id: str = "src_jacred",
        source_name: str = "JacRed",
        limit: int = 20,
    ) -> list[TorrentCandidateDTO]:
        cfg = config or {}
        root = (base_url or str(cfg.get("base_url") or "")).strip().rstrip("/")
        if not root:
            return []
        endpoint = root if "/api/" in root else f"{root}/api/v1.0/torrents"
        params: dict[str, Any] = {"sort": "date"}
        if cfg.get("api_key"):
            params["apikey"] = str(cfg["api_key"]).strip()
        sep = "&" if "?" in endpoint else "?"
        payload = await self._fetch_jacred_json(f"{endpoint}{sep}{urlencode(params)}", cfg, timeout=7.0)
        return parse_jacred_items(payload, source_id=source_id, source_name=source_name)[:limit]

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = config or {}
        root = (base_url or str(cfg.get("base_url") or "https://jacred.xyz")).strip().rstrip("/")
        started = time.perf_counter()
        try:
            items = await self.search_torrents(
                query="Inception",
                year=2010,
                base_url=root,
                config=cfg,
                limit=5,
            )
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "message": f"JacRed отвечает ({ping_ms} мс, найдено раздач: {len(items)})",
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {"ok": False, "ping_ms": ping_ms, "message": f"Ошибка JacRed: {exc}"}
