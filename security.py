"""GullyPark Nagpur - access keys, rate limits and response hardening.

What this protects against
--------------------------
* Anyone on the network pressing the staff buttons: changing lane counts,
  clearing alerts, registering lanes, wiping the database. Those actions now
  need a PIN (attendant PIN or NMC admin PIN) sent in the ``X-GullyPark-Key``
  header. Drivers and residents still need no login at all.
* PIN guessing: five wrong PINs from one address lock that address out for
  five minutes. An IPv6 visitor counts as a whole network, not one address.
* Flooding: per-address request limits, a cap on bays one address can hold at
  once, and a cap on request size.
* Script injection and framing: a nonce-based Content-Security-Policy and the
  usual hardening headers on every response.

What it does not do: encrypt traffic. On a real pilot, put the app behind
HTTPS (a reverse proxy or a tunnel) so PINs and hold tokens cannot be read on
shared Wi-Fi.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import secrets
import threading
import time
import unicodedata
from collections import deque
from typing import Optional

from fastapi import HTTPException, Request
from starlette.datastructures import MutableHeaders

import database as db

# --------------------------------------------------------------------------
# Access keys (PINs)
# --------------------------------------------------------------------------
KEY_HEADER = "x-gullypark-key"
STAFF_ENV = "GULLYPARK_STAFF_PIN"
ADMIN_ENV = "GULLYPARK_ADMIN_PIN"
MIN_KEY_LENGTH = 6
MAX_KEY_LENGTH = 128
_KEY_SPEC = {"staff": (STAFF_ENV, 6), "admin": (ADMIN_ENV, 8)}

_key_cache: dict[tuple[str, str], str] = {}
_key_lock = threading.Lock()


def _random_pin(digits: int) -> str:
    return "".join(secrets.choice("0123456789") for _ in range(digits))


def access_key(role: str) -> str:
    """The PIN for ``role`` ("staff" or "admin").

    Taken from the environment when set; otherwise a random PIN is created
    once and kept in the database, so it survives restarts and demo resets.
    There is deliberately no built-in default PIN."""
    env_name, digits = _KEY_SPEC[role]
    from_env = os.environ.get(env_name, "").strip()
    if from_env:
        if not MIN_KEY_LENGTH <= len(from_env) <= MAX_KEY_LENGTH:
            raise RuntimeError(
                f"{env_name} must be {MIN_KEY_LENGTH}-{MAX_KEY_LENGTH} characters.")
        return from_env
    cache_key = (db.DB_PATH, role)
    with _key_lock:
        if cache_key not in _key_cache:
            _key_cache[cache_key] = db.secret(
                f"{role}_pin", lambda: _random_pin(digits))
        return _key_cache[cache_key]


def key_source(role: str) -> str:
    return "environment" if os.environ.get(_KEY_SPEC[role][0], "").strip() else "database"


def _printable(role: str) -> str:
    """A PIN made here is printed: there is no other way to learn it. One from
    the environment is not: whoever set it knows it, and a hosting service
    keeps this output in its log."""
    if key_source(role) == "environment":
        return f"not shown, set in {_KEY_SPEC[role][0]}"
    return f"{access_key(role)}   (database)"


def print_keys() -> None:
    """Show the PINs to whoever started the server (and to nobody else)."""
    staff, admin = access_key("staff"), access_key("admin")
    if hmac.compare_digest(staff.encode(), admin.encode()):
        raise RuntimeError(
            f"{STAFF_ENV} and {ADMIN_ENV} must be different PINs.")
    print(
        "\n  GullyPark access PINs - keep these private\n"
        f"    Attendant PIN : {_printable('staff')}\n"
        f"    NMC admin PIN : {_printable('admin')}\n"
        f"    Choose your own with {STAFF_ENV} / {ADMIN_ENV}.\n",
        flush=True,
    )


class AccessDenied(Exception):
    def __init__(self, status: int, code: str, detail: str, role: str,
                 retry_after: Optional[int] = None):
        super().__init__(detail)
        self.status, self.code, self.detail, self.role = status, code, detail, role
        self.retry_after = retry_after


def _same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def _authorise(request: Request, need_admin: bool) -> str:
    role = "admin" if need_admin else "staff"
    guesser = ("auth", _counted_as(client_address(request.scope), IPV6_PIN_NETWORK))
    wait = _auth_failures.wait(guesser, *AUTH_FAILURES)
    if wait:
        raise AccessDenied(429, "key_locked",
                           "Too many wrong PINs. Try again in a few minutes.",
                           role, retry_after=wait)
    given = request.headers.get(KEY_HEADER, "").strip()
    if not given:
        raise AccessDenied(401, "key_required",
                           "This action needs the attendant or NMC PIN.", role)
    ok_length = len(given) <= MAX_KEY_LENGTH
    is_admin = ok_length and _same(given, access_key("admin"))
    is_staff = is_admin or (ok_length and _same(given, access_key("staff")))
    if is_admin or (is_staff and not need_admin):
        return "admin" if is_admin else "staff"
    if is_staff:  # a real attendant PIN on an NMC-only action: not a guess
        raise AccessDenied(403, "admin_key_required",
                           "This action needs the NMC admin PIN.", role)
    _auth_failures.add(guesser)
    raise AccessDenied(401, "bad_key", "Wrong PIN.", role)


def require_staff(request: Request) -> str:
    """FastAPI dependency: attendant PIN or NMC admin PIN. Returns the role."""
    return _authorise(request, need_admin=False)


def require_admin(request: Request) -> str:
    """FastAPI dependency: NMC admin PIN only."""
    return _authorise(request, need_admin=True)


# --------------------------------------------------------------------------
# Rate limits (in memory, per client address)
# --------------------------------------------------------------------------
# Set GULLYPARK_RATE_LIMIT=off to switch the per-address limits off (tests).
RATE_LIMITS_ON = os.environ.get("GULLYPARK_RATE_LIMIT", "on").strip().lower() not in (
    "off", "0", "false", "no")

# rule -> (requests, per seconds). Generous, because many phones can share one
# address (mobile carriers put thousands of users behind a few addresses).
RULES = {
    "hold": (10, 60),        # a new hold
    "report": (6, 60),       # "lane is full / blocked"
    "feedback": (6, 60),     # resident one-tap feedback
    "write": (90, 60),       # every other change (attendant taps included)
    "read": (600, 60),       # API polling
    "page": (120, 60),       # HTML pages
}
AUTH_FAILURES = (5, 300)     # wrong PINs per address before a lock-out
# Bays one address may have on hold at the same time. A hold lasts 10 minutes,
# so without this one script could lock every bay in the city.
MAX_ACTIVE_HOLDS = 6
MAX_BODY_BYTES = 16 * 1024   # the largest real request is well under 1 KB
_MAX_TRACKED = 20000


class _Windows:
    """Sliding-window counters keyed by (rule, address)."""

    def __init__(self) -> None:
        self._hits: dict[tuple, deque] = {}
        self._lock = threading.Lock()
        self._swept = 0.0
        # An address idle for longer than the longest window is forgotten.
        self.horizon = float(max(max(w for _, w in RULES.values()),
                                 AUTH_FAILURES[1]))

    def _trim(self, key: tuple, window: float, now: float) -> deque:
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - window:
            hits.popleft()
        return hits

    def wait(self, key: tuple, limit: int, window: float) -> int:
        """Seconds until ``key`` may try again (0 = not blocked). Does not count."""
        now = time.monotonic()
        with self._lock:
            hits = self._trim(key, window, now)
            if len(hits) < limit:
                return 0
            return max(1, math.ceil(hits[0] + window - now))

    def add(self, key: tuple) -> None:
        now = time.monotonic()
        with self._lock:
            self._hits.setdefault(key, deque()).append(now)
            self._sweep(now)

    def hit(self, key: tuple, limit: int, window: float) -> int:
        """Count one request. Returns 0 if allowed, else seconds to wait."""
        now = time.monotonic()
        with self._lock:
            hits = self._trim(key, window, now)
            if len(hits) >= limit:
                return max(1, math.ceil(hits[0] + window - now))
            hits.append(now)
            self._sweep(now)
            return 0

    def _sweep(self, now: float) -> None:
        # Forget idle addresses so memory stays bounded under a flood.
        if now - self._swept < 60 and len(self._hits) < _MAX_TRACKED:
            return
        self._swept = now
        for key in [k for k, hits in self._hits.items()
                    if not hits or hits[-1] <= now - self.horizon]:
            del self._hits[key]
        if len(self._hits) >= _MAX_TRACKED:
            self._hits.clear()

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


_requests = _Windows()
_auth_failures = _Windows()


def reset_limits() -> None:
    _requests.clear()
    _auth_failures.clear()


# On a hosting service every request arrives from the host's own proxy, so
# without help all visitors look like one address and would share one rate
# limit and one PIN lock-out. Set GULLYPARK_CLIENT_IP_HEADER to the header
# in which THAT proxy writes the visitor's address (on Render:
# CF-Connecting-IP). Leave it unset when the app is reached directly:
# anyone can send a header, so it is only believed when you say a trusted
# proxy sets it. X-Forwarded-For is never read on its own.
CLIENT_IP_HEADER = os.environ.get("GULLYPARK_CLIENT_IP_HEADER", "").strip().lower()


def _header(scope, name: str) -> str:
    """The last value of a request header (the one the nearest proxy wrote)."""
    wanted, found = name.encode("latin-1"), ""
    for key, value in scope.get("headers") or ():
        if key == wanted:
            found = value.decode("latin-1")
    return found


def client_address(scope) -> str:
    client = scope.get("client")
    peer = client[0] if client else "unknown"
    if CLIENT_IP_HEADER:
        claimed = _header(scope, CLIENT_IP_HEADER).split(",")[-1].strip()
        try:
            return str(ipaddress.ip_address(claimed))
        except ValueError:      # missing or not an address: do not guess
            return peer
    return peer


# One IPv6 line has billions of addresses and can use a new one for every
# request, so a limit on single IPv6 addresses stops nobody. Requests and holds
# are counted per /64 network (one home or one phone). Wrong PINs are counted
# per /48, the largest block one line normally gets.
IPV6_NETWORK, IPV6_PIN_NETWORK = 64, 48


def _counted_as(address: str, ipv6_bits: int = IPV6_NETWORK) -> str:
    """What the limits count ``address`` as: itself, or its IPv6 network."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:          # not an address, e.g. "unknown"
        return address
    if ip.version == 4:
        return str(ip)
    if ip.ipv4_mapped:          # an IPv4 visitor to a server listening on IPv6
        return str(ip.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(ip), ipv6_bits), strict=False))


