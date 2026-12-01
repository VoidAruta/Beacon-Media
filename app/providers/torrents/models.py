"""Shared DTOs and lightweight parsers for torrent candidates (Torznab, JacRed, RSS, Stremio infoHash)."""
from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from app.providers.audio_parser import (
    extract_resolution_height as _extract_resolution_height,
    parse_audio_and_codecs,
    quality_label_for_height,
)

MAX_TORRENT_PAYLOAD_BYTES = 4 * 1024 * 1024  # 4 MB cap for ARM64 1024 MB RAM budget
FORBIDDEN_XML_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

_HEX40_RE = re.compile(r"\b([a-fA-F0-9]{40})\b")
_BASE32_32_RE = re.compile(r"\b([A-Z2-7]{32})\b", re.IGNORECASE)
_SIZE_STR_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(TB|TiB|GB|GiB|MB|MiB|KB|KiB|B|ТБ|ГБ|МБ|КБ)\b",
    re.IGNORECASE,
)
_SEASON_EP_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])S(\d{1,2})\s*[.\-_ ]?E(\d{1,3})|\b(\d{1,2})x(\d{1,3})\b|Сезон\s*(\d{1,2}).*?Серия\s*(\d{1,3}))",
    re.IGNORECASE,
)

DEFAULT_TRACKERS: tuple[str, ...] = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
)


def extract_info_hash(value: str | None) -> str | None:
    """Extract normalized 40-char lowercase hex SHA1 infoHash from magnet URI or raw hash string."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.lower().startswith("magnet:"):
        parsed = urlparse(raw)
        params = parse_qs(parsed.query)
        for xt in params.get("xt", []):
            low = xt.strip()
            if low.lower().startswith("urn:btih:"):
                candidate = low[9:].strip()
                if len(candidate) == 40 and all(c in "0123456789abcdefABCDEF" for c in candidate):
                    return candidate.lower()
                if len(candidate) == 32:
                    try:
                        return base64.b32decode(candidate.upper()).hex().lower()
                    except Exception:
                        pass
    m40 = _HEX40_RE.search(raw)
    if m40:
        return m40.group(1).lower()
    if len(raw) == 32 and _BASE32_32_RE.fullmatch(raw):
        try:
            return base64.b32decode(raw.upper()).hex().lower()
        except Exception:
            pass
    return None


def build_magnet_uri(
    info_hash: str,
    *,
    display_name: str | None = None,
    trackers: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Construct a valid magnet URI from a 40-char infoHash."""
    ih = (extract_info_hash(info_hash) or str(info_hash or "").strip().lower())
    parts = [f"magnet:?xt=urn:btih:{ih}"]
    if display_name:
        parts.append(f"dn={quote(display_name[:180], safe='')}")
    tr_list = list(trackers) if trackers else list(DEFAULT_TRACKERS)
    seen: set[str] = set()
    for tr in tr_list[:8]:
        cleaned = str(tr or "").strip()
        if cleaned.startswith("tracker:"):
            cleaned = cleaned[len("tracker:") :].strip()
        if not cleaned or cleaned in seen:
            continue
        if cleaned.startswith(("http://", "https://", "udp://", "wss://")):
            seen.add(cleaned)
            parts.append(f"tr={quote(cleaned, safe='')}")
    return "&".join(parts)


def parse_size_to_bytes(raw: Any) -> int:
    """Convert numeric byte count or human-readable size string (e.g. '4.25 GiB') to int bytes."""
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    text = str(raw).strip()
    if not text:
        return 0
    if text.isdigit():
        return max(0, int(text))
    m = _SIZE_STR_RE.search(text)
    if not m:
        return 0
    try:
        val = float(m.group(1).replace(",", "."))
    except ValueError:
        return 0
    unit = m.group(2).upper()
    multipliers = {
        "B": 1,
        "KB": 1024,
        "KIB": 1024,
        "КБ": 1024,
        "MB": 1024**2,
        "MIB": 1024**2,
        "МБ": 1024**2,
        "GB": 1024**3,
        "GIB": 1024**3,
        "ГБ": 1024**3,
        "TB": 1024**4,
        "TIB": 1024**4,
        "ТБ": 1024**4,
    }
    return max(0, int(val * multipliers.get(unit, 1)))


