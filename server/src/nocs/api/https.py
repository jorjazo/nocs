"""Requests that reach nocsd over HTTPS through Tailscale (``tailscale serve``).

tailscaled ends the TLS and passes each request to nocsd's own Unix socket, which only
root may connect to, saying in ``X-Forwarded-*`` who asked and for what: it overwrites
whatever the client sent there. Only on that socket are these headers believed: on the
TCP port any local process could write them, and Tailscale pairing trusts the address.

The box's MagicDNS name over plain HTTP then leads to the HTTPS one.
"""

from __future__ import annotations

from collections.abc import Callable
from ipaddress import ip_address
from pathlib import Path

from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from nocs.services.tailscale import hostname


class HttpsMiddleware:
    """The outermost one: what comes after it sees the request the browser made."""

    def __init__(
        self, app: ASGIApp, socket: Path | None, https_name: Callable[[], str | None]
    ) -> None:
        self._app = app
        self._socket = str(socket) if socket is not None else None
        self._https_name = https_name
        """The box's name on the tailnet while it answers there over HTTPS."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        if self._proxied(scope):
            forwarded = _forwarded(scope)
            if forwarded is not None:
                await self._app(forwarded, receive, send)
            elif scope["type"] == "websocket":
                await WebSocketClose(code=1008)(scope, receive, send)
            else:
                refusal = PlainTextResponse("only Tailscale connects here", status_code=400)
                await refusal(scope, receive, send)
            return
        url = self._redirect(scope)
        if url is not None:
            # Temporary: HTTPS may be switched off again.
            await RedirectResponse(url)(scope, receive, send)
            return
        await self._app(scope, receive, send)

    def _proxied(self, scope: Scope) -> bool:
        """Whether the request came in by the Unix socket. The server's address tells,
        not the client's: that one is also missing on a TCP connection reset already."""
        server = scope.get("server")
        return self._socket is not None and bool(server) and server[0] == self._socket

    def _redirect(self, scope: Scope) -> str | None:
        """Where a page asked for over plain HTTP by the box's tailnet name is, if HTTPS
        is on. Not the API: pages open already keep working."""
        if scope["type"] != "http" or scope["scheme"] != "http":
            return None
        if scope["method"] not in ("GET", "HEAD"):
            return None
        if scope["path"] == "/api" or scope["path"].startswith("/api/"):
            return None
        name = self._https_name()
        if name is None:
            return None
        asked = hostname(Headers(scope=scope).get("host"))
        if asked is None or asked.rstrip(".").lower() != name.lower():
            return None
        return str(HTTPConnection(scope).url.replace(scheme="https", netloc=name))


def _forwarded(scope: Scope) -> Scope | None:
    """``scope`` as the browser made the request; ``None`` without Tailscale's headers."""
    headers = Headers(scope=scope)
    client, host = headers.get("x-forwarded-for"), headers.get("x-forwarded-host")
    if client is None or not host:
        return None
    try:
        address = str(ip_address(client))
        host_header = host.encode("latin-1")
    except ValueError:
        return None
    secure = headers.get("x-forwarded-proto") == "https"
    scheme = ("wss" if secure else "ws") if scope["type"] == "websocket" else None
    return {
        **scope,
        "client": (address, 0),
        "scheme": scheme or ("https" if secure else "http"),
        "server": (host, 443 if secure else 80),
        "headers": [
            *((k, v) for k, v in scope["headers"] if k != b"host"),
            (b"host", host_header),
        ],
    }
