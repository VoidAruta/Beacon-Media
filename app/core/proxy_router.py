"""Split-routing proxy client factory (trust_env=False, direct / proxy / auto_fallback)."""
from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Literal, Mapping
from urllib.parse import urlparse, urlunparse

import httpx

from app.core.errors import ApiError

logger = logging.getLogger("beacon.proxy_router")

ProxyMode = Literal["direct", "proxy", "auto_fallback"]
VALID_PROXY_MODES: tuple[ProxyMode, ...] = ("direct", "proxy", "auto_fallback")
ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
FALLBACK_HTTP_STATUSES = {403, 451, 502, 503, 504, 520, 521, 522, 523, 524}

_DIRECT_FAIL_CACHE: dict[str, float] = {}
_DIRECT_FAIL_CACHE_MAX = 256
_DIRECT_FAIL_TTL_SEC = 600.0
DIRECT_CONNECT_TIMEOUT_SEC = 2.5


def _host_of_url(url: Any) -> str | None:
    try:
        h = urlparse(str(url)).hostname
    except Exception:
        return None
    return str(h).lower() if h else None


def _direct_failed_recently(host: str | None) -> bool:
    if not host:
        return False
    now = time.time()
    exp = _DIRECT_FAIL_CACHE.get(host)
    if exp is None:
        return False
    if exp < now:
        _DIRECT_FAIL_CACHE.pop(host, None)
        return False
    return True


def _mark_direct_failed(host: str | None) -> None:
    if not host:
        return
    if len(_DIRECT_FAIL_CACHE) >= _DIRECT_FAIL_CACHE_MAX:
        try:
            oldest = next(iter(_DIRECT_FAIL_CACHE))
            _DIRECT_FAIL_CACHE.pop(oldest, None)
        except StopIteration:
            pass
    _DIRECT_FAIL_CACHE[host] = time.time() + _DIRECT_FAIL_TTL_SEC


def clear_direct_fail_cache() -> None:
    """Clear the 10-minute RAM cache of domains unreachable via direct route."""
    _DIRECT_FAIL_CACHE.clear()


def is_host_in_direct_fail_cache(host_or_url: str) -> bool:
    """Return True if host (or URL's host) is currently cached as direct-unreachable."""
    host = _host_of_url(host_or_url) if "://" in host_or_url else host_or_url.strip().lower()
    return _direct_failed_recently(host)


def _clamp_direct_timeout(raw_timeout: Any) -> httpx.Timeout:
    """Ensure auto_fallback direct probes fail fast on connect (<= 2.5s)."""
    if isinstance(raw_timeout, httpx.Timeout):
        conn = raw_timeout.connect
        eff_conn = min(conn, DIRECT_CONNECT_TIMEOUT_SEC) if conn is not None else DIRECT_CONNECT_TIMEOUT_SEC
        return httpx.Timeout(
            connect=eff_conn,
            read=raw_timeout.read,
            write=raw_timeout.write,
            pool=raw_timeout.pool,
        )
    if isinstance(raw_timeout, (int, float)) and raw_timeout > 0:
        val = float(raw_timeout)
        return httpx.Timeout(val, connect=min(val, DIRECT_CONNECT_TIMEOUT_SEC))
    return httpx.Timeout(12.0, connect=DIRECT_CONNECT_TIMEOUT_SEC)


