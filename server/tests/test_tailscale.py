# Starlette's TestClient is typed against the `httpx2` package; with plain `httpx`
# installed its response types are unknown to pyright.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Tailscale: the box on a tailnet, its owner's devices paired without the passphrase,
and nocs-system joining and leaving, with a fake ``tailscale`` on the PATH."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
import websockets
from fastapi.testclient import TestClient
from owner import PASSPHRASE, pair_owner
from starlette.types import Receive, Scope, Send

from nocs.api import create_app
from nocs.api.auth import COOKIE, SECURE_COOKIE
from nocs.api.schemas import AppState, TailscaleHttps, TailscaleState
from nocs.config import Settings
from nocs.services.tailscale import HTTPS_TIMEOUT, LOGIN_TIMEOUT, TailscaleService
from nocs.state import StateStore
from nocs.system.operations import Context
from nocs.system.protocol import HelperError, Message
from nocs.system.server import Config, Helper
from nocs.system.tailscale import (
    CERT_TIMEOUT,
    HTTPS_SOCKET,
    LINK_WAIT,
    SERVE_TIMEOUT,
    TIMEOUT,
    Peer,
    Status,
    Tailscale,
    is_tailnet_address,
    parse_serve,
    parse_status,
    parse_whois,
)

BOX_IP = "100.101.102.103"
PHONE_IP = "100.64.0.7"
FRIEND_IP = "100.64.0.8"
TAGGED_IP = "100.64.0.9"
OWNER_ID = 1111
BOX_NAME = "nocs.tail-home.ts.net"


def status_json(
    *, state: str = "Running", tags: list[str] | None = None, certs: bool = True
) -> dict[str, object]:
    """What ``tailscale status --json --peers=false`` says, less what NOCS ignores."""
    if state != "Running":
        return {"BackendState": state, "AuthURL": "", "Self": {"DNSName": "", "UserID": 0}}
    me: dict[str, object] = {
        "DNSName": f"{BOX_NAME}.",
        "HostName": "nocs",
        "TailscaleIPs": [BOX_IP, "fd7a:115c:a1e0::1"],
        "UserID": OWNER_ID,
    }
    if tags:
        me["Tags"] = tags
    return {
        "BackendState": "Running",
        "AuthURL": "",
        "Self": me,
        "CertDomains": [BOX_NAME] if certs else None,
        "User": {str(OWNER_ID): {"ID": OWNER_ID, "LoginName": "owner@example.com"}},
        "CurrentTailnet": {"Name": "owner@example.com", "MagicDNSSuffix": "tail-home.ts.net"},
    }


def serve_json(target: str = f"unix:{HTTPS_SOCKET}", name: str = BOX_NAME) -> Message:
    """What ``tailscale serve status --json`` says while it serves ``target``."""
    return {
        "TCP": {"443": {"HTTPS": True}},
        "Web": {f"{name}:443": {"Handlers": {"/": {"Proxy": target}}}},
    }


def whois_json(user: int, login: str, name: str, tags: list[str] | None = None) -> Message:
    node: dict[str, object] = {"Name": f"{name}.tail-home.ts.net.", "ComputedName": name}
    if tags:
        node["Tags"] = tags
    return {"Node": node, "UserProfile": {"ID": user, "LoginName": login}}


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake ``tailscale``: ``status`` prints ``status.json``, ``whois --json <ip>``
    ``whois-<ip>.json`` (else "peer not found"), ``login`` turns the status into
    ``login.json`` and waits like the real one, ``logout`` leaves the tailnet, ``serve``
    turns HTTPS on or off in ``serve.json``, and ``cert`` gives a key unless
    ``cert-error`` says why not; every call goes to ``calls.log``."""
    answers = tmp_path / "answers"
    answers.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "tailscale"
    script.write_text(f"""#!/bin/sh
echo "tailscale $*" >> "{answers}/calls.log"
case "$1" in
  status) cat "{answers}/status.json" ;;
  whois) if [ -f "{answers}/whois-$3.json" ]; then cat "{answers}/whois-$3.json";
         else echo "peer not found" >&2; exit 1; fi ;;
  login) cp "{answers}/login.json" "{answers}/status.json"; exec sleep 30 ;;
  serve) case "$*" in
      *" status "*) cat "{answers}/serve.json" 2>/dev/null || echo "{{}}" ;;
      *" off"|*" reset") rm -f "{answers}/serve.json" ;;
      *) cp "{answers}/serving.json" "{answers}/serve.json" ;;
    esac ;;
  cert) echo PRIVATE
        if [ -f "{answers}/cert-error" ]; then cat "{answers}/cert-error" >&2; exit 1; fi
        if [ -f "{answers}/after-cert.json" ]; then
          cp "{answers}/after-cert.json" "{answers}/status.json"
        fi ;;
  logout) echo '{{"BackendState": "NeedsLogin", "AuthURL": ""}}' > "{answers}/status.json" ;;
