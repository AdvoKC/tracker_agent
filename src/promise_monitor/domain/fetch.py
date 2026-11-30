"""Safe, polite fetching of third-party source URLs (Verifier, PRD §3.4).

URLs come from the tracker's evidence HTML and from LLM output, so they are untrusted:
- only http(s) on ports 80/443, never an https → http downgrade; every hop (including
  redirects) must resolve to a PUBLIC address — no localhost, private, link-local, reserved,
  NAT64 or IPv4-embedding ranges. The connection is PINNED: the socket is opened to an
  address the guard itself just resolved and approved (TLS SNI and the Host header keep the
  real name), so DNS rebinding can't send even one request to an internal host. The peer
  address is re-checked before the body is read as a second layer;
- an overall deadline per fetch (a slow-drip server can't hold the run lock);
- at most ``max_redirects`` hops, ``timeout`` per request, ``max_bytes`` read per response;
- at most one request per ``per_host_interval`` seconds per host;
- honest User-Agent (AGENTS.md rule 7) — we never pretend to be a browser, so some
  outlets answer 401/403 ("blocked"); the Verifier handles that with a search check.
"""

from __future__ import annotations

import ipaddress
import socket
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from promise_monitor.config import FetchConfig
from promise_monitor.logging_setup import get_logger

log = get_logger(__name__)

FetchStatus = Literal["ok", "blocked", "broken", "unsupported", "unsafe", "error"]
BLOCKED_CODES = frozenset({401, 402, 403, 429, 451})
SUPPORTED_TYPES = ("text/html", "application/xhtml+xml", "application/pdf")

Resolver = Callable[[str], list[str]]


def system_resolver(host: str) -> list[str]:
    return list({str(info[4][0]) for info in socket.getaddrinfo(host, None)})


# IPv6 ranges that embed (possibly private) IPv4 addresses but count as "global".
_EMBEDDING = tuple(
    ipaddress.ip_network(n)
    for n in ("64:ff9b::/96", "64:ff9b:1::/48", "::/96", "2002::/16", "2001::/32")
)


def is_public_ip(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw.split("%")[0])
    except ValueError:
        return False
    if not ip.is_global or ip.is_multicast:
        return False
    return not (ip.version == 6 and any(ip in n for n in _EMBEDDING))


def is_public_host(host: str, resolver: Resolver) -> bool:
    try:
        addrs = resolver(host)
    except (OSError, UnicodeError, ValueError):
        return False
    return bool(addrs) and all(is_public_ip(a) for a in addrs)


class UnsafeAddress(httpcore.ConnectError):
    """Raised by the pinned backend instead of connecting to a non-public address."""


class PinnedBackend(httpcore.NetworkBackend):
    """Resolves each host with the guard's resolver and connects only to an approved address.

    The check and the connect use the same resolution, so there is no window for DNS
    rebinding. httpcore still uses the origin's host name for TLS (SNI, certificate check)
    and the request keeps its Host header: only the socket's target address is pinned.
    """

    def __init__(self, resolver: Resolver, inner: httpcore.NetworkBackend | None = None) -> None:
        self._resolver = resolver
        self._inner = inner or httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        if port not in (80, 443):
            raise UnsafeAddress("non-standard port")
        try:
            addrs = self._resolver(host)
        except (OSError, UnicodeError, ValueError) as exc:
            raise httpcore.ConnectError(type(exc).__name__) from exc
        if not addrs or not all(is_public_ip(a) for a in addrs):
            raise UnsafeAddress("non-public address")
        last: Exception = httpcore.ConnectError("no address")
        for addr in addrs:
            try:
                return self._inner.connect_tcp(
                    addr.split("%")[0], port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise last

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Any = None
    ) -> httpcore.NetworkStream:
        raise UnsafeAddress("unix sockets are not allowed")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def pinned_transport(resolver: Resolver) -> httpx.HTTPTransport:
    """An httpx transport whose sockets go only to addresses the guard approved.
    (Passing a transport also turns off httpx's environment proxies: a proxy would be the
    pinned peer, not the source.)"""
    transport = httpx.HTTPTransport()
    transport._pool = httpcore.ConnectionPool(  # httpx has no public network_backend option
        ssl_context=httpx.create_ssl_context(),
        network_backend=PinnedBackend(resolver),
    )
    return transport


def _is_unsafe(exc: BaseException) -> bool:
    return isinstance(exc, UnsafeAddress) or isinstance(exc.__cause__, UnsafeAddress)


def _decoder(encoding: str) -> Any:
    """A bounded decompressor for the response's Content-Encoding (None = identity).
    We decompress ourselves so output can be capped: httpx would inflate a whole chunk."""
    enc = encoding.strip().lower()
    if enc in ("", "identity"):
        return None
    if enc in ("gzip", "x-gzip", "deflate"):
        return zlib.decompressobj(32 + zlib.MAX_WBITS)  # gzip or zlib header, auto-detected
    raise ValueError(f"unsupported content-encoding {enc[:20]}")


