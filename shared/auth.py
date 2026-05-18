"""Password hashing and Telegram Login Widget verification.

* Passwords use Argon2id via ``argon2-cffi`` - safe modern defaults.
* The Telegram Login Widget signs its payload with HMAC-SHA256 using
  ``sha256(bot_token)`` as key; we verify and reject anything older than
  ``TG_LOGIN_MAX_AGE_SEC``.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from typing import Mapping

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHash, VerificationError

from . import config


_PH = PasswordHasher()

TG_LOGIN_MAX_AGE_SEC = 24 * 3600  # auth_date older than this is rejected

# RFC 5322 simplified - good enough as a sanity check; the canonical
# validation is "the user can verify by clicking a link we emailed".
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------
def hash_password(plain: str) -> str:
    return _PH.hash(plain)


def verify_password(plain: str, hashed: str | None) -> bool:
    if not hashed:
        return False
    try:
        return _PH.verify(hashed, plain)
    except (VerifyMismatchError, InvalidHash, VerificationError):
        return False


def valid_email(s: str) -> bool:
    return bool(_EMAIL_RE.match((s or "").strip()))


def valid_password(s: str) -> tuple[bool, str]:
    s = s or ""
    if len(s) < 8:
        return False, "Пароль должен быть не короче 8 символов"
    if len(s) > 256:
        return False, "Пароль слишком длинный"
    return True, ""


# ---------------------------------------------------------------------------
# Telegram Login Widget verification
# ---------------------------------------------------------------------------
def verify_telegram_login(data: Mapping[str, str]) -> tuple[bool, str, dict]:
    """Verify the payload Telegram's Login Widget posts to our callback.

    Returns ``(ok, error_message, normalized_dict)``.  When ``ok`` is True,
    ``normalized_dict`` contains ``id``, ``first_name``, ``last_name``,
    ``username`` and ``photo_url`` with the correct Python types.
    """
    if not config.TELEGRAM_TOKEN:
        return False, "TELEGRAM_TOKEN is not configured", {}
    received_hash = (data.get("hash") or "").strip()
    if not received_hash:
        return False, "no hash in payload", {}

    # Build the data_check_string: all key=value pairs except ``hash``,
    # sorted alphabetically, joined with newlines.
    pairs = sorted(
        (k, str(v)) for k, v in data.items()
        if k != "hash" and v is not None and v != ""
    )
    data_check_string = "\n".join(f"{k}={v}" for k, v in pairs)
    secret_key = hashlib.sha256(config.TELEGRAM_TOKEN.encode("utf-8")).digest()
    calc = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        return False, "bad hash", {}

    try:
        auth_date = int(data.get("auth_date") or 0)
    except ValueError:
        auth_date = 0
    if auth_date <= 0 or (int(time.time()) - auth_date) > TG_LOGIN_MAX_AGE_SEC:
        return False, "auth_date is too old", {}

    try:
        tg_id = int(data["id"])
    except (KeyError, ValueError, TypeError):
        return False, "no id in payload", {}

    out = {
        "id": tg_id,
        "first_name": (data.get("first_name") or "").strip() or None,
        "last_name": (data.get("last_name") or "").strip() or None,
        "username": (data.get("username") or "").strip() or None,
        "photo_url": (data.get("photo_url") or "").strip() or None,
        "auth_date": auth_date,
    }
    return True, "", out


def telegram_bot_username() -> str | None:
    """Best-effort: return the bot's @username from the env, without an API call.

    Used by templates to render the <script data-telegram-login=...>.
    """
    raw = config.SUPPORT_URL or ""
    # https://t.me/SansaraVPN_bot  ->  SansaraVPN_bot
    m = re.search(r"t\.me/([A-Za-z0-9_]+)", raw)
    return m.group(1) if m else None
