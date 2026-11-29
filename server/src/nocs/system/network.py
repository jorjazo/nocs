"""The appliance's Wi-Fi: access point, station, and the fallback between them
(ADR 0028), through NetworkManager.

The box may have several Wi-Fi interfaces (the Pi's own and USB adapters). The owner
gives each one a role: at most one is the **station** (it joins the known networks,
which every interface shares) and at most one the **access point**; the rest are off.
By default the Pi's own (``wlan0``) is the station and no interface is the access point.

One actor, ``Network.run``, owns the Wi-Fi: every ``TICK`` seconds, or as soon as
an operation asks, it looks at the devices and decides.

- An interface that is the access point keeps it up.
- A station keeps its network. While no interface is the access point (none is, or
  its adapter is unplugged), the station falls back to an access point of its own:
  at boot, known networks get ``BOOT_GRACE`` seconds; then the access point starts.
  A station that loses its network for ``LOST_GRACE`` seconds gives way to it. As an
  access point, it looks for known networks every ``RETRY_STATIONS`` seconds, and only
  while no client is associated: a phone on it is never cut off.
- When neither role's interface is plugged in, the first one there is the station.
- A station that stays connected but receives nothing for ``STALL_GRACE`` seconds,
  not even its gateway's answer to a ping, joins its network again: the Pi's Wi-Fi
  has stopped passing traffic while NetworkManager still called it connected, until
  the access point dropped it (17 minutes once) or the box was switched off.
- The known networks are bound to the station's interface, so that NetworkManager
  joins them there and nowhere else; the other interfaces are disconnected.

Connections are NetworkManager keyfiles that nocs-system writes itself (mode
0600), so that no password ever appears on a command line. Settings (the roles,
the country, the access point's name and password, the last join) live in
a JSON file of nocs-system's (mode 0600): the password is never sent to nocsd.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, cast

import anyio
import anyio.to_thread

from nocs.system.protocol import HelperError, Message

log = logging.getLogger("nocs.system")

TICK = 10.0
BOOT_GRACE = 60.0
LOST_GRACE = 30.0
RETRY_STATIONS = 300.0
JOIN_WAIT = 45
"""Seconds NetworkManager gets to join a network before the access point comes back."""
JOIN_DELAY = 2.0
"""Seconds before joining, so that the reply reaches the phone on the access point."""
AP_ID = "nocs-ap"
AP_ADDRESS = "10.42.0.1"
DEFAULT_PASSWORD = "nocsnocs"
"""The access point's password until the owner sets one (printed in the quick start); the
owner may keep it."""
COUNTRY_ANYWHERE = "00"
_REGDB = (
    "AD AE AF AI AL AM AN AR AS AT AU AW AZ BA BB BD BE BF BG BH BL BM BN BO BR BS BT BW "
    "BY BZ CA CF CH CI CL CN CO CR CU CX CY CZ DE DK DM DO DZ EC EE EG ES ET FI FM FO FR "
    "GB GD GE GF GH GI GL GP GR GT GU GY HK HN HR HT HU ID IE IL IM IN IR IS IT JM JO JP "
    "KE KH KN KP KR KW KY KZ LB LC LI LK LS LT LU LV MA MC MD ME MF MH MK MN MO MP MQ MR "
    "MT MU MV MW MX MY NA NG NI NL NO NP NZ OM PA PE PF PG PH PK PL PM PR PT PW PY QA RE "
    "RO RS RU RW SA SE SG SI SK SM SN SR SV SX SY TC TD TG TH TN TR TT TW TZ UA UG US UY "
    "UZ VA VC VE VI VN VU WF WS YE YT ZA ZW "
)
COUNTRIES = frozenset(_REGDB.split())
"""The countries of the kernel's regulatory database (wireless-regdb 2026.05.30 in Ubuntu
26.04): ``iw reg set`` leaves the radio on the world domain for any other."""
SCAN_WAIT = 20
"""Seconds NetworkManager gets for a scan the owner asked for."""
STALL_GRACE = 60.0
"""Seconds a connected station may receive nothing before it joins its network again."""

PRIMARY = "wlan0"
"""The Pi's own Wi-Fi: the station until the owner says otherwise."""
UNUSABLE = frozenset({"unavailable", "unmanaged"})
"""NetworkManager's states of an interface it cannot use (switched off, no driver)."""
_INTERFACE = re.compile(r"[A-Za-z0-9_.-]{1,15}")

