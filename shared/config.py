"""Centralised configuration loaded from environment variables / .env file."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env from project root if present.
_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_ROOT / ".env")


def _env(key: str, default: str | None = None, *, required: bool = False) -> str:
    val = os.getenv(key, default)
    if required and not val:
        raise RuntimeError(f"Environment variable {key} is required but not set")
    return val or ""


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
ROOT_DIR = _ROOT
DATA_DIR = Path(_env("DATA_DIR", str(_ROOT / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(_env("DB_PATH", str(DATA_DIR / "vpn.db")))

XRAY_BIN = Path(_env("XRAY_BIN", str(_ROOT / "xray-bin" / "xray")))

# ---------------------------------------------------------------------------
# Source list of VLESS URIs.
#
# ``SOURCE_URLS`` is the canonical setting: a comma-separated list of
# upstream subscription URLs. Each one is fetched, parsed, quality-
# filtered (see ``shared.sni_filter``) and upserted into the local DB on
# every importer iteration. ``SOURCE_URL`` is kept for backward
# compatibility with the original single-URL deployment.
# ---------------------------------------------------------------------------
_DEFAULT_SOURCES = (
    "https://raw.githubusercontent.com/zieng2/wl/main/vless_lite.txt,"
    "https://raw.githubusercontent.com/AvenCores/goida-vpn-configs/refs/heads/main/githubmirror/26.txt"
)
_legacy_source = _env("SOURCE_URL", "")
_multi_sources = _env("SOURCE_URLS", _DEFAULT_SOURCES if not _legacy_source else "")
if _multi_sources:
    SOURCE_URLS = [u.strip() for u in _multi_sources.split(",") if u.strip()]
elif _legacy_source:
    SOURCE_URLS = [_legacy_source]
else:
    SOURCE_URLS = []
# Legacy single-URL attribute, kept so any external code that still reads
# ``config.SOURCE_URL`` keeps working. Always equal to the first entry.
SOURCE_URL = SOURCE_URLS[0] if SOURCE_URLS else ""

# Master switch for the URI-level quality filter. Set to ``0`` to disable
# (every URI flows through to the xray check, like before this feature
# landed). Default on - source lists are mostly junk without it.
ENABLE_QUALITY_FILTER = _env_int("ENABLE_QUALITY_FILTER", 1) == 1

# ---------------------------------------------------------------------------
# Checker
# ---------------------------------------------------------------------------
CHECK_TARGET = _env("CHECK_TARGET", "https://www.gstatic.com/generate_204")
# Full xray + GET check: heavy, run every ``CHECK_INTERVAL_SEC`` seconds.
CHECK_INTERVAL_SEC = _env_int("CHECK_INTERVAL_SEC", 300)  # 5 minutes
# Fast TCP-only sweep: cheap, runs every ``TCP_CHECK_INTERVAL_SEC`` seconds
# and removes dead servers quickly without firing up xray. It does NOT mark
# servers as valid on its own - that still requires the full check.
TCP_CHECK_INTERVAL_SEC = _env_int("TCP_CHECK_INTERVAL_SEC", 60)  # 1 minute
# xray+GET timeout. Anything that needs more than this to return a 24-byte
# generate_204 response is too slow to be useful and gets rejected.
# (Previously 10s; that let through borderline-unusable servers.)
CHECK_TIMEOUT_SEC = _env_int("CHECK_TIMEOUT_SEC", 6)
# Throughput probe: after generate_204 succeeds we GET a 256 KB payload
# through the same tunnel and reject the server if it sustains less than
# ``CHECK_MIN_KBPS``. This is what catches "answers ping but loads pages
# at 5 KB/s" servers that previously passed the cheap check.
# Set CHECK_MIN_KBPS=0 to skip the throughput probe entirely.
CHECK_THROUGHPUT_URL = _env(
    "CHECK_THROUGHPUT_URL",
    "https://speed.cloudflare.com/__down?bytes=131072",
)
CHECK_THROUGHPUT_TIMEOUT_SEC = _env_int("CHECK_THROUGHPUT_TIMEOUT_SEC", 8)
CHECK_MIN_KBPS = _env_int("CHECK_MIN_KBPS", 64)
CHECK_TCP_TIMEOUT_SEC = _env_int("CHECK_TCP_TIMEOUT_SEC", 3)
# Lower concurrency: the 1-CPU VPS contends badly with many xray processes
# in parallel, which adds artificial latency and produces false negatives.
CHECK_CONCURRENCY = _env_int("CHECK_CONCURRENCY", 8)
CHECK_PORT_BASE = _env_int("CHECK_PORT_BASE", 21080)
MAX_FAILS_BEFORE_DROP = _env_int("MAX_FAILS_BEFORE_DROP", 3)
# Russian residential SOCKS5 proxy used as a *secondary* reachability
# probe: after the main xray+GET check, we additionally TCP-CONNECT to
# the server through this proxy. A successful CONNECT means the endpoint
# is reachable from a RU IP - servers that pass this probe are ranked
# ABOVE servers reachable only from our German VPS, since they are far
# more likely to actually work for end users on Russian ISPs/mobile
# networks. Leave ``CHECK_RU_PROXY_HOST`` empty to disable the probe.
CHECK_RU_PROXY_HOST = _env("CHECK_RU_PROXY_HOST", "")
CHECK_RU_PROXY_PORT = _env_int("CHECK_RU_PROXY_PORT", 0)
CHECK_RU_PROXY_USER = _env("CHECK_RU_PROXY_USER", "")
CHECK_RU_PROXY_PASS = _env("CHECK_RU_PROXY_PASS", "")
CHECK_RU_PROXY_TIMEOUT_SEC = _env_int("CHECK_RU_PROXY_TIMEOUT_SEC", 5)
CHECK_RU_PROXY_CONCURRENCY = _env_int("CHECK_RU_PROXY_CONCURRENCY", 50)
# RU-reachability window: a server is "ru_reachable" if it passed the
# RU-proxy probe at least once within the last N seconds. Slightly
# longer than the main sticky window so a transient proxy hiccup
# doesn't drop the whole pool out of priority sort.
CHECK_RU_STICKY_WINDOW_SEC = _env_int("CHECK_RU_STICKY_WINDOW_SEC", 7200)  # 2 hours
SUBSCRIPTION_UPDATE_INTERVAL_HOURS = _env_int("SUBSCRIPTION_UPDATE_INTERVAL_HOURS", 1)
# Subscription stickiness: keep serving a config if it passed at least once
# within this window, even if the most recent check timed out. Smooths
# over transient checker hiccups so the user's Happ list doesn't churn.
SUB_STICKY_WINDOW_SEC = _env_int("SUB_STICKY_WINDOW_SEC", 3600)  # 1 hour
# Drop servers from the subscription whose last measured latency was
# above this threshold. Tightened from 2500 ms: anything above ~1.2 s on
# a small GET is borderline unusable for browsing on mobile, even if it
# eventually answers. Set to 0 to disable the filter.
SUB_MAX_LATENCY_MS = _env_int("SUB_MAX_LATENCY_MS", 1200)
# Cap how many servers per country end up in the subscription. The fastest
# ``N`` are kept and slower duplicates are dropped. Set to 0 to disable.
SUB_MAX_PER_COUNTRY = _env_int("SUB_MAX_PER_COUNTRY", 30)
# Hard cap on the total number of servers in the subscription ("promoted
# pool"). Everything beyond this stays in the candidate pool, gets
# checked every cycle, and is promoted only if its streak overtakes a
# slower row.
SUB_MAX_PROMOTED = _env_int("SUB_MAX_PROMOTED", 200)
# Minimum consecutive successful checks before a server is allowed into
# the promoted pool. Bumped from 1 to 3: "passed three cycles in a row"
# weeds out flaky servers that answer once then drop out. With a 5-minute
# cycle that's ~15 minutes of sustained reachability before promotion.
MIN_STREAK_OK = _env_int("MIN_STREAK_OK", 3)
# Pull the top-N globally fastest servers out of the country block and
# put them at the top of the subscription as an "⚡ ТОП" list. Set to 0
# to skip the top block entirely.
SUB_TOP_FASTEST = _env_int("SUB_TOP_FASTEST", 20)
# Display name (Profile-Title) that subscription clients (Happ etc.) show
# above the server list. Constant across users so every subscription is
# branded with the same service name.
PROFILE_TITLE = _env("PROFILE_TITLE", "Sansara VPN")

# ---------------------------------------------------------------------------
# API / Admin
# ---------------------------------------------------------------------------
API_HOST = _env("API_HOST", "0.0.0.0")
API_PORT = _env_int("API_PORT", 8080)
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL", f"http://localhost:{API_PORT}")
ADMIN_USERNAME = _env("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = _env("ADMIN_PASSWORD", "admin")
SECRET_KEY = _env("SECRET_KEY", "change-me-please-this-is-not-secure")

# ---------------------------------------------------------------------------
# Telegram bot
# ---------------------------------------------------------------------------
TELEGRAM_TOKEN = _env("TELEGRAM_TOKEN", "")
TELEGRAM_ADMINS = [
    int(x.strip()) for x in _env("TELEGRAM_ADMINS", "").split(",") if x.strip().lstrip("-").isdigit()
]
SUBSCRIPTION_DAYS_DEFAULT = _env_int("SUBSCRIPTION_DAYS_DEFAULT", 30)
SUB_PATH = _env("SUB_PATH", "/sub")  # base path for subscription URL

# Bot username (without @). Surfaced on the public landing page as a Telegram
# deep-link. Optional — landing page falls back to "go to /admin" if empty.
BOT_USERNAME = _env("BOT_USERNAME", "").lstrip("@")

# Optional: gate the bot behind a public Telegram channel.
# Set both to "" to disable the gate. To enable, the bot itself must be an
# administrator of the channel - otherwise ``get_chat_member`` will fail and
# the bot will fall back to letting users through.
TELEGRAM_REQUIRED_CHANNEL = _env("TELEGRAM_REQUIRED_CHANNEL", "")  # e.g. "@sansara_vpn"
TELEGRAM_CHANNEL_URL = _env("TELEGRAM_CHANNEL_URL", "")  # e.g. "https://t.me/sansara_vpn"
