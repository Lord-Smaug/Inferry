"""Who may come in: keys, host names, web pages of other sites, and addresses that try out keys."""

from __future__ import annotations

import hashlib
import hmac
import socket
import time
from dataclasses import dataclass, field
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

from aiohttp import web

from .config import Config, KeyGuard
from .store import plain


def bearer(request: web.Request) -> str:
    auth = request.headers.get("Authorization", "")
    return auth[7:].strip() if auth[:7].lower() == "bearer " else request.headers.get("X-Api-Key", "")


def _raw(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")     # a header may hold any bytes


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(_raw(a), _raw(b))


def client_name(request: web.Request, cfg: Config) -> str | None:
    """Who is asking, or None when keys are required and this one is not known."""
    key = bearer(request)
    name = next((name for name, want in cfg.api_keys.items() if same(key, want)), None)
    if cfg.server.api_keys and (name is None or len(cfg.server.api_keys) > 1):
        return name
    # No key, or one for everybody: the program and its address say more.
    return f"{product(request)} · {request.remote}"


def product(request: web.Request) -> str:
    return plain(request.headers.get("User-Agent", "").split(" ")[0].split("/")[0][:40]) or "client"


# Names that public DNS cannot answer for, so no outside web page can be served under them.
PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")


def known_host(request: web.Request, cfg: Config) -> bool:
    """DNS rebinding: a hostile page points its own domain at this address and is then "same origin" to the browser.
    Such a request carries that domain in Host. Addresses, one-word names and local suffixes cannot be such a domain."""
    if "Host" not in request.headers:
        return True                                    # not a browser
    try:
        host = (urlsplit("//" + request.headers["Host"]).hostname or "").rstrip(".")
    except ValueError:
        return False
    try:
        ip_address(host)
        return True
    except ValueError:
        pass
    known = {socket.gethostname().lower(), *(h.lower() for h in cfg.server.allowed_hosts)}
    return bool(host) and ("." not in host or host.endswith(PRIVATE_SUFFIXES) or host in known)


def foreign_page(request: web.Request, cfg: Config) -> bool:
    """Whether a web page of another site sent this through the visitor's browser. It cannot read the answer, but a form
    with a recording needs no permission and would change the model on the GPU."""
    origin = request.headers.get("Origin")
    if not origin:
        return False                                   # not a browser, or a page of our own
    try:
        u = urlsplit(origin)
        if origin != "null" and u.scheme not in ("http", "https"):
            return False                               # a browser extension or a desktop program
        host = u.hostname or ""
    except ValueError:
        return True
    if u.netloc == request.host or host == "localhost" or host in (h.lower() for h in cfg.server.allowed_hosts):
        return False
    try:
        return not ip_address(host).is_loopback
    except ValueError:
        return True


@dataclass
class _Address:
    since: float
    count: int = 0
    wrong: set[bytes] = field(default_factory=set)     # digests of the keys that were counted
    blocked_until: float = 0


class Guesses:
    """Shuts out an address that tries out keys. By default only different wrong keys count: a client with an outdated
    key repeats the same one and must not shut out the programs beside it. For the same reason a key that has already
    been used from an address goes on working there: behind a proxy or on one machine everybody has the same address."""

    MAX_ADDRESSES = 10_000                             # so that the list itself cannot be used to fill the memory

    def __init__(self):
        self._tried: dict[str, _Address] = {}
        self._used: dict[tuple[str, bytes], bool] = {}

    @staticmethod
    def address(remote: str | None) -> str:
        try:
            ip = ip_address((remote or "").split("%")[0])
        except ValueError:
            return remote or ""
        if ip.version == 6:
            if ip.ipv4_mapped:
                return str(ip.ipv4_mapped)
            return str(ip_network((ip, 64), strict=False))         # one subscriber has at least that many addresses
        return str(ip)

    def check(self, rule: KeyGuard, remote: str | None, key: str, right: bool) -> tuple[int | None, bool]:
        """Seconds until this address may try again, None if it may now; and whether this very key was one too many."""
        if not rule.max_wrong_keys:
            return None, False
        now, who, digest = time.monotonic(), self.address(remote), hashlib.sha256(_raw(key)).digest()
        a = self._tried.get(who)
        if a and a.blocked_until > now:
            if right and rule.keep_used_keys and (who, digest) in self._used:
                return None, False
            return int(a.blocked_until - now) + 1, False
        if right:
            self._remember(self._used, (who, digest), True)
            return None, False
        if a is None or a.blocked_until or now - a.since >= rule.window_s:
            a = _Address(now)
        if rule.count_repeats or digest not in a.wrong:
            a.wrong.add(digest)
            a.count += 1
        full = a.count >= rule.max_wrong_keys
        if full:
            a.blocked_until, a.wrong = now + rule.block_s, set()
        self._remember(self._tried, who, a)
        return None, full

    def _remember(self, where: dict, key, value) -> None:
        where.pop(key, None)                           # to the end: the first one is the oldest
        where[key] = value
        if len(where) > self.MAX_ADDRESSES:
            del where[next(iter(where))]
