"""ARM64-safe FFmpeg remux concurrency guard, seek replacement, and process-group cleanup."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import signal
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from app.providers.torrents.models import extract_info_hash

logger = logging.getLogger("beacon.remux_guard")

MAX_CONCURRENT_REMUX = 2
DEFAULT_REMUX_ACQUIRE_TIMEOUT_SEC = 1.5
DEFAULT_REMUX_STALL_TIMEOUT_SEC = 30.0
DEFAULT_TERMINATE_GRACE_SEC = 1.5

_STRICT_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_URL_CREDS_RE = re.compile(r"(https?://)([^/\s@]+)@")


class RemuxBusyError(RuntimeError):
    """Raised when all concurrent FFmpeg remux slots are occupied."""


def validate_strict_info_hash(raw_hash: str | None) -> str | None:
    """Validate and normalize a strict 40-char lowercase SHA1 torrent info_hash."""
    ih = extract_info_hash(raw_hash)
    if ih and _STRICT_HEX40_RE.match(ih):
        return ih
    return None


def validate_http_url(url: str | None) -> bool:
    """Ensure a URL uses http/https with a non-empty host."""
    if not url:
        return False
    parsed = urlparse(str(url).strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def scrub_url_credentials(text: str) -> str:
    """Redact any embedded Basic Auth user:pass@ credentials before logging."""
    return _URL_CREDS_RE.sub(r"\1***@", text)


def build_ffmpeg_remux_args(
    ffmpeg_bin: str,
    src_url: str,
    *,
    start: float = 0.0,
    audio_index: int = 0,
) -> list[str]:
    """Construct bounded ARM64-safe FFmpeg argv for video-copy + stereo AAC remux."""
    safe_audio_idx = max(0, min(32, int(audio_index)))
    args: list[str] = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-probesize",
        "5M",
        "-analyzeduration",
        "5000000",
        "-fflags",
        "+genpts+discardcorrupt",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_on_network_error",
        "1",
        "-reconnect_delay_max",
        "5",
        "-rw_timeout",
        "20000000",
    ]
    if start > 0.5:
        args.extend(["-ss", f"{float(start):.3f}"])
    args.extend(
        [
            "-i",
            src_url,
            "-map",
            "0:v:0?",
            "-map",
            f"0:a:{safe_audio_idx}?",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-threads",
            "2",
            "-ac",
            "2",
            "-b:a",
            "192k",
            "-max_muxing_queue_size",
            "1024",
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            "pipe:1",
        ]
    )
    return args


async def terminate_process_group(
    proc: Any,
    *,
    grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
) -> None:
    """Cleanly terminate an FFmpeg subprocess (and its isolated process group) without leaving zombies."""
    if proc is None:
        return
    if getattr(proc, "returncode", None) is not None:
        return

    pid = getattr(proc, "pid", None)
    own_pgid: int | None = None
    if isinstance(pid, int) and pid > 0 and hasattr(os, "getpgid") and hasattr(os, "killpg"):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            pgid = os.getpgid(pid)
            # Only signal the process group when the child owns its own session/PGID
            if pgid == pid and pgid != os.getpgrp():
                own_pgid = pgid

    # Step 1: SIGTERM
    sent_sigterm = False
    if own_pgid is not None:
        try:
            os.killpg(own_pgid, signal.SIGTERM)
            sent_sigterm = True
        except ProcessLookupError:
            sent_sigterm = True
        except (PermissionError, OSError):
            sent_sigterm = False
    if not sent_sigterm:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()

    # Step 2: Wait grace period, escalate to SIGKILL if still alive
    try:
        await asyncio.wait_for(proc.wait(), timeout=max(0.05, float(grace_sec)))
        return
    except asyncio.TimeoutError:
        pass
    except Exception:
        return

    sent_sigkill = False
    if own_pgid is not None:
        try:
            os.killpg(own_pgid, signal.SIGKILL)
            sent_sigkill = True
        except ProcessLookupError:
            sent_sigkill = True
        except (PermissionError, OSError):
            sent_sigkill = False
    if not sent_sigkill:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()

    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=1.0)


@dataclass
class _ActiveRemuxSession:
    session_id: str
    stream_key: str
    created_mono: float
    proc: Any = None


class FFmpegRemuxGuard:
    """Bounds concurrent FFmpeg remux processes and replaces stale seeks for the same stream."""

    def __init__(
        self,
        *,
        max_concurrent: int = MAX_CONCURRENT_REMUX,
        acquire_timeout_sec: float = DEFAULT_REMUX_ACQUIRE_TIMEOUT_SEC,
        stall_timeout_sec: float = DEFAULT_REMUX_STALL_TIMEOUT_SEC,
        terminate_grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.acquire_timeout_sec = max(0.05, float(acquire_timeout_sec))
        self.stall_timeout_sec = max(1.0, float(stall_timeout_sec))
        self.terminate_grace_sec = max(0.05, float(terminate_grace_sec))
        self._active: dict[str, _ActiveRemuxSession] = {}
        self._by_stream_key: dict[str, str] = {}
        self._cond: asyncio.Condition | None = None
        self._cond_loop: asyncio.AbstractEventLoop | None = None

    def _get_condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._cond is None or self._cond_loop is not loop:
            self._cond = asyncio.Condition()
            self._cond_loop = loop
        return self._cond

    @property
    def active_count(self) -> int:
        return len(self._active)

    async def acquire(self, stream_key: str) -> str:
        """Reserve a remux slot, replacing any prior session for the exact same stream_key."""
        cond = self._get_condition()
        old_session: _ActiveRemuxSession | None = None

        async with cond:
            existing_id = self._by_stream_key.pop(stream_key, None)
            if existing_id is not None:
                old_session = self._active.pop(existing_id, None)
                if old_session is not None:
                    cond.notify_all()

        # Terminate superseded seek process outside the lock so we don't block other sessions
        if old_session is not None and old_session.proc is not None:
            await terminate_process_group(old_session.proc, grace_sec=self.terminate_grace_sec)

        deadline = time.monotonic() + self.acquire_timeout_sec
        async with cond:
            while len(self._active) >= self.max_concurrent:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise RemuxBusyError(
                        f"All {self.max_concurrent} FFmpeg remux slots are currently busy"
                    )
                try:
                    await asyncio.wait_for(cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    if len(self._active) >= self.max_concurrent:
                        raise RemuxBusyError(
                            f"All {self.max_concurrent} FFmpeg remux slots are currently busy"
                        ) from None

            # Check again in case another concurrent seek for the same stream_key raced while waiting
            raced_id = self._by_stream_key.pop(stream_key, None)
            raced_session = self._active.pop(raced_id, None) if raced_id else None

            session_id = f"rmx_{secrets.token_hex(6)}"
            self._active[session_id] = _ActiveRemuxSession(
                session_id=session_id,
                stream_key=stream_key,
                created_mono=time.monotonic(),
            )
            self._by_stream_key[stream_key] = session_id

        if raced_session is not None and raced_session.proc is not None:
            await terminate_process_group(raced_session.proc, grace_sec=self.terminate_grace_sec)

        return session_id

    def attach_process(self, session_id: str, proc: Any) -> bool:
        """Bind a spawned FFmpeg subprocess to its reserved slot. Returns False if slot was superseded."""
        sess = self._active.get(session_id)
        if sess is None:
            return False
        sess.proc = proc
        return True

    async def release(self, session_id: str) -> None:
        """Terminate process if still running and free the remux slot."""
        cond = self._get_condition()
        sess: _ActiveRemuxSession | None = None
        async with cond:
            sess = self._active.pop(session_id, None)
            if sess is not None and self._by_stream_key.get(sess.stream_key) == session_id:
                self._by_stream_key.pop(sess.stream_key, None)
            cond.notify_all()

        if sess is not None and sess.proc is not None:
            await terminate_process_group(sess.proc, grace_sec=self.terminate_grace_sec)

    async def shutdown_all(self) -> int:
        """Terminate all active FFmpeg remux processes during graceful server shutdown."""
        cond = self._get_condition()
        async with cond:
            sessions = list(self._active.values())
            self._active.clear()
            self._by_stream_key.clear()
            cond.notify_all()

        procs = [s.proc for s in sessions if s.proc is not None]
        if procs:
            await asyncio.gather(
                *(
                    terminate_process_group(p, grace_sec=min(self.terminate_grace_sec, 1.0))
                    for p in procs
                ),
                return_exceptions=True,
            )
        return len(sessions)


REMUX_GUARD = FFmpegRemuxGuard()


async def shutdown_active_remux_processes() -> int:
    """Lifespan shutdown hook to kill any remaining FFmpeg remux processes."""
    return await REMUX_GUARD.shutdown_all()
