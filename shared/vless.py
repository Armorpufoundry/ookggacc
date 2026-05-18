"""VLESS URI parser + Xray client config generator.

Spec reference:
    vless://<uuid>@<host>:<port>?<query>#<fragment>

The implementation here is permissive: any unknown query parameter is preserved
in the original URI so the subscription stays byte-identical to upstream.
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any


_VLESS_RE = re.compile(r"^vless://", re.IGNORECASE)


@dataclass(slots=True)
class VlessLink:
    raw: str
    uuid: str
    host: str
    port: int
    params: dict[str, str] = field(default_factory=dict)
    name: str = ""

    @property
    def remark(self) -> str:
        return self.name or f"{self.host}:{self.port}"

    @property
    def server_key(self) -> str:
        """Stable identifier for dedup / DB keying.

        Hash of the full URI minus the fragment (``#display-name``), so two
        otherwise-identical entries that differ only in their label are
        deduped, but distinct configurations (different SNI / path / sid /
        port / ...) are preserved.
        """
        import hashlib

        url_wo_fragment = self.raw.split("#", 1)[0]
        return hashlib.sha1(url_wo_fragment.encode("utf-8")).hexdigest()

    def to_xray_outbound(self) -> dict[str, Any]:
        """Generate an Xray outbound block matching this VLESS link."""
        p = self.params

        stream: dict[str, Any] = {
            "network": p.get("type", "tcp"),
            "security": p.get("security", "none"),
        }

        # Transport-specific settings
        net = stream["network"]
        if net == "ws":
            stream["wsSettings"] = {
                "path": p.get("path", "/"),
                "headers": {"Host": p["host"]} if p.get("host") else {},
            }
        elif net == "grpc":
            stream["grpcSettings"] = {"serviceName": p.get("serviceName", "")}
        elif net in ("tcp", "raw"):
            if p.get("headerType") == "http":
                stream["tcpSettings"] = {
                    "header": {
                        "type": "http",
                        "request": {
                            "path": [p.get("path", "/")],
                            "headers": {"Host": [p["host"]]} if p.get("host") else {},
                        },
                    }
                }
        elif net == "h2" or net == "http":
            stream["httpSettings"] = {
                "host": [p["host"]] if p.get("host") else [],
                "path": p.get("path", "/"),
            }
        elif net in ("xhttp", "splithttp"):
            xhttp: dict[str, Any] = {
                "path": p.get("path", "/"),
                "mode": p.get("mode", "auto"),
            }
            if p.get("host"):
                xhttp["host"] = p["host"]
            stream["xhttpSettings"] = xhttp

        # Security-specific settings
        sec = stream["security"]
        if sec == "tls":
            stream["tlsSettings"] = {
                "serverName": p.get("sni") or p.get("host") or self.host,
                "fingerprint": p.get("fp", "chrome"),
                "alpn": p["alpn"].split(",") if p.get("alpn") else [],
            }
        elif sec == "reality":
            stream["realitySettings"] = {
                "serverName": p.get("sni") or self.host,
                "fingerprint": p.get("fp", "chrome"),
                "publicKey": p.get("pbk", ""),
                "shortId": p.get("sid", ""),
                "spiderX": p.get("spx", ""),
            }

        outbound: dict[str, Any] = {
            "protocol": "vless",
            "settings": {
                "vnext": [
                    {
                        "address": self.host,
                        "port": self.port,
                        "users": [
                            {
                                "id": self.uuid,
                                "encryption": p.get("encryption", "none"),
                                "flow": p.get("flow", ""),
                            }
                        ],
                    }
                ]
            },
            "streamSettings": stream,
            "tag": "proxy",
        }
        return outbound


def parse(uri: str) -> VlessLink | None:
    """Parse a single ``vless://...`` URI. Returns None if invalid."""
    uri = uri.strip()
    if not uri or not _VLESS_RE.match(uri):
        return None
    try:
        parsed = urllib.parse.urlparse(uri)
        if parsed.scheme.lower() != "vless":
            return None
        uuid = urllib.parse.unquote(parsed.username or "")
        host = parsed.hostname or ""
        port = parsed.port or 443
        if not uuid or not host:
            return None
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        name = urllib.parse.unquote(parsed.fragment or "")
        return VlessLink(raw=uri, uuid=uuid, host=host, port=port, params=params, name=name)
    except (ValueError, KeyError):
        return None


def parse_many(text: str) -> list[VlessLink]:
    out: list[VlessLink] = []
    for line in text.splitlines():
        link = parse(line)
        if link is not None:
            out.append(link)
    return out