esac
""")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    (answers / "status.json").write_text(json.dumps(status_json()))
    (answers / "serving.json").write_text(json.dumps(serve_json()))
    whois = {
        PHONE_IP: whois_json(OWNER_ID, "owner@example.com", "pixel-8"),
        FRIEND_IP: whois_json(2222, "friend@example.com", "friends-laptop"),
        TAGGED_IP: whois_json(OWNER_ID, "tagged-devices", "server", tags=["tag:server"]),
    }
    for ip, answer in whois.items():
        (answers / f"whois-{ip}.json").write_text(json.dumps(answer))
    return answers


def calls(tools: Path) -> list[str]:
    log = tools / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


# -- what Tailscale says ---------------------------------------------------------


def test_parse_status() -> None:
    assert parse_status(status_json()) == Status(
        "running",
        name=BOX_NAME,
        ips=(BOX_IP, "fd7a:115c:a1e0::1"),
        tailnet="owner@example.com",
        user_id=OWNER_ID,
        login="owner@example.com",
        cert_domains=(BOX_NAME,),
    )
    no_certs = parse_status(status_json(certs=False))
    assert no_certs is not None
    assert not no_certs.certifiable
    tagged = parse_status(status_json(tags=["tag:astro"]))
    assert tagged is not None
    assert (tagged.user_id, tagged.login) == (None, None)
    url = "https://login.tailscale.com/a/abc123"
    assert parse_status({"BackendState": "NeedsLogin", "AuthURL": url}) == Status(
        "needs_login", auth_url=url
    )
    assert parse_status({"BackendState": "NeedsMachineAuth"}) == Status("needs_approval")
    assert parse_status({"BackendState": "Mystery"}) == Status("starting")
    # Only a link to Tailscale's own HTTPS pages is passed on to the app.
    assert parse_status({"BackendState": "NeedsLogin", "AuthURL": "javascript:x"}) == Status(
        "needs_login"
    )
    for nonsense in (None, [], "x", {"BackendState": 3}):
        assert parse_status(nonsense) is None


def test_parse_whois() -> None:
    assert parse_whois(whois_json(OWNER_ID, "owner@example.com", "pixel-8")) == Peer(
        OWNER_ID, "owner@example.com", "pixel-8"
    )
    tagged = parse_whois(whois_json(OWNER_ID, "tagged-devices", "server", tags=["tag:server"]))
    assert tagged == Peer(None, "tagged-devices", "server")
    no_computed = {
        "Node": {"Name": "ipad.tail-home.ts.net."},
        "UserProfile": {"ID": 5, "LoginName": "a@b"},
    }
    assert parse_whois(no_computed) == Peer(5, "a@b", "ipad")
    for nonsense in (None, {}, {"Node": {}, "UserProfile": {"ID": True, "LoginName": "a"}}):
        assert parse_whois(nonsense) is None


def test_parse_serve() -> None:
    target = f"unix:{HTTPS_SOCKET}"
    assert parse_serve(serve_json(), BOX_NAME, target)
    assert not parse_serve(serve_json("http://127.0.0.1:3000"), BOX_NAME, target)
    # Renamed since: the certificate is for the old name.
    assert not parse_serve(serve_json(name="old.tail-home.ts.net"), BOX_NAME, target)
    plain = serve_json() | {"TCP": {"443": {"HTTP": True}}}
    assert not parse_serve(plain, BOX_NAME, target)
    for nonsense in (None, {}, [], {"Web": 3, "TCP": {"443": {"HTTPS": True}}}):
        assert not parse_serve(nonsense, BOX_NAME, target)


@pytest.mark.parametrize(
    ("address", "tailnet"),
    [
        ("100.64.0.1", True),
        ("100.127.255.254", True),
        ("100.128.0.1", False),
        ("192.168.1.10", False),
        ("fd7a:115c:a1e0::5", True),
        ("::ffff:100.64.0.1", True),
        ("fe80::1", False),
        ("testclient", False),
        (None, False),
    ],
)
def test_tailnet_addresses(address: str | None, tailnet: bool) -> None:
    assert is_tailnet_address(address) is tailnet


def test_the_names_of_the_box() -> None:
    box = parse_status(status_json())
    assert box is not None
    for host in (BOX_NAME, "NOCS.tail-home.ts.net.", BOX_IP, "fd7a:115c:a1e0::1"):
        assert box.names_box(host), host
    # Not the short name: a hostile network's DNS may own a single label.
    for host in ("nocs", "nocs.local", "evil.example", "192.168.1.5", "", None):
        assert not box.names_box(host), host


# -- nocsd: the state and the owner -------------------------------------------------


async def test_the_state_says_where_the_box_is(tools: Path) -> None:
    store = StateStore()
    service = TailscaleService(store, perform=_no_helper)
    assert store.get(("tailscale",)) is None
    await service.read()
    state = TailscaleState.model_validate(store.get(("tailscale",)))
    assert state.state == "running"
    assert state.name == BOX_NAME
    assert state.user == "owner@example.com"
    assert state.signing_in is False
    AppState.model_validate(store.snapshot())


async def test_without_tailscale_there_is_no_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    store = StateStore()
    service = TailscaleService(store, perform=_no_helper)
    assert await service.read() is None
    assert store.get(("tailscale",)) is None


async def test_only_the_owners_devices_by_the_boxs_name(tools: Path) -> None:
    service = TailscaleService(StateStore(), perform=_no_helper)
    peer = await service.owner(PHONE_IP, f"{BOX_NAME}:80")
    assert peer == Peer(OWNER_ID, "owner@example.com", "pixel-8")
    assert await service.owner(PHONE_IP, "[fd7a:115c:a1e0::1]:80") == peer
    assert await service.owner(FRIEND_IP, BOX_NAME) is None  # someone else's
    assert await service.owner(TAGGED_IP, BOX_NAME) is None  # a tagged node has no owner
    assert await service.owner("100.64.0.99", BOX_NAME) is None  # not on the tailnet
    assert await service.owner(PHONE_IP, "rebound.example") is None  # DNS rebinding
    assert await service.owner(PHONE_IP, "nocs") is None  # a short name, rebound
    # A process on the box itself: its node is the owner's too.
    (tools / f"whois-{BOX_IP}.json").write_text(
        json.dumps(whois_json(OWNER_ID, "owner@example.com", "nocs"))
    )
    assert await service.owner(BOX_IP, BOX_NAME) is None
    assert await service.owner(f"::ffff:{BOX_IP}", BOX_NAME) is None
    assert await service.owner(PHONE_IP, None) is None
    whois_before = sum("whois" in c for c in calls(tools))
    assert await service.owner("192.168.1.20", BOX_NAME) is None  # the LAN: not asked
    assert sum("whois" in c for c in calls(tools)) == whois_before


async def test_a_tagged_box_has_no_owner(tools: Path) -> None:
    (tools / "status.json").write_text(json.dumps(status_json(tags=["tag:astro"])))
    service = TailscaleService(StateStore(), perform=_no_helper)
    assert await service.owner(PHONE_IP, BOX_NAME) is None


async def test_a_box_off_the_tailnet_has_no_owner(tools: Path) -> None:
    (tools / "status.json").write_text(json.dumps(status_json(state="Stopped")))
    service = TailscaleService(StateStore(), perform=_no_helper)
    assert await service.owner(PHONE_IP, BOX_NAME) is None


async def _no_helper(op: str, args: Message, timeout: float) -> Message:
    raise AssertionError(f"{op} {args} reached nocs-system")


async def test_the_sign_in_link_is_only_the_askers(tools: Path) -> None:
    """The link puts the box on whoever's tailnet opens it first: the owner who asks to
    join gets it, the state (which reaches diagnostics) only that a sign-in waits."""
    url = "https://login.tailscale.com/a/abc123"
    asked: list[tuple[str, float]] = []

    async def helper(op: str, args: Message, timeout: float) -> Message:
        asked.append((op, timeout))
        (tools / "status.json").write_text(
            json.dumps({"BackendState": "NeedsLogin", "AuthURL": url})
        )
        return {"auth_url": url, "state": "needs_login"}

    store = StateStore()
    service = TailscaleService(store, perform=helper)
    assert await service.login() == url
    # nocs-system waits up to LINK_WAIT for the link: nocsd waits longer for it.
    assert asked == [("tailscale.login", LOGIN_TIMEOUT)]
    assert LOGIN_TIMEOUT > LINK_WAIT + TIMEOUT
    state = TailscaleState.model_validate(store.get(("tailscale",)))
    assert state.signing_in is True
    assert url not in json.dumps(store.snapshot())


# -- the API ----------------------------------------------------------------------


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(config_dir=tmp_path / "config", data_dir=tmp_path / "data")


def client(settings: Settings, address: str, host: str = BOX_NAME) -> TestClient:
    return TestClient(create_app(settings), base_url=f"http://{host}", client=(address, 50000))


def test_the_owners_phone_pairs_without_the_passphrase(tools: Path, settings: Settings) -> None:
    with TestClient(create_app(settings)) as first:
        pair_owner(first)  # the passphrase is set on the box's network
    with client(settings, PHONE_IP) as phone:
        status = phone.get("/api/auth").json()
        assert status["role"] is None
        assert status["tailscale"] == {"login": "owner@example.com", "device": "pixel-8"}
        response = phone.post("/api/auth/pair/tailscale", json={"name": "Pixel 8"})
        assert response.status_code == 201, response.text
        assert response.json()["name"] == "Pixel 8"
        assert response.cookies[COOKIE]
        status = phone.get("/api/auth").json()
        assert status["role"] == "owner"
        assert status["tailscale"] is None  # paired already
        assert phone.get("/api/state").status_code == 200


def test_tailscale_pairing_is_refused(tools: Path, settings: Settings) -> None:
    with client(settings, PHONE_IP) as phone:
        # Before the passphrase is set: it is set first, on the box's network.
        assert phone.get("/api/auth").json()["tailscale"] is None
        response = phone.post("/api/auth/pair/tailscale", json={"name": "Pixel"})
        assert response.status_code == 409, response.text
        assert (
            phone.post(
                "/api/auth/setup", json={"passphrase": PASSPHRASE, "name": "Pixel"}
            ).status_code
            == 201
        )
    cases = [
        (FRIEND_IP, BOX_NAME),  # another user of the tailnet
        (TAGGED_IP, BOX_NAME),
        (PHONE_IP, "rebound.example"),  # the owner's browser on a page rebound to the box
        ("192.168.1.20", BOX_NAME),  # not from the tailnet
    ]
    for address, host in cases:
        with client(settings, address, host) as other:
            assert other.get("/api/auth").json()["tailscale"] is None
            response = other.post("/api/auth/pair/tailscale", json={"name": "Other"})
            assert response.status_code == 403, (address, host, response.text)
            assert COOKIE not in response.cookies
    with client(settings, PHONE_IP) as phone:
        response = phone.post("/api/auth/pair/tailscale", json={"name": " "})
        assert response.status_code == 422, response.text


def test_join_and_leave_need_nocs_system(tools: Path, settings: Settings) -> None:
    with client(settings, "192.168.1.20", "nocs.local") as owner:
        pair_owner(owner)
        response = owner.post("/api/system/tailscale/login")
        assert response.status_code == 503, response.text
        assert "tailscale.login" in response.json()["detail"]


# -- nocs-system: joining and leaving ---------------------------------------------------


@asynccontextmanager
async def running() -> AsyncGenerator[Tailscale]:
    """nocs-system's actor, running as the helper runs it."""
    actor = Tailscale(link_wait=3.0)
    async with anyio.create_task_group() as tg:
        tg.start_soon(actor.run)
        await anyio.sleep(0.1)
        yield actor
        tg.cancel_scope.cancel()


