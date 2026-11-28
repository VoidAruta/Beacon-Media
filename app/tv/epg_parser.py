"""Low-RAM streaming XMLTV EPG parser using ElementTree.iterparse (+ .xml.gz support)."""
from __future__ import annotations

import gzip
import io
import logging
import os
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO

import httpx

from app.core.config import Settings
from app.core.time_utils import now_iso, utc_now
from app.db.connection import Database
from app.media.stream_proxy import validate_upstream_url

logger = logging.getLogger("beacon.tv.epg")

MAX_EPG_DOWNLOAD_BYTES = 32 * 1024 * 1024  # 32 MB compressed/raw safety cap


def parse_xmltv_datetime(raw: str | None) -> datetime | None:
    """Parse XMLTV timestamp like '20261126183000 +0300' or '20261126183000' into UTC."""
    if not raw:
        return None
    s = raw.strip()
    parts = s.split()
    ts_part = parts[0]
    tz_part = parts[1] if len(parts) > 1 else "+0000"

    if len(ts_part) < 12:
        return None
    if len(ts_part) == 12:
        ts_part = ts_part + "00"
    try:
        dt = datetime.strptime(ts_part[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None

    offset = timezone.utc
    if len(tz_part) == 5 and tz_part[0] in ("+", "-"):
        try:
            sign = 1 if tz_part[0] == "+" else -1
            hours = int(tz_part[1:3])
            mins = int(tz_part[3:5])
            offset = timezone(timedelta(minutes=sign * (hours * 60 + mins)))
        except ValueError:
            offset = timezone.utc

    return dt.replace(tzinfo=offset).astimezone(timezone.utc)


def extract_current_programs_from_stream(
    stream: BinaryIO,
    known_tvg_ids: set[str],
    *,
    now: datetime | None = None,
) -> dict[str, str]:
    """Stream-parse XMLTV using iterparse + elem.clear(), keeping only current program per tvg_id."""
    if not known_tvg_ids:
        return {}
    ref_now = now or utc_now()
    current_programs: dict[str, str] = {}

    # Peek magic bytes to support gzip-compressed .xml.gz streams transparently
    head = stream.read(2)
    stream.seek(0)
    xml_source: BinaryIO = gzip.GzipFile(fileobj=stream, mode="rb") if head == b"\x1f\x8b" else stream

    try:
        for _event, elem in ET.iterparse(xml_source, events=("end",)):
            if elem.tag == "programme":
                ch_id = (elem.attrib.get("channel") or "").strip()
                if ch_id and ch_id in known_tvg_ids:
                    start_dt = parse_xmltv_datetime(elem.attrib.get("start"))
                    stop_dt = parse_xmltv_datetime(elem.attrib.get("stop"))
                    if start_dt is not None and stop_dt is not None:
                        if start_dt <= ref_now < stop_dt:
                            title_el = elem.find("title")
                            if title_el is not None and title_el.text:
                                title_txt = title_el.text.strip()
                                if title_txt:
                                    current_programs[ch_id] = title_txt
                # CRITICAL: free element memory immediately for ARM64 384MB RAM limit
                elem.clear()
            elif elem.tag == "channel":
                elem.clear()
    finally:
        if xml_source is not stream:
            xml_source.close()

    return current_programs


async def update_epg_from_bytes(
    db: Database,
    xml_or_gz_bytes: bytes,
    *,
    now: datetime | None = None,
) -> int:
    """Update tv_channels.current_program for known tvg_id channels from raw/gzipped XMLTV."""
    rows = await db.fetchall(
        "SELECT channel_id, tvg_id FROM tv_channels WHERE enabled = 1 AND tvg_id IS NOT NULL"
    )
    known_tvg_ids = {str(r["tvg_id"]) for r in rows if r["tvg_id"]}
    if not known_tvg_ids:
        return 0

    programs = extract_current_programs_from_stream(
        io.BytesIO(xml_or_gz_bytes),
        known_tvg_ids,
        now=now,
    )
    if not programs:
        return 0

    updated_count = 0
    now_str = now_iso()
    for tvg_id, program_title in programs.items():
        cur = await db.execute(
            """
            UPDATE tv_channels
            SET current_program = ?, updated_at = ?
            WHERE tvg_id = ?
            """,
            (program_title, now_str, tvg_id),
        )
        if cur.rowcount:
            updated_count += cur.rowcount

    if updated_count > 0:
        await db.bump_all_profiles_tv_version()
    return updated_count


async def sync_xmltv_from_url(
    db: Database,
    epg_url: str,
    http_client: httpx.AsyncClient,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> int:
    """Stream XMLTV (.xml or .xml.gz) to $TMPDIR, iterparse it, and unlink immediately."""
    validate_upstream_url(epg_url, allow_private=settings.allow_private_upstream)

    rows = await db.fetchall(
        "SELECT tvg_id FROM tv_channels WHERE enabled = 1 AND tvg_id IS NOT NULL"
    )
    known_tvg_ids = {str(r["tvg_id"]) for r in rows if r["tvg_id"]}
    if not known_tvg_ids:
        return 0

    tmp_fd, tmp_name = tempfile.mkstemp(prefix="bcn_epg_", dir=str(settings.tmp_dir))
    tmp_path = Path(tmp_name)
    try:
        total = 0
        with os.fdopen(tmp_fd, "wb") as fh:
            async with http_client.stream("GET", epg_url, follow_redirects=False) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > MAX_EPG_DOWNLOAD_BYTES:
                        raise ValueError("EPG file exceeds 32 MB limit")
                    fh.write(chunk)

        with tmp_path.open("rb") as fh:
            programs = extract_current_programs_from_stream(fh, known_tvg_ids, now=now)

        if not programs:
            return 0

        updated = 0
        now_str = now_iso()
        for tvg_id, program_title in programs.items():
            cur = await db.execute(
                "UPDATE tv_channels SET current_program = ?, updated_at = ? WHERE tvg_id = ?",
                (program_title, now_str, tvg_id),
            )
            if cur.rowcount:
                updated += cur.rowcount
        if updated > 0:
            await db.bump_all_profiles_tv_version()
        return updated
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
