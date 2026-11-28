"""Generic No-Code HTTP JSON / RSS(XML) provider with URL templates, headers & path extraction."""
from __future__ import annotations

import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Literal
from urllib.parse import quote, urlparse, urlunparse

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

logger = logging.getLogger("beacon.provider.custom_http")

MAX_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MB cap for ARM64 RAM budget
_PATH_TOKEN_RE = re.compile(r"([^\.\[\]]+)|\[(\d+|\*)\]")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_FORBIDDEN_XML_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_TEMPLATE_VAR_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def render_url_template(template: str, variables: dict[str, Any]) -> str:
    """Safely substitute {query}, {imdb_id}, {year}, {page}, {season}, {episode} with URL-encoding."""
    raw = (template or "").strip()
    if not raw:
        return ""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        val = variables.get(key)
        if val is None:
            return ""
        return quote(str(val).strip(), safe="")

    return _TEMPLATE_VAR_RE.sub(_replace, raw)


def extract_json_path(data: Any, path: str | None) -> Any:
    """Dependency-free JSONPath/dot-path extractor supporting $.a.b[0].c and a.b.*.c."""
    if not path:
        return data
    cleaned = str(path).strip()
    if cleaned in ("$", "."):
        return data
    if cleaned.startswith("$."):
        cleaned = cleaned[2:]
    elif cleaned.startswith("$"):
        cleaned = cleaned[1:]

    tokens = _PATH_TOKEN_RE.findall(cleaned)
    cur: Any = data
    for key, idx in tokens:
        if cur is None:
            return None
        if key:
            if key == "*":
                if isinstance(cur, dict):
                    cur = list(cur.values())
                elif not isinstance(cur, list):
                    return None
            elif isinstance(cur, dict):
                cur = cur.get(key)
            elif isinstance(cur, list):
                if key.isdigit():
                    pos = int(key)
                    cur = cur[pos] if 0 <= pos < len(cur) else None
                else:
                    cur = [el.get(key) for el in cur if isinstance(el, dict) and key in el]
            else:
                return None
        elif idx:
            if idx == "*":
                if isinstance(cur, dict):
                    cur = list(cur.values())
                elif not isinstance(cur, list):
                    return None
            else:
                pos = int(idx)
                if isinstance(cur, list) and 0 <= pos < len(cur):
                    cur = cur[pos]
                else:
                    return None
    return cur


def _xml_strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_find_path(elem: ET.Element, path: str | None) -> str:
    """Extract text or @attr from an XML Element using slash/dot path (e.g. 'enclosure@url' or 'title')."""
    if not path:
        return ""
    cleaned = str(path).strip().lstrip("./")
    attr_name: str | None = None
    if "@" in cleaned:
        cleaned, attr_name = cleaned.rsplit("@", 1)
        cleaned = cleaned.rstrip("/.")
        attr_name = attr_name.strip()

    parts = [p for p in re.split(r"[/.]+", cleaned) if p] if cleaned else []
    cur: ET.Element | None = elem
    for part in parts:
        if cur is None:
            return ""
        found = None
        for child in list(cur):
            if _xml_strip_ns(child.tag).casefold() == part.casefold():
                found = child
                break
        cur = found
    if cur is None:
        return ""
    if attr_name:
        for k, v in cur.attrib.items():
            if _xml_strip_ns(k).casefold() == attr_name.casefold():
                return str(v).strip()
        return ""
    return (cur.text or "").strip()


def extract_xml_items(xml_text: str, items_path: str | None = None) -> list[ET.Element]:
    """Parse RSS/XML safely (blocking DOCTYPE/ENTITY) and return matching item elements."""
    if not xml_text:
        return []
    if _FORBIDDEN_XML_RE.search(xml_text):
        raise ProviderError("XML содержит запрещённые объявления DOCTYPE/ENTITY")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ProviderError(f"Ошибка разбора XML/RSS: {exc}") from exc

    target_tag = "item"
    if items_path and str(items_path).strip():
        parts = [p for p in re.split(r"[/.]+", str(items_path).strip()) if p]
        if parts:
            target_tag = parts[-1]

    matched = [el for el in root.iter() if _xml_strip_ns(el.tag).casefold() == target_tag.casefold()]
    if not matched and target_tag == "item":
        matched = [el for el in root.iter() if _xml_strip_ns(el.tag).casefold() == "entry"]
    return matched


def _sanitize_headers(raw_headers: Any) -> dict[str, str]:
    if not isinstance(raw_headers, dict):
        return {}
    clean: dict[str, str] = {}
    for k, v in raw_headers.items():
        ks = str(k or "").strip()
        vs = str(v or "").strip()
        if not ks or not vs:
            continue
        if any(c in ks for c in ("\r", "\n")) or any(c in vs for c in ("\r", "\n")):
            continue
        if vs == "***MASKED***":
            continue
        clean[ks] = vs
    return clean