async def test_login_gives_the_sign_in_link(tools: Path) -> None:
    (tools / "status.json").write_text(json.dumps(status_json(state="NeedsLogin")))
    url = "https://login.tailscale.com/a/abc123"
    (tools / "login.json").write_text(json.dumps({"BackendState": "NeedsLogin", "AuthURL": url}))
    async with running() as actor:
        assert await actor.login({}) == {"auth_url": url, "state": "needs_login"}
        assert "tailscale login --accept-dns=false --timeout=600s" in calls(tools)
        # Asked again while the first one waits: the same link, no second login.
        assert await actor.login({}) == {"auth_url": url, "state": "needs_login"}
        assert sum(c.startswith("tailscale login") for c in calls(tools)) == 1
        assert await actor.logout({}) == {}
        assert "tailscale logout" in calls(tools)


async def test_login_without_internet_gives_up(tools: Path) -> None:
    stuck = json.dumps(status_json(state="NeedsLogin"))
    (tools / "status.json").write_text(stuck)
    (tools / "login.json").write_text(stuck)
    async with running() as actor:
        with pytest.raises(HelperError, match="needs the internet"):
            await actor.login({})


async def test_login_refuses(tools: Path) -> None:
    async with running() as actor:
        with pytest.raises(HelperError, match="already"):
            await actor.login({})  # running already
        with pytest.raises(HelperError, match="unexpected"):
            await actor.login({"key": "x"})
        (tools / "status.json").write_text("tailscaled is not running")
        with pytest.raises(HelperError, match="not running"):
            await actor.login({})


