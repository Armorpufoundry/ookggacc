"""Happ-style connectivity check.

For each VLESS link we spawn a short-lived ``xray`` process that exposes a
local SOCKS5 inbound, then make a single GET to ``generate_204`` via that
proxy.  A 204 (or 200) response with empty/expected body counts as success.

We use httpx with the ``socks5h`` scheme so DNS happens inside the tunnel
(this mirrors what Happ / Streisand / V2RayN do).
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import httpx

from . import config
from .vless import VlessLink


# ---------------------------------------------------------------------------
# Port allocation helpers
# ---------------------------------------------------------------------------
def _free_port(base: int = config.CHECK_PORT_BASE) -> int:
    """Return a currently unused TCP port at or above ``base``."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _build_xray_config(link: VlessLink, socks_port: int) -> dict:
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "listen": "127.0.0.1",
                "port": socks_port,
                "protocol": "socks",
                "settings": {"udp": False, "auth": "noauth"},
                "tag": "socks-in",
            }
        ],
        "outbounds": [
            link.to_xray_outbound(),
            {"protocol": "freedom", "tag": "direct"},
        ],
        "routing": {
            "rules": [
                {"type": "field", "inboundTag": ["socks-in"], "outboundTag": "proxy"},
            ]
        },
    }


@asynccontextmanager
async def _xray_proxy(link: VlessLink) -> AsyncIterator[int]:
    """Start ``xray`` for the given link, yield the local SOCKS5 port."""
    port = _free_port()
    cfg = _build_xray_config(link, port)
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, dir=tempfile.gettempdir()
    ) as fh:
        json.dump(cfg, fh)
        cfg_path = fh.name

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            str(config.XRAY_BIN),
            "run",
            "-c",
            cfg_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "XRAY_LOCATION_ASSET": str(config.XRAY_BIN.parent)},
        )
        # Wait briefly for the inbound to come up
        for _ in range(20):
            await asyncio.sleep(0.1)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.2)
                try:
                    s.connect(("127.0.0.1", port))
                    break
                except OSError:
                    continue
            if proc.returncode is not None:
                raise RuntimeError("xray exited before becoming ready")
        yield port
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                proc.kill()
        try:
            Path(cfg_path).unlink(missing_ok=True)
        except OSError:
            pass


