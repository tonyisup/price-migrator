"""Local server security (SPEC §9).

A server on localhost can be reached by JavaScript on any website the user visits. This ASGI
middleware runs before routing and enforces, for every request:

- Host is 127.0.0.1:<port> or localhost:<port> (stops DNS rebinding);
- the per-launch session cookie, obtained once via /auth?token=<per-launch token>;
- no cross-site or same-site (another local port) fetches, via Sec-Fetch-Site when sent;
- only GET/HEAD/POST; a POST also needs an Origin matching this server.

The CSRF token (form field or X-CSRF-Token header) is checked by `csrf_protect`, an app-wide
dependency, so no route can forget it. Every response gets a strict CSP and no CORS headers.
"""
from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs

from fastapi import HTTPException, Request

CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"

SECURITY_HEADERS = [
    (b"content-security-policy",
     b"default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"),
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    # Not "no-referrer": with that policy browsers send `Origin: null` on every POST (Fetch
    # standard), which the Origin check rightly refuses. same-origin sends no referrer elsewhere.
    (b"referrer-policy", b"same-origin"),
    (b"cache-control", b"no-store"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
]


@dataclass
class Security:
    """Per-launch secrets. Only the launcher token and CSRF value go in the private server.json file."""
    port: int
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))      # in the launch URL
    session: str = field(default_factory=lambda: secrets.token_urlsafe(32))    # the cookie value
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(32))       # in forms and htmx
    last_activity: float = field(default_factory=time.monotonic)

    @property
    def cookie_name(self) -> str:
        # Cookies ignore ports: name it per port so another local server never gets a usable one.
        return f"pm_session_{self.port}"

    @property
    def hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    @property
    def auth_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/auth?token={self.token}"


def _eq(a: str | None, b: str) -> bool:
    return a is not None and hmac.compare_digest(a.encode(), b.encode())


def _cookie(header: str | None, name: str) -> str | None:
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None


class SecurityMiddleware:
    def __init__(self, app, security: Security):
        self.app = app
        self.sec = security

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":  # no websockets
            return await _plain(send, 403, "Forbidden")

        async def send_secure(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", [])
                           if not k.lower().startswith(b"access-control-")]
                message = dict(message, headers=headers + SECURITY_HEADERS)
            await send(message)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        host = headers.get("host")
        if host not in self.sec.hosts:
            return await _plain(send_secure, 400, "Bad Host header.")
        if headers.get("sec-fetch-site") in ("cross-site", "same-site"):
            return await _plain(send_secure, 403, "Requests from other sites are not allowed.")

        method, path = scope["method"], scope["path"]
        if method not in ("GET", "HEAD", "POST"):
            return await _plain(send_secure, 405, "Method not allowed.")

        if path == "/auth":
            if method != "GET":
                return await _plain(send_secure, 405, "Method not allowed.")
            token = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("token", [None])[0]
            if not _eq(token, self.sec.token):
                return await _plain(send_secure, 403, "This link has expired. Open Price Migrator from its icon.")
            cookie = f"{self.sec.cookie_name}={self.sec.session}; Path=/; HttpOnly; SameSite=Strict"
            await send_secure({"type": "http.response.start", "status": 303,
                               "headers": [(b"location", b"/"), (b"set-cookie", cookie.encode()),
                                           (b"content-length", b"0")]})
            return await send_secure({"type": "http.response.body", "body": b""})

        if not _eq(_cookie(headers.get("cookie"), self.sec.cookie_name), self.sec.session):
            return await _plain(send_secure, 403, "Not signed in. Open Price Migrator from its icon.")

        if method == "POST":
            origin = headers.get("origin")
            if origin is None or origin != f"http://{host}":
                return await _plain(send_secure, 403, "Request refused (wrong origin).")

        self.sec.last_activity = time.monotonic()
        return await self.app(scope, receive, send_secure)


async def csrf_protect(request: Request) -> None:
    """App-wide dependency: every POST needs the per-launch CSRF token."""
    if request.method != "POST":
        return
    sec: Security = request.app.state.security
    token = request.headers.get(CSRF_HEADER)
    if token is None:
        ctype = request.headers.get("content-type", "")
        if ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            token = (await request.form()).get(CSRF_FIELD)
    if not _eq(token if isinstance(token, str) else None, sec.csrf):
        raise HTTPException(status_code=403, detail="Request refused (missing or wrong form token). Reload the page.")


async def _plain(send, status: int, text: str) -> None:
    body = text.encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