# -- HTTPS ----------------------------------------------------------------------------


async def test_https_gets_a_certificate_then_serves(tools: Path) -> None:
    async with running() as actor:
        assert await actor.https({"on": True}) == {}
        done = [c for c in calls(tools) if "status" not in c]
        assert done == [
            f"tailscale cert --cert-file=- --key-file=- {BOX_NAME}",
            f"tailscale serve --bg --yes --https=443 unix:{HTTPS_SOCKET}",
        ]
        assert await actor.https({"on": True}) == {}  # on already
        assert sum("--bg" in c for c in calls(tools)) == 1
        assert await actor.https({"on": False}) == {}
        assert calls(tools)[-1] == "tailscale serve reset"
        assert await actor.https({"on": False}) == {}  # off already: nothing to do
        assert sum(c.endswith(" reset") for c in calls(tools)) == 1


async def test_https_leaves_what_else_tailscale_serves(tools: Path) -> None:
    shared = serve_json()
    shared["TCP"] = {"443": {"HTTPS": True}, "8443": {"HTTPS": True}}
    (tools / "serve.json").write_text(json.dumps(shared))
    async with running() as actor:
        await actor.https({"on": False})
        assert calls(tools)[-1] == "tailscale serve --yes --https=443 off"


async def test_https_forgets_a_name_the_box_had(tools: Path) -> None:
    async with running() as actor:
        for on in (True, False):
            (tools / "calls.log").unlink(missing_ok=True)
            (tools / "serve.json").write_text(json.dumps(serve_json(name="old.tail.ts.net")))
            await actor.https({"on": on})
            assert "tailscale serve reset" in calls(tools)
            assert any("--bg" in c for c in calls(tools)) is on


