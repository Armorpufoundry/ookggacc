"""SQLite data layer for the VPN service.

The schema is intentionally small and self-contained: three tables -
``users``, ``configs`` and ``check_log`` - all addressed by integer primary
keys.  All access uses a single shared connection guarded by an asyncio
lock so we can be called from any of the three runtime processes.
"""
from __future__ import annotations

import asyncio
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from . import config


_LOCK = asyncio.Lock()


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


_CONN: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _CONN
    if _CONN is None:
        Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        _CONN = _conn()
        _init_schema(_CONN)
    return _CONN


def _init_schema(c: sqlite3.Connection) -> None:
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER UNIQUE,
            username TEXT,
            full_name TEXT,
            sub_token TEXT UNIQUE NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            is_admin INTEGER NOT NULL DEFAULT 0,
            traffic_bytes INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            expires_at INTEGER,
            note TEXT
        );

        CREATE TABLE IF NOT EXISTS configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_key TEXT UNIQUE NOT NULL,  -- host:port:uuid
            raw TEXT NOT NULL,
            host TEXT NOT NULL,
            port INTEGER NOT NULL,
            remark TEXT,
            -- Default is_valid=0: a freshly-imported config is "unproven"
            -- until the full check actually completes a successful GET
            -- through xray. Promoting unproven servers to /sub is what
            -- caused Happ to show many "n/a" rows.
            is_valid INTEGER NOT NULL DEFAULT 0,
            last_ok_at INTEGER,
            last_fail_at INTEGER,
            fail_count INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER,
            ok_count INTEGER NOT NULL DEFAULT 0,
            check_count INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_configs_valid ON configs(is_valid);
        CREATE INDEX IF NOT EXISTS idx_configs_last_ok ON configs(last_ok_at);
        CREATE INDEX IF NOT EXISTS idx_users_token ON users(sub_token);

        CREATE TABLE IF NOT EXISTS check_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at INTEGER NOT NULL,
            finished_at INTEGER,
            total INTEGER NOT NULL DEFAULT 0,
            valid INTEGER NOT NULL DEFAULT 0,
            removed INTEGER NOT NULL DEFAULT 0,
            duration_ms INTEGER
        );

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    # ------------------------------------------------------------------
    # Migrations for older DBs created before the ``is_valid=0`` default
    # and the ``ok_count`` / ``check_count`` counters existed.
    # ------------------------------------------------------------------
    cols = {row[1] for row in c.execute("PRAGMA table_info(configs)")}
    if "ok_count" not in cols:
        c.execute("ALTER TABLE configs ADD COLUMN ok_count INTEGER NOT NULL DEFAULT 0")
    if "check_count" not in cols:
        c.execute("ALTER TABLE configs ADD COLUMN check_count INTEGER NOT NULL DEFAULT 0")
    if "streak_ok" not in cols:
        c.execute("ALTER TABLE configs ADD COLUMN streak_ok INTEGER NOT NULL DEFAULT 0")
        # One-time bootstrap: rows that were already passing checks
        # before this migration should not have to wait another full
        # checker cycle to re-qualify for the promoted pool. Seed their
        # streak with the existing ok_count (so a row that has 10
        # successful checks on record starts at streak=10, not 0).
        c.execute(
            "UPDATE configs SET streak_ok=ok_count "
            "WHERE last_ok_at IS NOT NULL AND ok_count > 0"
        )
    if "last_ru_ok_at" not in cols:
        # RU-reachability probe (see shared/proxy_check.py). Holds the
        # last unix-ts the server passed a TCP-CONNECT through the RU
        # residential proxy. Used as the primary sort key for the
        # subscription so users in Russia get servers their ISPs can
        # actually reach.
        c.execute("ALTER TABLE configs ADD COLUMN last_ru_ok_at INTEGER")
    # Indexes that depend on migration-added columns have to be created
    # AFTER the ALTER TABLE statements above, not in the executescript
    # block (CREATE INDEX would otherwise fail on an old DB that doesn't
    # have the column yet, aborting the rest of the schema init).
    c.execute("CREATE INDEX IF NOT EXISTS idx_configs_streak ON configs(streak_ok)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_configs_ru ON configs(last_ru_ok_at)")
    # Fix the legacy bug where freshly imported rows started life as
    # is_valid=1 even though no full check had ever confirmed them. Those
    # ghost rows are exactly what surface as "n/a" in Happ.
    c.execute("UPDATE configs SET is_valid=0 WHERE last_ok_at IS NULL AND is_valid=1")


# ---------------------------------------------------------------------------
# Dataclasses for typed access
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class User:
    id: int
    telegram_id: int | None
    username: str | None
    full_name: str | None
    sub_token: str
    is_active: bool
    is_admin: bool
    traffic_bytes: int
    created_at: int
    expires_at: int | None
    note: str | None

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and self.expires_at < int(time.time())


