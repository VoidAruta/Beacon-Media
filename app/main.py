"""FastAPI application factory with Beacon lifespan and graceful SIGTERM shutdown."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse

from app.api.v1.router import v1_router
from app.api.web_v1.router import web_v1_router
from app.api.ws.device_ws import router as ws_router
from app.api.ws.manager import DeviceConnectionManager
from app.core.cache import ActiveStreamTracker, TTLLRUCache
from app.core.config import Settings
from app.core.errors import ApiError, register_exception_handlers
from app.core.proxy_router import ProxyClientManager, create_http_client
from app.db.connection import Database
from app.db.migrations import run_migrations
from app.media.image_cache import ImageCacheService
from app.media.offline_cache import OfflineCacheService
from app.media.static_media import router as media_router
from app.media.stream_proxy import router as proxy_router
from app.providers.registry import (
    ProviderRegistry,
    cleanup_seed_demo_from_db,
    seed_demo_data,
)
from app.services.catalog_harvester import CatalogHarvester
from app.services.catalog_sync import TransientCatalogStore
from app.services.remux_guard import shutdown_active_remux_processes
from app.services.ui_builder import ensure_web_dist_built, needs_web_dist_build
from app.services.watcher import maintenance_loop, watcher_loop


def _configure_beacon_logging() -> None:
    beacon_logger = logging.getLogger("beacon")
    if not beacon_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(levelname)s [%(name)s]: %(message)s"))
        beacon_logger.addHandler(handler)
    beacon_logger.setLevel(logging.INFO)
    beacon_logger.propagate = False


_configure_beacon_logging()
logger = logging.getLogger("beacon.main")

RESERVED_PREFIXES = ("api/", "ws/", "media/", "proxy/")


def _mount_spa_routes(app: FastAPI, dist_dir: Path) -> None:
    """Serve built ./web/dist assets + SPA fallback strictly after API/WS/Media/Proxy routes."""

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> FileResponse:
        cleaned = full_path.lstrip("/")
        if (
            cleaned in ("api", "ws", "media", "proxy")
            or cleaned.startswith(RESERVED_PREFIXES)
        ):
            raise ApiError(404, "NOT_FOUND", f"Endpoint '/{cleaned}' not found")

        index_file = dist_dir / "index.html"
        if not index_file.is_file():
            raise ApiError(404, "WEB_UI_NOT_BUILT", "Web UI bundle is not present")

        root_resolved = dist_dir.resolve()
        if cleaned:
            candidate = (dist_dir / cleaned).resolve()
            if (
                str(candidate).startswith(str(root_resolved) + os.sep)
                and candidate.is_file()
            ):
                headers = {}
                if cleaned.startswith("assets/"):
                    headers["Cache-Control"] = "public, max-age=31536000, immutable"
                return FileResponse(str(candidate), headers=headers)

        return FileResponse(
            str(index_file),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )


def create_app(
    settings: Settings | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    cfg = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg.ensure_directories()
        db = Database(cfg.db_path)
        await db.connect()
        await run_migrations(db)

        owns_http = http_client is None
        client = http_client or create_http_client(
            timeout=httpx.Timeout(15.0, connect=3.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=8),
            follow_redirects=True,
            headers={"User-Agent": "BeaconMedia/1.0"},
        )
        proxy_manager = ProxyClientManager(client)
        image_cache = ImageCacheService(cfg, http_client=client)
        registry = ProviderRegistry(
            http_client=client,
            proxy_manager=proxy_manager,
            tmdb_api_base=cfg.tmdb_api_base,
            shikimori_api_base=cfg.shikimori_api_base,
            shikimori_min_interval_sec=cfg.shikimori_min_interval_sec,
        )
        ws_manager = DeviceConnectionManager()

        if cfg.seed_demo_on_startup:
            await seed_demo_data(db, registry, image_cache)
        else:
            cleaned = await cleanup_seed_demo_from_db(db, registry)
            if cleaned["deleted_titles"] > 0 or cleaned["deleted_episodes"] > 0:
                logger.info(
                    "Cleaned src_seed_demo items on startup: titles=%d, episodes=%d",
                    cleaned["deleted_titles"],
                    cleaned["deleted_episodes"],
                )

        transient_catalog = TransientCatalogStore(max_items=400)
        ram_cache = TTLLRUCache(
            max_size=cfg.ram_cache_max_entries,
            ttl_sec=float(cfg.ram_cache_ttl_sec),
        )
        variant_pool_cache = TTLLRUCache(
            max_size=128,
            ttl_sec=900.0,
            copy_values=False,
        )
        stream_tracker = ActiveStreamTracker(hold_sec=45.0)
        offline_cache = OfflineCacheService(db, registry, cfg, client)
        catalog_harvester = CatalogHarvester(
            db,
            registry,
            cfg,
            ram_cache=ram_cache,
            stream_tracker=stream_tracker,
            offline_cache=offline_cache,
        )

        app.state.settings = cfg
        app.state.db = db
        app.state.http_client = client
        app.state.proxy_manager = proxy_manager
        app.state.has_injected_http_client = http_client is not None
        app.state.image_cache = image_cache
        app.state.provider_registry = registry
        app.state.ws_manager = ws_manager
        app.state.transient_catalog = transient_catalog
        app.state.ram_cache = ram_cache
        app.state.variant_pool_cache = variant_pool_cache
        app.state.stream_tracker = stream_tracker
        app.state.offline_cache = offline_cache
        app.state.catalog_harvester = catalog_harvester

        bg_tasks: list[asyncio.Task] = [
            asyncio.create_task(
                watcher_loop(db, registry, ws_manager, client, image_cache, cfg),
                name="beacon-watcher",
            ),
            asyncio.create_task(
                maintenance_loop(db, image_cache, cfg, offline_cache=offline_cache),
                name="beacon-maintenance",
            ),
        ]
        if cfg.harvester_enabled and not cfg.seed_demo_on_startup:
            bg_tasks.append(
                asyncio.create_task(
                    catalog_harvester.run_loop(),
                    name="beacon-catalog-harvester",
                )
            )
        if needs_web_dist_build(cfg):
            bg_tasks.append(
                asyncio.create_task(
                    ensure_web_dist_built(cfg),
                    name="beacon-web-ui-build",
                )
            )
        app.state.bg_tasks = bg_tasks

        try:
            yield
        finally:
            # Graceful shutdown well within Beacon's 5-second SIGTERM budget (< 1s)
            catalog_harvester.stop()
            await offline_cache.stop()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(shutdown_active_remux_processes(), timeout=1.5)
            await ws_manager.close_all()
            for task in bg_tasks:
                task.cancel()
            if bg_tasks:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.gather(*bg_tasks, return_exceptions=True),
                        timeout=1.0,
                    )
            await proxy_manager.invalidate_all()
            if owns_http:
                await client.aclose()
            await db.close()

    app = FastAPI(
        title="Beacon Media",
        version=cfg.api_version,
        lifespan=lifespan,
    )
    register_exception_handlers(app)
    app.include_router(v1_router)
    app.include_router(web_v1_router)
    app.include_router(ws_router)
    app.include_router(media_router)
    app.include_router(proxy_router)
    _mount_spa_routes(app, cfg.effective_web_dist_dir)
    return app


app = create_app()
