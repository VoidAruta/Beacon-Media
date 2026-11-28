"""Application configuration using strictly relative paths from project root."""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def default_remote_config() -> dict[str, Any]:
    return {
        "completion_threshold_percent": 93,
        "progress_save_interval_sec": 15,
        "binge_prompt_before_end_sec": 35,
        "binge_countdown_sec": 10,
        "binge_max_unattended_episodes": 3,
        "default_max_height": 1080,
    }


@dataclass
class Settings:
    """Runtime settings for Beacon Media; overridable in tests."""

    base_dir: Path = field(default_factory=lambda: PROJECT_ROOT)
    data_dir: Path | None = None
    tmp_dir: Path | None = None

    service_name: str = "beacon"
    api_version: str = "1.0"
    healthcheck_url: str = "/api/v1/health"

    # Storage & media limits (Beacon ARM64 384MB RAM / limited /data partition)
    media_quota_mb: int = 300
    posters_cache_max_mb: int = 300
    media_touch_interval_sec: int = 24 * 3600  # Avoid flash wear: touch LRU at most once per 24h
    max_image_download_bytes: int = 10 * 1024 * 1024  # 10 MB
    max_image_pixels: int = 25_000_000

    # Streaming proxy, provider waterfall & SSRF guard
    proxy_chunk_size: int = 65536  # 64 KB streaming chunks
    allow_private_upstream: bool = False
    provider_resolve_timeout_sec: float = 15.0
    live_search_timeout_sec: float = 3.8
    federated_search_timeout_sec: float = 3.8
    catalog_sync_batch_limit: int = 25
    shikimori_min_interval_sec: float = 0.35
    tmdb_api_base: str = "https://api.themoviedb.org/3"
    shikimori_api_base: str = "https://shikimori.io/api"
    web_dist_dir: Path | None = None
    ram_limit_mb: int = 1024
    max_db_size_mb: int = 5120
    ram_cache_max_entries: int = 100
    ram_cache_ttl_sec: int = 600
    harvester_enabled: bool = True
    harvester_min_interval_sec: float = 1.5
    startup_warmup_threshold: int = 300
    startup_warmup_pages: int = 3
    web_completion_threshold_percent: int = 85
    media_cache_dir: Path | None = None
    media_cache_min_free_bytes: int = 1610612736  # 1.5 GiB
    media_cache_auto_cleanup_24h: bool = True

    @property
    def effective_web_dist_dir(self) -> Path:
        if self.web_dist_dir is not None:
            return self.web_dist_dir
        return self.base_dir / "web" / "dist"  # Strictly False in production; opt-in for local tests

    # Recommendation & sync tuning
    decay_half_life_days: float = 35.0
    dismiss_cooldown_days: int = 7
    outbox_dedup_ttl_days: int = 30
    continue_watching_fresh_hours: int = 48
    stream_ttl_seconds: int = 4 * 3600  # 4 hours
    remote_play_ttl_seconds: int = 60
    watcher_interval_sec: int = 4 * 3600
    lru_cleanup_interval_sec: int = 1800

    seed_demo_on_startup: bool = False

    def __post_init__(self) -> None:
        if self.data_dir is None:
            self.data_dir = self.base_dir / "data"
        else:
            self.data_dir = Path(self.data_dir)
        if self.tmp_dir is None:
            env_tmp = os.environ.get("TMPDIR")
            self.tmp_dir = Path(env_tmp) if env_tmp else Path(tempfile.gettempdir())
        else:
            self.tmp_dir = Path(self.tmp_dir)

    @property
    def db_path(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir / "beacon_media.db"

    @property
    def media_dir(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir / "media"

    @property
    def posters_dir(self) -> Path:
        return self.media_dir / "posters"

    @property
    def backdrops_dir(self) -> Path:
        return self.media_dir / "backdrops"

    @property
    def channels_dir(self) -> Path:
        return self.media_dir / "channels"

    @property
    def posters_cache_dir(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir / "posters_cache"

    @property
    def posters_cache_max_bytes(self) -> int:
        return max(1, int(self.posters_cache_max_mb)) * 1024 * 1024

    @property
    def media_quota_bytes(self) -> int:
        return self.media_quota_mb * 1024 * 1024

    def ensure_directories(self) -> None:
        assert self.data_dir is not None
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.posters_dir.mkdir(parents=True, exist_ok=True)
        self.posters_cache_dir.mkdir(parents=True, exist_ok=True)
        self.backdrops_dir.mkdir(parents=True, exist_ok=True)
        self.channels_dir.mkdir(parents=True, exist_ok=True)