async def test_https_says_when_tailscaled_does_not_answer(tools: Path) -> None:
    """Off is not reported done while HTTPS may still be on."""
    (tools / "serve.json").write_text("not JSON")
    async with running() as actor:
        with pytest.raises(HelperError, match="did not answer"):
            await actor.https({"on": False})
    # And nocsd keeps what it knew, rather than show it off.
    target = Path("/run/nocsd/https.sock")
    (tools / "serve.json").write_text(json.dumps(serve_json()))
    service = TailscaleService(StateStore(), perform=_no_helper, https_socket=target)
    await service.read()
    (tools / "serve.json").write_text("not JSON")
    await service.read()
    assert service.https_name == BOX_NAME


async def test_https_is_not_switched_on_for_another_name(tools: Path) -> None:
    """The box left its tailnet, or was renamed, while the certificate came."""
    moved = status_json()
    moved["Self"] = {"DNSName": "nocs.tail-other.ts.net.", "UserID": OWNER_ID}
    (tools / "after-cert.json").write_text(json.dumps(moved))
    async with running() as actor:
        with pytest.raises(HelperError, match="changed"):
            await actor.https({"on": True})
    assert not any("--bg" in c for c in calls(tools))


async def test_https_refuses(tools: Path) -> None:
    async with running() as actor:
        wrong: list[Message] = [{}, {"on": 1}, {"on": True, "target": "unix:/run/docker.sock"}]
        for args in wrong:
            with pytest.raises(HelperError, match="arguments"):
                await actor.https(args)
        (tools / "cert-error").write_text("acme: too many certificates")
        with pytest.raises(HelperError, match="acme: too many") as failed:
            await actor.https({"on": True})
        assert "PRIVATE" not in str(failed.value)  # what it prints holds the key
        assert not any("--bg" in c for c in calls(tools))  # not without a certificate
        (tools / "status.json").write_text(json.dumps(status_json(certs=False)))
        with pytest.raises(HelperError, match="certificates are off"):
            await actor.https({"on": True})
        (tools / "status.json").write_text(json.dumps(status_json(state="NeedsLogin")))
        with pytest.raises(HelperError, match="not on a tailnet"):
            await actor.https({"on": True})


