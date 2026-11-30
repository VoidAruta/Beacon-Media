"""Async SQLite connection manager enforcing WAL and foreign-key PRAGMAs."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

import aiosqlite


REQUIRED_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
    "PRAGMA busy_timeout=5000;",
    "PRAGMA cache_size=-12000;",
    "PRAGMA mmap_size=16777216;",
    "PRAGMA temp_store=MEMORY;",
    "PRAGMA wal_autocheckpoint=1000;",
)


async def apply_connection_pragmas(conn: aiosqlite.Connection) -> None:
    for pragma in REQUIRED_PRAGMAS:
        await conn.execute(pragma)


class _ReentrantAsyncLock:
    """Task-reentrant asyncio lock so savepoint() stays atomic across nested DB calls."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        self._depth = 0

    async def __aenter__(self) -> None:
        task = asyncio.current_task()
        if task is not None and self._owner is task:
            self._depth += 1
            return
        await self._lock.acquire()
        self._owner = task
        self._depth = 1

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._depth -= 1
        if self._depth <= 0:
            self._depth = 0
            self._owner = None
            self._lock.release()


class Database:
    """Lightweight single-connection aiosqlite manager optimized for ARM64 / 384MB RAM."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = _ReentrantAsyncLock()

    async def connect(self) -> None:
        if self._conn is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
        )
        conn.row_factory = aiosqlite.Row
        await apply_connection_pragmas(conn)
        self._conn = conn

    async def close(self) -> None:
        if self._conn is None:
            return
        async with self._lock:
            try:
                await self._conn.execute("PRAGMA optimize;")
            except Exception:
                pass
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def execute(
        self, sql: str, params: Iterable[Any] | None = None
    ) -> aiosqlite.Cursor:
        conn = self._require_conn()
        async with self._lock:
            return await conn.execute(sql, tuple(params) if params is not None else ())

    async def executemany(
        self, sql: str, seq_of_params: Iterable[Iterable[Any]]
    ) -> aiosqlite.Cursor:
        conn = self._require_conn()
        async with self._lock:
            return await conn.executemany(sql, seq_of_params)

    async def executescript(self, script: str) -> None:
        conn = self._require_conn()
        async with self._lock:
            await conn.executescript(script)
            # executescript resets connection state in sqlite3; re-assert pragmas
            await apply_connection_pragmas(conn)

    async def fetchone(
        self, sql: str, params: Iterable[Any] | None = None
    ) -> aiosqlite.Row | None:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                sql, tuple(params) if params is not None else ()
            )
            row = await cursor.fetchone()
            await cursor.close()
            return row

    async def fetchall(
        self, sql: str, params: Iterable[Any] | None = None
    ) -> list[aiosqlite.Row]:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                sql, tuple(params) if params is not None else ()
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return list(rows)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Serialized explicit transaction for atomic multi-statement writes."""
        conn = self._require_conn()
        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except Exception:
                await conn.execute("ROLLBACK;")
                raise
            else:
                await conn.execute("COMMIT;")

    @asynccontextmanager
    async def savepoint(self, name: str = "sp_op") -> AsyncIterator[None]:
        """Run a multi-statement logical unit inside an isolated SQLite SAVEPOINT.

        Because Database uses isolation_level=None (autocommit), starting a SAVEPOINT
        opens an explicit nested transaction that commits on normal exit and rolls
        back cleanly on any exception without affecting prior/subsequent operations.
        """
        safe_name = "".join(ch for ch in name if ch.isalnum() or ch == "_") or "sp_op"
        async with self._lock:
            await self.execute(f"SAVEPOINT {safe_name};")
            try:
                yield
            except Exception:
                try:
                    await self.execute(f"ROLLBACK TO SAVEPOINT {safe_name};")
                finally:
                    await self.execute(f"RELEASE SAVEPOINT {safe_name};")
                raise
            else:
                await self.execute(f"RELEASE SAVEPOINT {safe_name};")

    async def bump_profile_versions(
        self,
        profile_id: str,
        *,
        home: bool = False,
        catalog: bool = False,
        tv: bool = False,
    ) -> None:
        parts: list[str] = []
        if home:
            parts.append("home_version = home_version + 1")
        if catalog:
            parts.append("catalog_version = catalog_version + 1")
        if tv:
            parts.append("tv_version = tv_version + 1")
        if not parts:
            return
        sql = f"UPDATE profiles SET {', '.join(parts)} WHERE profile_id = ?"
        await self.execute(sql, (profile_id,))

    async def bump_all_profiles_tv_version(self) -> None:
        await self.execute("UPDATE profiles SET tv_version = tv_version + 1")
