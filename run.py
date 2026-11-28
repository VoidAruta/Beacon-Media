"""Foreground entrypoint for Beacon Media PaaS deployment."""
from __future__ import annotations

import os
import uvicorn


def _resolve_port() -> int:
    raw = os.environ.get("PORT", "8080") or "8080"
    try:
        port = int(raw)
    except ValueError:
        port = 8080
    if port < 1024 or port > 65535:
        port = 8080
    return port


def main() -> None:
    port = _resolve_port()
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=port,
        workers=1,
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
        timeout_graceful_shutdown=4,
        access_log=True,
    )


if __name__ == "__main__":
    main()
