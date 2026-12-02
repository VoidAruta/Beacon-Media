"""Universal Stremio Addons HTTP client (/manifest.json, /catalog, /meta, /stream)."""
from __future__ import annotations

import logging
import time
from typing import Any, Literal
from urllib.parse import quote

import httpx

from app.providers.base import (
    AudioTrackDTO,
    BaseMediaProvider,
    EpisodeDTO,
    IncompatibleCodecError,
    MAX_CATALOG_BATCH_LIMIT,
    MediaTitleDTO,
    PlaybackContextDTO,
    ProviderError,
    ResolvedStreamDTO,
    StreamNotFoundError,
    clamp_catalog_limit,
    detect_audio_metadata,
    extract_resolution_height,
    has_russian_audio_marker,
    is_tv_incompatible_release,
    make_safe_title_id,
)
from app.providers.torrents.models import (
    TorrentCandidateDTO,
    build_magnet_uri,
    extract_info_hash,
    parse_size_to_bytes,
    parse_torrent_metadata,
)

logger = logging.getLogger("beacon.provider.stremio_addon")


def normalize_addon_root(manifest_or_root_url: str) -> str:
    cleaned = (manifest_or_root_url or "").strip().rstrip("/")
    if cleaned.lower().endswith("/manifest.json"):
        return cleaned[: -len("/manifest.json")]
    return cleaned


def _detect_stream_format_and_container(
    raw_url: str,
    filename: str = "",
    label_txt: str = "",
) -> tuple[Literal["HLS", "MP4"], Literal["hls", "mp4", "mkv", "unknown"]]:
    """Infer stream format (HLS vs progressive MP4/MKV) without feeding MKV binaries to hls.js."""
    low_path = raw_url.lower().split("?")[0]
    low_url = raw_url.lower()
    low_meta = f"{filename} {label_txt}".lower()

    if low_path.endswith((".m3u8", ".m3u")) or ".m3u8" in low_path:
        return "HLS", "hls"
    if low_path.endswith(".mkv") or ".mkv" in low_meta or "matroska" in low_meta:
        return "MP4", "mkv"
    if low_path.endswith((".mp4", ".m4v", ".webm")) or ".mp4" in low_meta:
        return "MP4", "mp4"
    if "?download" in low_url or "/api/file/" in low_path:
        inferred = "mkv" if ("hevc" in low_meta or "x265" in low_meta or "h265" in low_meta) else "unknown"
        return "MP4", inferred  # type: ignore[return-value]
    return "HLS", "hls"


def _should_proxy_stremio_stream(
    *,
    fmt: str,
    hints: dict[str, Any],
    headers: dict[str, str],
    needs_filter: bool,
    source_name: str,
    addon_root: str,
    label_txt: str,
) -> bool:
    """Route CORS-restricted / Referer-bound / notWebReady HLS streams through Beacon stream proxy."""
    if needs_filter:
        return True
    if any(k.lower() in ("referer", "origin", "cookie", "authorization") for k in headers):
        return True
    if fmt == "HLS":
        if hints.get("notWebReady"):
            return True
        blob = f"{source_name} {addon_root} {label_txt}".casefold()
        if "yastream" in blob:
            return True
    return False


def _has_cyrillic(text: str) -> bool:
    return any("\u0400" <= ch <= "\u04ff" for ch in text)


