"""Tailscale on the box: what ``tailscale status`` and ``tailscale whois`` say, and
joining or leaving a tailnet.

nocsd reads the status and asks who a peer is itself: tailscaled answers those for any
local user. Joining (``tailscale login``) and leaving need root or tailscaled's operator,
so they are nocs-system operations (group ``tailscale``), on the appliance.

The box joins with ``--accept-dns=false``: it needs no tailnet names itself, and a
tailnet that overrides DNS would leave it resolving nothing at a site with no internet.

HTTPS is ``tailscale serve``: tailscaled answers on the tailnet's port 443 with a
certificate for the box's MagicDNS name, which it gets and renews from Let's Encrypt, and
passes the requests to nocsd's Unix socket. Switching it on and off is an operation too.
"""

from __future__ import annotations

import ipaddress
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import anyio
import anyio.abc

from nocs.system.protocol import HelperError, Message

log = logging.getLogger("nocs.system")

CLI = "tailscale"
TIMEOUT = 5.0
"""Seconds a ``tailscale`` command gets to answer; tailscaled answers in milliseconds."""
LOGIN_TIMEOUT = 600
"""Seconds ``tailscale login`` waits for the owner to sign in, in the background."""
LINK_WAIT = 20.0
"""Seconds the login operation waits for the sign-in link (from Tailscale's servers)."""
CERT_TIMEOUT = 120.0
"""Seconds the first certificate may take: Let's Encrypt checks the name over DNS."""
SERVE_TIMEOUT = 20.0
"""Seconds ``tailscale serve`` gets: it waits for a person when the tailnet refuses it."""
HTTPS_SOCKET = Path("/run/nocsd/https.sock")
"""nocsd's socket for HTTPS (``NOCS_TAILSCALE_SOCKET`` in its unit). nocs-system serves
this path only, never one it is told: tailscaled reaches any socket of the box as root."""

_TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")

type BackendState = Literal["running", "needs_login", "needs_approval", "stopped", "starting"]

_STATES: dict[str, BackendState] = {
    "Running": "running",
    "NeedsLogin": "needs_login",
    "NeedsMachineAuth": "needs_approval",
    "Stopped": "stopped",
    "Starting": "starting",
    "NoState": "starting",
}


@dataclass(frozen=True, slots=True)
class Status:
    """The box on its tailnet, as ``tailscale status --json`` says."""

    state: BackendState
    auth_url: str | None = None
    """Where to sign in, while a login waits for it."""
    name: str | None = None
    """The box's MagicDNS name, e.g. ``nocs.tail1234.ts.net``."""
    ips: tuple[str, ...] = ()
    tailnet: str | None = None
    user_id: int | None = None
    """The user who owns the box's node; ``None`` for a tagged node, which has none."""
    login: str | None = None
    """That user's login name, e.g. ``someone@github``."""
    cert_domains: tuple[str, ...] = ()
    """The names the tailnet lets the box have certificates for: none until an admin
    switches HTTPS certificates on."""

    @property
    def certifiable(self) -> bool:
        """Whether the box may have a certificate for its name."""
        return self.name is not None and self.name in self.cert_domains

    def names_box(self, host: str | None) -> bool:
        """Whether ``host`` (a request's, without its port) is the box's MagicDNS name or
        one of its tailnet addresses. Not the short name (``nocs``): a single label is
        nobody's, so a hostile network's DNS may hand it to a page of its own and rebind
        it to the box later."""
        if not host:
            return False
        host = host.lower().rstrip(".")
        return host in {n.lower() for n in (self.name, *self.ips) if n}

    def is_box(self, address: str) -> bool:
        """Whether ``address`` is one of the box's own: a connection from the box itself."""
        return _same_ip(address, self.ips)


@dataclass(frozen=True, slots=True)
class Peer:
    """Another node of the tailnet, as ``tailscale whois --json`` says."""

    user_id: int | None
    """Its owner; ``None`` for a tagged node."""
    login: str
    device: str
    """The node's name, e.g. ``pixel-8``."""