@dataclass(slots=True)
class Config:
    id: int
    server_key: str
    raw: str
    host: str
    port: int
    remark: str | None
    is_valid: bool
    last_ok_at: int | None
    last_fail_at: int | None
    fail_count: int
    latency_ms: int | None
    ok_count: int
    check_count: int
    streak_ok: int
    last_ru_ok_at: int | None
    created_at: int
    updated_at: int


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"],
        telegram_id=row["telegram_id"],
        username=row["username"],
        full_name=row["full_name"],
        sub_token=row["sub_token"],
        is_active=bool(row["is_active"]),
        is_admin=bool(row["is_admin"]),
        traffic_bytes=row["traffic_bytes"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        note=row["note"],
    )


def _row_to_config(row: sqlite3.Row) -> Config:
    return Config(
        id=row["id"],
        server_key=row["server_key"],
        raw=row["raw"],
        host=row["host"],
        port=row["port"],
        remark=row["remark"],
        is_valid=bool(row["is_valid"]),
        last_ok_at=row["last_ok_at"],
        last_fail_at=row["last_fail_at"],
        fail_count=row["fail_count"],
        latency_ms=row["latency_ms"],
        ok_count=row["ok_count"] if "ok_count" in row.keys() else 0,
        check_count=row["check_count"] if "check_count" in row.keys() else 0,
        streak_ok=row["streak_ok"] if "streak_ok" in row.keys() else 0,
        last_ru_ok_at=row["last_ru_ok_at"] if "last_ru_ok_at" in row.keys() else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
def make_token() -> str:
    return secrets.token_urlsafe(18)


def get_or_create_user(
    telegram_id: int,
    username: str | None = None,
    full_name: str | None = None,
    *,
    days: int | None = None,
) -> User:
    c = conn()
    row = c.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
    if row:
        # opportunistically update profile fields if they changed
        c.execute(
            "UPDATE users SET username=?, full_name=? WHERE id=?",
            (username, full_name, row["id"]),
        )
        return _row_to_user(c.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone())
    now = int(time.time())
    expires = now + days * 86400 if days else None
    c.execute(
        """
        INSERT INTO users (telegram_id, username, full_name, sub_token, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (telegram_id, username, full_name, make_token(), now, expires),
    )
    return _row_to_user(c.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone())


def get_user_by_token(token: str) -> User | None:
    row = conn().execute("SELECT * FROM users WHERE sub_token=?", (token,)).fetchone()
    return _row_to_user(row) if row else None


def get_user_by_id(uid: int) -> User | None:
    row = conn().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return _row_to_user(row) if row else None


def list_users(limit: int = 500) -> list[User]:
    rows = conn().execute("SELECT * FROM users ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_row_to_user(r) for r in rows]


def set_user_active(uid: int, active: bool) -> None:
    conn().execute("UPDATE users SET is_active=? WHERE id=?", (1 if active else 0, uid))


def extend_user(uid: int, days: int) -> None:
    user = get_user_by_id(uid)
    if not user:
        return
    base = user.expires_at if user.expires_at and user.expires_at > int(time.time()) else int(time.time())
    conn().execute("UPDATE users SET expires_at=? WHERE id=?", (base + days * 86400, uid))


def delete_user(uid: int) -> None:
    conn().execute("DELETE FROM users WHERE id=?", (uid,))


def rotate_token(uid: int) -> str:
    new_token = make_token()
    conn().execute("UPDATE users SET sub_token=? WHERE id=?", (new_token, uid))
    return new_token


# ---------------------------------------------------------------------------
# Configs
# ---------------------------------------------------------------------------
def upsert_configs(items: Iterable[tuple[str, str, str, int, str]]) -> int:
    """Insert or update configs.  ``items`` is iterable of
    ``(server_key, raw, host, port, remark)`` tuples.  Returns number inserted."""
    c = conn()
    now = int(time.time())
    inserted = 0
    for server_key, raw, host, port, remark in items:
        cur = c.execute(
            """
            INSERT INTO configs(server_key, raw, host, port, remark, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(server_key) DO UPDATE SET
                raw=excluded.raw,
                remark=excluded.remark,
                updated_at=excluded.updated_at
            """,
            (server_key, raw, host, port, remark, now, now),
        )
        inserted += cur.rowcount
    return inserted


def list_configs(valid_only: bool = False) -> list[Config]:
    sql = "SELECT * FROM configs"
    if valid_only:
        sql += " WHERE is_valid=1"
    sql += " ORDER BY is_valid DESC, latency_ms ASC NULLS LAST, id ASC"
    rows = conn().execute(sql).fetchall()
    return [_row_to_config(r) for r in rows]


def list_configs_for_subscription(
    sticky_window_sec: int,
    max_latency_ms: int | None = None,
    min_streak_ok: int = 1,
    ru_sticky_window_sec: int = 0,
    limit: int | None = None,
) -> list[Config]:
    """Return the "promoted" pool: servers we will serve to users.

    A row qualifies only if **all** are true:

    1. It has actually passed a full check (``last_ok_at IS NOT NULL``)
       within ``sticky_window_sec`` seconds.
    2. Its measured latency is at or below ``max_latency_ms`` (or the
       filter is disabled by passing ``None``).
    3. It has passed ``min_streak_ok`` checks **in a row** without
       failing in between - the two-tier promotion criterion.

    Sort order:

    * **RU-reachable first.** Rows whose ``last_ru_ok_at`` is within
      ``ru_sticky_window_sec`` come before those that aren't, because a
      server reachable from a Russian residential IP is far more likely
      to actually work for our target audience. Pass ``0`` to skip this
      tier (all rows treated equally).
    * Then fastest-first by ``latency_ms``.

    Optionally capped at ``limit`` rows. Everything in the DB that
    doesn't qualify stays in the "candidate" pool (still checked every
    cycle, just not served).
    """
    cutoff = int(time.time()) - max(0, sticky_window_sec)
    ru_cutoff = int(time.time()) - max(0, ru_sticky_window_sec)
    sql = """
        SELECT * FROM configs
        WHERE last_ok_at IS NOT NULL AND last_ok_at >= ?
          AND streak_ok >= ?
    """
    params: list = [cutoff, max(0, min_streak_ok)]
    if max_latency_ms is not None:
        sql += " AND latency_ms IS NOT NULL AND latency_ms <= ?"
        params.append(max_latency_ms)
    # Order: RU-reachable (=0) before not (=1), then fastest first.
    sql += (
        " ORDER BY "
        "  CASE WHEN last_ru_ok_at IS NOT NULL AND last_ru_ok_at >= ? "
        "       THEN 0 ELSE 1 END ASC,"
        "  latency_ms ASC NULLS LAST, id ASC"
    )
    params.append(ru_cutoff)
    if limit is not None and limit > 0:
        sql += " LIMIT ?"
        params.append(limit)
    rows = conn().execute(sql, tuple(params)).fetchall()
    return [_row_to_config(r) for r in rows]


def mark_ru_check_result(server_key: str, ok: bool) -> None:
    """Stamp ``last_ru_ok_at`` when the server is reachable from the RU
    proxy. Failure is a NO-OP: we don't want a flaky proxy or a brief
    upstream censorship blip to wipe the entire RU-priority pool.
    Freshness is enforced at read-time by ``ru_sticky_window_sec``.
    """
    if not ok:
        return
    conn().execute(
        "UPDATE configs SET last_ru_ok_at=? WHERE server_key=?",
        (int(time.time()), server_key),
    )


def mark_config_result(server_key: str, ok: bool, latency_ms: int | None) -> None:
    """Record the outcome of one check against a stored config.

    On success: stamps ``last_ok_at`` + ``latency_ms``, resets
    ``fail_count``, increments ``ok_count`` + ``streak_ok``, flips
    ``is_valid=1``. On failure: bumps ``fail_count`` and resets
    ``streak_ok=0`` (any single fail drops the server out of the
    promoted pool); after ``MAX_FAILS_BEFORE_DROP`` consecutive fails
    flips ``is_valid=0`` so ``drop_invalid()`` can remove it.

    Both branches bump ``check_count``.
    """
    c = conn()
    now = int(time.time())
    if ok:
        c.execute(
            """
            UPDATE configs SET is_valid=1, last_ok_at=?, fail_count=0,
                               latency_ms=?, updated_at=?,
                               ok_count=ok_count+1, check_count=check_count+1,
                               streak_ok=streak_ok+1
            WHERE server_key=?
            """,
            (now, latency_ms, now, server_key),
        )
    else:
        c.execute(
            """
            UPDATE configs SET last_fail_at=?, fail_count=fail_count+1,
                               updated_at=?, check_count=check_count+1,
                               streak_ok=0
            WHERE server_key=?
            """,
            (now, now, server_key),
        )
        c.execute(
            """
            UPDATE configs SET is_valid=0
            WHERE server_key=? AND fail_count>=?
            """,
            (server_key, config.MAX_FAILS_BEFORE_DROP),
        )


def drop_invalid(min_fails: int | None = None) -> int:
    """Remove configs that have failed at least ``min_fails`` times."""
    n = min_fails if min_fails is not None else config.MAX_FAILS_BEFORE_DROP
    cur = conn().execute("DELETE FROM configs WHERE fail_count>=? AND is_valid=0", (n,))
    return cur.rowcount or 0


def delete_config(config_id: int) -> bool:
    """Delete a single config by primary key. Returns True if a row was removed."""
    cur = conn().execute("DELETE FROM configs WHERE id=?", (config_id,))
    return (cur.rowcount or 0) > 0


def delete_configs_by_status(status: str) -> int:
    """Bulk-delete configs by health status.

    ``status``:
      * ``"failing"`` - everything currently flagged invalid (``is_valid=0``),
        whether or not it has ever passed. Useful for cleaning house after
        a flood of bad uploads.
      * ``"never_ok"`` - configs that have NEVER passed a full check
        (``last_ok_at IS NULL``). Subset of ``failing``.
      * ``"all"`` - nuke the whole table. Use with care.
    """
    c = conn()
    if status == "failing":
        cur = c.execute("DELETE FROM configs WHERE is_valid=0")
    elif status == "never_ok":
        cur = c.execute("DELETE FROM configs WHERE last_ok_at IS NULL")
    elif status == "all":
        cur = c.execute("DELETE FROM configs")
    else:
        raise ValueError(f"Unknown status filter: {status!r}")
    return cur.rowcount or 0


def list_configs_filtered(
    *,
    q: str | None = None,
    status: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> tuple[list[Config], int]:
    """Filtered + paginated config listing for the admin UI.

    Returns ``(rows, total_matching)`` so the template can render a
    "Showing 1-50 of 234" hint without a second query round-trip.

    * ``q`` matches case-insensitively against ``host`` or ``remark``.
    * ``status`` is one of: ``ok`` (passed a check, is_valid=1),
      ``failing`` (is_valid=0), ``never`` (never passed).
    """
    where: list[str] = []
    params: list = []
    if q:
        where.append("(LOWER(host) LIKE ? OR LOWER(COALESCE(remark,'')) LIKE ?)")
        like = f"%{q.strip().lower()}%"
        params.extend([like, like])
    if status == "ok":
        where.append("is_valid=1")
    elif status == "failing":
        where.append("is_valid=0")
    elif status == "never":
        where.append("last_ok_at IS NULL")
    sql_filter = (" WHERE " + " AND ".join(where)) if where else ""

    total = conn().execute(
        f"SELECT COUNT(*) FROM configs{sql_filter}", tuple(params)
    ).fetchone()[0]
    sql = (
        f"SELECT * FROM configs{sql_filter} "
        "ORDER BY is_valid DESC, latency_ms ASC NULLS LAST, id ASC "
        "LIMIT ? OFFSET ?"
    )
    rows = conn().execute(
        sql, tuple(params) + (max(1, limit), max(0, offset))
    ).fetchall()
    return [_row_to_config(r) for r in rows], int(total or 0)


def stats(
    sticky_window_sec: int | None = None,
    max_latency_ms: int | None = None,
    min_streak_ok: int = 1,
) -> dict[str, int]:
    """Return high-level pool counts.

    ``promoted`` mirrors the same criteria as ``list_configs_for_subscription``
    so the admin dashboard shows exactly how many rows are reaching /sub
    versus sitting in the "candidate" reserve.
    """
    c = conn()
    base = c.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM configs) AS total,
            (SELECT COUNT(*) FROM configs WHERE is_valid=1) AS valid,
            (SELECT COUNT(*) FROM configs
              WHERE is_valid=1 AND last_ok_at IS NOT NULL) AS verified,
            (SELECT COUNT(*) FROM users) AS users,
            (SELECT COUNT(*) FROM users WHERE is_active=1) AS active_users
        """
    ).fetchone()
    out = dict(base)
    if sticky_window_sec is not None:
        cutoff = int(time.time()) - max(0, sticky_window_sec)
        sql = (
            "SELECT COUNT(*) FROM configs WHERE last_ok_at IS NOT NULL"
            " AND last_ok_at >= ? AND streak_ok >= ?"
        )
        params: list = [cutoff, max(0, min_streak_ok)]
        if max_latency_ms is not None:
            sql += " AND latency_ms IS NOT NULL AND latency_ms <= ?"
            params.append(max_latency_ms)
        promoted = c.execute(sql, tuple(params)).fetchone()[0]
        out["promoted"] = promoted
        out["candidates"] = max(0, out["total"] - promoted)
    return out


# ---------------------------------------------------------------------------
# Check log
# ---------------------------------------------------------------------------
def log_check_start() -> int:
    cur = conn().execute(
        "INSERT INTO check_log(started_at) VALUES (?)", (int(time.time()),)
    )
    return cur.lastrowid or 0


def log_check_finish(log_id: int, total: int, valid: int, removed: int, duration_ms: int) -> None:
    conn().execute(
        """
        UPDATE check_log SET finished_at=?, total=?, valid=?, removed=?, duration_ms=?
        WHERE id=?
        """,
        (int(time.time()), total, valid, removed, duration_ms, log_id),
    )


def recent_checks(limit: int = 20) -> list[dict]:
    rows = conn().execute(
        "SELECT * FROM check_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]