class StremioAddonProvider(BaseMediaProvider):
    """Generic Stremio Addon protocol provider over HTTP JSON."""

    provider_key = "stremio_addon"
    display_name = "Stremio Addon"

    def _build_stremio_id(self, ctx: PlaybackContextDTO) -> str:
        base_id = (
            ctx.external_ids.imdb_id
            if ctx.external_ids and ctx.external_ids.imdb_id
            else (
                f"tmdb:{ctx.external_ids.tmdb_id}"
                if ctx.external_ids and ctx.external_ids.tmdb_id
                else ctx.external_id or ctx.title_id
            )
        )
        if ctx.content_type == "SERIES":
            s = max(1, ctx.season_number or 1)
            e = max(1, ctx.episode_number or 1)
            return f"{base_id}:{s}:{e}"
        return str(base_id)

    def _select_best_streams(
        self,
        streams: list[dict[str, Any]],
        *,
        require_tv_compatible: bool,
        max_height: int,
        preferred_voiceovers: list[str] | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        http_streams: list[dict[str, Any]] = []
        for s in streams:
            if not isinstance(s, dict):
                continue
            url = str(s.get("url") or "").strip()
            if url.startswith(("http://", "https://")):
                http_streams.append(s)

        if not http_streams:
            raise StreamNotFoundError("Stremio addon returned no HTTP(S) streams")

        compatible: list[tuple[dict[str, Any], int, str]] = []
        for s in http_streams:
            hints = s.get("behaviorHints") or {}
            label = " ".join(
                str(x)
                for x in (
                    s.get("name") or "",
                    s.get("title") or "",
                    s.get("description") or "",
                    hints.get("filename") or "",
                    s.get("url") or "",
                )
            )
            if require_tv_compatible and is_tv_incompatible_release(
                label, max_height=max_height
            ):
                continue
            height = extract_resolution_height(label, default=720)
            if require_tv_compatible and height > max_height:
                continue
            compatible.append((s, height, label))

        if not compatible:
            raise IncompatibleCodecError(
                "All Stremio addon streams exceed cap or use incompatible codecs (HEVC/HDR/4K)"
            )

        def _score(entry: tuple[dict[str, Any], int, str]) -> tuple[int, int, int]:
            _s, h, label = entry
            has_ru = 1 if has_russian_audio_marker(label) else 0
            pref_hit = 0
            if preferred_voiceovers:
                for idx, pv in enumerate(preferred_voiceovers):
                    if pv.casefold() in label.casefold():
                        pref_hit = len(preferred_voiceovers) - idx
                        break
            capped_h = h if h <= max_height else max(0, max_height - (h - max_height))
            return (has_ru, pref_hit, capped_h)

        compatible.sort(key=_score, reverse=True)
        primary = compatible[0]
        secondary = next(
            (c for c in compatible[1:] if c[1] <= primary[1] and c[0]["url"] != primary[0]["url"]),
            None,
        )
        return primary[0], (secondary[0] if secondary else None)

    async def fetch_collections(self) -> list[MediaTitleDTO]:
        return []

    async def search(self, query: str) -> list[MediaTitleDTO]:
        return []

    async def get_title_details(self, external_id: str) -> MediaTitleDTO | None:
        return None

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        return []

    @staticmethod
    def _classify_stremio_kind(
        cat_info: dict[str, Any] | None,
        meta_item: dict[str, Any] | None = None,
        default_media_type: str = "movie",
    ) -> Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]:
        cat_blob = " ".join(
            str((cat_info or {}).get(k) or "") for k in ("id", "name", "type")
        ).casefold()
        meta_genres = " ".join(
            str(g) for g in ((meta_item or {}).get("genres") or [])
        ).casefold()
        meta_country = str((meta_item or {}).get("country") or "").casefold()
        raw_type = str((meta_item or {}).get("type") or (cat_info or {}).get("type") or default_media_type).casefold()

        if "donghua" in cat_blob or "донхуа" in cat_blob:
            return "DONGHUA"
        if "anime" in cat_blob or "аниме" in cat_blob or "anime" in meta_genres:
            return "ANIME"
        if raw_type == "movie":
            # Strictly keep Asian feature films as MOVIE
            return "MOVIE"
        if any(w in cat_blob for w in ("dorama", "kdrama", "дорама")) or (
            any(
                c in meta_country
                for c in (
                    "korea",
                    "japan",
                    "china",
                    "taiwan",
                    "hong kong",
                    "thailand",
                    "корея",
                    "япония",
                    "китай",
                    "тайвань",
                    "гонконг",
                    "таиланд",
                )
            )
            and "anime" not in meta_genres
            and "animation" not in meta_genres
            and "documentary" not in meta_genres
            and "reality" not in meta_genres
        ):
            return "DORAMA"
        return "SERIES"

    def _meta_to_dto(
        self,
        m: dict[str, Any],
        *,
        default_media_type: str,
        cat_info: dict[str, Any] | None = None,
        forced_kind: str | None = None,
    ) -> MediaTitleDTO | None:
        mid = str(m.get("id") or "").strip()
        if not mid:
            return None
        mapped_kind = (
            forced_kind
            if forced_kind in ("MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA")
            else self._classify_stremio_kind(cat_info, m, default_media_type)
        )
        raw_type = str(m.get("type") or default_media_type).lower()
        is_movie = mapped_kind == "MOVIE" or raw_type == "movie"
        if is_movie and mapped_kind not in ("ANIME", "DONGHUA", "DORAMA"):
            mapped_kind = "MOVIE"

        title_id = make_safe_title_id("ttl_stremio_", mid)
        title = str(m.get("name") or mid).strip()
        rel_info = str(m.get("releaseInfo") or "2024")
        year = int(rel_info[:4]) if len(rel_info) >= 4 and rel_info[:4].isdigit() else 2024

        imdb_raw = (
            mid if mid.startswith("tt") else (m.get("imdb_id") or (m.get("ids") or {}).get("imdb"))
        )
        ext_ids: dict[str, Any] = {}
        if imdb_raw:
            ext_ids["imdb_id"] = str(imdb_raw)
        tmdb_raw = m.get("tmdb_id") or (m.get("ids") or {}).get("tmdb")
        if tmdb_raw is not None and str(tmdb_raw).isdigit():
            ext_ids["tmdb_id"] = int(tmdb_raw)
            ext_ids["tmdb_media_type"] = "movie" if is_movie else "tv"

        try:
            rating = round(float(m.get("imdbRating") or 7.5), 1)
        except (TypeError, ValueError):
            rating = 7.5

        eps: list[EpisodeDTO] = []
        raw_videos = m.get("videos")
        if isinstance(raw_videos, list) and raw_videos and not is_movie:
            seen_se: set[tuple[int, int]] = set()
            for idx, vid in enumerate(raw_videos[:100], start=1):
                if not isinstance(vid, dict):
                    continue
                s = max(1, int(vid.get("season") or 1))
                e = max(1, int(vid.get("episode") or idx))
                if (s, e) in seen_se:
                    continue
                seen_se.add((s, e))
                eps.append(
                    EpisodeDTO(
                        episode_id=f"ep_{title_id}_s{s:02d}_e{e:02d}",
                        season_number=s,
                        episode_number=e,
                        title=str(vid.get("title") or vid.get("name") or f"Серия {e}"),
                        subtitle=None,
                        duration_sec=2700,
                        air_date=(str(vid.get("released"))[:10] if vid.get("released") else None),
                        external_episode_id=str(vid.get("id") or f"{mid}:{s}:{e}"),
                        available_audio=[AudioTrackDTO("Stremio", "Stremio Stream", "DUB", "ru")],
                    )
                )
        elif not is_movie:
            eps.append(
                EpisodeDTO(
                    episode_id=f"ep_{title_id}_s01_e01",
                    season_number=1,
                    episode_number=1,
                    title="Серия 1",
                    subtitle=None,
                    duration_sec=2700,
                    external_episode_id=f"{mid}:1:1",
                    available_audio=[AudioTrackDTO("Stremio", "Stremio Stream", "DUB", "ru")],
                )
            )
        else:
            eps.append(
                EpisodeDTO(
                    episode_id=f"ep_{title_id}_movie",
                    season_number=0,
                    episode_number=0,
                    title=title,
                    subtitle=None,
                    duration_sec=6000,
                    external_episode_id=str(mid),
                    available_audio=[AudioTrackDTO("Stremio", "Stremio Stream", "DUB", "ru")],
                )
            )

        genres_label = " • ".join(str(g) for g in (m.get("genres") or [])[:3] if g) or "Stremio"
        desc = str(m.get("description") or title).strip()
        return MediaTitleDTO(
            title_id=title_id,
            external_id=mid,
            type="MOVIE" if is_movie else "SERIES",
            content_kind=mapped_kind,  # type: ignore[arg-type]
            title=title,
            year=year,
            duration_minutes=100 if is_movie else 45,
            seasons_count=0 if is_movie else max((e.season_number for e in eps), default=1),
            country_label=str(m.get("country") or "Мир"),
            genres_label=genres_label,
            rating=rating,
            short_tagline=(desc[:110] + "...") if len(desc) > 110 else (desc or title),
            short_description=desc or title,
            poster_source_url=m.get("poster"),
            backdrop_source_url=m.get("background") or m.get("poster"),
            tags=[("TOPIC", "FAMILY_STORIES"), ("ERA", "MODERN" if year >= 2005 else "CLASSIC")],
            episodes=eps,
            external_ids=ext_ids,
        )

    @staticmethod
    def _catalog_supports_search(cat: dict[str, Any]) -> bool:
        extra = cat.get("extra")
        if isinstance(extra, list):
            if any(isinstance(e, dict) and e.get("name") == "search" for e in extra):
                return True
            if extra:
                return False
        extra_sup = cat.get("extraSupported")
        if isinstance(extra_sup, list):
            return "search" in extra_sup
        return True

    def _select_manifest_catalogs(
        self,
        manifest: dict[str, Any],
        content_kind: str | None,
        *,
        for_search: bool,
    ) -> list[dict[str, Any]]:
        catalogs = [c for c in (manifest.get("catalogs") or []) if isinstance(c, dict) and c.get("id")]
        if not catalogs:
            catalogs = [
                {"type": "movie", "id": "top", "name": "Movies"},
                {"type": "series", "id": "top", "name": "Series"},
            ]

        if for_search:
            searchable = [c for c in catalogs if self._catalog_supports_search(c)]
            if searchable:
                catalogs = searchable

        kind_up = (content_kind or "ALL").strip().upper()
        if kind_up == "ALL":
            return catalogs[:4]

        exact = [
            c
            for c in catalogs
            if self._classify_stremio_kind(c, None, str(c.get("type") or "movie")) == kind_up
        ]
        if exact:
            return exact[:3]

        if for_search and kind_up in ("DORAMA", "ANIME", "DONGHUA"):
            return [c for c in catalogs if str(c.get("type") or "").lower() in ("series", "tv")][:2]
        return []

    async def _fetch_manifest(
        self, client: httpx.AsyncClient, root: str
    ) -> dict[str, Any]:
        resp = await client.get(f"{root}/manifest.json", timeout=5.0)
        if resp.status_code >= 400:
            return {}
        data = resp.json()
        return data if isinstance(data, dict) else {}

    async def fetch_addon_catalog(
        self,
        manifest_url: str,
        *,
        media_type: str = "movie",
        catalog_id: str = "top",
        query: str | None = None,
        page: int = 1,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        cat_info: dict[str, Any] | None = None,
        forced_kind: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        root = normalize_addon_root(manifest_url)
        if not root:
            return []
        capped = clamp_catalog_limit(limit)
        skip = max(0, (max(1, page) - 1) * capped)
        if query:
            url = f"{root}/catalog/{media_type}/{catalog_id}/search={quote(query.strip())}.json"
        elif skip > 0:
            url = f"{root}/catalog/{media_type}/{catalog_id}/skip={skip}.json"
        else:
            url = f"{root}/catalog/{media_type}/{catalog_id}.json"
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(url, timeout=5.0)
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            metas = resp.json().get("metas") or []
        finally:
            if owns:
                await client.aclose()

        out: list[MediaTitleDTO] = []
        for m in metas[:capped]:
            if not isinstance(m, dict):
                continue
            dto = self._meta_to_dto(
                m,
                default_media_type=media_type,
                cat_info=cat_info,
                forced_kind=forced_kind,
            )
            if dto is not None:
                out.append(dto)
        return out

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
        root = normalize_addon_root((base_url or str(cfg.get("manifest_url") or "")).strip())
        if not root:
            return []
        capped = clamp_catalog_limit(limit)

        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        try:
            manifest = await self._fetch_manifest(client, root)
            selected = self._select_manifest_catalogs(manifest, content_kind, for_search=False)
            if not selected:
                return []

            results: list[MediaTitleDTO] = []
            seen_ids: set[str] = set()
            for cat in selected:
                if len(results) >= capped:
                    break
                mtype = str(cat.get("type") or "movie")
                cid = str(cat.get("id"))
                batch = await self.fetch_addon_catalog(
                    root,
                    media_type=mtype,
                    catalog_id=cid,
                    page=page,
                    limit=capped - len(results),
                    cat_info=cat,
                    config=cfg,
                )
                for dto in batch:
                    if dto.external_id not in seen_ids:
                        seen_ids.add(dto.external_id)
                        results.append(dto)
                        if len(results) >= capped:
                            break
            return results
        except Exception as exc:
            logger.warning("Stremio fetch_catalog failed for %s: %s", root, exc)
            return []
        finally:
            if owns:
                await client.aclose()

    async def search_catalog(
        self,
        query: str,
        content_kind: str | None = None,
        *,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if len(query.strip()) < 2:
            return []
        cfg = config or {}
        root = normalize_addon_root((base_url or str(cfg.get("manifest_url") or "")).strip())
        if not root:
            return []
        capped = clamp_catalog_limit(limit)

        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        try:
            manifest = await self._fetch_manifest(client, root)
            selected = self._select_manifest_catalogs(manifest, content_kind, for_search=True)
            if not selected:
                return []

            results: list[MediaTitleDTO] = []
            seen_ids: set[str] = set()
            kind_up = (content_kind or "ALL").strip().upper()
            for cat in selected:
                if len(results) >= capped:
                    break
                mtype = str(cat.get("type") or "movie")
                cid = str(cat.get("id"))
                batch = await self.fetch_addon_catalog(
                    root,
                    media_type=mtype,
                    catalog_id=cid,
                    query=query,
                    limit=capped - len(results),
                    cat_info=cat,
                    forced_kind=kind_up if kind_up in ("DORAMA", "ANIME", "DONGHUA") else None,
                    config=cfg,
                )
                for dto in batch:
                    if dto.external_id not in seen_ids:
                        seen_ids.add(dto.external_id)
                        results.append(dto)
                        if len(results) >= capped:
                            break
            return results
        except Exception as exc:
            logger.warning("Stremio search_catalog failed for %s: %s", root, exc)
            return []
        finally:
            if owns:
                await client.aclose()

    async def get_meta(
        self, manifest_url: str, media_type: str, item_id: str
    ) -> tuple[MediaTitleDTO | None, list[EpisodeDTO]]:
        root = normalize_addon_root(manifest_url)
        client = self._require_http_client()
        owns = self.http_client is None
        try:
            resp = await client.get(f"{root}/meta/{media_type}/{quote(item_id)}.json")
            resp.raise_for_status()
            meta = resp.json().get("meta")
        finally:
            if owns:
                await client.aclose()

        if not isinstance(meta, dict):
            return None, []
        is_movie = str(meta.get("type") or media_type) == "movie"
        title_id = f"ttl_stremio_{item_id.replace(':', '_')}"
        eps: list[EpisodeDTO] = []
        for idx, vid in enumerate(meta.get("videos") or [], start=1):
            s = int(vid.get("season") or 1)
            e = int(vid.get("episode") or idx)
            eps.append(
                EpisodeDTO(
                    episode_id=f"ep_{title_id}_s{s:02d}_e{e:02d}",
                    season_number=s,
                    episode_number=e,
                    title=str(vid.get("title") or vid.get("name") or f"Серия {e}"),
                    subtitle=None,
                    duration_sec=2700,
                    air_date=(str(vid.get("released"))[:10] if vid.get("released") else None),
                    external_episode_id=str(vid.get("id") or f"{item_id}:{s}:{e}"),
                    available_audio=[AudioTrackDTO("Stremio", "Stremio Stream", "DUB", "ru")],
                )
            )
        dto = MediaTitleDTO(
            title_id=title_id,
            external_id=item_id,
            type="MOVIE" if is_movie else "SERIES",
            content_kind="MOVIE" if is_movie else "SERIES",
            title=str(meta.get("name") or item_id),
            year=int(str(meta.get("releaseInfo") or "2024")[:4]) if str(meta.get("releaseInfo") or "").startswith(("19", "20")) else 2024,
            duration_minutes=100 if is_movie else 45,
            seasons_count=0 if is_movie else max((e.season_number for e in eps), default=1),
            country_label="Мир",
            genres_label=" • ".join((meta.get("genres") or [])[:3]) or "Stremio",
            rating=7.5,
            short_tagline=str(meta.get("name") or item_id),
            short_description=str(meta.get("description") or ""),
            poster_source_url=meta.get("poster"),
            backdrop_source_url=meta.get("background"),
            episodes=eps,
            external_ids={"imdb_id": item_id} if item_id.startswith("tt") else {},
        )
        return dto, eps

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        raise StreamNotFoundError("StremioAddonProvider requires PlaybackContextDTO")

    async def resolve_for_title(self, ctx: PlaybackContextDTO) -> ResolvedStreamDTO:
        manifest_url = (
            ctx.source_base_url or str(ctx.source_config.get("manifest_url") or "")
        ).strip()
        root = normalize_addon_root(manifest_url)
        if not root:
            raise StreamNotFoundError("Не указан URL manifest.json для Stremio-аддона")

        stremio_type = "movie" if ctx.content_type == "MOVIE" else "series"
        stremio_id = self._build_stremio_id(ctx)
        url = f"{root}/stream/{stremio_type}/{quote(stremio_id)}.json"

        client = self._require_http_client(ctx.source_config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(url)
            if resp.status_code in (401, 403):
                raise ProviderError(
                    f"Stremio addon auth error HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    retryable=False,
                )
            resp.raise_for_status()
            payload = resp.json()
        finally:
            if owns:
                await client.aclose()

        streams = payload.get("streams") or []
        best, fallback = self._select_best_streams(
            streams,
            require_tv_compatible=ctx.require_tv_compatible,
            max_height=ctx.max_height,
            preferred_voiceovers=ctx.preferred_voiceovers,
        )

        best_url = str(best["url"]).strip()
        fallback_url = str(fallback["url"]).strip() if fallback else None
        label_txt = " ".join(
            str(x) for x in (best.get("name") or "", best.get("title") or "", best.get("description") or "")
        )
        hints = best.get("behaviorHints") or {}
        filename = str(hints.get("filename") or "")
        height = min(ctx.max_height, extract_resolution_height(label_txt, default=ctx.max_height))
        fmt, _container = _detect_stream_format_and_container(best_url, filename, label_txt)
        raw_best_name = " ".join(str(best.get("name") or "Stremio").split())
        is_ru_or_cyr = has_russian_audio_marker(label_txt) or _has_cyrillic(label_txt)
        default_st = raw_best_name if is_ru_or_cyr else "Оригинал (EN)"
        studio, audio_label, audio_type = detect_audio_metadata(
            label_txt,
            preferred=ctx.preferred_voiceovers,
            default_studio=default_st,
        )

        headers: dict[str, str] = {"User-Agent": "BeaconMedia/1.0"}
        proxy_req = (hints.get("proxyHeaders") or {}).get("request")
        if isinstance(proxy_req, dict):
            headers.update({str(k): str(v) for k, v in proxy_req.items()})

        raw_subs = best.get("subtitles") or []
        subtitles: list[dict[str, str]] = []
        if isinstance(raw_subs, list):
            for idx, sub in enumerate(raw_subs):
                if isinstance(sub, dict) and sub.get("url"):
                    s_url = str(sub["url"]).strip()
                    s_lang = str(sub.get("lang") or "ru")
                    subtitles.append(
                        {
                            "id": str(sub.get("id") or f"sub_{idx}"),
                            "label": str(sub.get("label") or sub.get("lang") or f"Субтитры {idx + 1}"),
                            "lang": s_lang,
                            "url": s_url,
                            "format": "srt" if ".srt" in s_url.lower() else "vtt",
                        }
                    )

        needs_filter = bool(hints.get("mixedCodecs") or best.get("mixed_codecs"))
        use_proxy = _should_proxy_stremio_stream(
            fmt=fmt,
            hints=hints,
            headers=headers,
            needs_filter=needs_filter,
            source_name=str(ctx.source_config.get("source_name") or self.display_name),
            addon_root=root,
            label_txt=label_txt,
        )
        return ResolvedStreamDTO(
            upstream_url=best_url,
            fallback_upstream_url=fallback_url,
            format=fmt,
            resolution_height=height,
            audio_label=audio_label,
            studio_name=studio,
            audio_type=audio_type,
            http_headers=headers,
            use_proxy=use_proxy,
            needs_codec_filter=needs_filter,
            subtitles=subtitles,
        )

    @staticmethod
    def parse_torrent_streams(
        streams: list[dict[str, Any]],
        *,
        source_id: str = "src_stremio",
        source_name: str = "Stremio Addon",
    ) -> list[TorrentCandidateDTO]:
        """Extract P2P infoHash + fileIdx torrent candidates (e.g. Torrentio) without discarding them."""
        import re as _re

        seeders_re = _re.compile(r"(?:👤|seeders?[:\s]*|S[:\s]+)\s*(\d+)", _re.IGNORECASE)
        size_re = _re.compile(r"(?:💾\s*)?(\d+(?:[.,]\d+)?\s*(?:TB|TiB|GB|GiB|MB|MiB))", _re.IGNORECASE)

        out: list[TorrentCandidateDTO] = []
        for s in streams:
            if not isinstance(s, dict):
                continue
            raw_hash = str(s.get("infoHash") or s.get("infohash") or "").strip()
            if not raw_hash:
                continue
            ih = extract_info_hash(raw_hash)
            if not ih:
                continue

            file_idx: int | None = None
            if s.get("fileIdx") is not None:
                try:
                    file_idx = max(0, int(s["fileIdx"]))
                except (TypeError, ValueError):
                    file_idx = None

            hints = s.get("behaviorHints") or {}
            name_part = str(s.get("name") or "").strip()
            title_part = str(s.get("title") or s.get("description") or "").strip()
            filename_part = str(hints.get("filename") or "").strip()
            display_title = (
                filename_part
                or title_part.splitlines()[0].strip()
                if (filename_part or title_part)
                else f"{name_part} ({ih[:8]})"
            )
            full_blob = f"{name_part} {title_part} {filename_part}".strip()

            m_seed = seeders_re.search(full_blob)
            seeders = int(m_seed.group(1)) if m_seed else 1
            size_bytes = int(hints.get("videoSize") or 0)
            if size_bytes <= 0:
                m_sz = size_re.search(full_blob)
                if m_sz:
                    size_bytes = parse_size_to_bytes(m_sz.group(1))

            sources_list = s.get("sources") if isinstance(s.get("sources"), list) else None
            magnet = build_magnet_uri(ih, display_name=display_title, trackers=sources_list)
            meta = parse_torrent_metadata(full_blob)
            out.append(
                TorrentCandidateDTO(
                    title=display_title[:240],
                    source_id=source_id,
                    source_name=source_name,
                    provider_key="stremio_addon",
                    magnet=magnet,
                    info_hash=ih,
                    file_idx=file_idx,
                    size_bytes=size_bytes,
                    seeders=seeders,
                    peers=0,
                    quality=meta["quality"],
                    resolution_height=meta["resolution_height"],
                    audio_tags=meta["audio_tags"],
                    video_codecs=meta.get("video_codecs") or [],
                    is_raw_original=meta["is_raw_original"],
                    season=meta["season"],
                    episode=meta["episode"],
                    tracker=name_part or source_name,
                )
            )
        out.sort(key=lambda c: (c.seeders, c.resolution_height, c.size_bytes), reverse=True)
        return out

    async def collect_variants(
        self,
        ctx: PlaybackContextDTO,
        *,
        source_name: str | None = None,
        include_torrents: bool = True,
    ) -> list[Any]:
        """Single-pass Stremio /stream query returning BOTH direct HTTP and infoHash torrent StreamVariantDTOs."""
        from app.providers.audio_parser import (
            extract_resolution_height as _parse_height,
            parse_audio_and_codecs,
            quality_label_for_height,
        )
        from app.services.stream_models import StreamVariantDTO, make_variant_id

        manifest_url = (
            ctx.source_base_url or str(ctx.source_config.get("manifest_url") or "")
        ).strip()
        root = normalize_addon_root(manifest_url)
        if not root:
            return []

        stremio_type = "movie" if ctx.content_type == "MOVIE" else "series"
        stremio_id = self._build_stremio_id(ctx)
        url = f"{root}/stream/{stremio_type}/{quote(stremio_id)}.json"

        client = self._require_http_client(ctx.source_config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(url, timeout=6.0)
            if resp.status_code in (401, 403):
                raise ProviderError(
                    f"Stremio addon auth error HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    retryable=False,
                )
            if resp.status_code != 200:
                return []
            payload = resp.json()
        except ProviderError:
            raise
        except Exception as exc:
            logger.debug("Stremio collect_variants failed on %s: %s", url, exc)
            return []
        finally:
            if owns:
                await client.aclose()

        streams = payload.get("streams") or []
        if not isinstance(streams, list) or not streams:
            return []

        sid = ctx.source_id or "src_stremio"
        sname = source_name or str(ctx.source_config.get("source_name") or self.display_name)
        variants: list[StreamVariantDTO] = []

        # 1. Direct HTTP(S) streams
        for idx, s in enumerate(streams):
            if not isinstance(s, dict):
                continue
            raw_url = str(s.get("url") or "").strip()
            if not raw_url.startswith(("http://", "https://")):
                continue
            label_txt = " ".join(
                str(x) for x in (s.get("name") or "", s.get("title") or "", s.get("description") or "")
            ).strip()
            if ctx.require_tv_compatible and is_tv_incompatible_release(
                f"{label_txt} {raw_url}", max_height=ctx.max_height
            ):
                continue

            hints = s.get("behaviorHints") or {}
            filename = str(hints.get("filename") or "")
            height = _parse_height(label_txt, default=720)
            raw_stream_name = " ".join(str(s.get("name") or sname).split()) or "Stremio"
            is_ru_or_cyr = has_russian_audio_marker(label_txt) or _has_cyrillic(label_txt)
            default_st = raw_stream_name if is_ru_or_cyr else "Оригинал (EN)"
            parsed_audio = parse_audio_and_codecs(
                label_txt,
                preferred=ctx.preferred_voiceovers,
                default_studio=default_st,
            )
            eff_studio_key = parsed_audio.studio_key
            eff_studio_name = parsed_audio.studio_name
            eff_audio_type = parsed_audio.audio_type
            eff_language = parsed_audio.language
            if not is_ru_or_cyr and parsed_audio.studio_name == default_st:
                # Non-Russian Stremio scrapers (e.g. kisskh/onetouchtv/4KHDHub) without RU markers
                eff_studio_key = "original"
                eff_studio_name = f"Оригинал ({raw_stream_name})" if raw_stream_name.lower() != "stremio" else "Оригинал (EN)"
                eff_audio_type = "ORIGINAL"
                eff_language = "en"

            headers: dict[str, str] = {"User-Agent": "BeaconMedia/1.0"}
            proxy_req = (hints.get("proxyHeaders") or {}).get("request")
            if isinstance(proxy_req, dict):
                headers.update({str(k): str(v) for k, v in proxy_req.items()})

            raw_subs = s.get("subtitles") or []
            subtitles: list[dict[str, str]] = []
            if isinstance(raw_subs, list):
                for s_idx, sub in enumerate(raw_subs):
                    if isinstance(sub, dict) and sub.get("url"):
                        s_url = str(sub["url"]).strip()
                        subtitles.append(
                            {
                                "id": str(sub.get("id") or f"sub_{s_idx}"),
                                "label": str(sub.get("label") or sub.get("lang") or f"Субтитры {s_idx + 1}"),
                                "lang": str(sub.get("lang") or "ru"),
                                "url": s_url,
                                "format": "srt" if ".srt" in s_url.lower() else "vtt",
                            }
                        )

            fmt, container = _detect_stream_format_and_container(raw_url, filename, label_txt)
            needs_filter = bool(hints.get("mixedCodecs") or s.get("mixed_codecs"))
            use_proxy = _should_proxy_stremio_stream(
                fmt=fmt,
                hints=hints,
                headers=headers,
                needs_filter=needs_filter,
                source_name=sname,
                addon_root=root,
                label_txt=label_txt,
            )
            variants.append(
                StreamVariantDTO(
                    variant_id=make_variant_id("http", sid, f"{raw_url}:{idx}"),
                    transport="http",
                    source_id=sid,
                    source_name=sname,
                    provider_key=self.provider_key,
                    studio_key=eff_studio_key,
                    studio_name=eff_studio_name,
                    audio_type=eff_audio_type,
                    language=eff_language,
                    resolution_height=height,
                    quality_label=quality_label_for_height(height, is_raw=parsed_audio.is_raw_original),
                    video_codecs=parsed_audio.video_codecs,
                    container=container,
                    source_type=parsed_audio.source_type,
                    video_codec=parsed_audio.video_codec,
                    bit_depth=parsed_audio.bit_depth,
                    hdr_formats=parsed_audio.hdr_formats,
                    audio_mode=parsed_audio.audio_mode,
                    is_hi10p=parsed_audio.is_hi10p,
                    is_dv_p5=parsed_audio.is_dv_p5,
                    stream_url=raw_url,
                    headers=headers,
                    raw_title=label_txt[:240],
                    subtitles=subtitles,
                    use_proxy=use_proxy,
                    needs_codec_filter=needs_filter,
                )
            )

        # 2. P2P infoHash torrent streams (from the exact same HTTP response!)
        if include_torrents:
            torrent_cands = self.parse_torrent_streams(
                streams, source_id=sid, source_name=sname
            )
            for tc in torrent_cands:
                parsed_audio = parse_audio_and_codecs(
                    f"{tc.title} {' '.join(tc.audio_tags)}",
                    voices=tc.audio_tags,
                    preferred=ctx.preferred_voiceovers,
                    default_studio="Оригинал" if tc.is_raw_original else "Русская озвучка",
                )
                low_t = tc.title.lower()
                container = "mp4" if ".mp4" in low_t else ("mkv" if ".mkv" in low_t else "unknown")
                variants.append(
                    StreamVariantDTO(
                        variant_id=make_variant_id(
                            "torrent", sid, f"{tc.info_hash or tc.normalized_link()}:{tc.file_idx}"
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

    async def fetch_torrent_candidates(
        self,
        ctx: PlaybackContextDTO,
        *,
        source_name: str = "Stremio Addon",
    ) -> list[TorrentCandidateDTO]:
        """Query Stremio /stream endpoint and return any infoHash/fileIdx torrent candidates."""
        manifest_url = (
            ctx.source_base_url or str(ctx.source_config.get("manifest_url") or "")
        ).strip()
        root = normalize_addon_root(manifest_url)
        if not root:
            return []

        stremio_type = "movie" if ctx.content_type == "MOVIE" else "series"
        stremio_id = self._build_stremio_id(ctx)
        url = f"{root}/stream/{stremio_type}/{quote(stremio_id)}.json"

        client = self._require_http_client(ctx.source_config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(url, timeout=7.0)
            if resp.status_code >= 400:
                return []
            payload = resp.json()
        finally:
            if owns:
                await client.aclose()

        streams = payload.get("streams") or []
        return self.parse_torrent_streams(
            streams,
            source_id=ctx.source_id or "src_stremio",
            source_name=source_name,
        )

    @staticmethod
    def _analyze_manifest_dict(manifest: dict[str, Any], manifest_url: str) -> dict[str, Any]:
        name = str(manifest.get("name") or manifest.get("id") or "Stremio Addon").strip()
        addon_id = str(manifest.get("id") or "").strip()
        version = str(manifest.get("version") or "1.0.0").strip()
        description = str(manifest.get("description") or "").strip()

        raw_resources = manifest.get("resources") or []
        resource_names: list[str] = []
        for r in raw_resources:
            if isinstance(r, str):
                resource_names.append(r.strip().lower())
            elif isinstance(r, dict) and r.get("name"):
                resource_names.append(str(r["name"]).strip().lower())

        has_stream = "stream" in resource_names
        has_catalog = "catalog" in resource_names or bool(manifest.get("catalogs"))
        types = [str(t) for t in (manifest.get("types") or []) if t]
        catalogs = [c for c in (manifest.get("catalogs") or []) if isinstance(c, dict)]

        blob = f"{addon_id} {name} {description} {manifest_url}".casefold()
        has_debrid_or_http = any(
            kw in blob
            for kw in (
                "realdebrid",
                "alldebrid",
                "premiumize",
                "torbox",
                "debrid",
                "http",
                "hls",
                "direct",
                "online",
                "rezka",
                "kodik",
                "anilib",
                "filmix",
                "lampac",
                "torrserver",
            )
        )
        looks_torrent_only = (
            any(
                kw in blob
                for kw in (
                    "torrentio",
                    "thepiratebay",
                    "tpb+",
                    "yts",
                    "1337x",
                    "rarbg",
                    "rutracker",
                    "magnet",
                    "p2p",
                    "infohash",
                    "bittorrent",
                    "torrent",
                )
            )
            and not has_debrid_or_http
        )

        warning_message: str | None = None
        if not has_stream:
            warning_message = "Аддон не объявляет ресурс «stream» — он сможет давать только метаданные/каталог, но не видеопотоки."
        elif looks_torrent_only:
            warning_message = (
                "Похоже, аддон возвращает только торренты (infoHash/P2P) без прямых HTTP/HLS-ссылок. "
                "Для воспроизведения в Beacon Media нужен HTTP/HLS-аддон или настроенный Debrid/TorrServer."
            )

        return {
            "name": name,
            "addon_id": addon_id,
            "version": version,
            "description": description[:240],
            "resources": resource_names,
            "types": types,
            "catalogs_count": len(catalogs),
            "has_stream": has_stream,
            "has_catalog": has_catalog,
            "is_torrent_only_suspect": looks_torrent_only,
            "warning": warning_message,
            "has_stream_resource": has_stream,
            "has_catalog_resource": has_catalog,
            "torrent_only_warning": looks_torrent_only,
            "warning_message": warning_message,
        }

    async def validate_manifest(
        self,
        manifest_url: str,
        *,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        root = normalize_addon_root(manifest_url)
        if not root:
            return {
                "ok": False,
                "valid": False,
                "message": "Укажите URL manifest.json",
                "ping_ms": None,
            }
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        started = time.perf_counter()
        try:
            resp = await client.get(f"{root}/manifest.json", timeout=5.0)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            resp.raise_for_status()
            manifest = resp.json()
            if not isinstance(manifest, dict) or not (manifest.get("id") or manifest.get("name")):
                return {
                    "ok": False,
                    "valid": False,
                    "ping_ms": ping_ms,
                    "message": "Ответ не похож на валидный Stremio manifest.json",
                }
            info = self._analyze_manifest_dict(manifest, root)
            msg = f"Манифест «{info['name']}» v{info['version']} проверен ({ping_ms} мс)"
            if info["warning_message"]:
                msg = f"{msg} · Предупреждение: {info['warning_message']}"
            return {
                "ok": True,
                "valid": True,
                "ping_ms": ping_ms,
                "manifest_url": f"{root}/manifest.json",
                "message": msg,
                **info,
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "valid": False,
                "ping_ms": ping_ms,
                "message": f"Ошибка чтения manifest.json: {exc}",
            }
        finally:
            if owns:
                await client.aclose()

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = config or {}
        raw = (base_url or cfg.get("manifest_url") or "").strip()
        return await self.validate_manifest(raw, config=cfg)