type Role = Literal["station", "ap", "off"]


@dataclass(slots=True)
class Settings:
    station: str | None = PRIMARY
    """The interface that joins the known networks."""
    ap: str | None = None
    """The interface that is the access point; ``None``: the station falls back to one."""
    country: str = COUNTRY_ANYWHERE
    ap_ssid: str | None = None
    """``None``: ``NOCS-xxxx`` from the Pi's serial number."""
    ap_password: str = DEFAULT_PASSWORD
    set_up: bool = False
    """The owner has set the access point (the first run), whatever its password."""
    last_join: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class Paths:
    state: Path = Path("/var/lib/nocs-system/network.json")
    connections: Path = Path("/etc/NetworkManager/system-connections")
    dnsmasq: Path = Path("/etc/NetworkManager/dnsmasq-shared.d/nocs.conf")
    serial: Path = Path("/proc/device-tree/serial-number")
    interfaces: Path = Path("/sys/class/net")


@dataclass(frozen=True, slots=True)
class Device:
    """A Wi-Fi interface as NetworkManager sees it."""

    state: str = "unavailable"
    connection: str | None = None

    @property
    def mode(self) -> Literal["ap", "station", "none"]:
        if self.state != "connected" or self.connection is None:
            return "none"
        return "ap" if self.connection == AP_ID else "station"


@dataclass(slots=True)
class _Timers:
    started: float
    lost_since: float | None = None
    last_try: float = float("-inf")
    booting: bool = True
    pending_join: tuple[str, str | None] | None = None
    pending_ap: bool = False
    """New access point settings, to apply if it is on."""
    watched: str | None = None
    """The interface whose traffic ``received`` counts."""
    received: int | None = None
    """The station's received packets at the last tick."""
    silent_since: float | None = None
    bound: str | None = None
    """The interface the known networks were last bound to."""
    station: str | None = None
    """The station's interface at the last tick."""
    applied: tuple[str | None, str | None, frozenset[str]] | None = None
    """The roles (station, access point) and interfaces NetworkManager was last set for."""
    ap_failing_since: float | None = None
    """The access point's interface has failed to start it since then."""
    ap_skip_until: float = -math.inf
    """Until then, the access point's interface is given up on: the station falls back."""
    wake: anyio.Event = field(default_factory=anyio.Event)


# -- validation -------------------------------------------------------------------


def check_ssid(ssid: object) -> str:
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32:
        raise HelperError("invalid", "a network name is 1 to 32 bytes")
    if any(c in ssid for c in ";\\") or any(ord(c) < 32 for c in ssid):
        raise HelperError("invalid", "a network name has no control characters, ';' or '\\'")
    return ssid


def check_password(password: object) -> str:
    if not isinstance(password, str) or not 8 <= len(password) <= 63:
        raise HelperError("invalid", "a Wi-Fi password is 8 to 63 characters")
    if not password.isascii() or any(ord(c) < 32 for c in password):
        raise HelperError("invalid", "a Wi-Fi password is printable ASCII")
    return password


def check_interface(name: object) -> str | None:
    if name is None:
        return None
    if not isinstance(name, str) or not _INTERFACE.fullmatch(name):
        raise HelperError("invalid", "an interface is a name such as wlan0, or null")
    return name


