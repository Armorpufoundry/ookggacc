"""SOCKS5 TCP-reachability probe.

Used by the checker to verify that a VLESS endpoint is reachable from a
specific upstream proxy (typically a residential SOCKS5 in Russia) - not
just from our datacenter VPS. Many servers are blacklisted by Russian
ISPs even though they answer fine from Europe; doing this second probe
lets us prioritise endpoints that actually work for our target audience.

Implements just enough of RFC 1928 + RFC 1929 to do one CONNECT with
username/password auth and then close. No payload bytes are exchanged
with the destination, so this is roughly as cheap as ``tcp_probe`` plus
one extra round-trip to the proxy.
"""
from __future__ import annotations

import asyncio
import struct
import time

from .vless import VlessLink


async def tcp_via_socks5(
    proxy_host: str,
    proxy_port: int,
    user: str,
    password: str,
    dest_host: str,
    dest_port: int,
    timeout: float = 5.0,
) -> tuple[bool, float, str]:
    """TCP-connect to ``dest_host:dest_port`` through a SOCKS5 proxy.

    Returns ``(ok, latency_seconds, error)``. ``ok=True`` means the proxy
    replied with a CONNECT success - i.e. the destination accepted a TCP
    handshake from the proxy's vantage point. We do not send any payload
    or wait for application data.
    """
    start = time.monotonic()
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(proxy_host, proxy_port), timeout=timeout
        )

        # Greeting: version 5, 1 auth method offered: username/password (0x02).
        writer.write(b"\x05\x01\x02")
        await writer.drain()
        reply = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        if reply[0] != 0x05 or reply[1] != 0x02:
            return False, time.monotonic() - start, f"auth_method:{reply.hex()}"

        # Username/Password sub-negotiation (RFC 1929).
        ub = user.encode("utf-8")
        pb = password.encode("utf-8")
        if len(ub) > 255 or len(pb) > 255:
            return False, time.monotonic() - start, "auth_creds_too_long"
        writer.write(
            b"\x01" + bytes([len(ub)]) + ub + bytes([len(pb)]) + pb
        )
        await writer.drain()
        auth_reply = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        if auth_reply[0] != 0x01 or auth_reply[1] != 0x00:
            return False, time.monotonic() - start, f"auth_failed:{auth_reply.hex()}"

        # CONNECT request. We always send the destination as a DOMAINNAME
        # so the proxy does the DNS lookup from its own network (which
        # matters for hosts behind GeoDNS).
        dh = dest_host.encode("idna") if not dest_host.replace(".", "").isdigit() else dest_host.encode("ascii")
        if len(dh) > 255:
            return False, time.monotonic() - start, "host_too_long"
        req = (
            b"\x05\x01\x00\x03"
            + bytes([len(dh)])
            + dh
            + struct.pack(">H", dest_port)
        )
        writer.write(req)
        await writer.drain()

        # CONNECT reply: VER REP RSV ATYP BND.ADDR BND.PORT
        head = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
        if head[0] != 0x05:
            return False, time.monotonic() - start, f"socks_ver:{head[0]:#x}"
        if head[1] != 0x00:
            return False, time.monotonic() - start, f"socks_rep:{head[1]:#x}"
        atyp = head[3]
        # Drain BND.ADDR + BND.PORT so the proxy doesn't get a half-read.
        if atyp == 0x01:        # IPv4
            await asyncio.wait_for(reader.readexactly(4 + 2), timeout=timeout)
        elif atyp == 0x03:      # domain
            ln = await asyncio.wait_for(reader.readexactly(1), timeout=timeout)
            await asyncio.wait_for(reader.readexactly(ln[0] + 2), timeout=timeout)
        elif atyp == 0x04:      # IPv6
            await asyncio.wait_for(reader.readexactly(16 + 2), timeout=timeout)

        return True, time.monotonic() - start, ""
    except asyncio.TimeoutError:
        return False, time.monotonic() - start, "timeout"
    except (OSError, asyncio.IncompleteReadError, UnicodeError) as exc:
        return False, time.monotonic() - start, f"{type(exc).__name__}"
    finally:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass


async def prefilter_via_proxy(
    links: list[VlessLink],
    proxy_host: str,
    proxy_port: int,
    user: str,
    password: str,
    timeout: float = 5.0,
    concurrency: int = 50,
) -> list[tuple[VlessLink, bool, float, str]]:
    """Run ``tcp_via_socks5`` against every link in parallel."""
    sem = asyncio.Semaphore(max(1, concurrency))
    results: list[tuple[VlessLink, bool, float, str]] = []

    async def _run(link: VlessLink) -> None:
        async with sem:
            ok, latency, err = await tcp_via_socks5(
                proxy_host, proxy_port, user, password,
                link.host, link.port, timeout=timeout,
            )
            results.append((link, ok, latency, err))

    await asyncio.gather(*(_run(l) for l in links))
    return results