async def test_a_certificate_does_not_hold_up_the_helper(tools: Path) -> None:
    """It takes up to two minutes: a shutdown asked for meanwhile does not wait."""

    class Slow(Tailscale):
        async def https(self, args: Message) -> Message:
            await anyio.sleep_forever()
            raise AssertionError

    config = Config(
        uid=os.getuid(),
        gid=os.getgid(),
        enabled=frozenset({"tailscale"}),
        context=Context(tailscale=Slow()),
    )
    helper = Helper(config)
    async with anyio.create_task_group() as tg:
        tg.start_soon(helper.reply, b'{"id": 1, "op": "tailscale.https", "args": {"on": true}}')
        await anyio.sleep(0.05)
        with anyio.fail_after(5):
            await helper.reply(b'{"id": 2, "op": "tailscale.logout", "args": {}}')
        tg.cancel_scope.cancel()


async def test_the_state_says_whether_https_is_on(tools: Path, tmp_path: Path) -> None:
    socket_path = tmp_path / "https.sock"
    target = f"unix:{socket_path}"
    asked: list[tuple[str, Message, float]] = []

    async def helper(op: str, args: Message, timeout: float) -> Message:
        asked.append((op, args, timeout))
        (tools / "serve.json").write_text(json.dumps(serve_json(target)))
        return {}

    store = StateStore()
    service = TailscaleService(store, perform=helper, https_socket=socket_path)
    https = lambda: TailscaleState.model_validate(store.get(("tailscale",))).https  # noqa: E731
    await service.read()
    assert https() == TailscaleHttps(on=False, available=True, target=target)
    assert service.https_name is None
    await service.set_https(True)
    assert asked == [("tailscale.https", {"on": True}, HTTPS_TIMEOUT)]
    assert HTTPS_TIMEOUT > CERT_TIMEOUT + 2 * SERVE_TIMEOUT + 3 * TIMEOUT
    assert https() == TailscaleHttps(on=True, available=True, target=target)
    assert service.https_name == BOX_NAME
    (tools / "serve.json").unlink()
    (tools / "status.json").write_text(json.dumps(status_json(certs=False)))
    await service.read()
    assert https() == TailscaleHttps(on=False, available=False, target=target)
    # Where nocsd does not listen for it, there is nothing to offer.
    plain = StateStore()
    await TailscaleService(plain, perform=helper).read()
    assert TailscaleState.model_validate(plain.get(("tailscale",))).https is None


def forwarded(
    address: str = PHONE_IP, host: str = BOX_NAME, proto: str = "https"
) -> dict[str, str]:
    """What tailscaled adds to a request it passes on (and "localhost" as its Host)."""
    return {
        "Host": "localhost",
        "X-Forwarded-For": address,
        "X-Forwarded-Host": host,
        "X-Forwarded-Proto": proto,
    }


@pytest.fixture
def https_settings(settings: Settings, tmp_path: Path, tools: Path) -> Settings:
    path = tmp_path / "https.sock"
    (tools / "serve.json").write_text(json.dumps(serve_json(f"unix:{path}")))
    return settings.model_copy(update={"tailscale_socket": path})