def _ip(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _same_ip(address: str, addresses: tuple[str, ...]) -> bool:
    ip = _ip(address)
    return ip is not None and any(_ip(a) == ip for a in addresses)


def is_tailnet_address(address: str | None) -> bool:
    """Whether ``address`` is one Tailscale gives nodes (100.64.0.0/10, fd7a:115c:a1e0::/48)."""
    ip = _ip(address) if address else None
    if ip is None:
        return False
    return ip in (_TAILNET_V4 if ip.version == 4 else _TAILNET_V6)


def _field(data: object, key: str) -> object:
    """``data[key]`` where ``data`` is a JSON object, else ``None``."""
    return cast(dict[str, object], data).get(key) if isinstance(data, dict) else None


def _object(data: object, key: str) -> dict[str, object]:
    """``data[key]`` where both are JSON objects, else an empty one."""
    value = _field(data, key)
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _texts(value: object) -> tuple[str, ...]:
    """The strings of a JSON array; none if it is something else."""
    if not isinstance(value, list):
        return ()
    return tuple(v for v in cast(list[object], value) if isinstance(v, str))


def _id(value: object) -> int | None:
    """A user ID: Tailscale's are positive integers."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value else None


def parse_status(data: object) -> Status | None:
    """``tailscale status --json`` read; ``None`` if it is not what Tailscale says."""
    backend = _field(data, "BackendState")
    if not isinstance(backend, str):
        return None
    state = _STATES.get(backend, "starting")
    auth_url = _text(_field(data, "AuthURL"))
    url = auth_url if auth_url is not None and auth_url.startswith("https://") else None
    me = _field(data, "Self")
    if state != "running" or me is None:
        return Status(state, auth_url=url)
    user_id = None if _field(me, "Tags") else _id(_field(me, "UserID"))
    profile = _field(_field(data, "User"), str(user_id)) if user_id is not None else None
    dns = _text(_field(me, "DNSName"))
    return Status(
        state,
        auth_url=url,
        name=dns.rstrip(".") or None if dns is not None else None,
        ips=_texts(_field(me, "TailscaleIPs")),
        tailnet=_text(_field(_field(data, "CurrentTailnet"), "Name")),
        user_id=user_id,
        login=_text(_field(profile, "LoginName")),
        cert_domains=_texts(_field(data, "CertDomains")),
    )


def parse_serve(data: object, name: str, target: str) -> bool:
    """Whether ``tailscale serve status --json`` says that tailscaled answers HTTPS on
    port 443 for ``name`` and passes it to ``target``."""
    port = _field(_field(data, "TCP"), "443")
    handlers = _field(_field(_field(data, "Web"), f"{name}:443"), "Handlers")
    return _field(port, "HTTPS") is True and _proxies(handlers, target)


def serves_only(data: object, target: str) -> bool:
    """Whether tailscaled serves something, and nothing but HTTPS passed to ``target``:
    whatever the names, such as one the box had before it was renamed."""
    used = {key for key, value in _object({"serve": data}, "serve").items() if value}
    tcp, web = _object(data, "TCP"), _object(data, "Web")
    return (
        used == {"TCP", "Web"}
        and list(tcp) == ["443"]
        and all(_proxies(_field(site, "Handlers"), target) for site in web.values())
    )


def _proxies(handlers: object, target: str) -> bool:
    """Whether a site's only handler passes everything to ``target``."""
    paths = cast(dict[str, object], handlers) if isinstance(handlers, dict) else {}
    return list(paths) == ["/"] and _field(paths["/"], "Proxy") == target


def parse_whois(data: object) -> Peer | None:
    """``tailscale whois --json`` read; ``None`` if it is not what Tailscale says."""
    node, profile = _field(data, "Node"), _field(data, "UserProfile")
    user_id, login = _id(_field(profile, "ID")), _text(_field(profile, "LoginName"))
    if node is None or user_id is None or login is None:
        return None
    name = _text(_field(node, "Name"))
    device = _text(_field(node, "ComputedName")) or (name.split(".", 1)[0] if name else login)
    tagged = bool(_field(node, "Tags"))
    return Peer(user_id=None if tagged else user_id, login=login, device=device)


async def _json(*args: str, cli: str) -> object:
    """A ``tailscale`` command's JSON output; ``None`` if there is no Tailscale here,
    tailscaled does not answer, or the command fails (``whois`` of a stranger)."""
    with anyio.move_on_after(TIMEOUT):
        try:
            result = await anyio.run_process([cli, *args], check=False)
        except FileNotFoundError:
            return None
        if result.returncode != 0:
            return None
        try:
            return json.loads(result.stdout)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
    log.warning("tailscale %s did not answer in %.0f s", args[0], TIMEOUT)
    return None


async def status(cli: str = CLI) -> Status | None:
    """The box on its tailnet; ``None`` where there is no Tailscale, or tailscaled is not
    running."""
    return parse_status(await _json("status", "--json", "--peers=false", cli=cli))


async def serve_status(cli: str = CLI) -> object:
    """What ``tailscale serve status --json`` says; ``None`` if tailscaled did not answer,
    which is not the same as serving nothing (``{}``)."""
    return await _json("serve", "status", "--json", cli=cli)


async def whois(address: str, cli: str = CLI) -> Peer | None:
    """Who the node at ``address`` is; ``None`` if it is not on the box's tailnet."""
    if not is_tailnet_address(address):
        return None
    return parse_whois(await _json("whois", "--json", address, cli=cli))


_HTTPS_TARGET = f"unix:{HTTPS_SOCKET}"


class Tailscale:
    """nocs-system's side: join a tailnet (``tailscale.login``) and leave it
    (``tailscale.logout``), and switch HTTPS there on or off (``tailscale.https``).
    ``tailscale login`` runs in the background until the owner signs in with the link it
    gets, or gives up after ``LOGIN_TIMEOUT``."""

    def __init__(self, cli: str = CLI, link_wait: float = LINK_WAIT) -> None:
        self._cli = cli
        self._link_wait = link_wait
        self._tasks: anyio.abc.TaskGroup | None = None
        self._login: anyio.CancelScope | None = None
        self._https = anyio.Lock()

    async def run(self) -> None:
        async with anyio.create_task_group() as tasks:
            self._tasks = tasks
            try:
                await anyio.sleep_forever()
            finally:
                self._tasks = None

    async def login(self, args: Message) -> Message:
        """Start joining a tailnet; the sign-in link, once Tailscale's servers give one."""
        _no_args(args)
        current = await status(self._cli)
        if current is None:
            raise HelperError("failed", "Tailscale is not running on this box")
        if current.state == "running":
            raise HelperError("invalid", "the box is on a tailnet already: log out first")
        if self._login is None:
            if self._tasks is None:
                raise HelperError("failed", "nocs-system is not ready for Tailscale yet")
            await self._tasks.start(self._sign_in)
        with anyio.move_on_after(self._link_wait):
            while True:
                now = await status(self._cli)
                if now is not None and (now.auth_url or now.state in ("running", "needs_approval")):
                    return {"auth_url": now.auth_url, "state": now.state}
                await anyio.sleep(0.5)
        if self._login is not None:
            self._login.cancel()
        raise HelperError(
            "failed", "Tailscale gave no sign-in link: the box needs the internet to join"
        )

    async def logout(self, args: Message) -> Message:
        """Leave the tailnet: the box's node is removed from it."""
        _no_args(args)
        if self._login is not None:
            self._login.cancel()
        try:
            result = await anyio.run_process([self._cli, "logout"], check=False)
        except FileNotFoundError as e:
            raise HelperError("failed", "Tailscale is not installed") from e
        if result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip()
            raise HelperError("failed", f"tailscale logout: {detail or result.returncode}")
        log.info("left the tailnet")
        return {}

    async def https(self, args: Message) -> Message:
        """Answer HTTPS on the tailnet with a certificate for the box's name, or stop."""
        on = args.get("on")
        if not isinstance(on, bool) or set(args) != {"on"}:
            raise HelperError("invalid", "the arguments are {on: <boolean>}")
        async with self._https:
            current = await status(self._cli)
            if current is None or current.state != "running" or current.name is None:
                raise HelperError("failed", "the box is not on a tailnet with MagicDNS")
            if on:
                await self._certificate(current)
            # Read again: the box may have left its tailnet, or been renamed, while it
            # waited for the certificate, which is for that name.
            now = await status(self._cli)
            if now is None or now.state != "running" or now.name != current.name:
                raise HelperError("failed", "the box's name on the tailnet changed: try again")
            serving = await serve_status(self._cli)
            if serving is None:
                raise HelperError("failed", "tailscaled did not answer: try again")
            serves = parse_serve(serving, current.name, _HTTPS_TARGET)
            if serves_only(serving, _HTTPS_TARGET) and not (on and serves):
                # A name the box no longer has goes too: the tool turns off only this one.
                await self._tool("serve", "reset")
            elif serves and not on:
                await self._tool("serve", "--yes", "--https=443", "off")
            if on and not serves:
                await self._tool("serve", "--bg", "--yes", "--https=443", _HTTPS_TARGET)
            log.info("HTTPS is %s for %s", "on" if on else "off", current.name)
        return {}

    async def _certificate(self, box: Status) -> None:
        name = box.name
        if name is None or not box.certifiable:
            raise HelperError(
                "failed", "HTTPS certificates are off in the tailnet: see Tailscale's admin console"
            )
        # The certificate first, so that HTTPS is on only once it works (and the box's
        # plain HTTP may lead there). It is kept, and renewed, by tailscaled; here it is
        # only asked for: "-" because the tool would replace any file it is given.
        await self._tool(
            "cert", "--cert-file=-", "--key-file=-", name, timeout=CERT_TIMEOUT, quiet=True
        )

    async def _tool(self, *args: str, timeout: float = SERVE_TIMEOUT, quiet: bool = False) -> None:
        """Run ``tailscale`` with ``args``; ``HelperError("failed")`` with what it says
        (its standard error only if ``quiet``: the other one holds a private key)."""
        with anyio.move_on_after(timeout):
            try:
                result = await anyio.run_process([self._cli, *args], check=False)
            except FileNotFoundError as e:
                raise HelperError("failed", "Tailscale is not installed") from e
            if result.returncode == 0:
                return
            said = result.stderr if quiet else result.stderr + result.stdout
            detail = said.decode(errors="replace").strip()
            raise HelperError("failed", f"tailscale {args[0]}: {detail or result.returncode}")
        raise HelperError("failed", f"tailscale {args[0]} did not end in {timeout:.0f} s")

    async def _sign_in(self, *, task_status: anyio.abc.TaskStatus[None]) -> None:
        argv = [self._cli, "login", "--accept-dns=false", f"--timeout={LOGIN_TIMEOUT}s"]
        with anyio.CancelScope() as scope:
            self._login = scope
            task_status.started()
            try:
                result = await anyio.run_process(argv, check=False)
            except FileNotFoundError:
                log.warning("tailscale is not installed")
                return
            finally:
                self._login = None
            if result.returncode == 0:
                log.info("joined a tailnet")
            else:
                detail = result.stderr.decode(errors="replace").strip()
                log.info("tailscale login ended: %s", detail or result.returncode)


def _no_args(args: Message) -> None:
    if args:
        raise HelperError("invalid", f"unexpected arguments: {', '.join(sorted(args))}")
