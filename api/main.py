"""FastAPI app: public subscription endpoint + protected admin dashboard."""
from __future__ import annotations

import base64
import secrets
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared import config, db, naming  # noqa: E402
from shared.sni_filter import filter_links  # noqa: E402
from shared.vless import parse_many  # noqa: E402
from shared.xray_check import check_many, prefilter_tcp  # noqa: E402


BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="VPN service", docs_url="/api/docs", redoc_url=None)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

security = HTTPBasic()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _require_admin(creds: HTTPBasicCredentials = Depends(security)) -> str:
    ok_user = secrets.compare_digest(creds.username, config.ADMIN_USERNAME)
    ok_pass = secrets.compare_digest(creds.password, config.ADMIN_PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )
    return creds.username


def _human_dt(ts: int | None) -> str:
    if not ts:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _human_bytes(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    f = float(n)
    for u in units:
        if f < 1024:
            return f"{f:.1f} {u}"
        f /= 1024
    return f"{f:.1f} PB"


templates.env.filters["dt"] = _human_dt
templates.env.filters["bytes"] = _human_bytes


# ---------------------------------------------------------------------------
# Public subscription endpoint
# ---------------------------------------------------------------------------
@app.get("/sub/{token}", response_class=PlainTextResponse)
async def get_subscription(token: str) -> Response:
    user = db.get_user_by_token(token)
    if not user or not user.is_active or user.is_expired:
        raise HTTPException(404, "Subscription not found or expired")

    # Pull only "promoted" configs: passed a full check within the sticky
    # window, met the streak threshold, and below the latency cap. This
    # is the curated pool that we surface to /sub. Everything else stays
    # in the candidate reserve in the DB and keeps being checked.
    max_lat = config.SUB_MAX_LATENCY_MS if config.SUB_MAX_LATENCY_MS > 0 else None
    hard_cap = config.SUB_MAX_PROMOTED if config.SUB_MAX_PROMOTED > 0 else None
    configs = db.list_configs_for_subscription(
        config.SUB_STICKY_WINDOW_SEC,
        max_latency_ms=max_lat,
        min_streak_ok=config.MIN_STREAK_OK,
        ru_sticky_window_sec=config.CHECK_RU_STICKY_WINDOW_SEC,
        limit=hard_cap,
    )
    # Render output: ⚡ТОП-N globally fastest first, then country-grouped
    # rest. Each server appears at most once across the two blocks.
    # ``ru_reachable`` is recomputed here from the persisted timestamp so
    # naming/normalisation can keep RU-reachable servers on top within
    # each block (the SQL ORDER BY already did that for the global list,
    # but normalize_lines re-sorts within country).
    ru_cutoff = int(time.time()) - max(0, config.CHECK_RU_STICKY_WINDOW_SEC)
    items = [
        (
            c.raw, c.host, c.latency_ms,
            bool(c.last_ru_ok_at and c.last_ru_ok_at >= ru_cutoff),
        )
        for c in configs
    ]
    cap = config.SUB_MAX_PER_COUNTRY if config.SUB_MAX_PER_COUNTRY > 0 else None
    top_n = config.SUB_TOP_FASTEST if config.SUB_TOP_FASTEST > 0 else None
    raw_lines = naming.normalize_lines(
        items, per_country_cap=cap, top_n_fastest=top_n,
    )
    # Defensive: drop any blank/whitespace entries and strip per-line - some
    # clients (notably Happ) raise "Неизвестный протокол «»" if the
    # decoded body contains a trailing empty line.
    lines = [l.strip() for l in raw_lines if l and l.strip()]
    body = "\n".join(lines)
    encoded = base64.b64encode(body.encode("utf-8")).decode("ascii")

    expire_unix = user.expires_at or 0
    total_traffic = 0  # we don't enforce traffic — set 0 so clients show ∞
    used_traffic = user.traffic_bytes
    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        # How often the client should re-fetch this subscription (in hours).
        "Profile-Update-Interval": str(config.SUBSCRIPTION_UPDATE_INTERVAL_HOURS),
        # Fixed brand title - clients (Happ etc.) show this as the profile
        # name. Avoid per-user labels here so every subscription shows the
        # service name consistently.
        "Profile-Title": _b64utf8(config.PROFILE_TITLE),
        "Subscription-Userinfo": (
            f"upload=0; download={used_traffic}; total={total_traffic}; expire={expire_unix}"
        ),
    }
    return Response(content=encoded, headers=headers, media_type="text/plain; charset=utf-8")


def _b64utf8(s: str) -> str:
    return "base64:" + base64.b64encode(s.encode("utf-8")).decode("ascii")


@app.get("/sub/{token}/plain", response_class=PlainTextResponse)
async def get_subscription_plain(token: str) -> str:
    """Same content but not base64-encoded - convenient for debugging."""
    user = db.get_user_by_token(token)
    if not user or not user.is_active or user.is_expired:
        raise HTTPException(404, "Subscription not found or expired")
    configs = db.list_configs(valid_only=True)
    return "\n".join(c.raw for c in configs) + "\n"