def check_country(country: object) -> str:
    if not isinstance(country, str) or (country != COUNTRY_ANYWHERE and country not in COUNTRIES):
        raise HelperError("invalid", "a country is two letters (ISO 3166) the radio knows, e.g. CL")
    return country


# -- NetworkManager -------------------------------------------------------------


def split_terse(line: str) -> list[str]:
    """``nmcli -t`` fields: separated by ':', with ':' and '\\' escaped by '\\'."""
    fields: list[str] = []
    current, escaped = "", False
    for char in line:
        if escaped:
            current, escaped = current + char, False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append(current)
            current = ""
        else:
            current += char
    fields.append(current)
    return fields


def in_range(output: str, exclude: str | None = None) -> list[Message]:
    """``nmcli -t -f SSID,SIGNAL,SECURITY device wifi list``: one entry per network
    name, its strongest signal (0 to 100), strongest first. Hidden networks (no name)
    and ``exclude`` (the box's own access point) are left out."""
    networks: dict[str, Message] = {}
    for line in output.splitlines():
        fields = split_terse(line)
        if len(fields) < 3 or not fields[0] or fields[0] == exclude:
            continue
        ssid, signal, security = fields[0], fields[1], fields[2].strip()
        strength = int(signal) if signal.isdigit() else 0
        seen = networks.get(ssid)
        if seen is None or strength > cast(int, seen["signal"]):
            networks[ssid] = {
                "ssid": ssid,
                "signal": strength,
                "secured": security not in ("", "--"),
            }
    return sorted(networks.values(), key=lambda n: (-cast(int, n["signal"]), str(n["ssid"])))


def keyfile(name: str, ssid: str, password: str | None, *, ap: bool, interface: str) -> str:
    lines = [
        "[connection]",
        f"id={name}",
        "type=wifi",
        f"interface-name={interface}",
        f"autoconnect={'false' if ap else 'true'}",
        "",
        "[wifi]",
        f"mode={'ap' if ap else 'infrastructure'}",
        f"ssid={ssid}",
        # Power saving makes the Pi miss frames: phones on the access point, and
        # stations that stop receiving.
        "powersave=2",
    ]
    if ap:
        lines.append("band=bg")
    if password is not None:
        lines += ["", "[wifi-security]", "key-mgmt=wpa-psk", f"psk={password}"]
    if ap:
        lines += ["", "[ipv4]", "method=shared", f"address1={AP_ADDRESS}/24", "", "[ipv6]"]
        lines.append("method=disabled")
    else:
        lines += ["", "[ipv4]", "method=auto", "", "[ipv6]", "method=auto"]
    return "\n".join(lines) + "\n"


def ap_modes(output: str) -> bool:
    """``iw phy <phy> info``: the radio can be an access point."""
    modes = False
    for line in output.splitlines():
        text = line.strip()
        if text.startswith("Supported interface modes:"):
            modes = True
        elif modes:
            if not text.startswith("* "):
                return False
            if text == "* AP":
                return True
    return False


