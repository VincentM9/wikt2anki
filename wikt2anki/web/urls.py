"""Only send public http(s) URLs to the web services, never local or private addresses.

Adapted from Agent Reach (agent_reach/utils/url.py), MIT License, see LICENSE-agent-reach.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

_BLOCKED_HOSTS = {
    "home.arpa", "instance-data", "internal", "ip6-localhost", "ip6-loopback", "lan",
    "local", "localdomain", "localhost", "metadata.google.internal",
}
_BLOCKED_SUFFIXES = (".home.arpa", ".internal", ".lan", ".local", ".localdomain", ".localhost")


def _literal_ip(host):
    """The IP address `host` spells, including legacy IPv4 forms like 0x7f.1, or None."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def public_url(url):
    """Return `url` normalized (https:// added if missing), or raise ValueError if it isn't
    clearly a public http(s) address."""
    candidate = str(url or "").strip()
    if (not candidate or "\\" in candidate
            or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in candidate)):
        raise ValueError("only public http(s) URLs are allowed")
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
        _ = parsed.port  # rejects malformed or out-of-range ports
    except (TypeError, ValueError):
        raise ValueError("only public http(s) URLs are allowed") from None
    ip = _literal_ip(host)
    if (parsed.scheme.lower() not in ("http", "https") or not host
            or parsed.username is not None or parsed.password is not None or "%" in host
            or host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_SUFFIXES)
            or ("." not in host and ip is None) or (ip is not None and not ip.is_global)):
        raise ValueError("only public http(s) URLs are allowed")
    return parsed.geturl()
