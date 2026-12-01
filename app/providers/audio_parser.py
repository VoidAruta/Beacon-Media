"""Unified word-boundary parser for voiceover studios, audio tracks, video codecs & resolutions.

Used across HTTP extractors (AniLiberty, HDRezka, Stremio HTTP) and torrent indexers
(JacRed, Torznab, Torrent/Nyaa RSS, Stremio infoHash) to guarantee:
- No substring false positives ('cubic' != Кубик в Кубе, 'submarine' != Субтитры,
  'avengers' != ENG, 'virus' != RUS, 'HDRezka'/'HDHub' != 720p, 'WEBRip' != 480p).
- Strict separation of video_codecs (HEVC, HDR, HDR10, Dolby Vision, 10bit, AV1)
  from audio_tags / studio_name.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal, Sequence

# Unicode-safe word boundary (works cleanly for both Latin and Cyrillic identifiers)
_WB_L = r"(?<![a-zа-яё0-9])"
_WB_R = r"(?![a-zа-яё0-9])"


def _wb(pattern: str) -> re.Pattern[str]:
    return re.compile(f"{_WB_L}(?:{pattern}){_WB_R}", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Named studio patterns (movies, series, anime, donghua, doramas)
# Tuple: (canonical_key, display_name, audio_type, language, compiled_regex)
# ---------------------------------------------------------------------------
_NAMED_STUDIOS: tuple[
    tuple[str, str, Literal["DUB", "SUB", "ORIGINAL"], str, re.Pattern[str]], ...
] = (
    # Anime / Donghua RU studios
    ("aniliberty", "AniLiberty", "DUB", "ru", _wb(r"aniliberty|anilibria|анилибрия|анилиберти")),
    ("studioband", "Студийная Банда", "DUB", "ru", _wb(r"studioband|studio[\s._\-]?band|студийная[\s._\-]+банда|ст\.?\s*банда")),
    ("anidub", "AniDUB", "DUB", "ru", _wb(r"anidub|анидаб")),
    ("anistar", "AniStar", "DUB", "ru", _wb(r"anistar|анистар")),
    ("shiza", "SHIZA Project", "DUB", "ru", _wb(r"shiza(?:[\s._\-]+project)?|шиза(?:[\s._\-]+проджект)?")),
    ("dreamcast", "DreamCast", "DUB", "ru", _wb(r"dreamcast|дримкаст")),
    ("animaunt", "AniMaunt", "DUB", "ru", _wb(r"animaunt|анимаунт")),
    ("animedia", "AniMedia", "DUB", "ru", _wb(r"animedia|анимедиа")),
    ("kansai", "Kansai", "DUB", "ru", _wb(r"kansai|кансай")),
    ("sovetromantica", "SovetRomantica", "DUB", "ru", _wb(r"sovetromantica|советромантика")),
    ("jamclub", "JAM Club", "DUB", "ru", _wb(r"jam[\s._\-]+club|jammed")),
    ("animevost", "AnimeVost", "DUB", "ru", _wb(r"animevost|анимевост")),
    ("kodik", "Kodik", "DUB", "ru", _wb(r"kodik|кодик")),
    ("amber", "Amber", "DUB", "ru", _wb(r"amber[\s._\-]+studio")),
    # Dorama RU studios & FSGs (strict word boundaries to prevent title false positives)
    ("softbox", "SoftBox", "DUB", "ru", _wb(r"softbox(?:[\s._\-]+tv)?|софтбокс")),
    ("steponee", "StepOnee", "DUB", "ru", _wb(r"steponee|степони")),
    ("highhopes", "HighHopes", "DUB", "ru", _wb(r"highhopes|high[\s._\-]+hopes|хай[\s._\-]*хоупс")),
    ("greentea", "GreenTea", "DUB", "ru", _wb(r"greentea|green[\s._\-]+tea")),
    ("dublik", "DubLik", "DUB", "ru", _wb(r"dublik(?:[\s._\-]+tv)?|дублик(?:[\s._\-]+тв)?")),
    ("lightbreeze", "Light Breeze", "DUB", "ru", _wb(r"light[\s._\-]+breeze")),
    ("ultradox", "Ультрадокс", "DUB", "ru", _wb(r"ultradox|ультрадокс")),
    ("tvg", "TVG", "DUB", "ru", _wb(r"tvg")),
    ("doramaland", "Doramaland", "DUB", "ru", _wb(r"doramaland|дорамалэнд")),
    (
        "mania_sub",
        "ФСГ Мания",
        "SUB",
        "ru",
        _wb(r"(?:фсг|fsg)[\s._\-]+(?:мания|mania)|mania[\s._\-]+(?:sub|фсг|fsg)|мания[\s._\-]+(?:саб|суб)"),
    ),
    (
        "cardinals_sub",
        "FSG Cardinals",
        "SUB",
        "ru",
        _wb(r"(?:фсг|fsg)[\s._\-]+(?:cardinals|кардиналс)|cardinals[\s._\-]+(?:sub|фсг|fsg)"),
    ),
    (
        "bears_sub",
        "FSG Bears",
        "SUB",
        "ru",
        _wb(r"(?:фсг|fsg)[\s._\-]+(?:bears|беарс|биарс)|bears[\s._\-]+(?:sub|фсг|fsg)"),
    ),
    (
        "zipper_sub",
        "FSG Zipper",
        "SUB",
        "ru",
        _wb(r"(?:фсг|fsg)[\s._\-]+(?:zipper|зиппер)|zipper[\s._\-]+(?:sub|фсг|fsg)"),
    ),
    (
        "alliance_sub",
        "FSG Альянс",
        "SUB",
        "ru",
        _wb(r"(?:фсг|fsg)[\s._\-]+(?:альянс|alliance)|альянс[\s._\-]+(?:саб|суб|фсг|fsg)"),
    ),
    (
        "azaleas_sub",
        "ФСГ Азалии",
        "SUB",
        "ru",
        _wb(r"(?:фсг|fsg)[\s._\-]+(?:азалии|azaleas)"),
    ),
    (
        "fireflies_sub",
        "FSG Fireflies",
        "SUB",
        "ru",
        _wb(r"(?:фсг|fsg)[\s._\-]+(?:fireflies|светлячки)"),
    ),
    # Movies & Series RU studios
    ("lostfilm", "LostFilm", "DUB", "ru", _wb(r"lostfilm|лостфильм")),
    ("hdrezka", "HDRezka Studio", "DUB", "ru", _wb(r"hdrezka(?:[\s._\-]+studio)?|резка[\s._\-]+студио")),
    ("rhs", "Red Head Sound", "DUB", "ru", _wb(r"red[\s._\-]+head[\s._\-]+sound|rhs")),
    ("kubik", "Кубик в Кубе", "DUB", "ru", _wb(r"кубик[\s._\-]+в[\s._\-]+кубе|kubik[\s._\-]+v[\s._\-]+kube|cube?[\s._\-]+in[\s._\-]+cube|квк|кубик")),
    ("newstudio", "NewStudio", "DUB", "ru", _wb(r"newstudio|ньюстудио")),
    ("alexfilm", "AlexFilm", "DUB", "ru", _wb(r"alexfilm|алексфильм")),
    ("jaskier", "Jaskier", "DUB", "ru", _wb(r"jaskier|яскьер")),
    ("tvshows", "TVShows", "DUB", "ru", _wb(r"tvshows")),
    ("amedia", "Amedia", "DUB", "ru", _wb(r"amedia|амедиа")),
    ("coldfilm", "ColdFilm", "DUB", "ru", _wb(r"coldfilm|колдфильм")),
    ("baibako", "BaibaKo", "DUB", "ru", _wb(r"baibako|байбако")),
    ("kerob", "Kerob", "DUB", "ru", _wb(r"kerob|кероб")),
    ("flarrow", "Flarrow Films", "DUB", "ru", _wb(r"flarrow(?:[\s._\-]+films)?|фларроу")),
    ("pifagor", "Пифагор", "DUB", "ru", _wb(r"пифагор|pifagor")),
    ("nevafilm", "Невафильм", "DUB", "ru", _wb(r"невафильм|nevafilm")),
    ("mosfilm", "Мосфильм", "DUB", "ru", _wb(r"мосфильм|mosfilm")),
    ("goblin", "Гоблин", "DUB", "ru", _wb(r"гоблин|goblin|пучков")),
    ("octopus", "Octopus", "DUB", "ru", _wb(r"octopus")),
    ("pride", "Pride Production", "DUB", "ru", _wb(r"pride[\s._\-]+production|прайд")),
    ("kinopub", "Кинопаб", "DUB", "ru", _wb(r"kinopub|кинопаб")),
    ("rhdub", "Дубляж (СНГ)", "DUB", "ru", _wb(r"дубляж[\s._\-]*\(?снг\)?|снг[\s._\-]+дубляж")),
)

# Generic audio type / language markers (strict word boundaries)
_DUB_RE = _wb(r"дубляж|дублированный|дубл|dub|dubbed|дб|пд")
_MVO_RE = _wb(r"mvo|многоголос\w*|пм")
_DVO_RE = _wb(r"dvo|двухголос\w*|дв")
_AVO_RE = _wb(r"avo|авторск\w*|одноголос\w*")
_SUB_RE = _wb(r"субтитры|субт|сабы|subtitles?|subs?|sub|rus[\s._\-]*sub|ru[\s._\-]*sub|eng[\s._\-]*sub|hardsub|softsub")
_ORIG_RE = _wb(r"оригинал|original|orig|raws?")
_RAW_MARKERS_RE = re.compile(
    r"(?:"
    + _WB_L + r"raws?" + _WB_R
    + r"|\[raw\]|\(raw\)"
    + r"|" + _WB_L + r"jpn" + _WB_R + r".*" + _WB_L + r"no[\s._\-]*subs?" + _WB_R
    + r"|" + _WB_L + r"raw[\s._\-]+anime" + _WB_R
    + r"|leopard-raws|ohys-raws|vc-?b[\s._\-]*studio|reinforce|anime[\s._\-]*-[\s._\-]*raw)",
    re.IGNORECASE,
)

_LANG_MARKERS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("ru", "RUS", _wb(r"rus|ru|рус|русск\w*")),
    ("uk", "UKR", _wb(r"ukr|ua|укр|украин\w*")),
    ("ja", "JPN", _wb(r"jpn|ja|jap|японск\w*|japanese")),
    ("ko", "KOR", _wb(r"kor|ko|корейск\w*|korean")),
    ("zh", "CHI", _wb(r"chi|zho|zh|китайск\w*|chinese|mandarin")),
    ("en", "ENG", _wb(r"eng|english|англ\w*")),
)

# ---------------------------------------------------------------------------
# Video codecs, dynamic range, bit depth & release source (PTT/RTN style)
# Strictly separated from audio_tags!
# ---------------------------------------------------------------------------
_VIDEO_CODEC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Dolby Vision", _wb(r"dolby[\s._\-]*vision|dovi|dv")),
    ("HDR10+", re.compile(r"(?<![a-z0-9])hdr10\+(?![a-z0-9])", re.IGNORECASE)),
    ("HDR10", _wb(r"hdr10")),
    ("HLG", _wb(r"hlg")),
    ("HDR", _wb(r"hdr")),
    ("HEVC", _wb(r"hevc|x265|h\.?265")),
    ("AV1", _wb(r"av1")),
    ("VP9", _wb(r"vp9|vp09")),
    ("AVC", _wb(r"x264|h\.?264|avc1?")),
    ("10bit", _wb(r"10[\s._\-]?bit|10bit|hi10p?|main[\s._\-]?10")),
    ("REMUX", _wb(r"bdremux|uhd[\s._\-]?remux|remux")),
)

_SOURCE_TYPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("REMUX", _wb(r"bdremux|uhd[\s._\-]?remux|remux")),
    ("BLURAY", _wb(r"blu[\s._\-]?ray|bdmv|uhd[\s._\-]?bd")),
    ("BDRIP", _wb(r"bdrip|bd[\s._\-]?rip|brrip|bdr")),
    ("WEB-DL", _wb(r"web[\s._\-]?dl|webdl|amzn[\s._\-]?web|nf[\s._\-]?web|dsnp[\s._\-]?web|atvp[\s._\-]?web")),
    ("WEBRIP", _wb(r"web[\s._\-]?rip|webrip")),
    ("HDTV", _wb(r"hdtv(?:rip)?|satrip|iptvrip|tvrip")),
    ("DVDRIP", _wb(r"dvd[\s._\-]?rip|dvdrip|dvd9|dvd5")),
    ("CAM", _wb(r"camrip|hdcam|telesync|hdts|ts[\s._\-]?rip|telecine")),
)

_HI10P_RE = _wb(r"hi10p?")
_BIT10_RE = _wb(r"10[\s._\-]?bit|10bit|hi10p?|main[\s._\-]?10|yuv420p10\w*")
_DV_P5_EXPLICIT_RE = _wb(r"dv[\s._\-]?p5|dovi[\s._\-]?p5|profile[\s._\-]?5|dv[\s._\-]?profile[\s._\-]?5")
_DV_COMPAT_PROFILE_RE = _wb(r"dv[\s._\-]?p[78]|dovi[\s._\-]?p[78]|profile[\s._\-]?[78](?:\.1)?")

# ---------------------------------------------------------------------------
# Resolution extraction (strict word boundaries; no false matches on HDRezka/HDHub/WEBRip)
# ---------------------------------------------------------------------------
_RES_2160_RE = re.compile(
    r"(?<![a-z0-9])(?:2160[pi]?|4k|uhd|3840x2160)(?![a-z0-9])", re.IGNORECASE
)
_RES_1080_RE = re.compile(
    r"(?<![a-z0-9])(?:1080[pi]?|fhd|full[\s._\-]*hd|1920x1080|bdremux)(?![a-z0-9])",
    re.IGNORECASE,
)
_RES_720_RE = re.compile(
    r"(?<![a-z0-9])(?:720[pi]?|1280x720|hdrip|hdtv)(?![a-z0-9])", re.IGNORECASE
)
_RES_576_RE = re.compile(r"(?<![a-z0-9])(?:576[pi]?)(?![a-z0-9])", re.IGNORECASE)
_RES_480_RE = re.compile(
    r"(?<![a-z0-9])(?:480[pi]?|dvdrip|sd)(?![a-z0-9])", re.IGNORECASE
)
_RES_360_RE = re.compile(r"(?<![a-z0-9])(?:360[pi]?)(?![a-z0-9])", re.IGNORECASE)

# Provider/aggregator names that contain 'HD' or 'sub' noise when parsing audio
_PROVIDER_NOISE_RE = _wb(r"hdhub|yastream|penguplay|torrentio|mediafusion|comet|knightcrawler")


@dataclass(slots=True)
class ParsedAudioInfo:
    """Structured PTT/RTN voiceover, language, and separated video release metadata."""

    studio_key: str
    studio_name: str
    audio_type: Literal["DUB", "SUB", "ORIGINAL"]
    language: str
    audio_tags: list[str]
    video_codecs: tuple[str, ...]
    is_raw_original: bool
    studios: list[tuple[str, str]]
    resolution_height: int = 0
    source_type: str = "UNKNOWN"
    hdr_formats: tuple[str, ...] = ()
    video_codec: str = "UNKNOWN"
    bit_depth: int = 8
    is_hi10p: bool = False
    is_dv_p5: bool = False
    audio_mode: str = "DUB"

    @property
    def audio_studio_key(self) -> str:
        return self.studio_key

    @property
    def audio_studio_name(self) -> str:
        return self.studio_name


def extract_resolution_height(text: str, default: int = 720) -> int:
    """Extract vertical video resolution with strict word boundaries.

    Never matches 'hd' inside 'HDRezka'/'HDHub' and never forces 'WEBRip' to 480p.
    """
    raw = text or ""
    if not raw.strip():
        return default
    if _RES_2160_RE.search(raw):
        return 2160
    if _RES_1080_RE.search(raw):
        return 1080
    if _RES_720_RE.search(raw):
        return 720
    if _RES_576_RE.search(raw):
        return 576
    if _RES_480_RE.search(raw):
        return 480
    if _RES_360_RE.search(raw):
        return 360
    return default


def quality_label_for_height(height: int, *, is_raw: bool = False) -> str:
    if height >= 2160:
        return "4K"
    if height >= 1080:
        return "1080p"
    if height >= 720:
        return "720p"
    if height >= 576:
        return "576p"
    if height >= 480:
        return "480p"
    if height >= 360:
        return "360p"
    return "RAW / Original" if is_raw else "SD"


def extract_source_type(text: str) -> str:
    """Extract normalized release source type (REMUX, BLURAY, BDRIP, WEB-DL, WEBRIP, HDTV, DVDRIP, CAM, UNKNOWN)."""
    if not text:
        return "UNKNOWN"
    for label, pat in _SOURCE_TYPE_PATTERNS:
        if pat.search(text):
            return label
    return "UNKNOWN"


def extract_video_codecs(text: str) -> tuple[str, ...]:
    """Extract video codec / HDR / bit-depth markers strictly separated from audio tags."""
    if not text:
        return ()
    found: list[str] = []
    seen: set[str] = set()
    for label, pat in _VIDEO_CODEC_PATTERNS:
        if label == "HDR" and ("HDR10" in seen or "HDR10+" in seen):
            continue
        if label == "HDR10" and "HDR10+" in seen:
            continue
        if pat.search(text) and label not in seen:
            seen.add(label)
            found.append(label)
    return tuple(found)


def extract_video_release_details(
    text: str,
    *,
    video_codecs: Sequence[str] | None = None,
) -> dict[str, object]:
    """Extract structured PTT/RTN video details: source_type, video_codec, hdr_formats, bit_depth, is_hi10p, is_dv_p5."""
    blob = text or ""
    extracted = extract_video_codecs(blob)
    codecs_tuple = tuple(dict.fromkeys([*(video_codecs or ()), *extracted]))
    upper_set = {c.upper() for c in codecs_tuple}

    source_type = extract_source_type(blob)

    # Canonical video codec (HEVC / AV1 / VP9 / H264 / UNKNOWN)
    if "AV1" in upper_set:
        video_codec = "AV1"
    elif "HEVC" in upper_set or "H265" in upper_set or "H.265" in upper_set or "X265" in upper_set:
        video_codec = "HEVC"
    elif "VP9" in upper_set:
        video_codec = "VP9"
    elif "AVC" in upper_set or "H264" in upper_set or "H.264" in upper_set or "X264" in upper_set:
        video_codec = "H264"
    else:
        video_codec = "UNKNOWN"

    # HDR formats tuple: ("DV", "HDR10+", "HDR10", "HLG", "HDR")
    hdr_list: list[str] = []
    has_dv = "DOLBY VISION" in upper_set or "DV" in upper_set or "DOVI" in upper_set
    if has_dv:
        hdr_list.append("DV")
    if "HDR10+" in upper_set:
        hdr_list.append("HDR10+")
    elif "HDR10" in upper_set:
        hdr_list.append("HDR10")
    elif "HDR" in upper_set:
        hdr_list.append("HDR")
    if "HLG" in upper_set:
        hdr_list.append("HLG")
    hdr_formats = tuple(hdr_list)

    bit_depth = 10 if ("10BIT" in upper_set or "10-BIT" in upper_set or bool(_BIT10_RE.search(blob))) else 8
    is_hi10p = bool(_HI10P_RE.search(blob)) or (video_codec == "H264" and bit_depth == 10)

    # DV Profile 5 detection: explicit P5 OR Dolby Vision without HDR10/HDR10+/HDR/P7/P8 fallback layer
    has_hdr_fallback = any(h in ("HDR10+", "HDR10", "HDR", "HLG") for h in hdr_formats) or bool(
        _DV_COMPAT_PROFILE_RE.search(blob)
    )
    is_dv_p5 = bool(
        has_dv and (bool(_DV_P5_EXPLICIT_RE.search(blob)) or not has_hdr_fallback)
    )

    return {
        "source_type": source_type,
        "video_codec": video_codec,
        "hdr_formats": hdr_formats,
        "bit_depth": bit_depth,
        "is_hi10p": is_hi10p,
        "is_dv_p5": is_dv_p5,
    }


def normalize_studio_key(studio_name: str | None) -> str:
    """Map any display studio string (e.g. 'HDrezka Studio', 'LostFilm') to a canonical key."""
    cleaned = (studio_name or "").strip()
    if not cleaned:
        return "unknown"
    for key, _display, _atype, _lang, pat in _NAMED_STUDIOS:
        if pat.search(cleaned):
            return key
    if _RAW_MARKERS_RE.search(cleaned) or _ORIG_RE.search(cleaned):
        return "original"
    if _SUB_RE.search(cleaned):
        return "sub"
    if _DUB_RE.search(cleaned):
        return "dub"
    if _MVO_RE.search(cleaned):
        return "mvo"
    if _DVO_RE.search(cleaned):
        return "dvo"
    if _AVO_RE.search(cleaned):
        return "avo"
    slug = re.sub(r"[^a-zа-яё0-9]+", "_", cleaned.casefold()).strip("_")
    return slug[:32] or "unknown"


def is_original_japanese_audio(text: str | None) -> bool:
    """Word-boundary detector for Japanese / Original / RAW audio labels."""
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(_ORIG_RE.search(raw) or _LANG_MARKERS[2][2].search(raw))


def parse_audio_and_codecs(
    text: str,
    *,
    voices: Sequence[str] | None = None,
    category: str | None = None,
    preferred: Sequence[str] | None = None,
    default_studio: str = "Русская озвучка",
) -> ParsedAudioInfo:
    """Parse normalized studio, audio_type, language, audio_tags, and separated PTT/RTN video metadata."""
    voice_list = [str(v).strip() for v in (voices or ()) if str(v).strip()]
    blob = " ".join(part for part in (text or "", " ".join(voice_list), category or "") if part).strip()
    clean_for_audio = _PROVIDER_NOISE_RE.sub(" ", blob)

    video_codecs = extract_video_codecs(blob)
    video_meta = extract_video_release_details(blob, video_codecs=video_codecs)
    detected_height = extract_resolution_height(blob, default=0)
    is_raw = bool(_RAW_MARKERS_RE.search(blob)) or bool(category and _wb(r"raws?").search(category))

    # 1. Detect all named studios (word-boundary safe)
    studios: list[tuple[str, str]] = []
    studio_meta: dict[str, tuple[Literal["DUB", "SUB", "ORIGINAL"], str]] = {}
    seen_keys: set[str] = set()

    # Check explicit voices first (e.g. JacRed row["voices"] or HDRezka translator name)
    for src_chunk in (*voice_list, clean_for_audio):
        if not src_chunk:
            continue
        for key, display, atype, lang, pat in _NAMED_STUDIOS:
            if key not in seen_keys and pat.search(src_chunk):
                seen_keys.add(key)
                studios.append((key, display))
                studio_meta[key] = (atype, lang)

    # 2. Detect generic audio tags (strictly audio, NEVER video codecs)
    audio_tags: list[str] = []
    seen_tags_cf: set[str] = set()

    def _add_tag(tag: str) -> None:
        cf = tag.casefold()
        if tag and cf not in seen_tags_cf:
            seen_tags_cf.add(cf)
            audio_tags.append(tag)

    if is_raw:
        _add_tag("RAW / Original")

    # Preserve recognized explicit JacRed/provider voice strings (excluding video codecs!)
    for v in voice_list:
        if any(p.fullmatch(v) for _lbl, p in _VIDEO_CODEC_PATTERNS):
            continue
        matched_display = None
        for _key, display, _at, _lg, pat in _NAMED_STUDIOS:
            if pat.search(v):
                matched_display = display
                break
        _add_tag(matched_display or v)

    for _key, display in studios:
        _add_tag(display)

    has_dub = bool(_DUB_RE.search(clean_for_audio))
    has_mvo = bool(_MVO_RE.search(clean_for_audio))
    has_dvo = bool(_DVO_RE.search(clean_for_audio))
    has_avo = bool(_AVO_RE.search(clean_for_audio))
    has_sub = bool(_SUB_RE.search(clean_for_audio))
    has_orig = bool(_ORIG_RE.search(clean_for_audio))

    if has_dub:
        _add_tag("Дубляж")
    if has_mvo:
        _add_tag("MVO")
    if has_dvo:
        _add_tag("DVO")
    if has_avo:
        _add_tag("AVO")
    if has_sub:
        _add_tag("Субтитры")

    detected_langs: list[str] = []
    for lang_code, lang_tag, pat in _LANG_MARKERS:
        if pat.search(clean_for_audio):
            detected_langs.append(lang_code)
            _add_tag(lang_tag)

    # 3. Determine primary audio_type
    audio_type: Literal["DUB", "SUB", "ORIGINAL"] = "DUB"
    if is_raw or (has_orig and not studios and not has_dub and not has_mvo and not has_dvo and not has_sub):
        audio_type = "ORIGINAL"
    elif has_sub and not studios and not has_dub and not has_mvo and not has_dvo and not has_avo:
        audio_type = "SUB"
    elif studios:
        # Use audio_type of first matched studio (e.g. mania_sub -> SUB)
        audio_type = studio_meta[studios[0][0]][0]
    elif has_orig and not has_dub and not has_mvo:
        audio_type = "ORIGINAL"

    # 4. Select primary studio (respecting user preferred list if multiple studios matched)
    chosen_key = ""
    chosen_name = ""
    chosen_lang = detected_langs[0] if detected_langs else "ru"

    if preferred:
        for pref in preferred:
            pref_clean = str(pref or "").strip()
            if not pref_clean:
                continue
            pref_key = normalize_studio_key(pref_clean)
            pref_cf = pref_clean.casefold()
            for skey, sname in studios:
                if skey == pref_key or pref_cf in sname.casefold():
                    chosen_key, chosen_name = skey, sname
                    audio_type, chosen_lang = studio_meta[skey]
                    break
            if chosen_name:
                break
            for v in voice_list:
                if pref_cf in v.casefold():
                    chosen_key = normalize_studio_key(v)
                    chosen_name = v
                    break
            if chosen_name:
                break

    if not chosen_name and studios:
        chosen_key, chosen_name = studios[0]
        audio_type, chosen_lang = studio_meta[chosen_key]
    elif not chosen_name and voice_list:
        first_v = voice_list[0]
        chosen_key = normalize_studio_key(first_v)
        chosen_name = first_v
        if _SUB_RE.search(first_v) and not _DUB_RE.search(first_v):
            audio_type = "SUB"
        elif (_ORIG_RE.search(first_v) or _RAW_MARKERS_RE.search(first_v)) and not _SUB_RE.search(first_v):
            audio_type = "ORIGINAL"
    elif not chosen_name:
        if audio_type == "ORIGINAL":
            chosen_key = "original"
            if "ja" in detected_langs or is_raw:
                chosen_name = "Оригинал (Японский)"
                chosen_lang = "ja"
            elif "ko" in detected_langs:
                chosen_name = "Оригинал (Корейский)"
                chosen_lang = "ko"
            elif "en" in detected_langs:
                chosen_name = "Оригинал (EN)"
                chosen_lang = "en"
            else:
                chosen_name = "Оригинал"
                chosen_lang = detected_langs[0] if detected_langs else "und"
        elif audio_type == "SUB":
            chosen_key = "sub"
            chosen_name = "Субтитры"
            chosen_lang = "ru" if "ru" in detected_langs else (detected_langs[0] if detected_langs else "ru")
        elif has_dub:
            chosen_key = "dub"
            chosen_name = "Дубляж"
            chosen_lang = "ru" if "ru" in detected_langs or not detected_langs else detected_langs[0]
        elif has_mvo:
            chosen_key = "mvo"
            chosen_name = "MVO"
            chosen_lang = "ru"
        elif has_dvo:
            chosen_key = "dvo"
            chosen_name = "DVO"
            chosen_lang = "ru"
        elif has_avo:
            chosen_key = "avo"
            chosen_name = "AVO"
            chosen_lang = "ru"
        elif "ru" in detected_langs:
            chosen_key = "rus"
            chosen_name = "Русская озвучка"
            chosen_lang = "ru"
        elif "en" in detected_langs:
            chosen_key = "original"
            chosen_name = "Оригинал (EN)"
            audio_type = "ORIGINAL"
            chosen_lang = "en"
        else:
            chosen_name = default_studio
            chosen_key = normalize_studio_key(default_studio)
            chosen_lang = detected_langs[0] if detected_langs else "ru"

    # 5. Determine fine-grained audio_mode (DUB / MVO / DVO / AVO / SUB / ORIGINAL)
    if audio_type == "SUB":
        audio_mode = "SUB"
    elif audio_type == "ORIGINAL":
        audio_mode = "ORIGINAL"
    elif has_mvo and not has_dub:
        audio_mode = "MVO"
    elif has_dvo and not has_dub:
        audio_mode = "DVO"
    elif has_avo and not has_dub:
        audio_mode = "AVO"
    else:
        audio_mode = "DUB"

    return ParsedAudioInfo(
        studio_key=chosen_key,
        studio_name=chosen_name,
        audio_type=audio_type,
        language=chosen_lang,
        audio_tags=audio_tags,
        video_codecs=video_codecs,
        is_raw_original=is_raw,
        studios=studios,
        resolution_height=detected_height,
        source_type=str(video_meta["source_type"]),
        hdr_formats=tuple(video_meta["hdr_formats"]),  # type: ignore[arg-type]
        video_codec=str(video_meta["video_codec"]),
        bit_depth=int(video_meta["bit_depth"]),  # type: ignore[arg-type]
        is_hi10p=bool(video_meta["is_hi10p"]),
        is_dv_p5=bool(video_meta["is_dv_p5"]),
        audio_mode=audio_mode,
    )