def station_id(ssid: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", ssid)[:20]
    return f"nocs-{slug}-{hashlib.sha256(ssid.encode()).hexdigest()[:6]}"


@dataclass(frozen=True, slots=True)
class Known:
    """A station connection: its NetworkManager id, network name and interface."""

    id: str
    ssid: str
    interface: str


@dataclass(frozen=True, slots=True)
class Roles:
    """The interfaces that act now: the roles the owner gave, among those plugged in."""

    station: str | None
    ap: str | None

    @property
    def fallback(self) -> bool:
        """The station opens an access point of its own when it has no network."""
        return self.ap is None


class Network:
    def __init__(
        self,
        paths: Paths | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._paths = paths or Paths()
        self._now = monotonic
        self._settings = self._load()
        self._timers = _Timers(started=monotonic())
        self._ap_capable: dict[str, bool] = {}

    # -- operations --------------------------------------------------------------

    async def status(self, _: Message) -> Message:
        devices, ethernet = await self._devices()
        known = await self._known()
        names = {k.id: k.ssid for k in known}
        settings = self._settings
        listed = set(devices) | {n for n in (settings.station, settings.ap) if n is not None}
        interfaces: dict[str, object] = {}
        for name in sorted(listed):
            device = devices.get(name)
            role: Role = (
                "station" if name == settings.station else "ap" if name == settings.ap else "off"
            )
            mode = device.mode if device else "none"
            interfaces[name] = {
                "present": device is not None,
                "usb": self._usb(name),
                "ap_capable": await self._can_ap(name) if device else False,
                "role": role,
                "mode": mode,
                "ssid": names.get(device.connection or "")
                if device and mode == "station"
                else None,
            }
        ap_on = next((n for n, d in devices.items() if d.mode == "ap"), None)
        return {
            "wifi": bool(devices),
            "interfaces": interfaces,
            "station": settings.station,
            "ap": settings.ap,
            "ethernet": ethernet,
            "country": settings.country,
            "ap_ssid": self._ap_ssid(),
            "set_up": settings.set_up,
            "ap_default_password": settings.ap_password == DEFAULT_PASSWORD,
            "ap_clients": await self._clients(ap_on) if ap_on else 0,
            "known": sorted({k.ssid for k in known}),
            "joining": self._timers.pending_join[0] if self._timers.pending_join else None,
            "last_join": settings.last_join,
        }

    async def join(self, args: Message) -> Message:
        """Accepted at once; the station joins in a moment. Where it is also the access
        point, the phone must follow it."""
        if set(args) - {"ssid", "password"}:
            raise HelperError("invalid", "the arguments are {ssid, password}")
        ssid = check_ssid(args.get("ssid"))
        password = args.get("password")
        if password is not None:
            password = check_password(password)
        devices, _ = await self._devices()
        if self._roles(devices).station is None:
            raise HelperError("invalid", "no Wi-Fi interface is the station: make one the station")
        self._timers.pending_join = (ssid, password)
        self._timers.wake.set()
        return {"accepted": True}

    async def scan(self, args: Message) -> Message:
        """The networks in range, strongest first: scanned now, only when asked (never
        periodically), which an access point allows without dropping its clients.
        While a join is pending, the last scan's results."""
        if args:
            raise HelperError("invalid", "a scan takes no arguments")
        devices, _ = await self._devices()
        roles = self._roles(devices)
        interface = roles.station or roles.ap
        if interface is None:
            return {"networks": []}
        rescan = "no" if self._timers.pending_join else "yes"
        output = await _nmcli(
            "--wait",
            str(SCAN_WAIT),
            "-t",
            "-f",
            "SSID,SIGNAL,SECURITY",
            "device",
            "wifi",
            "list",
            "ifname",
            interface,
            "--rescan",
            rescan,
        )
        return {"networks": in_range(output, exclude=self._ap_ssid())}

    async def forget(self, args: Message) -> Message:
        ssid = check_ssid(args.get("ssid"))
        for known in await self._known():
            if known.ssid == ssid:
                await _nmcli("connection", "delete", "id", known.id)
        return {}

    async def access_point(self, args: Message) -> Message:
        """Name, password and country of the access point; applied in a moment if it is
        on (after the reply, which then still reaches a phone on it)."""
        if not args or set(args) - {"ssid", "password", "country"}:
            raise HelperError("invalid", "the arguments are {ssid?, password?, country?}")
        if "ssid" in args:
            self._settings.ap_ssid = check_ssid(args["ssid"])
        if "password" in args:
            self._settings.ap_password = check_password(args["password"])
        if "country" in args:
            self._settings.country = check_country(args["country"])
        self._settings.set_up = True
        self._save()
        self._timers.pending_ap = True
        self._timers.wake.set()
        return {}

    async def set_roles(self, args: Message) -> Message:
        """Which interface is the station and which the access point (each one or none,
        never the same, not both none); the others are off. An interface takes a new
        role only while it is plugged in, and the access point only where its radio can
        be one."""
        if set(args) != {"station", "ap"}:
            raise HelperError("invalid", "the arguments are {station, ap}: interfaces or null")
        station, ap = check_interface(args["station"]), check_interface(args["ap"])
        if station is None and ap is None:
            raise HelperError("invalid", "an interface must be the station or the access point")
        if station == ap:
            raise HelperError(
                "invalid", "one interface cannot be both the station and the access point"
            )
        devices, _ = await self._devices()
        for name, before in ((station, self._settings.station), (ap, self._settings.ap)):
            if name is not None and name != before and name not in devices:
                raise HelperError("invalid", f"{name} is not plugged in")
        if ap is not None and ap != self._settings.ap and not await self._can_ap(ap):
            raise HelperError("invalid", f"{ap} cannot be an access point")
        log.info("roles: station %s, access point %s", station or "none", ap or "none")
        self._settings.station, self._settings.ap = station, ap
        self._save()
        self._timers.wake.set()
        return {}

    # -- the actor ---------------------------------------------------------------

    async def run(self) -> None:
        await self._set_country()
        while True:
            try:
                await self.tick()
            except HelperError as e:
                log.warning("network: %s", e)
            except Exception:  # the actor must outlive any one bad tick
                log.exception("network: tick failed")
            with anyio.move_on_after(TICK):
                await self._timers.wake.wait()
            self._timers.wake = anyio.Event()

    async def tick(self) -> None:
        timers = self._timers
        devices, _ = await self._devices()
        roles = self._roles(devices)
        if timers.pending_join is not None:
            ssid, password = timers.pending_join
            try:
                if roles.station is not None:
                    await anyio.sleep(JOIN_DELAY)
                    await self._join(roles.station, ssid, password, fallback=roles.fallback)
            finally:
                timers.pending_join = None
            return
        if not devices:
            return
        # Each step on its own: one that fails (an adapter NetworkManager cannot use, a
        # profile it cannot change) must not stop the others.
        await _step("binding the known networks", self._bind(roles.station or roles.ap))
        applied = (roles.station, roles.ap, frozenset(devices))
        if applied != timers.applied:
            timers.applied = applied
            if roles.station != timers.station:
                # A new station looks for the known networks at once.
                timers.station, timers.last_try, timers.lost_since = roles.station, -math.inf, None
            # Only the station joins networks by itself (disconnecting an interface
            # stops that too, until it is switched on again).
            for name in devices:
                on = "yes" if name == roles.station else "no"
                await _nmcli("device", "set", name, "autoconnect", on, check=False)
        for name, device in devices.items():
            if name not in (roles.station, roles.ap) and device.state == "connected":
                log.info("%s is off: disconnecting it", name)
                await _step(f"disconnecting {name}", _nmcli("device", "disconnect", name))
        if roles.ap is not None:
            await _step("the access point", self._keep_ap(roles.ap, devices[roles.ap]))
        if roles.station is not None:
            station = self._keep_station(roles.station, devices[roles.station], roles.fallback)
            await _step("the station", station)

    # -- steps -------------------------------------------------------------------

    def _roles(self, devices: dict[str, Device]) -> Roles:
        settings, timers = self._settings, self._timers
        usable = [name for name, d in devices.items() if d.state not in UNUSABLE]
        station = settings.station if settings.station in usable else None
        ap = settings.ap if settings.ap in usable else None
        if ap is not None and self._now() < timers.ap_skip_until:
            ap = None  # it does not start: the station keeps the box reachable meanwhile
        if station is None and ap is None and usable:
            # Neither is plugged in: the first one there keeps the box reachable.
            station = min(usable, key=lambda name: (self._usb(name), name))
        return Roles(station, ap)

    async def _keep_ap(self, interface: str, device: Device) -> None:
        timers = self._timers
        if device.mode == "ap":
            timers.ap_failing_since = None
            if timers.pending_ap:
                await anyio.sleep(JOIN_DELAY)
                log.info("restarting the access point with its new settings")
                await self._start_ap(interface)
            return
        log.info("%s is the access point: starting it", interface)
        try:
            await self._start_ap(interface)
        except HelperError:
            now = self._now()
            if timers.ap_failing_since is None:
                timers.ap_failing_since = now
            elif now - timers.ap_failing_since >= LOST_GRACE:
                log.warning(
                    "%s has not started the access point for %.0f s: the station opens one "
                    "of its own, and %s tries again in %.0f s",
                    interface,
                    now - timers.ap_failing_since,
                    interface,
                    RETRY_STATIONS,
                )
                timers.ap_failing_since, timers.ap_skip_until = None, now + RETRY_STATIONS
            raise
        timers.ap_failing_since = None

    async def _keep_station(self, interface: str, device: Device, fallback: bool) -> None:
        timers, now = self._timers, self._now()
        if device.mode == "station":
            timers.lost_since, timers.booting = None, False
            await self._watch_station(interface, device)
            return
        if device.mode == "ap":
            if not fallback:
                return  # the access point is moving to its own interface
            if timers.pending_ap:
                await anyio.sleep(JOIN_DELAY)
                log.info("restarting the access point with its new settings")
                await self._start_ap(interface)
            elif now - timers.last_try >= RETRY_STATIONS and await self._clients(interface) == 0:
                timers.last_try = now
                await self._try_known(interface, fallback=True)
            return
        if not fallback:
            # NetworkManager joins known networks by itself, and gives up after a few
            # tries: look for them again now and then.
            if now - timers.started >= BOOT_GRACE and now - timers.last_try >= RETRY_STATIONS:
                timers.last_try = now
                await self._try_known(interface, fallback=False)
            return
        if not timers.booting and now - timers.last_try >= RETRY_STATIONS:
            # A network lost, or a new station: the known networks in range first.
            timers.last_try = now
            if await self._try_known(interface, fallback=False):
                return
        if timers.lost_since is None:
            timers.lost_since = timers.started if timers.booting else now
        grace = BOOT_GRACE if timers.booting else LOST_GRACE
        if now - timers.lost_since >= grace:
            log.info("no known network for %.0f s: starting the access point", grace)
            timers.booting, timers.lost_since = False, None
            await self._start_ap(interface)

    async def _watch_station(self, interface: str, device: Device) -> None:
        """Join the station's network again when it has received nothing for
        ``STALL_GRACE`` seconds. A quiet tick pings the gateway first: its answer, or
        the ARP that precedes it, counts as received. Without a gateway the station is
        not judged."""
        timers = self._timers
        if timers.watched != interface:
            timers.watched, timers.received, timers.silent_since = interface, None, None
        received = self._received(interface)
        if received is None or received != timers.received:
            timers.received, timers.silent_since = received, None
            return
        gateway = await self._gateway(interface)
        if gateway is None:
            timers.silent_since = None
            return
        await _run("ping", "-c", "1", "-W", "2", "-I", interface, gateway, check=False)
        answered = self._received(interface)
        if answered != received:
            timers.received, timers.silent_since = answered, None
            return
        now = self._now()
        if timers.silent_since is None:
            timers.silent_since = now
            return
        if now - timers.silent_since < STALL_GRACE or device.connection is None:
            return
        log.warning(
            "%s has received nothing for %.0f s, not even from %s: joining again",
            interface,
            now - timers.silent_since,
            gateway,
        )
        timers.received, timers.silent_since = None, None
        try:
            await _nmcli("--wait", str(JOIN_WAIT), "connection", "up", "id", device.connection)
        except HelperError as e:  # disconnected now: the access point follows if it lasts
            log.warning("cannot join again: %s", e)

    def _received(self, interface: str) -> int | None:
        path = self._paths.interfaces / interface / "statistics" / "rx_packets"
        try:
            return int(path.read_text())
        except (OSError, ValueError):
            return None

    async def _gateway(self, interface: str) -> str | None:
        output = await _run("ip", "-4", "route", "show", "default", "dev", interface, check=False)
        for line in output.splitlines():
            words = line.split()
            if len(words) >= 3 and words[:2] == ["default", "via"]:
                return words[2]
        return None

    async def _join(
        self, interface: str, ssid: str, password: str | None, *, fallback: bool
    ) -> None:
        name = station_id(ssid)
        path = self._paths.connections / f"{name}.nmconnection"
        await anyio.to_thread.run_sync(
            _write_secret,
            path,
            keyfile(name, ssid, password, ap=False, interface=interface),
        )
        await _nmcli("connection", "load", str(path))
        self._timers.bound = None  # the others follow at the next tick
        log.info("joining %r on %s", ssid, interface)
        try:
            await _nmcli("--wait", str(JOIN_WAIT), "connection", "up", "id", name)
        except HelperError as e:
            log.warning("cannot join %r: %s", ssid, e)
            self._record_join(ssid, str(e))
            await _nmcli("connection", "delete", "id", name, check=False)
            if fallback:
                await self._start_ap(interface)
            return
        self._record_join(ssid, None)

    async def _try_known(self, interface: str, *, fallback: bool) -> bool:
        """Join a known network in range on ``interface``; whether it did."""
        known = await self._known()
        if not known:
            return False
        output = await _nmcli(
            "-t",
            "-f",
            "SSID",
            "device",
            "wifi",
            "list",
            "ifname",
            interface,
            "--rescan",
            "yes",
            check=False,
        )
        visible = set(output.splitlines())
        for network in known:
            if network.ssid in visible:
                log.info("%r is in range: joining it on %s", network.ssid, interface)
                try:
                    await _nmcli("--wait", str(JOIN_WAIT), "connection", "up", "id", network.id)
                except HelperError as e:
                    log.info("cannot join %r: %s", network.ssid, e)
                    if fallback:
                        await self._start_ap(interface)
                    return False
                return True
        return False

    async def _bind(self, interface: str | None) -> None:
        """Bind the known networks to ``interface``, so that NetworkManager joins them
        there and on no other one."""
        if interface is None or self._timers.bound == interface:
            return
        for network in await self._known():
            if network.interface != interface:
                await _nmcli(
                    "connection", "modify", "id", network.id, "connection.interface-name", interface
                )
        self._timers.bound = interface

    async def _start_ap(self, interface: str) -> None:
        self._timers.pending_ap = False  # it starts with the settings as they are now
        await self._set_country()
        await anyio.to_thread.run_sync(self._write_ap, interface)
        await _nmcli("connection", "load", str(self._paths.connections / f"{AP_ID}.nmconnection"))
        await _nmcli("--wait", "20", "connection", "up", "id", AP_ID)

    def _write_ap(self, interface: str) -> None:
        settings = self._settings
        _write_secret(
            self._paths.connections / f"{AP_ID}.nmconnection",
            keyfile(AP_ID, self._ap_ssid(), settings.ap_password, ap=True, interface=interface),
        )
        # Phones that ask DNS rather than mDNS find the box by the name they use at home.
        host = socket.gethostname()
        self._paths.dnsmasq.parent.mkdir(parents=True, exist_ok=True)
        self._paths.dnsmasq.write_text(
            f"address=/{host}.local/{AP_ADDRESS}\naddress=/{host}/{AP_ADDRESS}\n"
        )

    async def _set_country(self) -> None:
        if self._settings.country != COUNTRY_ANYWHERE:
            await _run("iw", "reg", "set", self._settings.country, check=False)

    async def _devices(self) -> tuple[dict[str, Device], bool]:
        """The Wi-Fi interfaces by name, and whether a cable is connected."""
        output = await _nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status")
        devices: dict[str, Device] = {}
        ethernet = False
        for line in output.splitlines():
            fields = split_terse(line)
            if len(fields) < 4:
                continue
            name, kind, state, connection = fields[:4]
            if kind == "wifi":
                devices[name] = Device(state.split(" ")[0], connection or None)
            elif kind == "ethernet" and state == "connected":
                ethernet = True
        return devices, ethernet

    def _usb(self, interface: str) -> bool:
        """A USB adapter, rather than the computer's own Wi-Fi. Unplugged, systemd's
        name for one (after its MAC address) says it."""
        device = self._paths.interfaces / interface / "device"
        if not device.exists():
            return interface.startswith("wlx")
        return "/usb" in os.path.realpath(device)

    async def _can_ap(self, interface: str) -> bool:
        if interface not in self._ap_capable:
            try:
                phy = (self._paths.interfaces / interface / "phy80211" / "name").read_text()
            except OSError:
                return False  # unplugged; asked again when it is back
            output = await _run("iw", "phy", phy.strip(), "info", check=False)
            self._ap_capable[interface] = ap_modes(output)
        return self._ap_capable[interface]

    async def _known(self) -> list[Known]:
        """Station connections, with their network names and interfaces."""
        output = await _nmcli("-t", "-f", "NAME,TYPE", "connection", "show")
        known: list[Known] = []
        for line in output.splitlines():
            fields = split_terse(line)
            if len(fields) < 2 or fields[1] != "802-11-wireless" or fields[0] == AP_ID:
                continue
            details = await _nmcli(
                "-g",
                "802-11-wireless.ssid,802-11-wireless.mode,connection.interface-name",
                "connection",
                "show",
                "id",
                fields[0],
            )
            # One value per line (escaped as in terse output): name, mode, interface.
            values = [split_terse(line)[0] for line in details.strip("\n").split("\n")]
            values += [""] * (3 - len(values))
            if values[0] and values[1] != "ap":
                known.append(Known(fields[0], values[0], values[2]))
        return known

    async def _clients(self, interface: str) -> int:
        output = await _run("iw", "dev", interface, "station", "dump", check=False)
        return sum(1 for line in output.splitlines() if line.startswith("Station "))

    def _ap_ssid(self) -> str:
        if self._settings.ap_ssid:
            return self._settings.ap_ssid
        try:
            serial = self._paths.serial.read_text().strip("\0\n ")
        except OSError:
            serial = ""
        return f"NOCS-{(serial[-4:] or '0000').upper()}"

    def _record_join(self, ssid: str, error: str | None) -> None:
        self._settings.last_join = {
            "ssid": ssid,
            "ok": error is None,
            "error": error,
            "at": time.time(),
        }
        self._save()

    def _load(self) -> Settings:
        try:
            data = json.loads(self._paths.state.read_text())
            return Settings(**{k: v for k, v in data.items() if k in Settings.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return Settings()

    def _save(self) -> None:
        _write_secret(self._paths.state, json.dumps(asdict(self._settings), indent=2) + "\n")


def _write_secret(path: Path, content: str) -> None:
    """Write a file only root can read, replacing the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(f".{path.name}.new")
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write(content)
    new.replace(path)


async def _step(what: str, step: Awaitable[object]) -> None:
    try:
        await step
    except HelperError as e:
        log.warning("network: %s: %s", what, e)


async def _run(*argv: str, check: bool = True) -> str:
    try:
        result = await anyio.run_process(list(argv), check=False)
    except FileNotFoundError as e:
        if check:
            raise HelperError("failed", f"{argv[0]} is not installed") from e
        return ""
    if check and result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise HelperError("failed", f"{argv[0]}: {detail or f'exit status {result.returncode}'}")
    return result.stdout.decode(errors="replace")


async def _nmcli(*args: str, check: bool = True) -> str:
    return await _run("nmcli", *args, check=check)