async def tcp_probe(host: str, port: int, timeout: float = 3.0) -> tuple[bool, float, str]:
    """Try to open a raw TCP socket to ``host:port``.

    This is a cheap pre-filter: if we can't even complete a TCP handshake the
    endpoint is dead and there is no point firing up xray for it. Matches what
    Happ does internally as a first step.
    """
    import time

    start = time.monotonic()
    try:
        fut = asyncio.open_connection(host=host, port=port)
        reader, writer = await asyncio.wait_for(fut, timeout=timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        return True, time.monotonic() - start, ""
    except asyncio.TimeoutError:
        return False, time.monotonic() - start, "tcp_timeout"
    except (OSError, ConnectionError) as exc:
        return False, time.monotonic() - start, f"tcp:{type(exc).__name__}"


async def prefilter_tcp(
    links: list[VlessLink],
    timeout: float = 3.0,
    concurrency: int = 200,
) -> list[tuple[VlessLink, bool, float, str]]:
    """Run cheap TCP-only probes against every link in parallel."""
    sem = asyncio.Semaphore(concurrency)
    results: list[tuple[VlessLink, bool, float, str]] = []

    async def _run(link: VlessLink) -> None:
        async with sem:
            ok, latency, err = await tcp_probe(link.host, link.port, timeout=timeout)
            results.append((link, ok, latency, err))

    await asyncio.gather(*(_run(l) for l in links))
    return results


async def check_link(link: VlessLink) -> tuple[bool, float, str]:
    """Return ``(ok, latency_seconds, error_message)`` for one VLESS link.

    Two probes run through the tunnel back-to-back:

    1. ``CHECK_TARGET`` (a tiny ``generate_204``-style GET). Confirms the
       server can establish a connection and produce HTTP. Latency is
       measured from this probe.
    2. ``CHECK_THROUGHPUT_URL`` — a small (256 KB by default) payload.
       If the sustained transfer rate falls below ``CHECK_MIN_KBPS`` the
       server is rejected. This catches the very common case of a server
       that answers a 24-byte ping but stalls on real traffic, which is
       exactly what users mean when they say "loads slowly / drops out".

    Set ``CHECK_MIN_KBPS=0`` (or an empty ``CHECK_THROUGHPUT_URL``) to
    skip step 2 and keep the old behaviour.
    """
    import time

    start = time.monotonic()
    try:
        async with _xray_proxy(link) as port:
            # httpx with the `[socks]` extra accepts `socks5://`; DNS happens
            # remotely (i.e. through the tunnel) which is what we want — same
            # behaviour as the Android Connectivity Check / Happ.
            proxy_url = f"socks5://127.0.0.1:{port}"
            async with httpx.AsyncClient(
                proxy=proxy_url,
                timeout=config.CHECK_TIMEOUT_SEC,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                resp = await client.get(config.CHECK_TARGET)
                latency = time.monotonic() - start
                if resp.status_code not in (200, 204):
                    return False, latency, f"HTTP {resp.status_code}"

                if (
                    config.CHECK_MIN_KBPS > 0
                    and config.CHECK_THROUGHPUT_URL
                ):
                    tp_start = time.monotonic()
                    try:
                        tp_resp = await client.get(
                            config.CHECK_THROUGHPUT_URL,
                            timeout=config.CHECK_THROUGHPUT_TIMEOUT_SEC,
                        )
                    except asyncio.TimeoutError:
                        return False, latency, "throughput_timeout"
                    except Exception as exc:  # noqa: BLE001
                        return False, latency, "throughput_err:" + type(exc).__name__
                    if tp_resp.status_code not in (200, 206):
                        return False, latency, f"throughput_http_{tp_resp.status_code}"
                    bytes_read = len(tp_resp.content)
                    tp_elapsed = max(time.monotonic() - tp_start, 1e-3)
                    kbps = (bytes_read / 1024.0) / tp_elapsed
                    if kbps < config.CHECK_MIN_KBPS:
                        return False, latency, f"low_kbps={int(kbps)}"

                return True, latency, ""
    except asyncio.TimeoutError:
        return False, time.monotonic() - start, "timeout"
    except Exception as exc:  # noqa: BLE001
        return False, time.monotonic() - start, type(exc).__name__ + ": " + str(exc)[:80]


async def check_many(
    links: list[VlessLink],
    concurrency: int | None = None,
) -> list[tuple[VlessLink, bool, float, str]]:
    """Check many links in parallel and return per-link results."""
    sem = asyncio.Semaphore(concurrency or config.CHECK_CONCURRENCY)
    results: list[tuple[VlessLink, bool, float, str]] = []

    async def _run(link: VlessLink) -> None:
        async with sem:
            ok, latency, err = await check_link(link)
            results.append((link, ok, latency, err))

    await asyncio.gather(*(_run(l) for l in links))
    return results


# ---------------------------------------------------------------------------
# Quick CLI for ad-hoc testing
# ---------------------------------------------------------------------------
async def _cli_main() -> None:
    from .vless import parse  # noqa: WPS433

    if len(sys.argv) < 2:
        print("Usage: python -m shared.xray_check '<vless uri>'", file=sys.stderr)
        sys.exit(2)
    link = parse(sys.argv[1])
    if not link:
        print("Could not parse VLESS URI", file=sys.stderr)
        sys.exit(2)
    ok, latency, err = await check_link(link)
    print(f"ok={ok} latency={latency:.2f}s err={err!r}")


if __name__ == "__main__":
    asyncio.run(_cli_main())
