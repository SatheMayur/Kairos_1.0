"""Network safety helpers for fetching user-supplied URLs."""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_global and not ip.is_multicast


def is_public_http_url(url: str | None) -> bool:
    """True only for http(s) URLs whose host resolves solely to public addresses.

    A user-supplied URL must never make the server call itself, the LAN, or a
    cloud metadata address. Hostnames are resolved, so a public-looking name
    that points at a private address is refused too. Unresolvable hosts are refused.
    """
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname
    try:
        return _ip_is_public(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or 80, type=socket.SOCK_STREAM)
    except OSError:
        return False
    try:
        addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    except ValueError:
        return False
    return bool(addresses) and all(_ip_is_public(ip) for ip in addresses)
