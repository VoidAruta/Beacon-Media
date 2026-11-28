"""Torrent indexer providers (Torznab, JacRed, Torrent/Nyaa RSS) and shared DTOs."""
from app.providers.torrents.jacred_provider import JacRedProvider
from app.providers.torrents.models import (
    TorrentCandidateDTO,
    build_magnet_uri,
    extract_info_hash,
    format_bytes_human,
    parse_torrent_metadata,
)
from app.providers.torrents.torrent_rss_provider import (
    NYAA_CATEGORIES,
    TorrentRssProvider,
)
from app.providers.torrents.torznab_provider import TorznabProvider

__all__ = [
    "TorrentCandidateDTO",
    "TorznabProvider",
    "JacRedProvider",
    "TorrentRssProvider",
    "NYAA_CATEGORIES",
    "build_magnet_uri",
    "extract_info_hash",
    "format_bytes_human",
    "parse_torrent_metadata",
]