def by_socket(settings: Settings, headers: dict[str, str]) -> TestClient:
    """A client whose requests come in by the Unix socket, as uvicorn tells it."""
    app = create_app(settings)

    async def behind(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            scope = {**scope, "server": (str(settings.tailscale_socket), None), "client": None}
        await app(scope, receive, send)

    return TestClient(behind, base_url=f"https://{BOX_NAME}", headers=headers)


def test_the_owners_phone_pairs_over_https(https_settings: Settings) -> None:
    with TestClient(create_app(https_settings)) as first:
        pair_owner(first)
    origin = {"Origin": f"https://{BOX_NAME}"}
    with by_socket(https_settings, forwarded()) as phone:
        status = phone.get("/api/auth").json()
        assert status["tailscale"] == {"login": "owner@example.com", "device": "pixel-8"}
        response = phone.post("/api/auth/pair/tailscale", json={"name": "Pixel 8"}, headers=origin)
        assert response.status_code == 201, response.text
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(f"{SECURE_COOKIE}=")
        assert "Secure" in cookie
        assert "Domain" not in cookie  # as __Host- asks
        assert phone.get("/api/auth").json()["role"] == "owner"
        # A page that came over plain HTTP from that name is another origin.
        plain = phone.put(
            "/api/auth/observer",
            json={"enabled": True},
            headers={"Origin": f"http://{BOX_NAME}"},
        )
        assert plain.status_code == 403, plain.text
        me = phone.get("/api/auth").json()["device"]["id"]
        gone = phone.delete(f"/api/auth/devices/{me}", headers=origin)
        assert gone.status_code == 204
        cleared = gone.headers.get_list("set-cookie")
        for name in (COOKIE, SECURE_COOKIE):
            assert any(c.startswith(f"{name}=") and "Secure" in c for c in cleared), name


def test_a_paired_device_stays_paired_when_https_comes_and_goes(https_settings: Settings) -> None:
    with client(https_settings, PHONE_IP) as plain:
        token = pair_owner(plain)
    with by_socket(https_settings, forwarded()) as phone:
        response = phone.get("/api/auth", headers={"Cookie": f"{COOKIE}={token}"})
        assert response.json()["role"] == "owner"
        # Its own cookie over HTTPS: the plain one is left for when HTTPS is off.
        assert response.headers["set-cookie"].startswith(f"{SECURE_COOKIE}={token};")


@pytest.mark.parametrize(
    "headers",
    [
        forwarded(address=FRIEND_IP),
        forwarded(address=TAGGED_IP),
        forwarded(address=BOX_IP),  # a process on the box, by its own name
        forwarded(address="192.168.1.20"),
        forwarded(host="rebound.example"),
    ],
)
def test_https_offers_the_tailnet_only_to_the_owner(
    https_settings: Settings, headers: dict[str, str]
) -> None:
    with TestClient(create_app(https_settings)) as first:
        pair_owner(first)
    with by_socket(https_settings, headers) as other:
        assert other.get("/api/auth").json()["tailscale"] is None
        response = other.post("/api/auth/pair/tailscale", json={"name": "Other"})
        assert response.status_code == 403, response.text


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": BOX_NAME},
        {"Host": BOX_NAME, "X-Forwarded-For": PHONE_IP},
        forwarded(address="not an address"),
        forwarded(address=f"{PHONE_IP}, {FRIEND_IP}"),
    ],
)
def test_the_socket_is_only_for_tailscale(
    https_settings: Settings, headers: dict[str, str]
) -> None:
    with by_socket(https_settings, headers) as stranger:
        assert stranger.get("/api/health").status_code == 400


def test_forwarded_headers_count_only_on_the_socket(https_settings: Settings) -> None:
    """On the TCP port anyone could write them, a local process too."""
    with TestClient(create_app(https_settings)) as first:
        pair_owner(first)
    with client(https_settings, "127.0.0.1", BOX_NAME) as local:
        headers = forwarded() | {"Host": BOX_NAME}
        assert local.get("/api/auth", headers=headers).json()["tailscale"] is None
        response = local.post("/api/auth/pair/tailscale", json={"name": "x"}, headers=headers)
        assert response.status_code == 403
        assert "set-cookie" not in response.headers


def wait_for_https(client: TestClient, on: bool) -> None:
    """Until nocsd has read Tailscale's status, which it does in the background."""
    pair_owner(client)
    for _ in range(200):
        now = client.get("/api/state").json()["state"]["tailscale"]
        if now is not None and now["https"]["on"] is on:
            return
        time.sleep(0.05)
    raise AssertionError(f"HTTPS is not {'on' if on else 'off'} yet")


def test_the_tailnet_name_leads_to_https(https_settings: Settings, tools: Path) -> None:
    with client(https_settings, PHONE_IP) as phone:
        wait_for_https(phone, on=True)
        moved = phone.get("/some/page?a=1", follow_redirects=False)
        assert moved.status_code == 307
        assert moved.headers["location"] == f"https://{BOX_NAME}/some/page?a=1"
        # The API stays, for pages open already, and so do the other names.
        assert phone.get("/api/health", follow_redirects=False).status_code == 200
        for host in ("nocs.local", BOX_IP, "nocs", "[", ""):
            response = phone.get("/", headers={"Host": host}, follow_redirects=False)
            assert response.status_code == 404, host  # no web app in this test
    (tools / "serve.json").unlink()
    with client(https_settings, PHONE_IP) as phone:
        wait_for_https(phone, on=False)
        assert phone.get("/", follow_redirects=False).status_code == 404
    # On, but the tailnet gives no certificates any more: nobody is sent there.
    (tools / "serve.json").write_text(
        json.dumps(serve_json(f"unix:{https_settings.tailscale_socket}"))
    )
    (tools / "status.json").write_text(json.dumps(status_json(certs=False)))
    with client(https_settings, PHONE_IP) as phone:
        wait_for_https(phone, on=True)
        assert phone.get("/", follow_redirects=False).status_code == 404