def format_bytes_human(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "—"
    units = ("Б", "КБ", "МБ", "ГБ", "ТБ")
    val = float(size_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.2f} {unit}" if unit in ("ГБ", "ТБ") else f"{val:.0f} {unit}"
        val /= 1024.0
    return f"{size_bytes} Б"


def parse_torrent_metadata(
    title: str,
    *,
    category: str | None = None,
    extra_text: str | None = None,
    voices: list[str] | None = None,
) -> dict[str, Any]:
    """Extract quality label, resolution height, RAW/Original flag, clean audio tags, video codecs & S/E."""
    blob = f"{title or ''} {category or ''} {extra_text or ''}".strip()
    detected_height = _extract_resolution_height(blob, default=0)
    parsed_audio = parse_audio_and_codecs(
        blob,
        voices=voices,
        category=category,
        default_studio="Русская озвучка",
    )
    quality = quality_label_for_height(detected_height, is_raw=parsed_audio.is_raw_original)

    season: int | None = None
    episode: int | None = None
    m_se = _SEASON_EP_RE.search(title or "")
    if m_se:
        s_raw = m_se.group(1) or m_se.group(3) or m_se.group(5)
        e_raw = m_se.group(2) or m_se.group(4) or m_se.group(6)
        if s_raw and e_raw:
            season = int(s_raw)
            episode = int(e_raw)

    return {
        "quality": quality,
        "resolution_height": detected_height or 720,
        "source_type": parsed_audio.source_type,
        "hdr_formats": list(parsed_audio.hdr_formats),
        "video_codec": parsed_audio.video_codec,
        "bit_depth": parsed_audio.bit_depth,
        "is_hi10p": parsed_audio.is_hi10p,
        "is_dv_p5": parsed_audio.is_dv_p5,
        "is_raw_original": parsed_audio.is_raw_original,
        "audio_tags": list(parsed_audio.audio_tags),
        "video_codecs": list(parsed_audio.video_codecs),
        "studio_key": parsed_audio.studio_key,
        "studio_name": parsed_audio.studio_name,
        "audio_studio_key": parsed_audio.studio_key,
        "audio_studio_name": parsed_audio.studio_name,
        "audio_mode": parsed_audio.audio_mode,
        "audio_type": parsed_audio.audio_type,
        "language": parsed_audio.language,
        "studios": list(parsed_audio.studios),
        "season": season,
        "episode": episode,
    }


@dataclass
class TorrentCandidateDTO:
    """Normalized torrent release returned by Torznab, JacRed, Torrent/Nyaa RSS, or Stremio infoHash."""

    title: str
    source_id: str
    source_name: str
    provider_key: str
    magnet: str | None = None
    info_hash: str | None = None
    torrent_url: str | None = None
    file_idx: int | None = None
    size_bytes: int = 0
    seeders: int = 0
    peers: int = 0
    quality: str = "1080p"
    resolution_height: int = 1080
    source_type: str = "UNKNOWN"
    video_codec: str = "UNKNOWN"
    bit_depth: int = 8
    hdr_formats: list[str] = field(default_factory=list)
    audio_mode: str = "DUB"
    is_hi10p: bool = False
    is_dv_p5: bool = False
    audio_tags: list[str] = field(default_factory=list)
    video_codecs: list[str] = field(default_factory=list)
    is_raw_original: bool = False
    season: int | None = None
    episode: int | None = None
    published_at: str | None = None
    tracker: str | None = None
    category: str | None = None
    imdb_id: str | None = None
    tmdb_id: int | None = None
    year: int | None = None

    def normalized_link(self) -> str:
        if self.magnet and self.magnet.strip().lower().startswith("magnet:"):
            return self.magnet.strip()
        if self.info_hash:
            return build_magnet_uri(self.info_hash, display_name=self.title)
        if self.torrent_url:
            return self.torrent_url.strip()
        return ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["size_label"] = format_bytes_human(self.size_bytes)
        d["link"] = self.normalized_link()
        return d