def source_tag(request: Request) -> Optional[str]:
    """A salted hash of the caller's address, stored on a hold so the cap on
    simultaneous holds works without keeping raw IP addresses."""
    if not RATE_LIMITS_ON:
        return None
    salt = db.secret("address_salt", lambda: secrets.token_hex(16))
    visitor = _counted_as(client_address(request.scope))
    digest = hashlib.sha256(f"{salt}|{visitor}".encode())
    return digest.hexdigest()[:24]


def _rule_for(method: str, path: str) -> Optional[str]:
    if path.startswith("/static/") or path == "/healthz":
        return None
    if method in ("GET", "HEAD", "OPTIONS"):
        return "read" if path.startswith("/api/") else "page"
    if path.endswith("/hold"):
        return "hold"
    if path.endswith("/report"):
        return "report"
    if path.endswith("/resident-feedback"):
        return "feedback"
    return "write"


# --------------------------------------------------------------------------
# Response headers
# --------------------------------------------------------------------------
BASE_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "same-origin"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()"),
    ("Cross-Origin-Opener-Policy", "same-origin-allow-popups"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)
# JSON, static files, errors: nothing here is a document that runs script.
DEFAULT_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"


def new_nonce() -> str:
    return secrets.token_urlsafe(18)


def page_csp(nonce: str) -> str:
    """Policy for the HTML views. Scripts run only from this server or with
    this response's nonce, so markup injected into a page cannot execute, and
    nothing can be loaded from or sent to another host. Styles stay
    'unsafe-inline' because the bundled Tailwind build writes them at runtime."""
    return (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; "
        "frame-ancestors 'none'"
    )


