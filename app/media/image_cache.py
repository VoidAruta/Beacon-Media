"""Pillow WebP image optimizer, $TMPDIR downloader, and 300MB LRU quota manager."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
import socket
import tempfile
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageDraw, ImageOps

from app.core.config import Settings
from app.core.time_utils import now_iso
from app.db.connection import Database

MediaKind = Literal["poster", "backdrop", "channel"]

KIND_SPECS: dict[MediaKind, tuple[tuple[int, int], int, str]] = {
    "poster": ((240, 360), 78, "posters"),
    "backdrop": ((640, 360), 72, "backdrops"),
    "channel": ((160, 160), 80, "channels"),
}


def _is_safe_remote_url(url: str) -> bool:
    """Validate URL scheme and reject loopback/private/link-local targets."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            return False
        return True
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        for info in infos:
            addr = info[4][0]
            ip = ipaddress.ip_address(addr)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False
    except OSError:
        return False
    return True


def _process_image_to_webp(
    src_path: Path,
    dest_path: Path,
    kind: MediaKind,
    max_pixels: int,
) -> int:
    """Resize/crop image to exact contract dimensions as RGB-only WebP (no alpha)."""
    Image.MAX_IMAGE_PIXELS = max_pixels
    (target_w, target_h), quality, _ = KIND_SPECS[kind]

    with Image.open(src_path) as img:
        # Flatten transparency onto clean dark/neutral background and drop alpha
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            bg_color = (24, 28, 36) if kind != "channel" else (245, 247, 250)
            rgba = img.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, bg_color)
            canvas.paste(rgba, mask=rgba.split()[-1])
            rgb_img = canvas
        else:
            rgb_img = img.convert("RGB")

        if kind == "channel":
            fitted = ImageOps.contain(rgb_img, (target_w - 16, target_h - 16), Image.Resampling.LANCZOS)
            out = Image.new("RGB", (target_w, target_h), (245, 247, 250))
            offset = ((target_w - fitted.width) // 2, (target_h - fitted.height) // 2)
            out.paste(fitted, offset)
        else:
            out = ImageOps.fit(
                rgb_img,
                (target_w, target_h),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.4),
            )

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        out.save(dest_path, format="WEBP", quality=quality, method=4)

    return dest_path.stat().st_size


def _generate_seed_artwork_webp(
    dest_path: Path,
    kind: MediaKind,
    seed_key: str,
    palette_rgb: tuple[int, int, int],
) -> int:
    """Generate a lightweight, valid RGB WebP asset locally for offline demo items."""
    (target_w, target_h), quality, _ = KIND_SPECS[kind]
    r, g, b = palette_rgb
    img = Image.new("RGB", (target_w, target_h), (r, g, b))
    draw = ImageDraw.Draw(img)

    # Subtle vertical gradient bands for clean visual differentiation without fonts
    steps = 12
    for i in range(steps):
        factor = 1.0 - (i / steps) * 0.45
        band_color = (
            max(12, min(245, int(r * factor))),
            max(12, min(245, int(g * factor))),
            max(12, min(245, int(b * factor))),
        )
        y0 = int(i * target_h / steps)
        y1 = int((i + 1) * target_h / steps)
        draw.rectangle([0, y0, target_w, y1], fill=band_color)

    # Geometric accent badge based on deterministic hash
    digest = hashlib.sha256(seed_key.encode("utf-8")).digest()
    accent = (
        min(255, r + 45 + (digest[0] % 35)),
        min(255, g + 45 + (digest[1] % 35)),
        min(255, b + 45 + (digest[2] % 35)),
    )
    margin = max(12, target_w // 12)
    draw.rectangle(
        [margin, margin, target_w - margin, target_h - margin],
        outline=accent,
        width=2,
    )
    if kind == "channel":
        cx, cy = target_w // 2, target_h // 2
        rad = target_w // 4
        draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=accent)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest_path, format="WEBP", quality=quality, method=4)
    return dest_path.stat().st_size