# ---------------------------------------------------------------------------
# One-tap deep-link redirector
# ---------------------------------------------------------------------------
# Telegram's Bot API does not accept custom URL schemes (e.g. ``happ://``,
# ``v2rayng://``) directly in inline button ``url=`` fields - it rejects them
# with "Unsupported URL protocol". The bot therefore points buttons at this
# HTTPS endpoint, which 302-redirects the user's browser to the real deep
# link, which the mobile OS then hands off to the installed client.
_CLIENT_BUILDERS: dict[str, Any] = {
    "happ": lambda sub_url: "happ://add/"
        + base64.urlsafe_b64encode(sub_url.encode("utf-8")).decode("ascii").rstrip("="),
    "v2rayng": lambda sub_url: "v2rayng://install-sub?url="
        + urllib.parse.quote(sub_url, safe=""),
    "streisand": lambda sub_url: "streisand://import/"
        + urllib.parse.quote(sub_url, safe=""),
    "hiddify": lambda sub_url: "hiddify://import/"
        + urllib.parse.quote(sub_url, safe=""),
}


@app.get("/r/{client}/{token}")
async def redirect_to_client(client: str, token: str) -> RedirectResponse:
    user = db.get_user_by_token(token)
    if not user or not user.is_active or user.is_expired:
        raise HTTPException(404, "Subscription not found or expired")
    builder = _CLIENT_BUILDERS.get(client)
    if not builder:
        raise HTTPException(404, f"Unknown client '{client}'")
    sub_url = f"{config.PUBLIC_BASE_URL.rstrip('/')}/sub/{token}"
    return RedirectResponse(url=builder(sub_url), status_code=302)


# ---------------------------------------------------------------------------
# Public health
# ---------------------------------------------------------------------------
def _sub_stats() -> dict[str, int]:
    """Return ``db.stats()`` with the same filters /sub uses, so the
    admin UI / /health expose the real ``promoted`` and ``candidates``
    pool sizes (not just raw ``is_valid``)."""
    return db.stats(
        sticky_window_sec=config.SUB_STICKY_WINDOW_SEC,
        max_latency_ms=config.SUB_MAX_LATENCY_MS if config.SUB_MAX_LATENCY_MS > 0 else None,
        min_streak_ok=config.MIN_STREAK_OK,
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "stats": _sub_stats()}


# ---------------------------------------------------------------------------
# Public landing page (no auth) -- previously this route returned the admin
# dashboard and so popped a Basic Auth dialog on every visit to the root.
# Now the dashboard lives at /admin (auth-gated) and / is a friendly
# bot/subscription discovery page anyone can hit.
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        "landing.html",
        {
            "request": request,
            "stats": _sub_stats(),
            "public_base": config.PUBLIC_BASE_URL,
            "bot_username": config.BOT_USERNAME,
            "channel_url": config.TELEGRAM_CHANNEL_URL,
        },
    )


# ---------------------------------------------------------------------------
# Admin dashboard (HTML)
# ---------------------------------------------------------------------------
@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request, _: str = Depends(_require_admin)) -> HTMLResponse:
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "stats": _sub_stats(),
            "checks": db.recent_checks(limit=10),
            "public_base": config.PUBLIC_BASE_URL,
        },
    )


@app.get("/admin/users", response_class=HTMLResponse)
async def admin_users(request: Request, _: str = Depends(_require_admin)) -> HTMLResponse:
    return templates.TemplateResponse(
        "users.html",
        {
            "request": request,
            "users": db.list_users(limit=500),
            "public_base": config.PUBLIC_BASE_URL,
            "now": int(time.time()),
        },
    )


@app.post("/admin/users/create")
async def admin_user_create(
    full_name: str = Form(""),
    username: str = Form(""),
    days: int = Form(30),
    _: str = Depends(_require_admin),
) -> RedirectResponse:
    # use a synthetic negative telegram_id so it does not clash with real ones
    synthetic = -int(time.time() * 1000)
    db.get_or_create_user(
        telegram_id=synthetic,
        username=username or None,
        full_name=full_name or "manual",
        days=days,
    )
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{uid}/toggle")
async def admin_user_toggle(uid: int, _: str = Depends(_require_admin)) -> RedirectResponse:
    user = db.get_user_by_id(uid)
    if user:
        db.set_user_active(uid, not user.is_active)
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{uid}/extend")
async def admin_user_extend(
    uid: int,
    days: int = Form(30),
    _: str = Depends(_require_admin),
) -> RedirectResponse:
    db.extend_user(uid, days)
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{uid}/rotate")
async def admin_user_rotate(uid: int, _: str = Depends(_require_admin)) -> RedirectResponse:
    db.rotate_token(uid)
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{uid}/delete")
async def admin_user_delete(uid: int, _: str = Depends(_require_admin)) -> RedirectResponse:
    db.delete_user(uid)
    return RedirectResponse("/admin/users", status_code=303)


