"""Fetch the upstream VLESS list and seed the local DB without checking.

Useful for the very first run so the admin dashboard already has rows before
the background checker finishes its first pass.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from shared import config, db
from shared.vless import parse_many


async def main() -> None:
    db.conn()
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(config.SOURCE_URL)
        r.raise_for_status()
    links = parse_many(r.text)
    items = [(l.server_key, l.raw, l.host, l.port, l.remark) for l in links]
    n = db.upsert_configs(items)
    print(f"Seeded {n} new configs ({len(items)} parsed from upstream)")


if __name__ == "__main__":
    asyncio.run(main())