def _swap_base_host(rendered_url: str, fallback_base: str) -> str:
    """Replace scheme+netloc of rendered_url with a fallback mirror URL."""
    p_orig = urlparse(rendered_url)
    p_fb = urlparse(fallback_base.strip())
    if not p_fb.scheme or not p_fb.netloc:
        return rendered_url
    fb_prefix = p_fb.path.rstrip("/")
    new_path = f"{fb_prefix}{p_orig.path}" if fb_prefix and not p_orig.path.startswith(fb_prefix) else p_orig.path
    return urlunparse((p_fb.scheme, p_fb.netloc, new_path, p_orig.params, p_orig.query, p_orig.fragment))


class CustomHttpProvider(BaseMediaProvider):
    """Universal No-Code Generic HTTP JSON / RSS(XML) catalog & stream provider."""

    provider_key = "custom_http"
    display_name = "Generic HTTP JSON / RSS (No-Code)"
    is_metadata_only = False

    def _candidate_urls(
        self,
        template: str,
        variables: dict[str, Any],
        *,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[str]:
        cfg = config or {}
        tpl = (template or "").strip()
        if not tpl and base_url:
            tpl = base_url.strip()
        if not tpl:
            return []
        if tpl.startswith("/") and base_url:
            tpl = f"{base_url.rstrip('/')}{tpl}"
        primary = render_url_template(tpl, variables)
        if not primary:
            return []
        urls = [primary]
        for fb in cfg.get("fallback_urls") or []:
            fb_str = str(fb or "").strip()
            if not fb_str:
                continue
            alt = _swap_base_host(primary, fb_str)
            if alt and alt not in urls:
                urls.append(alt)
        return urls

    async def _fetch_payload(
        self,
        template: str,
        variables: dict[str, Any],
        *,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        timeout: float = 8.0,
    ) -> tuple[str, Any]:
        cfg = config or {}
        urls = self._candidate_urls(template, variables, base_url=base_url, config=cfg)
        if not urls:
            raise ProviderError("Не задан URL-шаблон для Generic HTTP источника")

        headers = _sanitize_headers(cfg.get("headers"))
        fmt_hint = str(cfg.get("format") or "auto").strip().lower()

        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        last_exc: Exception | None = None
        try:
            for url in urls:
                validate_upstream_url(url, allow_private=True)
                try:
                    resp = await client.get(url, headers=headers, timeout=timeout)
                    if resp.status_code >= 500 or resp.status_code == 429:
                        last_exc = ProviderError(f"HTTP {resp.status_code}")
                        continue
                    resp.raise_for_status()
                    raw_bytes = resp.content[:MAX_RESPONSE_BYTES]
                    text = raw_bytes.decode("utf-8", errors="replace")
                    ct = (resp.headers.get("content-type") or "").lower()
                    is_xml = (
                        fmt_hint in ("rss", "xml")
                        or ("xml" in ct and fmt_hint != "json")
                        or (fmt_hint == "auto" and text.lstrip().startswith("<"))
                    )
                    if is_xml:
                        return "rss", text
                    return "json", resp.json()
                except ProviderError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    continue
        finally:
            if owns:
                await client.aclose()
        if last_exc:
            raise ProviderError(f"Generic HTTP request failed: {last_exc}") from last_exc
        return "json", {}

    def _dto_from_fields(self, f: dict[str, Any]) -> MediaTitleDTO | None:
        title = str(f.get("title") or "").strip()
        if not title:
            return None
        raw_id = str(f.get("id") or "").strip()
        stream_url = str(f.get("stream_url") or "").strip()
        if not raw_id:
            seed = stream_url or f"{title}:{f.get('year') or ''}"
            raw_id = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]

        ext_id = f"custom:{raw_id}"
        tid = make_safe_title_id("ttl_ch", ext_id)

        raw_year = f.get("year")
        year = 2024
        if raw_year is not None:
            m = _YEAR_RE.search(str(raw_year))
            if m:
                year = int(m.group(1))

        raw_kind = str(f.get("content_kind") or "MOVIE").strip().upper()
        ckind: Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"] = (
            raw_kind if raw_kind in ("MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA") else "MOVIE"  # type: ignore[assignment]
        )
        raw_type = str(f.get("type") or ("SERIES" if ckind in ("SERIES", "ANIME", "DONGHUA", "DORAMA") else "MOVIE")).strip().upper()
        ctype: Literal["MOVIE", "SERIES"] = "SERIES" if raw_type == "SERIES" else "MOVIE"

        try:
            rating = round(float(f.get("rating") or 0.0), 1)
        except (TypeError, ValueError):
            rating = 0.0

        ext_ids: dict[str, Any] = {}
        if f.get("imdb_id"):
            ext_ids["imdb_id"] = str(f["imdb_id"]).strip()
        if f.get("tmdb_id") and str(f["tmdb_id"]).isdigit():
            ext_ids["tmdb_id"] = int(f["tmdb_id"])
            ext_ids["tmdb_media_type"] = "tv" if ctype == "SERIES" else "movie"
        if f.get("kp_id") and str(f["kp_id"]).isdigit():
            ext_ids["kp_id"] = int(f["kp_id"])
        if f.get("mal_id") and str(f["mal_id"]).isdigit():
            ext_ids["mal_id"] = int(f["mal_id"])
        if f.get("anilist_id") and str(f["anilist_id"]).isdigit():
            ext_ids["anilist_id"] = int(f["anilist_id"])

        episodes: list[EpisodeDTO] = []
        if stream_url.startswith(("http://", "https://")):
            episodes.append(
                EpisodeDTO(
                    episode_id=f"ep_{tid}_movie" if ctype == "MOVIE" else f"ep_{tid}_s01_e001",
                    season_number=0 if ctype == "MOVIE" else 1,
                    episode_number=0 if ctype == "MOVIE" else 1,
                    title=title,
                    subtitle=None,
                    duration_sec=6000 if ctype == "MOVIE" else 2700,
                    external_episode_id=stream_url,
                    available_audio=[AudioTrackDTO("Custom HTTP", "Direct Stream", "DUB", "ru")],
                )
            )

        poster = str(f.get("poster") or "").strip() or None
        desc = str(f.get("description") or "").strip()[:900]
        orig = str(f.get("original_title") or "").strip() or None
        return MediaTitleDTO(
            title_id=tid,
            type=ctype,
            content_kind=ckind,
            title=title,
            original_title=orig,
            year=year,
            duration_minutes=100 if ctype == "MOVIE" else 45,
            seasons_count=0 if ctype == "MOVIE" else 1,
            country_label=str(f.get("country") or "Custom HTTP"),
            genres_label=str(f.get("genres") or ckind),
            rating=rating,
            short_tagline="Custom HTTP",
            short_description=desc,
            series_status="RELEASED" if ctype == "MOVIE" else "COMPLETED",
            poster_source_url=poster,
            backdrop_source_url=poster,
            external_id=ext_id,
            external_ids=ext_ids,
            playable_status="verified" if stream_url.startswith(("http://", "https://")) else "unknown",
            episodes=episodes,
        )

    def _extract_dtos(
        self,
        fmt: str,
        payload: Any,
        config: dict[str, Any] | None,
        *,
        limit: int,
    ) -> list[MediaTitleDTO]:
        cfg = config or {}
        items_path = cfg.get("items_path")
        fmap = cfg.get("field_map") if isinstance(cfg.get("field_map"), dict) else {}
        out: list[MediaTitleDTO] = []

        if fmt == "rss":
            xml_items = extract_xml_items(str(payload or ""), items_path)
            default_map = {
                "id": "guid",
                "title": "title",
                "description": "description",
                "poster": "enclosure@url",
                "stream_url": "link",
                "year": "pubDate",
            }
            eff_map = {**default_map, **{k: str(v) for k, v in fmap.items() if v}}
            for el in xml_items[:limit]:
                fields = {k: _xml_find_path(el, p) for k, p in eff_map.items()}
                # If enclosure@url is a video stream rather than image, reuse as stream_url
                enc = _xml_find_path(el, "enclosure@url")
                if enc and any(enc.lower().endswith(ext) for ext in (".m3u8", ".mp4", ".mkv")):
                    fields["stream_url"] = enc
                    if fields.get("poster") == enc:
                        fields["poster"] = ""
                dto = self._dto_from_fields(fields)
                if dto is not None:
                    out.append(dto)
            return out

        # JSON mode
        raw_items = extract_json_path(payload, items_path) if items_path else payload
        if isinstance(raw_items, dict):
            raw_items = [raw_items]
        if not isinstance(raw_items, list):
            return []

        default_jmap = {
            "id": "id",
            "title": "title",
            "original_title": "original_title",
            "year": "year",
            "poster": "poster",
            "description": "description",
            "rating": "rating",
            "imdb_id": "imdb_id",
            "tmdb_id": "tmdb_id",
            "kp_id": "kp_id",
            "mal_id": "mal_id",
            "anilist_id": "anilist_id",
            "stream_url": "stream_url",
            "content_kind": "content_kind",
            "type": "type",
        }
        eff_jmap = {**default_jmap, **{k: str(v) for k, v in fmap.items() if v}}
        for entry in raw_items[:limit]:
            if not isinstance(entry, dict):
                continue
            fields = {k: extract_json_path(entry, p) for k, p in eff_jmap.items()}
            dto = self._dto_from_fields(fields)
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
        tpl = str(cfg.get("catalog_url_template") or base_url or "").strip()
        if not tpl:
            return []
        fmt, payload = await self._fetch_payload(
            tpl,
            {"page": max(1, int(page)), "kind": content_kind or "ALL", "query": "", "year": "", "imdb_id": ""},
            base_url=base_url,
            config=cfg,
        )
        return self._extract_dtos(fmt, payload, cfg, limit=clamp_catalog_limit(limit))

    async def search_catalog(
        self,
        query: str,
        content_kind: str | None = None,
        *,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        cfg = config or {}
        q = (query or "").strip()
        if not q:
            return []
        tpl = str(cfg.get("search_url_template") or cfg.get("catalog_url_template") or base_url or "").strip()
        if not tpl:
            return []
        fmt, payload = await self._fetch_payload(
            tpl,
            {"query": q, "page": 1, "kind": content_kind or "ALL", "year": "", "imdb_id": ""},
            base_url=base_url,
            config=cfg,
        )
        items = self._extract_dtos(fmt, payload, cfg, limit=clamp_catalog_limit(limit))
        # If template did not include {query}, filter locally
        if "{query}" not in tpl:
            q_cf = q.casefold()
            items = [
                it
                for it in items
                if q_cf in it.title.casefold() or (it.original_title and q_cf in it.original_title.casefold())
            ]
        return items[: clamp_catalog_limit(limit)]

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        url = (external_episode_id or "").strip()
        if not url.startswith(("http://", "https://")):
            raise StreamNotFoundError("Custom HTTP episode has no direct stream URL")
        validate_upstream_url(url, allow_private=True)
        fmt: Literal["HLS", "MP4"] = "HLS" if ".m3u8" in url.lower() else "MP4"
        height = min(max_height, extract_resolution_height(url, default=1080))
        return ResolvedStreamDTO(
            upstream_url=url,
            fallback_upstream_url=None,
            format=fmt,
            resolution_height=height,
            audio_label="Custom HTTP",
            studio_name="Custom HTTP",
            audio_type="DUB",
            use_proxy=False,
        )

    async def resolve_for_title(self, ctx: PlaybackContextDTO) -> ResolvedStreamDTO:
        if ctx.external_episode_id and ctx.external_episode_id.startswith(("http://", "https://")):
            return await self.resolve_stream(ctx.external_episode_id, max_height=ctx.max_height)

        cfg = ctx.source_config or {}
        stream_tpl = str(cfg.get("stream_url_template") or cfg.get("search_url_template") or "").strip()
        if not stream_tpl:
            raise StreamNotFoundError("Не настроен stream_url_template в Generic HTTP источнике")

        ext = ctx.external_ids
        variables = {
            "query": ctx.title,
            "original_title": ctx.original_title or ctx.title,
            "year": ctx.year or "",
            "imdb_id": (ext.imdb_id if ext and ext.imdb_id else ""),
            "tmdb_id": (ext.tmdb_id if ext and ext.tmdb_id else ""),
            "kp_id": (ext.kp_id if ext and ext.kp_id else ""),
            "season": max(1, ctx.season_number or 1),
            "episode": max(1, ctx.episode_number or 1),
        }
        fmt, payload = await self._fetch_payload(
            stream_tpl,
            variables,
            base_url=ctx.source_base_url,
            config=cfg,
        )
        # Direct stream_url_path extraction if configured
        stream_path = str(cfg.get("stream_url_path") or "").strip()
        if fmt == "json" and stream_path:
            val = extract_json_path(payload, stream_path)
            if isinstance(val, list) and val:
                val = val[0]
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                return await self.resolve_stream(val, max_height=ctx.max_height)

        dtos = self._extract_dtos(fmt, payload, cfg, limit=5)
        for dto in dtos:
            for ep in dto.episodes:
                if ep.external_episode_id.startswith(("http://", "https://")):
                    return await self.resolve_stream(ep.external_episode_id, max_height=ctx.max_height)

        raise StreamNotFoundError(f"Generic HTTP источник не вернул поток для «{ctx.title}»")

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        cfg = config or {}
        tpl = str(
            cfg.get("catalog_url_template")
            or cfg.get("search_url_template")
            or base_url
            or ""
        ).strip()
        if not tpl:
            return {"ok": False, "ping_ms": 0, "message": "Укажите URL-шаблон каталога или поиска"}
        try:
            fmt, payload = await self._fetch_payload(
                tpl,
                {"query": "test", "page": 1, "year": 2024, "imdb_id": "tt0137523", "kind": "MOVIE"},
                base_url=base_url,
                config=cfg,
            )
            items = self._extract_dtos(fmt, payload, cfg, limit=5)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "message": f"Generic HTTP ({fmt.upper()}) ответил за {ping_ms} мс · карточек: {len(items)}",
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "ping_ms": ping_ms,
                "message": f"Ошибка Generic HTTP: {exc}",
            }