def test_browsers_ask_for_the_page_each_time(https_settings: Settings, tmp_path: Path) -> None:
    """Else they show the one they kept, and never see that the name leads to HTTPS."""
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<html></html>")
    (web / "assets" / "index-abc.js").write_text("")
    settings = https_settings.model_copy(update={"web_dir": web})
    with client(settings, "192.168.1.20", "nocs.local") as browser:
        page = browser.get("/")
        assert page.headers["cache-control"] == "no-cache"
        again = browser.get("/", headers={"If-None-Match": page.headers["etag"]})
        assert (again.status_code, again.headers["cache-control"]) == (304, "no-cache")
        assert "immutable" in browser.get("/assets/index-abc.js").headers["cache-control"]


def test_https_needs_nocs_system(https_settings: Settings) -> None:
    with client(https_settings, "192.168.1.20", "nocs.local") as owner:
        assert owner.put("/api/system/tailscale/https", json={"on": True}).status_code == 401
        pair_owner(owner)
        response = owner.put("/api/system/tailscale/https", json={"on": True})
        assert response.status_code == 503, response.text
        assert "tailscale.https" in response.json()["detail"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_nocsd_listens_on_both(tools: Path, tmp_path: Path) -> None:
    """The real server: HTTP and WebSockets by the port and by the Unix socket, where
    only its user (and root) connects; a socket left behind is replaced."""
    path, port = tmp_path / "run.sock", free_port()
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(path))
    env = {
        **os.environ,
        "NOCS_PORT": str(port),
        "NOCS_TAILSCALE_SOCKET": str(path),
        "NOCS_INDI_PORT": str(free_port()),
        "NOCS_PHD2_PORT": str(free_port()),
        "NOCS_GPSD_PORT": str(free_port()),
        "NOCS_CONFIG_DIR": str(tmp_path / "config"),
        "NOCS_DATA_DIR": str(tmp_path / "data"),
        "NOCS_SYSTEM_SOCKET": str(tmp_path / "no-socket"),
    }
    nocsd = subprocess.Popen(  # noqa: ASYNC220  (it starts at once)
        [sys.executable, "-m", "nocs"], env=env, stderr=subprocess.PIPE, text=True
    )
    ready = threading.Event()
    lines: list[str] = []

    def read() -> None:
        assert nocsd.stderr is not None
        for line in nocsd.stderr:
            lines.append(line)
            if "Uvicorn running on" in line:
                ready.set()

    threading.Thread(target=read, daemon=True).start()
    try:
        assert await anyio.to_thread.run_sync(ready.wait, 60), "".join(lines)
        assert path.stat().st_mode & 0o777 == 0o600
        pairing = {"passphrase": PASSPHRASE, "name": "tests"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as tcp:
            assert (await tcp.post("/api/auth/setup", json=pairing)).status_code == 201
            # What Tailscale would say counts for nothing here.
            answer = await tcp.get("/api/auth", headers=forwarded())
            assert answer.json()["tailscale"] is None
        transport = httpx.AsyncHTTPTransport(uds=str(path))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as uds:
            # Read before anything else asks: the Unix listener is up right after the port.
            assert (await uds.get("/api/health")).status_code == 400
            status = (await uds.get("/api/auth", headers=forwarded())).json()
            assert status["tailscale"] == {"login": "owner@example.com", "device": "pixel-8"}
            paired = await uds.post(
                "/api/auth/pair/tailscale", json={"name": "Pixel"}, headers=forwarded()
            )
            assert paired.status_code == 201, paired.text
            token = paired.cookies[SECURE_COOKIE]

        def connect(
            origin: str = f"https://{BOX_NAME}", by_tailscale: bool = True
        ) -> websockets.connect:
            said = {k: v for k, v in forwarded().items() if k != "Host"} if by_tailscale else {}
            return websockets.unix_connect(
                str(path),
                uri="ws://localhost/api/ws",  # the Host tailscaled sends
                origin=websockets.Origin(origin),
                additional_headers={**said, "Cookie": f"{SECURE_COOKIE}={token}"},
            )

        for refused in (
            connect(origin=f"http://{BOX_NAME}"),  # a page that came over plain HTTP
            connect(origin="https://evil.example"),
            connect(origin="http://localhost", by_tailscale=False),
        ):
            with pytest.raises(websockets.InvalidStatus) as status_error:
                await refused
            assert status_error.value.response.status_code == 403
        async with connect() as ws:
            await ws.send(json.dumps({"type": "hello"}))
            assert json.loads(await ws.recv())["type"] == "snapshot"
    finally:
        nocsd.terminate()
        code = await anyio.to_thread.run_sync(nocsd.wait, 30)
    assert code == 0, "".join(lines)
    # The log says who asked, not the socket.
    assert any(f'{PHONE_IP}:0 - "POST /api/auth/pair/tailscale' in line for line in lines)
