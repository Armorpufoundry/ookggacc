"""Background checker.

Two concurrent loops:

* **Slow / full** (every ``CHECK_INTERVAL_SEC`` seconds, default 5 min) -
  the gold-standard Happ-style check. Imports source, TCP pre-filters,
  spawns an ``xray`` per config, fetches ``CHECK_TARGET`` via SOCKS5. This
  is what promotes a server to ``is_valid=1`` and stamps ``last_ok_at``.
* **Fast / TCP sweep** (every ``TCP_CHECK_INTERVAL_SEC`` seconds, default
  60s) - cheap TCP-only probe over every known server. A failed handshake
  bumps ``fail_count``; a successful one does NOT promote the server. The
  point is to remove dead endpoints quickly without firing up xray. After
  ``MAX_FAILS_BEFORE_DROP`` consecutive failures (from either loop) the
  config is deleted from the DB.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
import time
from pathlib import Path

import httpx

# Make ``shared`` importable when running as ``python checker/main.py``.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared import config, db  # noqa: E402
from shared.vless import parse, parse_many  # noqa: E402
from shared.xray_check import check_many, prefilter_tcp  # noqa: E402
from shared.proxy_check import prefilter_via_proxy  # noqa: E402
from shared.sni_filter import filter_links  # noqa: E402


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [checker] %(levelname)s %(message)s",
)
log = logging.getLogger("checker")


async def fetch_one_source(url: str) -> str:
    # ``file://`` URIs are read straight off disk so operators can drop a
    # vless-list at e.g. /data/sources/top.txt inside the container and have
    # it re-imported every cycle, exactly like an HTTP source.
    if url.startswith("file://"):
        from urllib.parse import unquote, urlparse
        path = unquote(urlparse(url).path or url[len("file://"):])
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(url)
        r.raise_for_status()
        return r.text


async def import_source() -> int:
    """Pull every upstream subscription URL and upsert into the local DB.

    Each source is fetched independently - one timeout or 404 doesn't
    take down the whole import - then run through the URI-level quality
    filter (``shared.sni_filter``) so obvious junk never reaches the
    expensive xray + GET stage.
    """
    if not config.SOURCE_URLS:
        log.warning("No SOURCE_URLS configured; nothing to import")
        return 0

    total_imported = 0
    rejected_totals: dict[str, int] = {}
    for url in config.SOURCE_URLS:
        try:
            text = await fetch_one_source(url)
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to fetch %s: %s", url, exc)
            continue
        links = parse_many(text)
        if config.ENABLE_QUALITY_FILTER:
            accepted, rejected = filter_links(links)
        else:
            accepted, rejected = links, {}
        for k, v in rejected.items():
            rejected_totals[k] = rejected_totals.get(k, 0) + v
        items = [(l.server_key, l.raw, l.host, l.port, l.remark) for l in accepted]
        n = db.upsert_configs(items)
        total_imported += len(items)
        rej_str = ",".join(f"{k}={v}" for k, v in sorted(rejected.items())) or "none"
        log.info(
            "Source %s: %s parsed, %s passed filter (%s new). Rejected: %s",
            url, len(links), len(accepted), n, rej_str,
        )
    summary = ",".join(f"{k}={v}" for k, v in sorted(rejected_totals.items())) or "none"
    log.info("Import done: %s URIs upserted total. Filter summary: %s",
             total_imported, summary)
    return total_imported


async def run_once() -> dict:
    """Execute one full check pass (TCP pre-filter + xray + GET)."""
    db.conn()  # init schema
    await import_source()

    configs = db.list_configs(valid_only=False)
    if not configs:
        log.warning("No configs in DB after source import")
        return {"total": 0, "valid": 0, "removed": 0}

    # Build VlessLink objects again from stored raw strings.
    links = []
    for c in configs:
        link = parse(c.raw)
        if link:
            links.append(link)

    log_id = db.log_check_start()
    started = time.monotonic()

    # ---------- Stage 1: cheap TCP pre-filter -----------------------------
    # Most dead servers don't even accept TCP. Skip xray for those entirely.
    log.info(
        "Stage 1/3: TCP pre-filter for %s configs (timeout=%ss)",
        len(links), config.CHECK_TCP_TIMEOUT_SEC,
    )
    tcp_results = await prefilter_tcp(links, timeout=config.CHECK_TCP_TIMEOUT_SEC)
    tcp_alive = [l for l, ok, *_ in tcp_results if ok]
    tcp_dead  = [(l, ok, lat, err) for l, ok, lat, err in tcp_results if not ok]
    log.info(
        "Stage 1/3 done: %s/%s passed TCP, %s dead",
        len(tcp_alive), len(links), len(tcp_dead),
    )

    # ---------- Stage 2: full xray + GET on TCP-alive only ---------------
    log.info(
        "Stage 2/3: xray + GET check of %s configs (timeout=%ss, concurrency=%s)",
        len(tcp_alive), config.CHECK_TIMEOUT_SEC, config.CHECK_CONCURRENCY,
    )
    xray_results = await check_many(tcp_alive)

    # ---------- Merge & persist xray results ------------------------------
    all_results = list(xray_results) + tcp_dead
    for link, ok, latency, err in all_results:
        db.mark_config_result(
            link.server_key,
            ok,
            int(latency * 1000) if ok else None,
        )
        if not ok:
            log.debug("FAIL %s -> %s", link.server_key, err)

    # ---------- Stage 3: RU residential proxy reachability ---------------
    # Only probe servers that passed xray+GET. Result is purely advisory:
    # success bumps their priority in /sub; failure is a no-op (we don't
    # demote anything in case the proxy itself is flaky).
    xray_ok_links = [l for l, ok, *_ in xray_results if ok]
    if config.CHECK_RU_PROXY_HOST and config.CHECK_RU_PROXY_PORT and xray_ok_links:
        log.info(
            "Stage 3/3: RU-proxy reachability for %s configs (proxy=%s:%s timeout=%ss)",
            len(xray_ok_links),
            config.CHECK_RU_PROXY_HOST, config.CHECK_RU_PROXY_PORT,
            config.CHECK_RU_PROXY_TIMEOUT_SEC,
        )
        ru_results = await prefilter_via_proxy(
            xray_ok_links,
            proxy_host=config.CHECK_RU_PROXY_HOST,
            proxy_port=config.CHECK_RU_PROXY_PORT,
            user=config.CHECK_RU_PROXY_USER,
            password=config.CHECK_RU_PROXY_PASS,
            timeout=config.CHECK_RU_PROXY_TIMEOUT_SEC,
            concurrency=config.CHECK_RU_PROXY_CONCURRENCY,
        )
        ru_ok = 0
        for link, ok, _lat, err in ru_results:
            db.mark_ru_check_result(link.server_key, ok)
            if ok:
                ru_ok += 1
            else:
                log.debug("RU FAIL %s -> %s", link.server_key, err)
        log.info(
            "Stage 3/3 done: %s/%s reachable from RU proxy",
            ru_ok, len(ru_results),
        )

    removed = db.drop_invalid()
    valid_after = sum(1 for _, ok, *_ in all_results if ok)
    duration_ms = int((time.monotonic() - started) * 1000)
    db.log_check_finish(
        log_id, total=len(all_results), valid=valid_after,
        removed=removed, duration_ms=duration_ms,
    )

    log.info(
        "Check finished: total=%s valid=%s removed=%s duration=%.1fs",
        len(all_results), valid_after, removed, duration_ms / 1000,
    )
    return {"total": len(all_results), "valid": valid_after, "removed": removed}


async def run_tcp_quick() -> dict:
    """Fast TCP-only sweep over every known config.

    * Re-imports the upstream list so fresh servers land in the DB on a
      1-minute cadence (rather than waiting for the next full check).
    * For each config, opens a raw TCP socket to ``host:port``. A failure
      bumps ``fail_count`` (eventually dropping the row); a success is a
      no-op - we deliberately do NOT promote ``is_valid=1`` here because
      a successful TCP handshake says nothing about whether VLESS/Reality
      actually works, only that the port is alive.
    """
    db.conn()
    await import_source()

    configs = db.list_configs(valid_only=False)
    if not configs:
        return {"total": 0, "dead": 0, "removed": 0}

    links = []
    for c in configs:
        link = parse(c.raw)
        if link:
            links.append(link)

    started = time.monotonic()
    tcp_results = await prefilter_tcp(links, timeout=config.CHECK_TCP_TIMEOUT_SEC)

    dead = 0
    for link, ok, _, err in tcp_results:
        if not ok:
            db.mark_config_result(link.server_key, False, None)
            dead += 1

    removed = db.drop_invalid()
    duration_ms = int((time.monotonic() - started) * 1000)

    log.info(
        "TCP sweep: total=%s dead=%s removed=%s duration=%.1fs",
        len(tcp_results), dead, removed, duration_ms / 1000,
    )
    return {"total": len(tcp_results), "dead": dead, "removed": removed}


_STOP = asyncio.Event()


def _handle_signal(*_a) -> None:  # noqa: ANN001
    log.info("Signal received, stopping after current iteration")
    _STOP.set()


async def _periodic(label: str, runner, interval: int) -> None:
    """Run ``runner()`` repeatedly with ``interval`` seconds between iterations.

    Errors are logged but do not stop the loop. Shuts down promptly when
    ``_STOP`` is set.
    """
    while not _STOP.is_set():
        try:
            await runner()
        except Exception:  # noqa: BLE001
            log.exception("%s iteration failed", label)
        try:
            await asyncio.wait_for(_STOP.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


async def main() -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_signal)
        except NotImplementedError:
            signal.signal(sig, _handle_signal)

    db.conn()
    log.info(
        "Starting checker: full check every %ss, fast TCP sweep every %ss",
        config.CHECK_INTERVAL_SEC, config.TCP_CHECK_INTERVAL_SEC,
    )
    await asyncio.gather(
        _periodic("Full check", run_once, config.CHECK_INTERVAL_SEC),
        _periodic("TCP sweep", run_tcp_quick, config.TCP_CHECK_INTERVAL_SEC),
    )


if __name__ == "__main__":
    if "--once" in sys.argv:
        asyncio.run(run_once())
    else:
        asyncio.run(main())
