"""Thin bridge to the Beacon PaaS injected SDK with graceful local dev fallback.

Never uses .env files or python-dotenv. The `beacon` package is injected at runtime
by the Beacon supervisor and must NOT be listed in requirements.txt.
Exact Beacon SDK signatures:
  - beacon.secret(key)
  - beacon.notify(f"{title}: {message}", level="info" | "warn" | "error")
  - beacon.cookies_expired(secret_name, note=detail)
  - beacon.state
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

logger = logging.getLogger("beacon.bridge")

try:
    import beacon as _beacon_sdk  # type: ignore[import-not-found]
except ImportError:
    _beacon_sdk = None

ALLOWED_NOTIFY_LEVELS = {"info", "warn", "error"}


def normalize_notify_level(level: str) -> str:
    low = (level or "info").strip().lower()
    if low == "warning":
        return "warn"
    if low in ALLOWED_NOTIFY_LEVELS:
        return low
    return "info"


class BeaconBridge:
    """Wrapper around `beacon` SDK (`secret`, `notify`, `cookies_expired`, `state`)."""

    def __init__(self, sdk_module: Any | None = None) -> None:
        self._sdk_override: Any | None = sdk_module
        self._dev_state: dict[str, Any] = {}
        self._dev_notifications: list[dict[str, Any]] = []
        self._secret_overrides: dict[str, str | None] = {}
        self._unattached_until: dict[str, float] = {}
        self._logged_unattached: set[str] = set()

    @property
    def _sdk(self) -> Any | None:
        return self._sdk_override if self._sdk_override is not None else _beacon_sdk

    @property
    def is_beacon_runtime(self) -> bool:
        return self._sdk is not None

    def set_sdk_override(self, sdk_module: Any | None) -> None:
        """For unit tests only: inject a mock beacon SDK module."""
        self._sdk_override = sdk_module
        self._unattached_until.clear()
        self._logged_unattached.clear()

    def set_secret_override(self, key: str, value: str | None) -> None:
        """For unit tests only: override a secret in-memory."""
        self._secret_overrides[key] = value

    def clear_secret_overrides(self) -> None:
        self._secret_overrides.clear()
        self._unattached_until.clear()
        self._logged_unattached.clear()

    def secret(self, key: str, default: str | None = None) -> str | None:
        if key in self._secret_overrides:
            return self._secret_overrides[key]

        sdk = self._sdk
        if sdk is not None and hasattr(sdk, "secret"):
            now_mono = time.monotonic()
            cached_until = self._unattached_until.get(key)
            if cached_until is not None and now_mono < cached_until:
                return default
            try:
                val = sdk.secret(key)
                self._unattached_until.pop(key, None)
                self._logged_unattached.discard(key)
                if val is not None and str(val) != "":
                    return str(val)
                return default
            except Exception as exc:
                err_text = str(exc)
                err_low = err_text.casefold()
                is_unattached = (
                    "403" in err_text
                    or "не привязан" in err_low
                    or "not attached" in err_low
                )
                if is_unattached and self._sdk_override is None:
                    self._unattached_until[key] = now_mono + 60.0
                    if key not in self._logged_unattached:
                        self._logged_unattached.add(key)
                        logger.info(
                            "Optional secret '%s' is not attached in Beacon (open/default mode active)",
                            key,
                        )
                else:
                    logger.warning("beacon.secret(%s) failed: %s", key, exc)
                return default

        env_val = os.environ.get(f"BEACON_SECRET_{key}") or os.environ.get(key)
        if env_val is not None and env_val != "":
            return env_val
        return default

    def get_secret(self, key: str, default: str | None = None) -> str | None:
        return self.secret(key, default)

    def notify(self, title: str, message: str, level: str = "warn") -> None:
        norm_level = normalize_notify_level(level)
        formatted = f"{title}: {message}" if title else message
        entry = {"title": title, "message": message, "text": formatted, "level": norm_level}
        self._dev_notifications.append(entry)
        if len(self._dev_notifications) > 200:
            self._dev_notifications = self._dev_notifications[-200:]

        sdk = self._sdk
        if sdk is not None and hasattr(sdk, "notify"):
            try:
                sdk.notify(formatted, level=norm_level)
                return
            except Exception as exc:
                logger.warning("beacon.notify failed: %s", exc)

        logger.warning("Beacon notification [%s] %s", norm_level, formatted)

    def cookies_expired(self, secret_name: str, note: str = "") -> None:
        entry = {
            "secret_name": secret_name,
            "note": note,
            "level": "error",
            "cookies_expired": True,
        }
        self._dev_notifications.append(entry)
        if len(self._dev_notifications) > 200:
            self._dev_notifications = self._dev_notifications[-200:]

        sdk = self._sdk
        if sdk is not None and hasattr(sdk, "cookies_expired"):
            try:
                sdk.cookies_expired(secret_name, note=note)
                return
            except Exception as exc:
                logger.warning("beacon.cookies_expired failed: %s", exc)

        logger.error("Cookies expired for secret '%s': %s", secret_name, note)

    def get_state(self, key: str, default: Any = None) -> Any:
        sdk = self._sdk
        if sdk is not None and hasattr(sdk, "state"):
            try:
                state_obj = sdk.state
                if hasattr(state_obj, "get"):
                    return state_obj.get(key, default)
            except Exception as exc:
                logger.warning("beacon.state.get(%s) failed: %s", key, exc)
        return self._dev_state.get(key, default)

    def set_state(self, key: str, value: Any) -> None:
        sdk = self._sdk
        if sdk is not None and hasattr(sdk, "state"):
            try:
                state_obj = sdk.state
                if hasattr(state_obj, "set"):
                    state_obj.set(key, value)
                    return
                if isinstance(state_obj, dict):
                    state_obj[key] = value
                    return
            except Exception as exc:
                logger.warning("beacon.state.set(%s) failed: %s", key, exc)
        self._dev_state[key] = value

    @property
    def recent_notifications(self) -> list[dict[str, Any]]:
        return list(self._dev_notifications)


beacon_bridge = BeaconBridge()