def _json_response(status: int, payload: dict, extra: Optional[dict] = None):
    body = json.dumps(payload).encode("utf-8")
    headers = [(b"content-type", b"application/json"),
               (b"content-length", str(len(body)).encode())]
    for name, value in (extra or {}).items():
        headers.append((name.lower().encode(), str(value).encode()))
    return ({"type": "http.response.start", "status": status, "headers": headers},
            {"type": "http.response.body", "body": body})


class SecurityMiddleware:
    """Rate limits, the request-size cap and hardening headers, in one pass."""

    def __init__(self, app, max_body: int = MAX_BODY_BYTES):
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path, method = scope.get("path", ""), scope.get("method", "GET")

        async def send_hardened(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in BASE_HEADERS:
                    if name not in headers:
                        headers[name] = value
                if "Content-Security-Policy" not in headers:
                    headers["Content-Security-Policy"] = DEFAULT_CSP
                if path.startswith("/api/"):
                    headers["Cache-Control"] = "no-store"   # tokens, live state
                elif path.startswith("/static/") and "Cache-Control" not in headers:
                    # Keep a copy, but ask before using it (a cheap 304), so a
                    # browser never runs an out-of-date bundled script.
                    headers["Cache-Control"] = "no-cache"
                # Behind a trusted proxy the app itself speaks plain HTTP;
                # the proxy says whether the visitor used HTTPS.
                secure = scope.get("scheme") == "https" or (
                    CLIENT_IP_HEADER
                    and _header(scope, "x-forwarded-proto").split(",")[-1].strip() == "https")
                if secure:
                    headers["Strict-Transport-Security"] = "max-age=31536000"
            await send(message)

        async def reject(status, code, detail, extra=None):
            for message in _json_response(
                    status, {"detail": detail, "code": code}, extra):
                await send_hardened(message)

        if RATE_LIMITS_ON:
            rule = _rule_for(method, path)
            if rule:
                visitor = _counted_as(client_address(scope))
                wait = _requests.hit((rule, visitor), *RULES[rule])
                if wait:
                    await reject(429, "rate_limited",
                                 "Too many requests. Please wait a moment.",
                                 {"Retry-After": wait})
                    return

        declared = dict(scope.get("headers") or []).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.max_body:
            await reject(413, "too_large", "Request is too large.")
            return

        received = 0

        async def receive_capped():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body:   # no (or a false) Content-Length
                    raise HTTPException(status_code=413,
                                        detail="Request is too large.")
            return message

        await self.app(scope, receive_capped, send_hardened)


# --------------------------------------------------------------------------
# Input hygiene
# --------------------------------------------------------------------------
_BIDI_CONTROLS = set("‪‫‬‭‮⁦⁧⁨⁩")


def plain_text(value: str) -> str:
    """Names typed by NMC staff are plain text: no markup, no control or
    text-direction characters. (Every page also escapes on output; this keeps
    bad data out of the registry, printed boards and shared messages too.)"""
    value = " ".join(str(value).split())
    for ch in value:
        if ch in "<>" or ch in _BIDI_CONTROLS or unicodedata.category(ch) == "Cc":
            raise ValueError("Use plain text only: no <, > or control characters.")
    return value


if __name__ == "__main__":   # python -m security  -> show the PINs again
    db.init_db()
    print_keys()
