# Starlette's TestClient is typed against the `httpx2` package; with plain `httpx`
# installed its response types are unknown to pyright.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""The appliance's Wi-Fi (ADR 0028) against a simulated NetworkManager and iw."""

import os
import re
import shutil
import stat
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from owner import pair_owner
from test_system import config, serving

from nocs.api import create_app
from nocs.config import Settings
from nocs.system import network as network_module
from nocs.system import operations as operations_module
from nocs.system.network import (
    AP_ID,
    BOOT_GRACE,
    DEFAULT_PASSWORD,
    LOST_GRACE,
    RETRY_STATIONS,
    STALL_GRACE,
    Network,
    Paths,
    ap_modes,
    check_country,
    check_password,
    check_ssid,
    in_range,
    split_terse,
    station_id,
)
from nocs.system.operations import Context
from nocs.system.protocol import HelperError, Message
from nocs.system.server import Config

USB = "wlx00c0ca123456"
"""A USB adapter's interface, as systemd names it after its MAC address."""


class FakeNetworkManager:
    """What nmcli and iw would answer, and what they were asked."""

    def __init__(self) -> None:
        self.connections: dict[str, dict[str, str]] = {}
        """id → {ssid, mode, psk, interface}, as loaded from keyfiles."""
        self.devices: dict[str, dict[str, str | None]] = {
            "wlan0": {"state": "disconnected", "active": None}
        }
        self.reachable: dict[str, str | None] = {}
        """Networks in range, with their passwords."""
        self.clients = 0
        self.scan = ""
        """``device wifi list`` with SSID, SIGNAL and SECURITY, in terse output."""
        self.country: str | None = None
        self.calls: list[tuple[str, ...]] = []
        self.net: Path | None = None
        """/sys/class/net."""
        self.gateway: str | None = "192.168.1.1"
        self.answers = True
        """The gateway answers a ping: the link passes traffic."""
        self.ap_phys = {"phy0"}
        """Radios that can be an access point."""
        self.ap_fails: set[str] = set()
        """Interfaces whose driver refuses the access point, whatever iw says."""
        self.modify_fails = False
        self.autoconnect: dict[str, bool] = {}

    # wlan0, the Pi's own, which most tests are about
    @property
    def active(self) -> str | None:
        return self.devices["wlan0"]["active"]

    @active.setter
    def active(self, name: str | None) -> None:
        self.devices["wlan0"]["active"] = name

    @property
    def state(self) -> str:
        return str(self.devices["wlan0"]["state"])

    @state.setter
    def state(self, state: str) -> None:
        self.devices["wlan0"]["state"] = state

    @property
    def exists(self) -> bool:
        return "wlan0" in self.devices

    @exists.setter
    def exists(self, exists: bool) -> None:
        if not exists:
            self.devices.pop("wlan0", None)

    def plug(self, interface: str = USB, *, phy: str = "phy1", ap: bool = True) -> None:
        """A USB adapter, as NetworkManager and /sys show it."""
        assert self.net is not None
        self.devices[interface] = {"state": "disconnected", "active": None}
        sys = self.net.parent / "devices/platform/usb4/4-1/4-1.3/4-1.3:1.0"
        sys.mkdir(parents=True, exist_ok=True)
        (self.net / interface / "statistics").mkdir(parents=True)
        (self.net / interface / "statistics" / "rx_packets").write_text("1000\n")
        (self.net / interface / "device").symlink_to(sys)
        (self.net / interface / "phy80211").mkdir()
        (self.net / interface / "phy80211" / "name").write_text(f"{phy}\n")
        if ap:
            self.ap_phys.add(phy)

    def unplug(self, interface: str = USB) -> None:
        assert self.net is not None
        del self.devices[interface]
        shutil.rmtree(self.net / interface)

    def known(self, ssid: str, password: str | None = None, interface: str = "wlan0") -> None:
        self.connections[f"netplan-wlan0-{ssid}"] = {
            "ssid": ssid,
            "mode": "infrastructure",
            "psk": password or "",
            "interface": interface,
        }

    def receive(self, packets: int = 1, interface: str = "wlan0") -> None:
        assert self.net is not None
        path = self.net / interface / "statistics" / "rx_packets"
        path.write_text(f"{int(path.read_text()) + packets}\n")

    def up(self, name: str) -> bool:
        c = self.connections[name]
        interface = c["interface"] or "wlan0"
        if interface not in self.devices:
            return False
        device = self.devices[interface]
        if c["mode"] == "ap" and interface in self.ap_fails:
            return False
        if c["mode"] == "ap" or self.reachable.get(c["ssid"], "missing") == (c["psk"] or None):
            for other in self.devices.values():
                if other["active"] == name:
                    other["active"], other["state"] = None, "disconnected"
            device["active"], device["state"] = name, "connected"
            return True
        device["active"], device["state"] = None, "disconnected"
        return False

    async def run(self, *argv: str, check: bool = True) -> str:
        self.calls.append(argv)
        command = [a for a in argv if a not in ("-t",)]
        match command:
            case ["nmcli", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"]:
                wifi = "".join(
                    f"{name}:wifi:{d['state']}:{d['active'] or ''}\n"
                    for name, d in self.devices.items()
                )
                return f"{wifi}eth0:ethernet:unavailable:\np2p-dev-wlan0:wifi-p2p:disconnected:\n"
            case ["nmcli", "-f", "NAME,TYPE", "connection", "show"]:
                return "".join(f"{name}:802-11-wireless\n" for name in self.connections)
            case ["nmcli", "-g", _, "connection", "show", "id", name]:
                # One value per line, as nmcli 1.54 prints a connection's fields.
                c = self.connections[name]
                return f"{c['ssid']}\n{c['mode']}\n{c['interface']}\n"
            case ["nmcli", "connection", "load", path]:
                text = Path(path).read_text()  # noqa: ASYNC240 (a fake, in tests)
                fields = dict(re.findall(r"^([\w-]+)=(.*)$", text, re.M))
                self.connections[fields["id"]] = {
                    "ssid": fields["ssid"],
                    "mode": fields["mode"],
                    "psk": fields.get("psk", ""),
                    "interface": fields.get("interface-name", ""),
                }
                return ""
            case ["nmcli", "connection", "modify", "id", name, "connection.interface-name", to]:
                if self.modify_fails:
                    return self.fail(check, "Error: failed to modify: netplan")
                self.connections[name]["interface"] = to
                return ""
            case ["nmcli", "--wait", _, "connection", "up", "id", name]:
                if self.up(name):
                    return ""
                return self.fail(
                    check, "Error: Connection activation failed: Secrets were required"
                )
            case ["nmcli", "connection", "down", "id", name]:
                for d in self.devices.values():
                    if d["active"] == name:
                        d["active"], d["state"] = None, "disconnected"
                return ""
            case ["nmcli", "device", "disconnect", interface]:
                self.devices[interface].update(active=None, state="disconnected")
                return ""
            case ["nmcli", "device", "set", interface, "autoconnect", on]:
                assert interface in self.devices
                self.autoconnect[interface] = on == "yes"
                return ""
            case ["nmcli", "connection", "delete", "id", name]:
                self.connections.pop(name, None)
                return ""
            case [
                "nmcli",
                "-f",
                "SSID",
                "device",
                "wifi",
                "list",
                "ifname",
                _,
                "--rescan",
                "yes",
            ]:
                return "".join(f"{ssid}\n" for ssid in self.reachable)
            case [
                "nmcli",
                "--wait",
                _,
                "-f",
                "SSID,SIGNAL,SECURITY",
                "device",
                "wifi",
                "list",
                "ifname",
                interface,
                "--rescan",
                _,
            ]:
                assert interface in self.devices
                return self.scan
            case ["iw", "dev", interface, "station", "dump"]:
                return "".join(
                    f"Station 00:11:22:33:44:{i:02x} (on {interface})\n"
                    for i in range(self.clients)
                )
            case ["iw", "phy", phy, "info"]:
                modes = "\t\t * managed\n" + ("\t\t * AP\n" if phy in self.ap_phys else "")
                return (
                    f"Wiphy {phy}\n\tSupported interface modes:\n{modes}\t\t * monitor\n\tBand 1:\n"
                )
            case ["ip", "-4", "route", "show", "default", "dev", _]:
                if self.gateway is None:
                    return ""
                return f"default via {self.gateway} proto dhcp src 192.168.1.20 metric 600\n"
            case ["ping", "-c", "1", "-W", _, "-I", interface, gateway]:
                assert gateway == self.gateway
                if self.answers:
                    self.receive(interface=interface)
                return ""
            case ["iw", "reg", "set", country]:
                self.country = country
                return ""
            case _:
                raise AssertionError(f"unexpected command: {argv}")

    @staticmethod
    def fail(check: bool, message: str) -> str:
        if check:
            raise HelperError("failed", f"nmcli: {message}")
        return ""

    def ap_is_up(self, interface: str = "wlan0") -> bool:
        device = self.devices.get(interface)
        return device is not None and device["active"] == AP_ID and device["state"] == "connected"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def nm(monkeypatch: pytest.MonkeyPatch) -> FakeNetworkManager:
    fake = FakeNetworkManager()
    monkeypatch.setattr(network_module, "_run", fake.run)
    monkeypatch.setattr(network_module, "JOIN_DELAY", 0.0)
    monkeypatch.setattr(network_module.socket, "gethostname", lambda: "nocs")
    return fake


@pytest.fixture
def paths(tmp_path: Path, nm: FakeNetworkManager) -> Paths:
    (tmp_path / "serial-number").write_text("10000000a1b2c3d4\0")
    nm.net = tmp_path / "sys/class/net"
    (nm.net / "wlan0/statistics").mkdir(parents=True)
    (nm.net / "wlan0/statistics/rx_packets").write_text("1000\n")
    (nm.net / "wlan0/phy80211").mkdir()
    (nm.net / "wlan0/phy80211/name").write_text("phy0\n")
    return Paths(
        state=tmp_path / "state/network.json",
        connections=tmp_path / "connections",
        dnsmasq=tmp_path / "dnsmasq-shared.d/nocs.conf",
        serial=tmp_path / "serial-number",
        interfaces=nm.net,
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


def make(paths: Paths, clock: Clock) -> Network:
    return Network(paths, monotonic=clock)


async def test_at_boot_known_networks_get_a_minute_then_the_access_point(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    network = make(paths, clock)
    await network.tick()
    assert not nm.ap_is_up()
    clock.now += BOOT_GRACE
    await network.tick()
    assert nm.ap_is_up()
    ap = nm.connections[AP_ID]
    assert (ap["ssid"], ap["mode"], ap["psk"]) == ("NOCS-C3D4", "ap", DEFAULT_PASSWORD)
    assert paths.dnsmasq.read_text() == "address=/nocs.local/10.42.0.1\naddress=/nocs/10.42.0.1\n"
    keyfile = paths.connections / f"{AP_ID}.nmconnection"
    assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600
    assert "\npowersave=2\n" in keyfile.read_text()  # its own, whatever the default
    assert not any(DEFAULT_PASSWORD in " ".join(call) for call in nm.calls)


async def test_a_lost_station_gives_way_to_the_access_point(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.known("Home", "home-secret")
    nm.active, nm.state = "netplan-wlan0-Home", "connected"
    network = make(paths, clock)
    await network.tick()
    nm.active, nm.state = None, "disconnected"
    await network.tick()
    clock.now += LOST_GRACE - 1
    await network.tick()
    assert not nm.ap_is_up()
    clock.now += 1
    await network.tick()
    assert nm.ap_is_up()


def rejoins(nm: FakeNetworkManager) -> int:
    return sum(
        1 for call in nm.calls if call[-4:] == ("connection", "up", "id", "netplan-wlan0-Home")
    )


async def test_a_station_that_receives_nothing_joins_again(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.known("Home", "home-secret")
    nm.reachable = {"Home": "home-secret"}
    nm.active, nm.state = "netplan-wlan0-Home", "connected"
    network = make(paths, clock)
    for _ in range(10):  # quiet, but the gateway answers
        await network.tick()
        clock.now += 10
    assert rejoins(nm) == 0
    nm.answers = False
    await network.tick()  # the first silent tick
    clock.now += STALL_GRACE - 1
    await network.tick()
    assert rejoins(nm) == 0
    clock.now += 1
    await network.tick()
    assert rejoins(nm) == 1
    assert nm.active == "netplan-wlan0-Home"
    clock.now += 10
    await network.tick()  # it counts again from the next tick
    assert rejoins(nm) == 1


async def test_a_station_with_traffic_is_not_pinged(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.known("Home", "home-secret")
    nm.active, nm.state = "netplan-wlan0-Home", "connected"
    network = make(paths, clock)
    for _ in range(3):
        nm.receive(50)
        await network.tick()
        clock.now += STALL_GRACE
    assert not any(call[0] == "ping" for call in nm.calls)


async def test_a_station_without_a_gateway_is_not_judged(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.known("Home", "home-secret")
    nm.active, nm.state = "netplan-wlan0-Home", "connected"
    nm.gateway, nm.answers = None, False
    network = make(paths, clock)
    for _ in range(3):
        await network.tick()
        clock.now += STALL_GRACE
    assert rejoins(nm) == 0


async def test_the_access_point_is_left_only_without_clients(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.known("Home", "home-secret")
    network = make(paths, clock)
    clock.now += BOOT_GRACE
    await network.tick()
    assert nm.ap_is_up()
    nm.reachable = {"Home": "home-secret"}
    nm.clients = 1
    clock.now += RETRY_STATIONS
    await network.tick()
    assert nm.ap_is_up()  # a phone is on it
    nm.clients = 0
    await network.tick()
    assert nm.active == "netplan-wlan0-Home"


async def test_join_a_network(nm: FakeNetworkManager, paths: Paths, clock: Clock) -> None:
    network = make(paths, clock)
    clock.now += BOOT_GRACE
    await network.tick()
    nm.reachable = {"Casa Pérez": "casa-12345"}
    assert await network.join({"ssid": "Casa Pérez", "password": "casa-12345"}) == {
        "accepted": True
    }
    assert (await network.status({}))["joining"] == "Casa Pérez"
    await network.tick()
    assert nm.active == station_id("Casa Pérez")
    status = await network.status({})
    assert status["joining"] is None
    assert status["interfaces"] == {
        "wlan0": {
            "present": True,
            "usb": False,
            "ap_capable": True,
            "role": "station",
            "mode": "station",
            "ssid": "Casa Pérez",
        }
    }
    last = status["last_join"]
    assert isinstance(last, dict)
    assert (last["ssid"], last["ok"], last["error"]) == ("Casa Pérez", True, None)
    assert not any("casa-12345" in " ".join(call) for call in nm.calls)


async def test_a_failed_join_comes_back_as_the_access_point(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    network = make(paths, clock)
    nm.reachable = {"Home": "the-right-one"}
    await network.join({"ssid": "Home", "password": "a-wrong-one"})
    await network.tick()
    assert nm.ap_is_up()
    assert station_id("Home") not in nm.connections  # not retried with the wrong password
    last = (await network.status({}))["last_join"]
    assert isinstance(last, dict)
    assert last["ok"] is False
    assert "Secrets were required" in str(last["error"])


async def test_only_an_access_point(nm: FakeNetworkManager, paths: Paths, clock: Clock) -> None:
    nm.known("Home", "home-secret")
    nm.active, nm.state = "netplan-wlan0-Home", "connected"
    network = make(paths, clock)
    await network.set_roles({"station": None, "ap": "wlan0"})
    await network.tick()
    assert nm.ap_is_up()
    with pytest.raises(HelperError, match="no Wi-Fi interface is the station"):
        await network.join({"ssid": "Home", "password": "home-secret"})
    status = await network.status({})
    assert (status["station"], status["ap"]) == (None, "wlan0")
    assert '"station": null' in paths.state.read_text()  # kept for the next start
    assert stat.S_IMODE(paths.state.stat().st_mode) == 0o600


def bound(nm: FakeNetworkManager) -> set[str]:
    """The interfaces the known networks are bound to."""
    return {c["interface"] for c in nm.connections.values() if c["mode"] != "ap"}


async def test_an_access_point_beside_a_station(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.plug()
    nm.known("Home", "home-secret")
    nm.reachable = {"Home": "home-secret"}
    nm.active, nm.state = "netplan-wlan0-Home", "connected"
    network = make(paths, clock)
    await network.set_roles({"station": USB, "ap": "wlan0"})
    await network.tick()
    # The access point starts at once on its own interface, which leaves the network
    # for the adapter.
    assert nm.ap_is_up("wlan0")
    assert bound(nm) == {USB}
    assert ("nmcli", "device", "set", USB, "autoconnect", "yes") in nm.calls
    clock.now += BOOT_GRACE
    await network.tick()  # NetworkManager may join by itself; else the box asks it to
    assert nm.devices[USB]["active"] == "netplan-wlan0-Home"
    status = await network.status({})
    interfaces = status["interfaces"]
    assert isinstance(interfaces, dict)
    assert interfaces[USB] == {
        "present": True,
        "usb": True,
        "ap_capable": True,
        "role": "station",
        "mode": "station",
        "ssid": "Home",
    }
    assert interfaces["wlan0"] == {
        "present": True,
        "usb": False,
        "ap_capable": True,
        "role": "ap",
        "mode": "ap",
        "ssid": None,
    }
    # The station loses its network: it never opens an access point of its own.
    nm.reachable = {}
    nm.devices[USB].update(active=None, state="disconnected")
    for _ in range(10):
        clock.now += BOOT_GRACE
        await network.tick()
    assert nm.ap_is_up("wlan0")
    assert nm.devices[USB]["state"] == "disconnected"
    # A join goes to the adapter; a failure leaves the access point alone.
    await network.join({"ssid": "Cafe", "password": "cafe-secret"})
    await network.tick()
    assert nm.ap_is_up("wlan0")
    assert nm.connections == {
        AP_ID: nm.connections[AP_ID],
        "netplan-wlan0-Home": nm.connections["netplan-wlan0-Home"],
    }
    nm.reachable = {"Cafe": "cafe-secret"}
    await network.join({"ssid": "Cafe", "password": "cafe-secret"})
    await network.tick()
    assert nm.devices[USB]["active"] == station_id("Cafe")
    assert nm.connections[station_id("Cafe")]["interface"] == USB


async def test_the_roles_swap(nm: FakeNetworkManager, paths: Paths, clock: Clock) -> None:
    nm.plug()
    nm.known("Home", "home-secret")
    nm.reachable = {"Home": "home-secret"}
    network = make(paths, clock)
    await network.set_roles({"station": USB, "ap": "wlan0"})
    await network.tick()
    clock.now += BOOT_GRACE
    await network.tick()
    assert nm.ap_is_up("wlan0")
    assert nm.devices[USB]["active"] == "netplan-wlan0-Home"
    await network.set_roles({"station": "wlan0", "ap": USB})
    await network.tick()
    assert nm.ap_is_up(USB)
    assert nm.connections[AP_ID]["interface"] == USB
    assert bound(nm) == {"wlan0"}
    await network.tick()
    assert nm.active == "netplan-wlan0-Home"


async def test_an_interface_off_is_disconnected(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.plug()
    nm.known("Home", "home-secret")
    nm.active, nm.state = "netplan-wlan0-Home", "connected"
    nm.devices[USB].update(active="Neighbours", state="connected")
    network = make(paths, clock)
    await network.tick()  # wlan0 is the station, the adapter is off
    assert nm.active == "netplan-wlan0-Home"
    assert nm.devices[USB]["state"] == "disconnected"
    interfaces = (await network.status({}))["interfaces"]
    assert isinstance(interfaces, dict)
    assert {name: i["role"] for name, i in interfaces.items()} == {"wlan0": "station", USB: "off"}


async def test_an_access_point_unplugged_gives_the_station_its_fallback(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.plug()
    network = make(paths, clock)
    await network.set_roles({"station": "wlan0", "ap": USB})
    await network.tick()
    assert nm.ap_is_up(USB)
    nm.unplug()
    clock.now += BOOT_GRACE
    await network.tick()
    assert nm.ap_is_up("wlan0")  # no known network: the box stays reachable
    status = await network.status({})
    interfaces = status["interfaces"]
    assert isinstance(interfaces, dict)
    assert interfaces[USB] == {
        "present": False,
        "usb": True,
        "ap_capable": False,
        "role": "ap",
        "mode": "none",
        "ssid": None,
    }
    nm.plug(phy="phy2")
    await network.tick()
    assert nm.ap_is_up(USB)  # back on its own interface
    assert not nm.ap_is_up("wlan0")


async def test_with_neither_interface_plugged_in_the_first_one_there_is_the_station(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.plug()
    nm.plug("wlx00c0ca654321", phy="phy2")
    network = make(paths, clock)
    await network.set_roles({"station": None, "ap": USB})
    nm.unplug()
    clock.now += BOOT_GRACE
    await network.tick()
    assert nm.ap_is_up("wlan0")


async def test_an_access_point_that_does_not_start_gives_the_station_its_fallback(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.plug()
    nm.ap_fails.add(USB)
    network = make(paths, clock)
    await network.set_roles({"station": "wlan0", "ap": USB})
    await network.tick()
    assert not nm.ap_is_up(USB)
    clock.now += LOST_GRACE
    await network.tick()  # given up on for a while
    clock.now += BOOT_GRACE
    await network.tick()
    assert nm.ap_is_up("wlan0")
    assert nm.autoconnect == {"wlan0": True, USB: False}
    nm.ap_fails.clear()
    clock.now += RETRY_STATIONS
    await network.tick()
    assert nm.ap_is_up(USB)  # it tries again, and the access point moves there


async def test_a_step_that_fails_does_not_stop_the_others(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.plug()
    nm.known("Home", "home-secret")
    nm.modify_fails = True
    network = make(paths, clock)
    await network.set_roles({"station": USB, "ap": "wlan0"})
    await network.tick()
    assert nm.ap_is_up("wlan0")


async def test_an_interface_networkmanager_cannot_use_has_no_role(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.plug()
    network = make(paths, clock)
    await network.set_roles({"station": "wlan0", "ap": USB})
    nm.devices[USB]["state"] = "unavailable"
    clock.now += BOOT_GRACE
    await network.tick()
    assert nm.ap_is_up("wlan0")


async def test_a_new_station_looks_for_the_known_networks_at_once(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    nm.plug()
    nm.known("Home", "home-secret")
    nm.reachable = {"Home": "home-secret"}
    nm.active, nm.state = "netplan-wlan0-Home", "connected"
    network = make(paths, clock)
    await network.tick()
    clock.now += 10
    await network.set_roles({"station": USB, "ap": None})
    await network.tick()  # wlan0 is off now, and the adapter joins Home
    assert nm.state == "disconnected"
    assert nm.devices[USB]["active"] == "netplan-wlan0-Home"
    assert not nm.ap_is_up(USB)


async def test_roles_are_checked(nm: FakeNetworkManager, paths: Paths, clock: Clock) -> None:
    nm.plug(ap=False)
    network = make(paths, clock)
    cases: list[tuple[Message, str]] = [
        ({"station": None, "ap": None}, "must be the station or the access point"),
        ({"station": "wlan0", "ap": "wlan0"}, "cannot be both"),
        ({"station": "wlan1", "ap": None}, "wlan1 is not plugged in"),
        ({"station": "wlan0", "ap": USB}, f"{USB} cannot be an access point"),
        ({"station": "wlan0;reboot", "ap": None}, "an interface is a name"),
        ({"station": "wlan0"}, "the arguments are"),
    ]
    for roles, error in cases:
        with pytest.raises(HelperError, match=error):
            await network.set_roles(roles)
    await network.set_roles({"station": USB, "ap": "wlan0"})
    nm.unplug()
    await network.set_roles({"station": USB, "ap": None})  # it keeps its role unplugged
    assert (await network.status({}))["station"] == USB


def test_access_point_modes() -> None:
    info = "Wiphy phy1\n\tSupported interface modes:\n\t\t * managed\n\t\t * AP\n\tBand 1:\n"
    assert ap_modes(info)
    assert not ap_modes(info.replace("* AP", "* monitor"))
    assert not ap_modes("Wiphy phy1\n\tBand 1:\n\t\t * AP\n")


async def test_the_access_point_changes_at_once(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    network = make(paths, clock)
    await network.set_roles({"station": None, "ap": "wlan0"})
    await network.tick()
    await network.access_point({"ssid": "Rig West", "password": "dark-skies-1", "country": "CL"})
    assert nm.connections[AP_ID]["psk"] == DEFAULT_PASSWORD  # the reply goes out first
    await network.tick()
    ap = nm.connections[AP_ID]
    assert (ap["ssid"], ap["psk"], nm.country) == ("Rig West", "dark-skies-1", "CL")
    status = await network.status({})
    assert (status["ap_ssid"], status["ap_default_password"], status["country"]) == (
        "Rig West",
        False,
        "CL",
    )
    assert "dark-skies-1" not in str(status)
    with pytest.raises(HelperError, match="8 to 63"):
        await network.access_point({"password": "short"})


async def test_the_first_run_may_keep_the_default_password(
    nm: FakeNetworkManager, paths: Paths, clock: Clock
) -> None:
    network = make(paths, clock)
    status = await network.status({})
    assert (status["set_up"], status["ap_default_password"]) == (False, True)
    await network.access_point({"password": DEFAULT_PASSWORD, "country": "CL"})
    status = await network.status({})
    assert (status["set_up"], status["ap_default_password"]) == (True, True)
    assert (await make(paths, clock).status({}))["set_up"]  # kept for the next start


async def test_forget(nm: FakeNetworkManager, paths: Paths, clock: Clock) -> None:
    nm.known("Home", "home-secret")
    nm.known("Office", "office-secret")
    network = make(paths, clock)
    await network.forget({"ssid": "Home"})
    assert (await network.status({}))["known"] == ["Office"]


def test_networks_in_range() -> None:
    output = "\n".join(
        [
            "Home:48:WPA2",
            "Home:81:WPA2",  # a second access point of the same network
            r"Café\:2:81:WPA1 WPA2",
            "::WPA2",  # hidden
            "Plaza:30:",  # open
            "NOCS-C3D4:99:WPA2",
        ]
    )
    assert in_range(output, exclude="NOCS-C3D4") == [
        {"ssid": "Café:2", "signal": 81, "secured": True},
        {"ssid": "Home", "signal": 81, "secured": True},
        {"ssid": "Plaza", "signal": 30, "secured": False},
    ]


async def test_scan_when_asked(nm: FakeNetworkManager, paths: Paths, clock: Clock) -> None:
    nm.scan = "Home:70:WPA2\nNOCS-C3D4:99:WPA2\n"
    network = make(paths, clock)
    assert await network.scan({}) == {"networks": [{"ssid": "Home", "signal": 70, "secured": True}]}
    assert nm.calls[-1][-2:] == ("--rescan", "yes")
    # While the box is about to leave for a network, the last results, no new scan.
    await network.join({"ssid": "Home", "password": "home-secret"})
    await network.scan({})
    assert nm.calls[-1][-2:] == ("--rescan", "no")
    with pytest.raises(HelperError):
        await network.scan({"band": "5"})
    nm.exists = False
    assert await network.scan({}) == {"networks": []}


@pytest.mark.parametrize("ssid", ["", "x" * 33, "a;b", "a\\b", "line\nbreak", 7])
def test_bad_network_names(ssid: object) -> None:
    with pytest.raises(HelperError):
        check_ssid(ssid)


def test_names_passwords_and_countries() -> None:
    assert check_ssid("Casa Pérez") == "Casa Pérez"
    assert check_password("12345678") == "12345678"
    for bad in ("1234567", "x" * 64, "contraseña", None):
        with pytest.raises(HelperError):
            check_password(bad)
    assert check_country("CL") == "CL"
    assert check_country("00") == "00"  # the world domain, before the first run
    for bad in ("cl", "CHL", "", None, "XX", "EU", ["CL"]):
        with pytest.raises(HelperError):
            check_country(bad)


def test_nmcli_terse_fields() -> None:
    assert split_terse(r"wlan0:wifi:connected:My\:Net") == ["wlan0", "wifi", "connected", "My:Net"]
    assert split_terse(r"a\\b:c") == ["a\\b", "c"]


def test_station_ids_are_safe_file_names() -> None:
    name = station_id("../../etc; rm -rf")
    assert re.fullmatch(r"nocs-[A-Za-z0-9_-]+", name)
    assert os.sep not in name


def test_the_api_publishes_and_joins(nm: FakeNetworkManager, paths: Paths, tmp_path: Path) -> None:
    cfg = config(tmp_path, enabled=frozenset({"network"}))
    cfg = Config(
        uid=cfg.uid,
        gid=cfg.gid,
        enabled=cfg.enabled,
        socket=cfg.socket,
        context=Context(network=Network(paths)),
    )
    nm.reachable = {"Home": "home-secret"}
    with serving(cfg):
        settings = Settings(
            indi_host="127.0.0.1",
            indi_port=9,
            gpsd_port=9,
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            system_socket=cfg.socket,
        )
        with TestClient(create_app(settings)) as client:
            pair_owner(client)
            response = client.post(
                "/api/system/network/join", json={"ssid": "Home", "password": "home-secret"}
            )
            assert response.status_code == 202, response.text
            network = client.get("/api/state").json()["state"]["network"]
            assert network["ap_ssid"] == "NOCS-C3D4"
            assert (network["set_up"], network["ap_default_password"]) == (False, True)
            response = client.put("/api/system/network/access-point", json={"password": "short"})
            assert response.status_code == 422
            assert "8 to 63" in response.json()["detail"]
            response = client.post(
                "/api/system/network/setup", json={"country": "XX", "password": "dark-skies-1"}
            )
            assert response.status_code == 422
            assert "the radio knows" in response.text
            response = client.post(
                "/api/system/network/setup", json={"country": "cl", "password": "dark-skies-1"}
            )
            assert response.status_code == 202, response.text
            network = client.get("/api/state").json()["state"]["network"]
            assert (network["set_up"], network["ap_default_password"]) == (True, False)
            assert network["country"] == "CL"
            nm.scan = "Home:64:WPA2\nPlaza:20:\n"
            response = client.post("/api/system/network/scan")
            assert response.status_code == 200, response.text
            assert response.json() == [
                {"ssid": "Home", "signal": 64, "secured": True},
                {"ssid": "Plaza", "signal": 20, "secured": False},
            ]
            response = client.put(
                "/api/system/network/roles", json={"station": "wlan0", "ap": "wlan0"}
            )
            assert response.status_code == 422
            assert "cannot be both" in response.json()["detail"]
            response = client.put(
                "/api/system/network/roles", json={"station": None, "ap": "wlan0"}
            )
            assert response.status_code == 204, response.text
            network = client.get("/api/state").json()["state"]["network"]
            assert (network["station"], network["ap"]) == (None, "wlan0")
            assert network["interfaces"]["wlan0"]["role"] == "ap"


def test_the_first_run_names_the_box_and_checks_everything_first(
    nm: FakeNetworkManager, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    renamed: list[tuple[str, ...]] = []
    host = ["nocs"]

    async def run(*argv: str) -> str:
        if argv[0] == "hostnamectl":
            renamed.append(argv)
            host[0] = argv[-1]
        return ""

    monkeypatch.setattr(operations_module, "run", run)
    monkeypatch.setattr(network_module.socket, "gethostname", lambda: host[0])
    nm.connections[AP_ID] = {"ssid": "NOCS-C3D4", "mode": "ap", "psk": DEFAULT_PASSWORD}
    nm.active, nm.state, nm.clients = AP_ID, "connected", 1  # this phone, on the access point
    cfg = config(tmp_path, enabled=frozenset({"network", "hostname"}))
    cfg = Config(
        uid=cfg.uid,
        gid=cfg.gid,
        enabled=cfg.enabled,
        socket=cfg.socket,
        context=Context(hosts=cfg.context.hosts, network=Network(paths)),
    )
    with serving(cfg):
        settings = Settings(
            indi_host="127.0.0.1",
            indi_port=9,
            gpsd_port=9,
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            system_socket=cfg.socket,
        )
        with TestClient(create_app(settings)) as client:
            pair_owner(client)
            setup = {"country": "CL", "password": "dark-skies-1"}
            # A mistake in any step changes nothing, the name included.
            for bad, detail in (
                ({"hostname": "rig 2"}, "hyphens"),
                ({"hostname": "rig-2", "password": "short"}, "8 to 63"),
                ({"hostname": "rig-2", "join": {"ssid": "a;b"}}, "no control characters"),
                ({"hostname": "rig-2", "join": {"ssid": "Home", "password": "short"}}, "8 to 63"),
            ):
                response = client.post("/api/system/network/setup", json=setup | bad)
                assert response.status_code == 422, bad
                assert detail in response.json()["detail"]
            assert renamed == []
            assert client.get("/api/state").json()["state"]["network"]["set_up"] is False
            # The name it has already: not renamed again.
            response = client.post("/api/system/network/setup", json=setup | {"hostname": "nocs"})
            assert response.status_code == 202, response.text
            assert renamed == []
            response = client.post(
                "/api/system/network/setup", json=setup | {"hostname": " Rig-West "}
            )
            assert response.status_code == 202, response.text
            assert renamed == [("hostnamectl", "set-hostname", "rig-west")]
            assert "127.0.1.1\trig-west" in cfg.context.hosts.read_text()
            # Renamed first: the access point restarts under the new name, which its
            # DNS gives phones that do not ask mDNS.
            for _ in range(100):
                if paths.dnsmasq.exists() and "rig-west.local" in paths.dnsmasq.read_text():
                    break
                time.sleep(0.05)
            assert paths.dnsmasq.read_text() == (
                "address=/rig-west.local/10.42.0.1\naddress=/rig-west/10.42.0.1\n"
            )
            assert nm.ap_is_up()
            assert nm.connections[AP_ID]["psk"] == "dark-skies-1"
