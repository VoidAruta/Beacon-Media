"""Automatic background builder for ./web/dist when missing or stale on PaaS deployment."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import time
from pathlib import Path

from app.core.config import Settings

logger = logging.getLogger("beacon.ui_builder")
SOURCE_HASH_FILE = ".source_hash"


def _raise_nofile_limit() -> None:
    """Raise POSIX soft open-file limit to avoid EMFILE during Rollup/Vite builds."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = min(hard, 16384) if hard != resource.RLIM_INFINITY else 16384
        if soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except Exception:
        pass


def compute_web_source_hash(web_dir: Path) -> str:
    """Compute stable SHA-256 digest of frontend source and build config files."""
    h = hashlib.sha256()
    candidates: list[Path] = []
    for name in ("package.json", "tsconfig.json", "vite.config.ts", "index.html"):
        p = web_dir / name
        if p.is_file():
            candidates.append(p)
    src_dir = web_dir / "src"
    if src_dir.is_dir():
        candidates.extend(sorted(p for p in src_dir.rglob("*") if p.is_file()))

    for path in candidates:
        rel = path.relative_to(web_dir).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(path.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:24]


def needs_web_dist_build(cfg: Settings) -> bool:
    """Return True if default ./web/dist is missing or out of sync with web/src."""
    if cfg.web_dist_dir is not None:
        return False
    web_dir = cfg.base_dir / "web"
    if not (web_dir / "package.json").is_file():
        return False
    dist_dir = cfg.effective_web_dist_dir
    index_file = dist_dir / "index.html"
    if not index_file.is_file():
        return True
    hash_file = dist_dir / SOURCE_HASH_FILE
    if not hash_file.is_file():
        # Existing pre-built bundle without stamp -> stamp if non-empty, avoid unexpected rebuild unless modified
        try:
            current = compute_web_source_hash(web_dir)
            hash_file.write_text(current, encoding="utf-8")
        except Exception:
            pass
        return False
    try:
        saved = hash_file.read_text(encoding="utf-8").strip()
        return saved != compute_web_source_hash(web_dir)
    except Exception:
        return False


async def _run_step(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    timeout_sec: float = 240.0,
) -> tuple[int, str]:
    kwargs: dict[str, object] = {}
    if os.name == "posix":
        kwargs["preexec_fn"] = _raise_nofile_limit
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
        **kwargs,  # type: ignore[arg-type]
    )
    try:
        stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.CancelledError:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.8)
        except Exception:
            proc.kill()
        raise
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "Timed out after %ds" % int(timeout_sec)

    output = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
    return proc.returncode or 0, output


async def _check_oxide_ready(node_bin: str | None, web_dir: Path, env: dict[str, str]) -> tuple[bool, str]:
    if not node_bin:
        return True, ""
    rc, out = await _run_step(
        [node_bin, "-e", "require('@tailwindcss/oxide'); console.log('OXIDE_OK')"],
        env=env,
        cwd=web_dir,
        timeout_sec=15.0,
    )
    return (rc == 0 and "OXIDE_OK" in out), out


async def ensure_web_dist_built(cfg: Settings) -> None:
    """Build web/dist once in background if missing or stale, without delaying server startup."""
    dist_dir = cfg.effective_web_dist_dir
    index_file = dist_dir / "index.html"
    web_dir = cfg.base_dir / "web"
    if not (web_dir / "package.json").is_file():
        return

    src_hash = compute_web_source_hash(web_dir)
    hash_file = dist_dir / SOURCE_HASH_FILE
    if index_file.is_file() and hash_file.is_file():
        try:
            if hash_file.read_text(encoding="utf-8").strip() == src_hash:
                return
        except Exception:
            pass

    npm_bin = shutil.which("npm")
    node_bin = shutil.which("node")
    if not npm_bin:
        logger.warning(
            "Web UI bundle '%s' needs rebuild and 'npm' was not found; build web/dist manually.",
            index_file,
        )
        return

    npm_cache_dir = (cfg.tmp_dir or Path("/tmp")) / "beacon-npm-cache"
    npm_cache_dir.mkdir(parents=True, exist_ok=True)
    node_modules_dir = web_dir / "node_modules"

    env = dict(os.environ)
    env["NODE_OPTIONS"] = "--max-old-space-size=512"
    env["npm_config_cache"] = str(npm_cache_dir)
    env["npm_config_update_notifier"] = "false"
    env["npm_config_fund"] = "false"
    env["npm_config_audit"] = "false"

    started = time.monotonic()
    logger.info("Web UI bundle missing or updated; starting background build in %s", web_dir)

    build_succeeded = False
    try:
        oxide_ok = False
        if (node_modules_dir / ".bin").exists():
            oxide_ok, _ = await _check_oxide_ready(node_bin, web_dir, env)
            if not oxide_ok:
                logger.info("Existing web/node_modules missing native binding; reinstalling cleanly for host arch")
                shutil.rmtree(node_modules_dir, ignore_errors=True)

        if not oxide_ok:
            rc, out = await _run_step(
                [
                    npm_bin,
                    "--prefix",
                    str(web_dir),
                    "install",
                    "--no-audit",
                    "--no-fund",
                    "--no-package-lock",
                    "--include=optional",
                ],
                env=env,
                timeout_sec=240.0,
            )
            if rc != 0:
                logger.warning("Web UI npm install failed (rc=%d):\n%s", rc, out[-2500:])
                return

            oxide_ok, check_out = await _check_oxide_ready(node_bin, web_dir, env)
            if not oxide_ok:
                logger.info(
                    "Native @tailwindcss/oxide unavailable on host (%s); installing WASI fallback",
                    check_out.strip().splitlines()[-1] if check_out.strip() else "unknown",
                )
                rc_w, out_w = await _run_step(
                    [
                        npm_bin,
                        "--prefix",
                        str(web_dir),
                        "install",
                        "--no-save",
                        "--no-audit",
                        "--no-fund",
                        "--no-package-lock",
                        "@tailwindcss/oxide-wasm32-wasi",
                    ],
                    env=env,
                    timeout_sec=180.0,
                )
                if rc_w != 0:
                    logger.warning("Failed installing @tailwindcss/oxide-wasm32-wasi:\n%s", out_w[-2000:])
                    return
                env["NAPI_RS_FORCE_WASI"] = "true"

        rc, out = await _run_step(
            [npm_bin, "--prefix", str(web_dir), "run", "build"],
            env=env,
            timeout_sec=180.0,
        )
        if rc != 0 or not index_file.is_file():
            logger.warning("Web UI build failed (rc=%d):\n%s", rc, out[-3500:])
            return

        hash_file.write_text(src_hash, encoding="utf-8")
        build_succeeded = True
        elapsed = time.monotonic() - started
        logger.info("Web UI built successfully at %s in %.1fs", dist_dir, elapsed)
    finally:
        if build_succeeded and node_modules_dir.exists():
            shutil.rmtree(node_modules_dir, ignore_errors=True)
        shutil.rmtree(npm_cache_dir, ignore_errors=True)