def _raw_chunks(resp: httpx.Response) -> Any:
    """Undecoded body chunks (a response built in memory, e.g. by a test transport, has its
    bytes already loaded: they are yielded as one chunk)."""
    try:
        yield from resp.iter_raw()
    except httpx.StreamConsumed:
        yield resp.content


def _peer_is_public(resp: httpx.Response) -> bool:
    """The address the connection really went to (None under test transports)."""
    stream = resp.extensions.get("network_stream")
    if stream is None:
        return True
    addr = stream.get_extra_info("server_addr")
    return addr is None or is_public_ip(str(addr[0]))


@dataclass(frozen=True)
class FetchResult:
    url: str
    final_url: str | None
    status: FetchStatus
    http_status: int | None
    content_type: str | None
    body: bytes
    error: str | None = None


class SafeFetcher:
    def __init__(
        self,
        cfg: FetchConfig,
        user_agent: str,
        *,
        transport: httpx.BaseTransport | None = None,
        resolver: Resolver = system_resolver,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._resolver = resolver
        self._sleep = sleep
        self._clock = clock
        self._last_hit: dict[str, float] = {}
        self._http = httpx.Client(
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.5",
            },
            timeout=cfg.timeout_seconds,
            follow_redirects=False,  # we follow manually so every hop is checked
            transport=transport if transport is not None else pinned_transport(resolver),
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> SafeFetcher:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _throttle(self, host: str) -> None:
        last = self._last_hit.get(host)
        if last is not None:
            wait = self._cfg.per_host_interval_seconds - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_hit[host] = self._clock()

    def fetch(self, url: str) -> FetchResult:
        current, previous_scheme = url, None
        deadline = time.monotonic() + 3 * self._cfg.timeout_seconds
        for _hop in range(self._cfg.max_redirects + 1):
            parts = urlsplit(current)
            try:
                host = (parts.hostname or "").lower()
                port = parts.port
            except ValueError:
                return FetchResult(url, current, "unsafe", None, None, b"", "bad url")
            if parts.scheme not in ("http", "https") or not host:
                return FetchResult(url, current, "unsafe", None, None, b"", "not http(s)")
            if port not in (None, 80, 443):
                return FetchResult(url, current, "unsafe", None, None, b"", "non-standard port")
            if previous_scheme == "https" and parts.scheme == "http":
                return FetchResult(url, current, "unsafe", None, None, b"", "https to http")
            if not is_public_host(host, self._resolver):
                return FetchResult(url, current, "unsafe", None, None, b"", "non-public address")
            previous_scheme = parts.scheme
            result = self._get_with_retries(url, current, host, deadline)
            if isinstance(result, FetchResult):
                return result
            current = result  # redirect target
        return FetchResult(url, current, "broken", None, None, b"", "too many redirects")

    def _get_with_retries(
        self, url: str, current: str, host: str, deadline: float
    ) -> FetchResult | str:
        attempts = self._cfg.max_retries + 1
        for attempt in range(attempts):
            if time.monotonic() > deadline:
                return FetchResult(url, current, "broken", None, None, b"", "too slow")
            self._throttle(host)
            try:
                with self._http.stream("GET", current) as resp:
                    if not _peer_is_public(resp):
                        return FetchResult(
                            url, current, "unsafe", None, None, b"", "non-public address"
                        )
                    if resp.is_redirect:
                        loc = resp.headers.get("location")
                        if not loc:
                            return FetchResult(url, current, "broken", resp.status_code, None, b"")
                        return str(urljoin(current, loc))
                    ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    code = resp.status_code
                    if code >= 500 and attempt + 1 < attempts:
                        self._sleep(2.0 * (attempt + 1))
                        continue
                    if code in BLOCKED_CODES:
                        return FetchResult(url, current, "blocked", code, ctype, b"")
                    if code >= 400:
                        return FetchResult(url, current, "broken", code, ctype, b"")
                    if not ctype.startswith(SUPPORTED_TYPES):
                        return FetchResult(url, current, "unsupported", code, ctype, b"")
                    body = bytearray()
                    dec = _decoder(resp.headers.get("content-encoding", ""))
                    for raw in _raw_chunks(resp):
                        room = self._cfg.max_bytes - len(body)
                        body.extend(dec.decompress(raw, room) if dec is not None else raw)
                        if len(body) >= self._cfg.max_bytes:
                            break
                        if time.monotonic() > deadline:
                            return FetchResult(url, current, "broken", code, ctype, b"", "too slow")
                    body_bytes = bytes(body[: self._cfg.max_bytes])
                    return FetchResult(url, current, "ok", code, ctype, body_bytes)
            except (httpx.InvalidURL, httpx.DecodingError, ValueError, zlib.error) as exc:
                return FetchResult(url, current, "broken", None, None, b"", type(exc).__name__)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if _is_unsafe(exc):
                    return FetchResult(
                        url, current, "unsafe", None, None, b"", "non-public address"
                    )
                if attempt + 1 < attempts:
                    self._sleep(2.0 * (attempt + 1))
                    continue
                return FetchResult(url, current, "broken", None, None, b"", type(exc).__name__)
        return FetchResult(
            url, current, "error", None, None, b"", "unreachable"
        )  # pragma: no cover