class ImageCacheService:
    """Manages WebP media generation, remote download into $TMPDIR, and LRU eviction."""

    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._http = http_client
        self._recent_touches: dict[str, float] = {}

    def _dir_for_kind(self, kind: MediaKind) -> Path:
        if kind == "poster":
            return self.settings.posters_dir
        if kind == "backdrop":
            return self.settings.backdrops_dir
        return self.settings.channels_dir

    def _subdir_name(self, kind: MediaKind) -> str:
        return KIND_SPECS[kind][2]

    def _make_filename(self, asset_id: str, kind: MediaKind, content_hash: str) -> str:
        short_hash = content_hash[:8]
        if kind == "poster":
            return f"{asset_id}_{short_hash}_240x360.webp"
        if kind == "backdrop":
            return f"{asset_id}_{short_hash}_640x360.webp"
        return f"{asset_id}_{short_hash}_160x160.webp"

    async def process_local_file(
        self,
        db: Database,
        src_path: Path,
        asset_id: str,
        kind: MediaKind,
        source_url: str | None = None,
    ) -> str:
        """Convert an existing local image file to exact contract WebP and track in LRU."""
        data = src_path.read_bytes()
        content_hash = hashlib.sha256(data).hexdigest()
        filename = self._make_filename(asset_id, kind, content_hash)
        dest_dir = self._dir_for_kind(kind)
        dest_path = dest_dir / filename
        rel_path = f"/media/{self._subdir_name(kind)}/{filename}"

        size_bytes = await asyncio.to_thread(
            _process_image_to_webp,
            src_path,
            dest_path,
            kind,
            self.settings.max_image_pixels,
        )
        await self._record_entry(db, rel_path, kind, source_url, content_hash, size_bytes)
        return rel_path

    async def download_and_cache(
        self,
        db: Database,
        source_url: str,
        asset_id: str,
        kind: MediaKind,
    ) -> str:
        """Download remote image to $TMPDIR (max 10 MB), convert to WebP, and delete temp file."""
        if not self.settings.allow_private_upstream and not _is_safe_remote_url(source_url):
            raise ValueError("Disallowed or unsafe image URL")

        client = self._http
        owns_client = False
        if client is None:
            client = httpx.AsyncClient(timeout=10.0, follow_redirects=False)
            owns_client = True

        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix="bcn_img_", dir=str(self.settings.tmp_dir)
        )
        tmp_path = Path(tmp_name)
        try:
            total = 0
            hasher = hashlib.sha256()
            with os.fdopen(tmp_fd, "wb") as fh:
                async with client.stream("GET", source_url) as resp:
                    resp.raise_for_status()
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        total += len(chunk)
                        if total > self.settings.max_image_download_bytes:
                            raise ValueError("Image exceeds 10 MB download limit")
                        fh.write(chunk)
                        hasher.update(chunk)

            content_hash = hasher.hexdigest()
            filename = self._make_filename(asset_id, kind, content_hash)
            dest_path = self._dir_for_kind(kind) / filename
            rel_path = f"/media/{self._subdir_name(kind)}/{filename}"

            size_bytes = await asyncio.to_thread(
                _process_image_to_webp,
                tmp_path,
                dest_path,
                kind,
                self.settings.max_image_pixels,
            )
            await self._record_entry(db, rel_path, kind, source_url, content_hash, size_bytes)
            await self.enforce_lru_quota(db)
            return rel_path
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if owns_client:
                await client.aclose()

    async def ensure_seed_asset(
        self,
        db: Database,
        asset_id: str,
        kind: MediaKind,
        palette_rgb: tuple[int, int, int],
    ) -> str:
        """Create deterministic local WebP artwork for SeedDemoProvider if not cached."""
        seed_key = f"seed:{asset_id}:{kind}:{palette_rgb}"
        content_hash = hashlib.sha256(seed_key.encode("utf-8")).hexdigest()
        filename = self._make_filename(asset_id, kind, content_hash)
        dest_path = self._dir_for_kind(kind) / filename
        rel_path = f"/media/{self._subdir_name(kind)}/{filename}"

        if dest_path.exists():
            size_bytes = dest_path.stat().st_size
        else:
            size_bytes = await asyncio.to_thread(
                _generate_seed_artwork_webp,
                dest_path,
                kind,
                seed_key,
                palette_rgb,
            )
        await self._record_entry(db, rel_path, kind, None, content_hash, size_bytes)
        return rel_path

    async def _record_entry(
        self,
        db: Database,
        rel_path: str,
        kind: MediaKind,
        source_url: str | None,
        content_hash: str,
        size_bytes: int,
    ) -> None:
        now = now_iso()
        await db.execute(
            """
            INSERT INTO media_cache_entries (
                rel_path, kind, source_url, content_hash, size_bytes, last_accessed_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rel_path) DO UPDATE SET
                size_bytes = excluded.size_bytes,
                last_accessed_at = excluded.last_accessed_at
            """,
            (rel_path, kind, source_url, content_hash, size_bytes, now, now),
        )
        import time as _time
        self._recent_touches[rel_path] = _time.monotonic()

    async def touch_access(self, db: Database, rel_path: str) -> bool:
        """Update last_accessed_at at most once per 24h per file to avoid flash wear."""
        import time as _time
        from datetime import timedelta
        from app.core.time_utils import to_iso_utc, utc_now

        interval = self.settings.media_touch_interval_sec
        mono_now = _time.monotonic()
        last_mono = self._recent_touches.get(rel_path)
        if last_mono is not None and (mono_now - last_mono) < interval:
            return False

        now_dt = utc_now()
        cutoff = to_iso_utc(now_dt - timedelta(seconds=interval))
        now_str = to_iso_utc(now_dt)
        cur = await db.execute(
            """
            UPDATE media_cache_entries
            SET last_accessed_at = ?
            WHERE rel_path = ? AND last_accessed_at < ?
            """,
            (now_str, rel_path, cutoff),
        )
        self._recent_touches[rel_path] = mono_now
        if len(self._recent_touches) > 4096:
            self._recent_touches.clear()
        return bool(cur.rowcount and cur.rowcount > 0)

    async def enforce_lru_quota(
        self, db: Database, quota_bytes: int | None = None
    ) -> int:
        """Evict least-recently-used cached WebP files when exceeding disk quota."""
        limit = quota_bytes if quota_bytes is not None else self.settings.media_quota_bytes
        row = await db.fetchone(
            "SELECT COALESCE(SUM(size_bytes), 0) AS total_bytes FROM media_cache_entries"
        )
        total = int(row["total_bytes"]) if row else 0
        if total <= limit:
            return 0

        evicted = 0
        rows = await db.fetchall(
            """
            SELECT rel_path, size_bytes
            FROM media_cache_entries
            ORDER BY last_accessed_at ASC, created_at ASC
            """
        )
        media_root = self.settings.media_dir.resolve()
        for entry in rows:
            if total <= limit:
                break
            rel_path = str(entry["rel_path"])
            size_bytes = int(entry["size_bytes"])
            # rel_path is "/media/posters/foo.webp" -> resolve relative to data_dir
            rel_sub = rel_path.removeprefix("/media/").lstrip("/")
            file_path = (media_root / rel_sub).resolve()
            if file_path.is_relative_to(media_root):
                try:
                    file_path.unlink(missing_ok=True)
                except OSError:
                    pass
            await db.execute(
                "DELETE FROM media_cache_entries WHERE rel_path = ?",
                (rel_path,),
            )
            total -= size_bytes
            evicted += 1
        return evicted
