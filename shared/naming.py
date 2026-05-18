"""Subscription remark normalization.

Rewrites every config's ``#fragment`` (display label) to a clean
``<flag> <country-ru>`` form (with ``№N`` suffix for duplicates) and
sorts the whole list by country, so each subscription refresh produces
a consistent, country-grouped result.

No WIFI/LTE labels — just the country.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import urllib.parse
from dataclasses import dataclass
from typing import Any

_log = logging.getLogger("naming")


# Country (russian) -> emoji flag.
FLAG_BY_COUNTRY: dict[str, str] = {
    "Австралия": "🇦🇺",
    "Австрия": "🇦🇹",
    "Азербайджан": "🇦🇿",
    "Антарктида": "🇦🇶",
    "Армения": "🇦🇲",
    "Беларусь": "🇧🇾",
    "Бельгия": "🇧🇪",
    "Болгария": "🇧🇬",
    "Бразилия": "🇧🇷",
    "Великобритания": "🇬🇧",
    "Венгрия": "🇭🇺",
    "Вьетнам": "🇻🇳",
    "Германия": "🇩🇪",
    "Гонконг": "🇭🇰",
    "Греция": "🇬🇷",
    "Грузия": "🇬🇪",
    "Дания": "🇩🇰",
    "Европа": "🇪🇺",
    "Израиль": "🇮🇱",
    "Индия": "🇮🇳",
    "Индонезия": "🇮🇩",
    "Иран": "🇮🇷",
    "Ирландия": "🇮🇪",
    "Исландия": "🇮🇸",
    "Испания": "🇪🇸",
    "Италия": "🇮🇹",
    "Казахстан": "🇰🇿",
    "Канада": "🇨🇦",
    "Кипр": "🇨🇾",
    "Китай": "🇨🇳",
    "Корея": "🇰🇷",
    "Латвия": "🇱🇻",
    "Литва": "🇱🇹",
    "Малайзия": "🇲🇾",
    "Мексика": "🇲🇽",
    "Молдова": "🇲🇩",
    "Нидерланды": "🇳🇱",
    "Новая Зеландия": "🇳🇿",
    "Норвегия": "🇳🇴",
    "Парагвай": "🇵🇾",
    "Перу": "🇵🇪",
    "Филиппины": "🇵🇭",
    "Чили": "🇨🇱",
    "Аргентина": "🇦🇷",
    "Колумбия": "🇨🇴",
    "Венесуэла": "🇻🇪",
    "Эквадор": "🇪🇨",
    "Уругвай": "🇺🇾",
    "Боливия": "🇧🇴",
    "Коста-Рика": "🇨🇷",
    "Пакистан": "🇵🇰",
    "Бангладеш": "🇧🇩",
    "Шри-Ланка": "🇱🇰",
    "Кения": "🇰🇪",
    "Египет": "🇪🇬",
    "Нигерия": "🇳🇬",
    "Марокко": "🇲🇦",
    "Алжир": "🇩🇿",
    "ОАЭ": "🇦🇪",
    "Польша": "🇵🇱",
    "Португалия": "🇵🇹",
    "Россия": "🇷🇺",
    "Румыния": "🇷🇴",
    "Сербия": "🇷🇸",
    "Сингапур": "🇸🇬",
    "Словакия": "🇸🇰",
    "Словения": "🇸🇮",
    "США": "🇺🇸",
    "Таиланд": "🇹🇭",
    "Тайвань": "🇹🇼",
    "Турция": "🇹🇷",
    "Узбекистан": "🇺🇿",
    "Украина": "🇺🇦",
    "Финляндия": "🇫🇮",
    "Франция": "🇫🇷",
    "Хорватия": "🇭🇷",
    "Чехия": "🇨🇿",
    "Швейцария": "🇨🇭",
    "Швеция": "🇸🇪",
    "Эстония": "🇪🇪",
    "ЮАР": "🇿🇦",
    "Япония": "🇯🇵",
}

COUNTRY_BY_FLAG: dict[str, str] = {flag: country for country, flag in FLAG_BY_COUNTRY.items()}


# ---------------------------------------------------------------------------
# Country priority tiers.
#
# Servers in lower-numbered tiers always come before higher ones in /sub,
# regardless of latency: the audience is in Russia, so an RU/СНГ endpoint
# at 600ms is more useful to them than a German one at 80ms (less likely
# to be blocked by their ISP, faster real throughput, lower censorship
# risk). Within a tier we still sort RU-reachable first, then by latency.
#
#   0  – РФ + СНГ     : home turf, top priority
#   1  – США / Румыния / Эстония : asked-for "second tier"
#   2  – Европа        : everything else in EU/EEA/UK
#   3  – Остальное      : Asia / Americas / Africa / Oceania
#  99  – unknown country (kept at the bottom alongside unmapped flags)
TIER_BY_COUNTRY: dict[str, int] = {
    # Tier 0: РФ + СНГ (Commonwealth of Independent States, broadly).
    "Россия":     0,
    "Беларусь":   0,
    "Казахстан":  0,
    "Украина":    0,
    "Армения":    0,
    "Азербайджан": 0,
    "Молдова":    0,
    "Узбекистан": 0,
    "Грузия":     0,
    # Tier 1: explicitly asked-for next-priority block.
    "США":         1,
    "Румыния":     1,
    "Эстония":     1,
    # Tier 2: rest of Europe.
    "Австрия":     2,
    "Бельгия":     2,
    "Болгария":   2,
    "Великобритания": 2,
    "Венгрия":     2,
    "Германия":    2,
    "Греция":      2,
    "Дания":       2,
    "Европа":      2,
    "Ирландия":    2,
    "Исландия":    2,
    "Испания":     2,
    "Италия":      2,
    "Кипр":        2,
    "Латвия":      2,
    "Литва":       2,
    "Нидерланды":  2,
    "Норвегия":    2,
    "Польша":      2,
    "Португалия":  2,
    "Сербия":      2,
    "Словакия":    2,
    "Словения":    2,
    "Финляндия":   2,
    "Франция":     2,
    "Хорватия":    2,
    "Чехия":       2,
    "Швейцария":   2,
    "Швеция":      2,
    # Tier 3: остальной мир — всё под флагом, не входящее в вышестоящие корзины.
    "Австралия":   3,
    "Антарктида":  3,
    "Бразилия":    3,
    "Вьетнам":     3,
    "Гонконг":     3,
    "Израиль":     3,
    "Индия":       3,
    "Индонезия":   3,
    "Иран":        3,
    "Канада":      3,
    "Китай":       3,
    "Корея":       3,
    "Малайзия":    3,
    "Мексика":     3,
    "Новая Зеландия": 3,
    "ОАЭ":         3,
    "Сингапур":    3,
    "Таиланд":     3,
    "Тайвань":      3,
    "Турция":      3,
    "ЮАР":         3,
    "Япония":       3,
    "Аргентина":   3,
    "Бангладеш":   3,
    "Боливия":     3,
    "Венесуэла":   3,
    "Египет":      3,
    "Кения":       3,
    "Колумбия":    3,
    "Коста-Рика":  3,
    "Марокко":     3,
    "Нигерия":     3,
    "Пакистан":    3,
    "Парагвай":    3,
    "Перу":        3,
    "Уругвай":     3,
    "Филиппины":   3,
    "Чили":        3,
    "Шри-Ланка":   3,
    "Эквадор":     3,
    "Алжир":       3,
}


# ---------------------------------------------------------------------------
# ISO 3166 alpha-2 -> russian country name (must match a key in
# FLAG_BY_COUNTRY so the country survives the rest of the pipeline).
#
# This is used as a final fallback when the upstream label has no flag
# / country hint at all ("TCP, VK [V.O.I.D]", "0080 - Универсальный",
# etc.) — we geolocate the host's IP via the bundled DB-IP database
# ("IP Geolocation by DB-IP", CC-BY 4.0) and translate the resulting
# ISO code into our russian name.
# ---------------------------------------------------------------------------
ISO_TO_RU: dict[str, str] = {
    "AU": "Австралия", "AT": "Австрия", "AZ": "Азербайджан",
    "AQ": "Антарктида", "AM": "Армения", "BY": "Беларусь",
    "BE": "Бельгия", "BG": "Болгария", "BR": "Бразилия",
    "GB": "Великобритания", "HU": "Венгрия", "VN": "Вьетнам",
    "DE": "Германия", "HK": "Гонконг", "GR": "Греция",
    "GE": "Грузия", "DK": "Дания", "IL": "Израиль",
    "IN": "Индия", "ID": "Индонезия", "IR": "Иран",
    "IE": "Ирландия", "IS": "Исландия", "ES": "Испания",
    "IT": "Италия", "KZ": "Казахстан", "CA": "Канада",
    "CY": "Кипр", "CN": "Китай",
    "KR": "Корея", "KP": "Корея",
    "LV": "Латвия", "LT": "Литва", "MY": "Малайзия",
    "MX": "Мексика", "MD": "Молдова", "NL": "Нидерланды",
    "NZ": "Новая Зеландия",
    "NO": "Норвегия", "AE": "ОАЭ", "PL": "Польша",
    "PT": "Португалия", "RU": "Россия", "RO": "Румыния",
    "RS": "Сербия", "SG": "Сингапур", "SK": "Словакия",
    "SI": "Словения", "US": "США", "TH": "Таиланд",
    "TW": "Тайвань", "TR": "Турция", "UZ": "Узбекистан",
    "UA": "Украина", "FI": "Финляндия", "FR": "Франция",
    "HR": "Хорватия", "CZ": "Чехия", "CH": "Швейцария",
    "SE": "Швеция", "EE": "Эстония", "ZA": "ЮАР", "JP": "Япония",
    # Тier 3 extensions populated alongside FLAG_BY_COUNTRY above.
    "AR": "Аргентина", "BD": "Бангладеш", "BO": "Боливия",
    "VE": "Венесуэла", "EG": "Египет", "KE": "Кения",
    "CO": "Колумбия", "CR": "Коста-Рика", "MA": "Марокко",
    "NG": "Нигерия", "PK": "Пакистан", "PY": "Парагвай",
    "PE": "Перу", "UY": "Уругвай", "PH": "Филиппины",
    "CL": "Чили", "LK": "Шри-Ланка", "EC": "Эквадор",
    "DZ": "Алжир",
}


def _tier(country: str) -> int:
    """Return the priority tier for ``country`` (lower = closer to the top).

    Returns ``99`` for an empty / unknown country so it sorts below every
    known tier without colliding with them.
    """
    return TIER_BY_COUNTRY.get(country, 99)


# Substring hints inside the display name. Order matters — first match wins.
TEXT_HINTS: list[tuple[str, str]] = [
    ("нидерланд", "Нидерланды"),
    ("netherlands", "Нидерланды"),
    ("holland", "Нидерланды"),
    ("the netherlands", "Нидерланды"),
    ("герман", "Германия"),
    ("germany", "Германия"),
    ("польш", "Польша"),
    ("poland", "Польша"),
    ("казахстан", "Казахстан"),
    ("kazakhstan", "Казахстан"),
    ("австри", "Австрия"),
    ("austria", "Австрия"),
    ("великобрит", "Великобритания"),
    ("лондон", "Великобритания"),
    ("london", "Великобритания"),
    ("great britain", "Великобритания"),
    ("united kingdom", "Великобритания"),
    ("england", "Великобритания"),
    ("латви", "Латвия"),
    ("latvia", "Латвия"),
    ("швец", "Швеция"),
    ("sweden", "Швеция"),
    ("швейцар", "Швейцария"),
    ("switzerland", "Швейцария"),
    ("финлянд", "Финляндия"),
    ("finland", "Финляндия"),
    ("индия", "Индия"),
    ("india", "Индия"),
    ("сша", "США"),
    ("usa", "США"),
    ("united states", "США"),
    ("япон", "Япония"),
    ("japan", "Япония"),
    ("литв", "Литва"),
    ("lithuania", "Литва"),
    ("франц", "Франция"),
    ("france", "Франция"),
    ("эстон", "Эстония"),
    ("estonia", "Эстония"),
    ("росси", "Россия"),
    ("russia", "Россия"),
    ("китай", "Китай"),
    ("china", "Китай"),
    ("гонконг", "Гонконг"),
    ("hong kong", "Гонконг"),
    ("антарктид", "Антарктида"),
    ("норвег", "Норвегия"),
    ("norway", "Норвегия"),
    ("итал", "Италия"),
    ("italy", "Италия"),
    ("хорват", "Хорватия"),
    ("croatia", "Хорватия"),
    ("чех", "Чехия"),
    ("czech", "Чехия"),
    ("ирланд", "Ирландия"),
    ("ireland", "Ирландия"),
    ("исланд", "Исландия"),
    ("iceland", "Исландия"),
    ("new zealand", "Новая Зеландия"),
    ("новая зелан", "Новая Зеландия"),
    ("polsha", "Польша"),
    ("belg", "Бельгия"),
    ("бельг", "Бельгия"),
    ("bulgar", "Болгария"),
    ("болгар", "Болгария"),
    ("turkey", "Турция"),
    ("türkiye", "Турция"),
    ("turkiye", "Турция"),
    ("турц", "Турция"),
    ("brazil", "Бразилия"),
    ("бразил", "Бразилия"),
    ("canada", "Канада"),
    ("канада", "Канада"),
    ("singapore", "Сингапур"),
    ("сингапур", "Сингапур"),
    ("australia", "Австралия"),
    ("австрал", "Австралия"),
    ("south africa", "ЮАР"),
    ("юар", "ЮАР"),
    ("европ", "Европа"),
    ("europe", "Европа"),
    ("румын", "Румыния"),
    ("romania", "Румыния"),
    ("молдов", "Молдова"),
    ("moldova", "Молдова"),
    ("украин", "Украина"),
    ("ukraine", "Украина"),
    ("беларус", "Беларусь"),
    ("belarus", "Беларусь"),
    ("грузи", "Грузия"),
    ("georgia", "Грузия"),
    ("армен", "Армения"),
    ("armenia", "Армения"),
    ("азербайджан", "Азербайджан"),
    ("azerbaijan", "Азербайджан"),
    ("узбекистан", "Узбекистан"),
    ("uzbekistan", "Узбекистан"),
    ("корея", "Корея"),
    ("korea", "Корея"),
    ("тайван", "Тайвань"),
    ("taiwan", "Тайвань"),
    ("вьетнам", "Вьетнам"),
    ("vietnam", "Вьетнам"),
    ("таиланд", "Таиланд"),
    ("thailand", "Таиланд"),
    ("индонез", "Индонезия"),
    ("indonesia", "Индонезия"),
    ("малайз", "Малайзия"),
    ("malaysia", "Малайзия"),
    ("израил", "Израиль"),
    ("israel", "Израиль"),
    ("иран", "Иран"),
    ("iran", "Иран"),
    ("оаэ", "ОАЭ"),
    ("uae", "ОАЭ"),
    ("emirates", "ОАЭ"),
    ("испан", "Испания"),
    ("spain", "Испания"),
    ("португал", "Португалия"),
    ("portugal", "Португалия"),
    ("грец", "Греция"),
    ("greece", "Греция"),
    ("кипр", "Кипр"),
    ("cyprus", "Кипр"),
    ("вeнгр", "Венгрия"),
    ("венгр", "Венгрия"),
    ("hungary", "Венгрия"),
    ("серб", "Сербия"),
    ("serbia", "Сербия"),
    ("словак", "Словакия"),
    ("slovakia", "Словакия"),
    ("словен", "Словения"),
    ("slovenia", "Словения"),
    ("мексик", "Мексика"),
    ("mexico", "Мексика"),
    ("дани", "Дания"),
    ("denmark", "Дания"),
]


# Hostname hints (matched at word boundaries inside hostname).
HOST_HINTS: list[tuple[str, str]] = [
    ("usa", "США"),
    ("us", "США"),
    ("nl", "Нидерланды"),
    ("de", "Германия"),
    ("fi", "Финляндия"),
    ("riga", "Латвия"),
    ("lv", "Латвия"),
    ("swe", "Швеция"),
    ("se", "Швеция"),
    ("uk", "Великобритания"),
    ("gb", "Великобритания"),
    ("kz", "Казахстан"),
    ("ru", "Россия"),
    ("fr", "Франция"),
    ("at", "Австрия"),
    ("ch", "Швейцария"),
    ("pl", "Польша"),
    ("tr", "Турция"),
    ("jp", "Япония"),
    ("hk", "Гонконг"),
    ("sg", "Сингапур"),
    ("ca", "Канада"),
    ("br", "Бразилия"),
    ("au", "Австралия"),
    ("is", "Исландия"),
    ("no", "Норвегия"),
    ("nz", "Новая Зеландия"),
    ("polsha", "Польша"),
    ("lt", "Литва"),
    ("ee", "Эстония"),
    ("cz", "Чехия"),
    ("bg", "Болгария"),
    ("it", "Италия"),
    ("ie", "Ирландия"),
    ("be", "Бельгия"),
]


_FRAGMENT_RE = re.compile(r"#([^#]*)$")


def _fix_mojibake(value: str) -> str:
    """Some upstream lists arrive double-encoded — recover original UTF-8."""
    if "ðŸ" in value or "Ð" in value:
        try:
            return value.encode("latin1").decode("utf-8")
        except UnicodeError:
            return value
    return value


def _flag_in(value: str) -> str:
    for index in range(len(value) - 1):
        pair = value[index : index + 2]
        if pair in COUNTRY_BY_FLAG:
            return COUNTRY_BY_FLAG[pair]
    return ""


def _from_text_hints(value: str) -> str:
    lower = value.lower()
    for hint, country in TEXT_HINTS:
        if hint in lower:
            return country
    return ""


def _from_host_hints(host: str) -> str:
    host = (host or "").lower()
    if not host:
        return ""
    for hint, country in HOST_HINTS:
        if re.search(r"(^|[.-])" + re.escape(hint) + r"($|[.-]|\d)", host):
            return country
    if "openbypass" in host:
        return "США"
    return ""


# ---------------------------------------------------------------------------
# IP-geolocation fallback ("IP Geolocation by DB-IP", CC-BY 4.0).
#
# The label / host string-matching pipeline above gets us most of the way,
# but some upstream lists ship labels like ``TCP, VK [V.O.I.D]`` or
# ``0080 - Универсальный | 20daluan.eu | @CID_VPN`` where the country is
# completely unguessable from text alone. For those, we look up the
# server's IP in a bundled DB-IP country database, then translate the
# resulting ISO code into a russian country name via ``ISO_TO_RU``.
#
# The reader is loaded lazily on first use so the rest of the module
# stays importable even when the mmdb file is missing (dev / CI).
# Hostnames that are not raw IPv4/IPv6 are resolved once and cached in
# process for the lifetime of the worker.
# ---------------------------------------------------------------------------
_MMDB_READER: Any = None
_MMDB_INIT_DONE: bool = False
_DNS_CACHE: dict[str, str] = {}
_IP_GEO_CACHE: dict[str, str] = {}

# Defensive cap so a misconfigured DNS resolver can't stall the API for
# minutes per /sub request. Each unique hostname is only ever resolved
# once, but the first lookup is still bounded.
_DNS_TIMEOUT_SEC = 2.0


def _get_mmdb_reader() -> Any:
    """Lazy-init a maxminddb reader against the bundled DB-IP database."""
    global _MMDB_READER, _MMDB_INIT_DONE
    if _MMDB_INIT_DONE:
        return _MMDB_READER
    _MMDB_INIT_DONE = True
    path = os.environ.get("DBIP_MMDB_PATH", "/app/dbip-country-lite.mmdb")
    try:
        import maxminddb  # type: ignore
    except ImportError as exc:
        _log.info("maxminddb not installed, IP geolocation disabled: %s", exc)
        return None
    try:
        _MMDB_READER = maxminddb.open_database(path)
        _log.info("loaded DB-IP country mmdb from %s", path)
    except (FileNotFoundError, OSError) as exc:
        _log.warning("DB-IP mmdb unavailable at %s: %s", path, exc)
        _MMDB_READER = None
    return _MMDB_READER


def _resolve_to_ip(host: str) -> str:
    """Return the first IPv4/IPv6 address for ``host`` (or ``host`` itself
    if it's already a literal IP). Cached and bounded by ``_DNS_TIMEOUT_SEC``
    for the first lookup of each unique hostname.
    """
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    cached = _DNS_CACHE.get(host)
    if cached is not None:
        return cached
    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(_DNS_TIMEOUT_SEC)
    try:
        info = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        ip = info[0][4][0] if info else ""
    except (socket.gaierror, OSError, UnicodeError):
        ip = ""
    finally:
        socket.setdefaulttimeout(old_timeout)
    _DNS_CACHE[host] = ip
    return ip


def _from_ip_geo(host: str) -> str:
    """Final fallback: country inferred from the host's IP via DB-IP.

    Returns ``""`` if the lookup fails or the resulting ISO code isn't
    one of the countries we have a flag for (so the entry stays in the
    "unknown" tail rather than getting a half-broken label).
    """
    if not host:
        return ""
    cached = _IP_GEO_CACHE.get(host)
    if cached is not None:
        return cached
    reader = _get_mmdb_reader()
    if reader is None:
        _IP_GEO_CACHE[host] = ""
        return ""
    ip = _resolve_to_ip(host)
    if not ip:
        _IP_GEO_CACHE[host] = ""
        return ""
    try:
        info = reader.get(ip)
    except (ValueError, OSError) as exc:
        _log.debug("mmdb lookup failed for %s (%s): %s", host, ip, exc)
        _IP_GEO_CACHE[host] = ""
        return ""
    if not info:
        _IP_GEO_CACHE[host] = ""
        return ""
    iso = (info.get("country") or {}).get("iso_code") or ""
    country = ISO_TO_RU.get(iso, "")
    _IP_GEO_CACHE[host] = country
    return country


def infer_country(name: str, host: str = "") -> str:
    """Return russian country name for the given display name + host, or "".

    Resolution chain (first non-empty wins):
      1. Flag emoji embedded in the label (e.g. ``🇩🇪 Frankfurt``).
      2. Substring text hints inside the label (``germany``, ``герман``).
      3. Substring host hints (``-de-``, ``de.``, ``openbypass`` → US).
      4. IP geolocation against the bundled DB-IP database.
    """
    fixed = _fix_mojibake(name or "")
    return (
        _flag_in(fixed)
        or _from_text_hints(fixed)
        or _from_host_hints(host)
        or _from_ip_geo(host)
    )


@dataclass(slots=True)
class _Entry:
    raw: str          # full vless URI (will be rebuilt with new fragment)
    prefix: str       # everything up to and including the '#'
    host: str
    original_name: str
    country: str
    tier: int         # priority tier; see TIER_BY_COUNTRY (0=top)
    latency_ms: int | None  # most recent measured latency; None = untested
    ru_reachable: bool      # True if reachable from the RU residential proxy
    order: int        # original position, used as stable tiebreaker


def _split(raw: str) -> tuple[str, str]:
    """Split ``vless://...#fragment`` into ``("vless://...#", "fragment")``.

    Returns ``(raw, "")`` if no fragment is present.
    """
    idx = raw.rfind("#")
    if idx < 0:
        return raw, ""
    return raw[: idx + 1], _fix_mojibake(urllib.parse.unquote(raw[idx + 1 :]))


def normalize_lines(
    items,
    per_country_cap: int | None = None,
    top_n_fastest: int | None = None,
) -> list[str]:
    """Rename and sort ``(raw_vless_uri, host, latency_ms[, ru_reachable])``
    tuples.

    Output ordering:

    1. Optional global "⚡ ТОП" block: the ``top_n_fastest`` entries
       ranked **(ru_reachable first, then fastest)** across all
       countries. Servers reachable through the RU residential proxy
       come before those that aren't, because they are far more likely
       to actually work for end users on Russian ISPs. Each gets a
       name like ``⚡№1 · 🇩🇪 Германия``. These entries are removed from
       the country block below so every physical server appears once.
    2. Country block: remaining entries grouped by country (alphabetical
       by russian name). Within a country, sort by
       ``(ru_reachable first, then latency_ms ascending)``. Numbering
       within each country follows the resulting order:
       ``🇩🇪 Германия №1`` is the highest-priority German server
       outside the top-N block.
    3. Stable on original input order as the final tiebreaker.

    ``per_country_cap``: keep only the top ``N`` per country (applies
    to the country block only; the top-N block is unaffected). Pass
    ``None`` for no cap.

    Entries whose country we cannot infer keep their original fragment
    and are appended at the end, preserving their relative input order.
    """
    entries: list[_Entry] = []
    for order, item in enumerate(items):
        # Accept 2-/3-/4-tuples: (raw, host)[, latency_ms][, ru_reachable].
        latency_ms: int | None = None
        ru_reachable: bool = False
        if len(item) == 2:
            raw, host = item  # type: ignore[misc]
        elif len(item) == 3:
            raw, host, latency_ms = item  # type: ignore[misc]
        else:
            raw, host, latency_ms, ru_reachable = item  # type: ignore[misc]
        raw = (raw or "").strip()
        if not raw:
            continue
        prefix, name = _split(raw)
        country = infer_country(name, host or "")
        entries.append(_Entry(
            raw=raw, prefix=prefix, host=host or "",
            original_name=name, country=country,
            tier=_tier(country),
            latency_ms=latency_ms, ru_reachable=bool(ru_reachable),
            order=order,
        ))

    # Count duplicates per country so we know whether to append ``№N``.
    counts: dict[str, int] = {}
    for e in entries:
        if e.country:
            counts[e.country] = counts.get(e.country, 0) + 1

    known = [e for e in entries if e.country]
    unknown = [e for e in entries if not e.country]

    out: list[str] = []

    # ------------------------------------------------------------------
    # Stage 1: pull off the top-N globally fastest entries (only those
    # with a measured latency) and emit them as an "⚡ ТОП" block first.
    # ------------------------------------------------------------------
    top_ids: set[int] = set()
    if top_n_fastest is not None and top_n_fastest > 0:
        timed = [e for e in known if e.latency_ms is not None]
        # Tier first (РФ/СНГ always on top of the top block, then США/РО/ЭЕ,
        # then Европа, then остальное), then RU-reachable, then fastest.
        timed.sort(key=lambda e: (e.tier, not e.ru_reachable, e.latency_ms, e.order))
        for rank, e in enumerate(timed[:top_n_fastest], start=1):
            flag = FLAG_BY_COUNTRY[e.country]
            # No latency suffix - our VPS-side ping isn't representative
            # of what the user's device sees, and putting a stale "591мс"
            # next to Happ's actual measurement was confusing. Happ shows
            # its own per-device ping on the right side anyway.
            new_name = f"⚡№{rank} · {flag} {e.country}"
            out.append(e.prefix + urllib.parse.quote(new_name, safe=""))
            top_ids.add(id(e))
        # Remove top-N picks from the per-country listing so each server
        # appears exactly once in the final output.
        known = [e for e in known if id(e) not in top_ids]

    # ------------------------------------------------------------------
    # Stage 2: country-grouped block.
    #
    # Sort by tier first so the section starts with РФ/СНГ, then США/РО/ЭЕ,
    # then the rest of Europe, then the rest of the world. Within a tier
    # countries are alphabetical (by russian name) so users see a stable
    # grouping; within a country we still prefer RU-reachable + fastest.
    # ------------------------------------------------------------------
    _BIG = 10**12  # sentinel that pushes untested entries to the bottom of a country
    known.sort(key=lambda e: (
        e.tier,
        e.country,
        not e.ru_reachable,  # RU-reachable first within each country
        e.latency_ms if e.latency_ms is not None else _BIG,
        e.order,
    ))

    # Apply per-country cap (drop slowest in each group) after sorting.
    if per_country_cap is not None and per_country_cap > 0:
        kept: list[_Entry] = []
        per_country_kept: dict[str, int] = {}
        for e in known:
            n = per_country_kept.get(e.country, 0)
            if n < per_country_cap:
                kept.append(e)
                per_country_kept[e.country] = n + 1
        known = kept

    # Recount after both top-N extraction and per-country cap so that the
    # ``№N`` suffix accurately reflects the visible list.
    counts = {}
    for e in known:
        counts[e.country] = counts.get(e.country, 0) + 1

    seen: dict[str, int] = {}
    for e in known:
        seen[e.country] = seen.get(e.country, 0) + 1
        suffix = f" №{seen[e.country]}" if counts[e.country] > 1 else ""
        flag = FLAG_BY_COUNTRY[e.country]
        new_name = f"{flag} {e.country}{suffix}"
        out.append(e.prefix + urllib.parse.quote(new_name, safe=""))

    # Preserve original line for unknown-country entries (still useful so the
    # user can see what's left to map). Keep original fragment encoding.
    for e in unknown:
        out.append(e.raw)

    return out