@app.get("/admin/configs", response_class=HTMLResponse)
async def admin_configs(
    request: Request,
    q: str = "",
    status: str = "",
    page: int = 1,
    page_size: int = 50,
    _: str = Depends(_require_admin),
) -> HTMLResponse:
    # Defensive int() casts: query params arrive as strings on some
    # ASGI middleware stacks even with `int` type hints, and the template
    # does arithmetic on them.
    page = max(1, int(page))
    page_size = max(10, min(500, int(page_size)))
    rows, total = db.list_configs_filtered(
        q=q or None,
        status=status or None,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    last_page = max(1, (int(total) + page_size - 1) // page_size)
    return templates.TemplateResponse(
        "configs.html",
        {
            "request": request,
            "configs": rows,
            "stats": _sub_stats(),
            "q": q,
            "status": status,
            # NOTE: keyed as ``current_page`` because ``base.html`` does
            # ``{% set page = request.url.path %}`` at template-level, which
            # would otherwise shadow our integer page index with a string
            # URL inside child templates.
            "current_page": int(page),
            "page_size": int(page_size),
            "total": int(total),
            "last_page": int(last_page),
        },
    )


@app.post("/admin/configs/recheck")
async def admin_recheck(_: str = Depends(_require_admin)) -> JSONResponse:
    """Trigger a one-off check pass synchronously (in-process)."""
    from checker.main import run_once  # local import to avoid circular

    result = await run_once()
    return JSONResponse(result)


@app.post("/admin/configs/{cid}/delete")
async def admin_config_delete(cid: int, _: str = Depends(_require_admin)) -> RedirectResponse:
    db.delete_config(cid)
    return RedirectResponse("/admin/configs", status_code=303)


@app.post("/admin/configs/drop")
async def admin_configs_drop(
    target: str = Form("failing"),
    _: str = Depends(_require_admin),
) -> RedirectResponse:
    """Bulk-delete configs by status. ``target`` is one of failing/never_ok/all.

    Wired up to the dropdown in the admin UI. ``all`` is gated by a JS
    ``confirm()`` in the template to avoid finger-fumble disasters.
    """
    db.delete_configs_by_status(target)
    return RedirectResponse("/admin/configs", status_code=303)


@app.post("/admin/configs/upload")
async def admin_configs_upload(
    file: UploadFile = File(...),
    speed_check: bool = Form(False),
    keep_top: int = Form(0),
    _: str = Depends(_require_admin),
) -> JSONResponse:
    """Accept a ``.txt`` of VLESS URIs, validate, and upsert into the DB.

    Pipeline:
      1. Parse every ``vless://...`` line.
      2. URI-level quality filter (SNI sanity, reality has ``pbk``, etc).
      3. TCP probe with the standard 3 s timeout - drops dead hosts.
      4. *Optional* (``speed_check=True``): xray + GET through each
         survivor, sort by measured latency, keep the fastest ``keep_top``
         (``0`` = keep all that pass).
      5. ``upsert_configs`` - new rows enter the DB; ``mark_config_result``
         is called for everything we actually measured so the row is
         immediately promoted instead of waiting another checker cycle.

    Returns a JSON breakdown the admin UI renders inline so the operator
    can see exactly what was rejected and at which stage.
    """
    raw_bytes = await file.read()
    text = raw_bytes.decode("utf-8", errors="ignore")
    links = parse_many(text)
    parsed = len(links)

    accepted, rejected_quality = filter_links(links)

    tcp_alive: list = []
    if accepted:
        tcp_results = await prefilter_tcp(accepted, timeout=3)
        tcp_alive = [l for l, ok, *_ in tcp_results if ok]
    tcp_dead = len(accepted) - len(tcp_alive)

    survivors: list = list(tcp_alive)
    measured_latencies: dict[str, int] = {}
    xray_dead = 0
    if speed_check and tcp_alive:
        xray_results = await check_many(tcp_alive)
        ok_pairs = [(l, lat) for l, ok, lat, _ in xray_results if ok]
        xray_dead = len(tcp_alive) - len(ok_pairs)
        ok_pairs.sort(key=lambda t: t[1])
        if keep_top > 0:
            ok_pairs = ok_pairs[:keep_top]
        survivors = [l for l, _ in ok_pairs]
        measured_latencies = {l.server_key: int(lat * 1000) for l, lat in ok_pairs}

    items = [(l.server_key, l.raw, l.host, l.port, l.remark) for l in survivors]
    inserted = db.upsert_configs(items)
    for sk, lat_ms in measured_latencies.items():
        db.mark_config_result(sk, True, lat_ms)

    return JSONResponse(
        {
            "filename": file.filename or "upload.txt",
            "parsed": parsed,
            "rejected_quality": rejected_quality,
            "rejected_quality_total": sum(rejected_quality.values()),
            "tcp_alive": len(tcp_alive),
            "tcp_dead": tcp_dead,
            "speed_check": speed_check,
            "xray_dead": xray_dead,
            "inserted_or_updated": inserted,
            "added_to_db": len(survivors),
        }
    )


@app.get("/admin/api/stats")
async def admin_api_stats(_: str = Depends(_require_admin)) -> JSONResponse:
    return JSONResponse({"stats": _sub_stats(), "checks": db.recent_checks(5)})
