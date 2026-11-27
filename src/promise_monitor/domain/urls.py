"""URL normalization and outlet allowlist checks (used by News Scout, later the Verifier)."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from promise_monitor.config import NewsSourcesConfig

_TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "mc_", "ref", "amp")
_HOST_OK = re.compile(r"[a-z0-9.-]{1,253}")  # ASCII host names only (IDNs arrive as xn--)


def normalize_url(url: str) -> str | None:
    """Lowercase scheme/host, drop fragments, tracking params, default ports, trailing '/'."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    try:
        hostname, port_num = parts.hostname, parts.port  # .port raises on e.g. :99999
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not hostname:
        return None
    host = hostname.lower()
    if not _HOST_OK.fullmatch(host):  # e.g. "evil.com\.ng": browsers see another host
        return None
    if host.startswith("www."):
        host = host[4:]
    port = f":{port_num}" if port_num and port_num not in (80, 443) else ""
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith(_TRACKING_PREFIXES)]
    )
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https", host + port, path, query, ""))


def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _matches(host: str, domain: str) -> bool:
    domain = domain.lower().lstrip(".")
    return host == domain or host.endswith("." + domain)


def outlet_reject_reason(url: str, sources: NewsSourcesConfig) -> str | None:
    """Why ``url`` may not be cited (None = it may). Blocklist first, then Nigerian-ness."""
    host = host_of(url)
    if any(_matches(host, d) for d in sources.blocked):
        return "outlet_blocked"
    return None if allowed_outlet(url, sources) else "outlet_not_nigerian"


def allowed_outlet(url: str, sources: NewsSourcesConfig) -> str | None:
    """The outlet's display name if ``url`` may be cited, else None.

    Accepted: a known outlet (any TLD), an official site, or any host under a Nigerian
    suffix (``*.ng``). Blocked hosts are never accepted.
    """
    host = host_of(url)
    if any(_matches(host, d) for d in sources.blocked):
        return None
    for outlet in sources.outlets:
        if _matches(host, outlet.domain):
            return outlet.name
    for suffix in sources.official_suffixes:
        if _matches(host, suffix):
            return f"Official ({host})"
    for suffix in sources.nigerian_suffixes:
        if _matches(host, suffix):
            return f"Nigerian site ({host})"
    return None


def allowed_domains_text(sources: NewsSourcesConfig) -> str:
    """How the rule reads in the News Scout prompt."""
    parts = [
        "any Nigerian news site (any domain ending in "
        + ", ".join(f".{s}" for s in sources.nigerian_suffixes or ("ng",))
        + ")",
        "official sites (" + ", ".join(f"*.{s}" for s in sources.official_suffixes) + ")",
        "these Nigerian or international outlets on other domains: "
        + ", ".join(o.domain for o in sources.outlets),
    ]
    text = "; ".join(parts)
    if sources.blocked:
        text += ". NEVER use: " + ", ".join(sources.blocked)
    return text
