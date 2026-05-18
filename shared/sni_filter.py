"""Pre-flight quality filter for VLESS URIs.

Runs purely on the URI itself (no network) so it's cheap to evaluate on
every imported / uploaded line. Catches the obviously-broken or
placeholder entries that would otherwise waste an xray spawn and an
upstream GET in the main checker.

Designed around the patterns the user demonstrated in ``top.txt``:

* SNI must be present + non-placeholder when ``security`` is ``reality``
  (Reality without a real SNI is unhealthy by definition - it has nowhere
  to fall back to and is trivially detectable by middleware).
* SNI must not be a raw IP address (means the publisher forgot to set
  it).
* SNI must look like a real hostname - at least one ``.``, no spaces, no
  obvious placeholder fragments (``rkn``, ``fuck``, ``test.test``, …).
* The endpoint host must be a real address - not ``0.0.0.0`` /
  ``localhost`` (in the wild these are used as section-separator markers
  inside subscription dumps).
* Reality requires ``pbk``; without it, no client can establish the
  Reality handshake.

Use ``filter_links(links)`` to apply the filter to a list and get
``(accepted, reject_reasons)``.
"""
from __future__ import annotations

import re
from typing import Iterable

from .vless import VlessLink


_IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

# Hosts that show up as URI section markers in third-party subscription
# dumps (e.g. ``vless://...@0.0.0.0:443?...#↓↓↓ Ниже Для WiFi ↓↓↓``).
_BAD_HOSTS: frozenset[str] = frozenset({
    "", "0.0.0.0", "127.0.0.1", "localhost", "::1", "::",
})

# Substring matches inside the SNI that we treat as a hard rejection.
# ``rkn`` covers ``fuck.rkn`` and a long tail of placeholder names that
# Russian publishers use as a joke / filler.
_JUNK_SNI_SUBSTRINGS: tuple[str, ...] = (
    "fuck", "rkn", " ", "\t", "test.test", "xxx-test",
)

# Whole-string matches: SNIs that *technically* parse but are well-known
# dummy defaults nobody would ship intentionally.
_PLACEHOLDER_SNI: frozenset[str] = frozenset({
    "localhost", "example.com", "test.com", "test", "google",
    "127.0.0.1", "0.0.0.0",
})


def quality_check(link: VlessLink) -> str | None:
    """Return ``None`` if ``link`` looks fine, otherwise a short rejection reason.

    The reason string is intentionally short and category-prefixed so that
    callers can aggregate by ``reason.split(':', 1)[0]`` for tidy log
    output ("``reality_no_pbk=12,sni_is_ip=3``" etc.).
    """
    host = (link.host or "").strip().lower()
    if host in _BAD_HOSTS:
        return f"bad_host:{host}"
    if not (1 <= link.port <= 65535):
        return f"bad_port:{link.port}"

    p = link.params
    sec = (p.get("security") or "none").lower()
    sni = (p.get("sni") or "").strip().lower()

    if sec == "reality":
        if not p.get("pbk"):
            return "reality_no_pbk"
        if not sni:
            return "reality_no_sni"

    if sni:
        if _IP_RE.match(sni):
            return f"sni_is_ip:{sni}"
        for bad in _JUNK_SNI_SUBSTRINGS:
            if bad in sni:
                return f"junk_sni:{sni}"
        if sni in _PLACEHOLDER_SNI:
            return f"placeholder_sni:{sni}"
        # Single-label SNI without a dot is almost always a placeholder
        # ("default", "anyhost", …). Real Reality / TLS SNIs are FQDNs.
        if "." not in sni:
            return f"sni_no_dot:{sni}"
        if len(sni) < 4:
            return f"sni_too_short:{sni}"

    return None


def filter_links(
    links: Iterable[VlessLink],
) -> tuple[list[VlessLink], dict[str, int]]:
    """Split a sequence of links into ``(accepted, reject_counts)``.

    ``reject_counts`` is keyed by the category prefix (everything before
    the first ``:`` in the reason) so it stays compact in logs even when
    the source has thousands of entries.
    """
    accepted: list[VlessLink] = []
    reject_counts: dict[str, int] = {}
    for link in links:
        reason = quality_check(link)
        if reason is None:
            accepted.append(link)
            continue
        key = reason.split(":", 1)[0]
        reject_counts[key] = reject_counts.get(key, 0) + 1
    return accepted, reject_counts