@dataclass(frozen=True)
class ProxyRoutePolicy:
    """Resolved network routing policy for a source or media request."""

    proxy_mode: ProxyMode = "direct"
    proxy_url: str | None = None
    proxy_profile_id: str | None = None
    proxy_media: bool = False

    def to_config_dict(self) -> dict[str, Any]:
        return {
            "proxy_mode": self.proxy_mode,
            "proxy_url": self.proxy_url,
            "proxy_profile_id": self.proxy_profile_id,
            "proxy_media": self.proxy_media,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "ProxyRoutePolicy":
        if not raw:
            return cls()
        mode_raw = str(raw.get("proxy_mode") or "direct").strip().lower()
        mode: ProxyMode = mode_raw if mode_raw in VALID_PROXY_MODES else "direct"  # type: ignore[assignment]
        url_raw = str(raw.get("proxy_url") or "").strip() or None
        pid_raw = str(raw.get("proxy_profile_id") or "").strip() or None
        p_media = bool(raw.get("proxy_media", False))
        return cls(
            proxy_mode=mode,
            proxy_url=url_raw,
            proxy_profile_id=pid_raw,
            proxy_media=p_media,
        )


def validate_proxy_url(raw_url: str) -> str:
    """Validate http(s) / socks5(h) proxy URL strictly (allows localhost/LAN tunnels)."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ApiError(400, "INVALID_PROXY_URL", "РЈРєР°Р¶РёС‚Рµ Р°РґСЂРµСЃ РїСЂРѕРєСЃРё (http:// РёР»Рё socks5://)")
    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise ApiError(400, "INVALID_PROXY_URL", "РќРµРєРѕСЂСЂРµРєС‚РЅС‹Р№ С„РѕСЂРјР°С‚ Р°РґСЂРµСЃР° РїСЂРѕРєСЃРё") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_PROXY_SCHEMES:
        raise ApiError(
            400,
            "DISALLOWED_PROXY_SCHEME",
            "РџРѕРґРґРµСЂР¶РёРІР°СЋС‚СЃСЏ С‚РѕР»СЊРєРѕ СЃС…РµРјС‹ http://, https://, socks5:// Рё socks5h://",
        )
    if not parsed.hostname:
        raise ApiError(400, "INVALID_PROXY_URL", "Р’ Р°РґСЂРµСЃРµ РїСЂРѕРєСЃРё РѕС‚СЃСѓС‚СЃС‚РІСѓРµС‚ С…РѕСЃС‚")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ApiError(400, "INVALID_PROXY_PORT", "РќРµРєРѕСЂСЂРµРєС‚РЅС‹Р№ РїРѕСЂС‚ РїСЂРѕРєСЃРё") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ApiError(400, "INVALID_PROXY_PORT", "РџРѕСЂС‚ РїСЂРѕРєСЃРё РґРѕР»Р¶РµРЅ Р±С‹С‚СЊ РІ РґРёР°РїР°Р·РѕРЅРµ 1..65535")
    return cleaned


def mask_proxy_url(raw_url: str | None) -> str:
    """Mask password credentials in proxy URLs before logging or UI display."""
    if not raw_url:
        return ""
    try:
        parsed = urlparse(raw_url)
        if not parsed.password:
            return raw_url
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{parsed.username}:***@{host}"
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return urlunparse(
            (parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
        )
    except Exception:
        return "***"


def create_http_client(
    *,
    proxy_url: str | None = None,
    timeout: httpx.Timeout | float | None = None,
    limits: httpx.Limits | None = None,
    follow_redirects: bool = True,
    headers: dict[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient with trust_env=False and optional explicit proxy."""
    eff_timeout = timeout if timeout is not None else httpx.Timeout(15.0, connect=DIRECT_CONNECT_TIMEOUT_SEC)
    eff_limits = limits or httpx.Limits(max_connections=20, max_keepalive_connections=8)
    eff_headers = {"User-Agent": "BeaconMedia/1.0"}
    if headers:
        eff_headers.update(headers)

    kwargs: dict[str, Any] = {
        "timeout": eff_timeout,
        "limits": eff_limits,
        "follow_redirects": follow_redirects,
        "headers": eff_headers,
        "trust_env": False,
    }
    if transport is not None:
        kwargs["transport"] = transport
    elif proxy_url:
        kwargs["proxy"] = proxy_url
    return httpx.AsyncClient(**kwargs)


class ProxyAwareHttpClient:
    """Drop-in httpx.AsyncClient adapter implementing direct / proxy / auto_fallback routing."""

    def __init__(
        self,
        *,
        direct_client: httpx.AsyncClient,
        proxy_client: httpx.AsyncClient | None = None,
        policy: ProxyRoutePolicy | None = None,
        owns_direct: bool = False,
        owns_proxy: bool = False,
    ) -> None:
        self._direct = direct_client
        self._proxy = proxy_client
        self.policy = policy or ProxyRoutePolicy()
        self._owns_direct = owns_direct
        self._owns_proxy = owns_proxy
        self.last_route: Literal["direct", "proxy"] = "direct"

    @property
    def _effective_mode(self) -> ProxyMode:
        if self.policy.proxy_mode == "proxy" and self._proxy is not None:
            return "proxy"
        if self.policy.proxy_mode == "auto_fallback" and self._proxy is not None:
            return "auto_fallback"
        return "direct"

    def build_request(self, method: str, url: str, **kwargs: Any) -> httpx.Request:
        client = self._proxy if self._effective_mode == "proxy" and self._proxy is not None else self._direct
        return client.build_request(method, url, **kwargs)

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        mode = self._effective_mode
        if mode == "proxy" and self._proxy is not None:
            self.last_route = "proxy"
            return await self._proxy.request(method, url, **kwargs)

        if mode == "auto_fallback" and self._proxy is not None:
            _host = _host_of_url(url)
            if _direct_failed_recently(_host):
                self.last_route = "proxy"
                return await self._proxy.request(method, url, **kwargs)
            try:
                self.last_route = "direct"
                direct_kwargs = dict(kwargs)
                direct_kwargs["timeout"] = _clamp_direct_timeout(kwargs.get("timeout"))
                resp = await self._direct.request(method, url, **direct_kwargs)
                if resp.status_code not in FALLBACK_HTTP_STATUSES:
                    return resp
                logger.info(
                    "auto_fallback: direct %s %s returned HTTP %s, retrying via proxy",
                    method,
                    url,
                    resp.status_code,
                )
                await resp.aclose()
                _mark_direct_failed(_host)
            except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
                logger.info(
                    "auto_fallback: direct %s %s failed (%s), retrying via proxy",
                    method,
                    url,
                    exc,
                )
                _mark_direct_failed(_host)
            self.last_route = "proxy"
            return await self._proxy.request(method, url, **kwargs)

        self.last_route = "direct"
        return await self._direct.request(method, url, **kwargs)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def head(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("HEAD", url, **kwargs)

    async def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        follow_redirects: bool | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        send_kwargs: dict[str, Any] = {"stream": stream, **kwargs}
        if follow_redirects is not None:
            send_kwargs["follow_redirects"] = follow_redirects

        mode = self._effective_mode
        if mode == "proxy" and self._proxy is not None:
            self.last_route = "proxy"
            return await self._proxy.send(request, **send_kwargs)

        if mode == "auto_fallback" and self._proxy is not None:
            _host = _host_of_url(request.url)
            if _direct_failed_recently(_host):
                self.last_route = "proxy"
                return await self._proxy.send(request, **send_kwargs)
            try:
                self.last_route = "direct"
                direct_req = request
                if "timeout" not in request.extensions:
                    direct_req = self._direct.build_request(
                        request.method,
                        request.url,
                        headers=request.headers,
                        content=request.content,
                        timeout=_clamp_direct_timeout(None),
                    )
                resp = await self._direct.send(direct_req, **send_kwargs)
                if resp.status_code not in FALLBACK_HTTP_STATUSES:
                    return resp
                logger.info(
                    "auto_fallback: direct stream %s returned HTTP %s, retrying via proxy",
                    request.url,
                    resp.status_code,
                )
                await resp.aclose()
                _mark_direct_failed(_host)
            except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
                logger.info(
                    "auto_fallback: direct stream %s failed (%s), retrying via proxy",
                    request.url,
                    exc,
                )
                _mark_direct_failed(_host)
            self.last_route = "proxy"
            return await self._proxy.send(request, **send_kwargs)

        self.last_route = "direct"
        return await self._direct.send(request, **send_kwargs)

    @contextlib.asynccontextmanager
    async def stream(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> AsyncIterator[httpx.Response]:
        mode = self._effective_mode
        if mode == "proxy" and self._proxy is not None:
            self.last_route = "proxy"
            async with self._proxy.stream(method, url, **kwargs) as resp:
                yield resp
            return

        if mode == "auto_fallback" and self._proxy is not None:
            _host = _host_of_url(url)
            if _direct_failed_recently(_host):
                self.last_route = "proxy"
                async with self._proxy.stream(method, url, **kwargs) as proxy_resp:
                    yield proxy_resp
                return
            direct_kwargs = dict(kwargs)
            direct_kwargs["timeout"] = _clamp_direct_timeout(kwargs.get("timeout"))
            req = self._direct.build_request(method, url, **direct_kwargs)
            resp: httpx.Response | None = None
            try:
                self.last_route = "direct"
                cand = await self._direct.send(req, stream=True)
                if cand.status_code in FALLBACK_HTTP_STATUSES:
                    await cand.aclose()
                    _mark_direct_failed(_host)
                else:
                    resp = cand
            except (httpx.TimeoutException, httpx.TransportError, OSError):
                resp = None
                _mark_direct_failed(_host)

            if resp is not None:
                try:
                    yield resp
                finally:
                    await resp.aclose()
                return

            self.last_route = "proxy"
            async with self._proxy.stream(method, url, **kwargs) as proxy_resp:
                yield proxy_resp
            return

        self.last_route = "direct"
        async with self._direct.stream(method, url, **kwargs) as resp:
            yield resp

    async def aclose(self) -> None:
        if self._owns_direct:
            await self._direct.aclose()
        if self._owns_proxy and self._proxy is not None:
            await self._proxy.aclose()


class ProxyClientManager:
    """Caches lightweight httpx.AsyncClient pools per proxy URL (trust_env=False, ARM64-safe)."""

    def __init__(
        self,
        direct_client: httpx.AsyncClient,
        *,
        client_factory: Callable[[str | None], httpx.AsyncClient] | None = None,
    ) -> None:
        self.direct_client = direct_client
        self._client_factory = client_factory
        self._proxy_clients: dict[str, httpx.AsyncClient] = {}

    def get_proxy_client(self, proxy_url: str) -> httpx.AsyncClient:
        cleaned = proxy_url.strip()
        existing = self._proxy_clients.get(cleaned)
        if existing is not None:
            return existing
        if self._client_factory is not None:
            client = self._client_factory(cleaned)
        else:
            client = create_http_client(proxy_url=cleaned)
        # Keep memory footprint bounded on ARM64
        if len(self._proxy_clients) >= 8:
            oldest_key = next(iter(self._proxy_clients))
            self._proxy_clients.pop(oldest_key, None)
        self._proxy_clients[cleaned] = client
        return client

    def get_routed_client(self, policy: ProxyRoutePolicy | None) -> ProxyAwareHttpClient:
        pol = policy or ProxyRoutePolicy()
        proxy_client: httpx.AsyncClient | None = None
        if pol.proxy_mode in ("proxy", "auto_fallback") and pol.proxy_url:
            proxy_client = self.get_proxy_client(pol.proxy_url)
        return ProxyAwareHttpClient(
            direct_client=self.direct_client,
            proxy_client=proxy_client,
            policy=pol,
        )

    async def invalidate_all(self) -> None:
        clients = list(self._proxy_clients.values())
        self._proxy_clients.clear()
        for cl in clients:
            with contextlib.suppress(Exception):
                await cl.aclose()


async def resolve_default_proxy_url(db: Any) -> str | None:
    """Return default proxy_url from proxy_profiles (if any)."""
    if db is None:
        return None
    try:
        row = await db.fetchone(
            "SELECT proxy_url FROM proxy_profiles WHERE is_default = 1 ORDER BY created_at ASC LIMIT 1"
        )
        if row and row["proxy_url"]:
            return str(row["proxy_url"]).strip() or None
    except Exception:
        pass
    return None


async def resolve_source_proxy_policy(
    db: Any,
    source_row: Mapping[str, Any] | str | None,
) -> ProxyRoutePolicy:
    """Resolve effective ProxyRoutePolicy for a source row or source_id."""
    if db is None or source_row is None:
        return ProxyRoutePolicy()

    row: Any = source_row
    if isinstance(source_row, str):
        try:
            row = await db.fetchone(
                "SELECT proxy_mode, proxy_profile_id, proxy_media FROM sources WHERE source_id = ?",
                (source_row,),
            )
        except Exception:
            row = None
        if row is None:
            return ProxyRoutePolicy()

    keys = row.keys() if hasattr(row, "keys") else ()
    if "proxy_mode" in keys and row["proxy_mode"]:
        raw_mode = str(row["proxy_mode"]).strip().lower()
    else:
        # When no explicit mode is stored, prefer auto_fallback if a default proxy exists.
        _default_proxy = await resolve_default_proxy_url(db)
        raw_mode = "auto_fallback" if _default_proxy else "direct"
    mode: ProxyMode = raw_mode if raw_mode in VALID_PROXY_MODES else "direct"  # type: ignore[assignment]
    profile_id = (
        str(row["proxy_profile_id"]).strip()
        if "proxy_profile_id" in keys and row["proxy_profile_id"]
        else None
    )
    proxy_media = bool(int(row["proxy_media"] or 0)) if "proxy_media" in keys else False

    proxy_url: str | None = None
    if mode in ("proxy", "auto_fallback") or proxy_media:
        if profile_id:
            try:
                prow = await db.fetchone(
                    "SELECT proxy_url FROM proxy_profiles WHERE id = ?",
                    (profile_id,),
                )
                if prow and prow["proxy_url"]:
                    proxy_url = str(prow["proxy_url"]).strip() or None
            except Exception:
                proxy_url = None
        if proxy_url is None:
            proxy_url = await resolve_default_proxy_url(db)

    return ProxyRoutePolicy(
        proxy_mode=mode,
        proxy_url=proxy_url,
        proxy_profile_id=profile_id,
        proxy_media=proxy_media,
    )


async def test_proxy_connection(
    proxy_url: str,
    *,
    client_factory: Callable[[str], httpx.AsyncClient] | None = None,
    timeout_sec: float = 6.0,
) -> dict[str, Any]:
    """Probe a proxy URL for reachability, latency (ms), and external exit IP."""
    cleaned = validate_proxy_url(proxy_url)
    masked = mask_proxy_url(cleaned)
    client = (
        client_factory(cleaned)
        if client_factory is not None
        else create_http_client(
            proxy_url=cleaned,
            timeout=httpx.Timeout(timeout_sec, connect=min(4.0, timeout_sec)),
            follow_redirects=True,
        )
    )
    probe_urls = (
        "https://api.ipify.org?format=json",
        "https://ifconfig.me/ip",
    )
    last_error = "РќРµ СѓРґР°Р»РѕСЃСЊ РїРѕРґРєР»СЋС‡РёС‚СЊСЃСЏ С‡РµСЂРµР· РїСЂРѕРєСЃРё"
    try:
        for probe_url in probe_urls:
            started = time.perf_counter()
            try:
                resp = await client.get(probe_url, timeout=timeout_sec)
                latency_ms = int(round((time.perf_counter() - started) * 1000))
                if resp.status_code >= 400:
                    last_error = f"HTTP {resp.status_code}"
                    continue
                exit_ip: str | None = None
                ct = (resp.headers.get("content-type") or "").lower()
                if "json" in ct or resp.text.strip().startswith("{"):
                    try:
                        data = resp.json()
                        if isinstance(data, dict) and data.get("ip"):
                            exit_ip = str(data["ip"]).strip()
                    except Exception:
                        exit_ip = None
                if not exit_ip:
                    text_ip = resp.text.strip().splitlines()[0].strip() if resp.text.strip() else ""
                    if text_ip and len(text_ip) <= 64:
                        exit_ip = text_ip
                return {
                    "ok": True,
                    "latency_ms": latency_ms,
                    "exit_ip": exit_ip,
                    "proxy_url_masked": masked,
                    "error": None,
                }
            except Exception as exc:
                last_error = str(exc)
                continue
        return {
            "ok": False,
            "latency_ms": None,
            "exit_ip": None,
            "proxy_url_masked": masked,
            "error": last_error,
        }
    finally:
        await client.aclose()
