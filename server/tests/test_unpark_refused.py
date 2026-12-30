"""Unparking a mount whose driver says it refuses: INDI 2.2.6 with a ZWO mount parked by
going home."""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from fakes import FakeClient, driver_info, number_property, switch_property

import nocs.equipment.service as equipment_module
import nocs.mount.service as mount_module
from nocs.clock import Clock
from nocs.devices import DeviceError, DeviceInterface, UnparkRefusedError
from nocs.equipment import EquipmentService
from nocs.equipment.profiles import DeviceConfig, Profile, ProfileStore, Role
from nocs.indi import IndiClient, PropertyState
from nocs.indi.drivers import DriverFifo
from nocs.indi.park_data import mark_unparked
from nocs.jobs import JobManager
from nocs.mount.service import MountService
from nocs.state import StateStore

NAME = "ZWO AM5"
DRIVER = "indi_lx200am5"
PARKED = f"""<parkdata>
    <device name="Other mount">
        <parkstatus>true</parkstatus>
    </device>
    <device name="{NAME}">
        <parkstatus>
true
        </parkstatus>
    </device>
</parkdata>
"""


class Driver(DriverFifo):
    """indiserver with INDI 2.2.6's AM5 driver: it loads whether it is parked from the
    file when it connects, and asks the mount too, but cannot unpark it."""

    def __init__(self, park_data: Path) -> None:
        super().__init__(Path("/nonexistent"))
        self.park_data = park_data
        self.latched = False
        """The mount itself says it is parked."""
        self.commands: list[str] = []
        self.client = FakeClient()
        self.client.responder = self.respond

    def start(self, driver: str) -> None:
        self.commands.append("start")
        asyncio.get_running_loop().call_soon(self.define)

    def stop(self, driver: str) -> None:
        self.commands.append("stop")
        asyncio.get_running_loop().call_soon(self.client.delete, NAME)

    def define(self) -> None:
        self.client.define(driver_info(NAME, DeviceInterface.TELESCOPE, DRIVER))
        self.client.define(switch_property(NAME, "CONNECTION", CONNECT=False, DISCONNECT=True))

    def park(self, parked: bool, state: PropertyState = PropertyState.OK) -> None:
        values = {"PARK": "On" if parked else "Off", "UNPARK": "Off" if parked else "On"}
        self.client.update(NAME, "TELESCOPE_PARK", state, values)

    def respond(self, device: str, name: str, values: Mapping[str, str | float | bool]) -> None:
        loop = asyncio.get_running_loop()
        if name == "CONNECTION" and values.get("CONNECT") is True:
            loop.call_soon(self.connect)
        elif name == "TELESCOPE_PARK":
            loop.call_soon(self.client.message, NAME, "[ERROR] Mount refused to unpark (0).")
            loop.call_soon(self.park, True, PropertyState.ALERT)

    def connect(self) -> None:
        on = {"CONNECT": "On", "DISCONNECT": "Off"}
        self.client.update(NAME, "CONNECTION", PropertyState.OK, on)
        for prop in (
            switch_property(NAME, "TELESCOPE_PARK", PARK=False, UNPARK=False),
            switch_property(NAME, "ON_COORD_SET", TRACK=True),
            number_property(NAME, "EQUATORIAL_EOD_COORD", RA=1, DEC=2),
        ):
            self.client.define(prop)
        recorded = self.park_data.read_text().split(NAME)[1]
        self.park("true" in recorded or self.latched)


class Bridge:
    def __init__(self, client: IndiClient) -> None:
        self.client = client

    def watch(self, watcher: Callable[[IndiClient | None], None]) -> Callable[[], None]:
        return lambda: None


class NoSites:
    active = None

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        return lambda: None

    def location(self) -> None:
        return None


@pytest.fixture
def park_data(tmp_path: Path) -> Path:
    path = tmp_path / "ParkData.xml"
    path.write_text(PARKED)
    return path


@pytest.fixture
def driver(park_data: Path) -> Driver:
    return Driver(park_data)


@pytest.fixture
def store() -> StateStore:
    return StateStore()


@pytest.fixture
async def equipment(
    tmp_path: Path, driver: Driver, store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[EquipmentService]:
    monkeypatch.setattr(equipment_module, "SETTLE_QUIET", 0.01)
    monkeypatch.setattr(mount_module, "PROPERTY_WAIT", 0.01)  # it has no site nor time
    monkeypatch.setattr(mount_module, "PARKED_WAIT", 0.05)
    profiles = ProfileStore(tmp_path)
    profiles.put("rig", Profile(name="Rig", devices={Role.MOUNT: DeviceConfig(driver=DRIVER)}))
    service = EquipmentService(store, profiles, Bridge(driver.client), driver, driver_timeout=1)
    yield service
    await service.close()


def mount_service(
    equipment: EquipmentService, store: StateStore, driver: Driver, park_data: Path | None
) -> MountService:
    bridge = Bridge(driver.client)
    sites = cast(Any, NoSites())
    return MountService(store, JobManager(store), equipment, bridge, Clock(store), sites, park_data)


async def connect(equipment: EquipmentService, *, unpark: bool = False) -> None:
    equipment.connect("rig", unpark=unpark)
    await equipment.settled()
    assert equipment.ready_device(Role.MOUNT) == NAME


async def test_a_refused_unpark_restarts_the_driver_as_unparked(
    equipment: EquipmentService, store: StateStore, driver: Driver, park_data: Path
) -> None:
    mount = mount_service(equipment, store, driver, park_data)
    await connect(equipment)
    assert mount.parked()

    # The owner taps Unpark again while it restarts.
    await asyncio.gather(mount.unpark(), mount.unpark())

    assert not mount.parked()
    assert driver.commands == ["start", "stop", "start"]
    assert equipment.ready_device(Role.MOUNT) == NAME


async def test_connecting_unparks_a_mount_that_refuses(
    equipment: EquipmentService, store: StateStore, driver: Driver, park_data: Path
) -> None:
    mount_service(equipment, store, driver, park_data)
    await connect(equipment, unpark=True)
    subscription = store.subscribe()
    try:
        async with asyncio.timeout(3):
            while store.get(("mount", "parked")) is not False:
                await subscription.get()
    finally:
        subscription.close()
    assert driver.commands == ["start", "stop", "start"]


async def test_a_mount_that_says_it_is_parked_stays_so(
    equipment: EquipmentService, store: StateStore, driver: Driver, park_data: Path
) -> None:
    driver.latched = True
    mount = mount_service(equipment, store, driver, park_data)
    await connect(equipment)
    with pytest.raises(UnparkRefusedError, match="refused to unpark"):
        await mount.unpark()
    assert mount.parked()
    assert driver.commands == ["start", "stop", "start"]


async def test_without_the_drivers_record_it_only_fails(
    equipment: EquipmentService, store: StateStore, driver: Driver
) -> None:
    mount = mount_service(equipment, store, driver, None)
    await connect(equipment)
    with pytest.raises(DeviceError, match="refused to unpark"):
        await mount.unpark()
    assert driver.commands == ["start"]


def test_marks_only_that_mount_as_unparked(park_data: Path) -> None:
    assert mark_unparked(park_data, NAME)
    other, mount = park_data.read_text().split(NAME)
    assert "<parkstatus>true</parkstatus>" in other
    assert "<parkstatus>false</parkstatus>" in mount
    assert not mark_unparked(park_data, NAME)  # it no longer is parked
    assert [p.name for p in park_data.parent.iterdir()] == ["ParkData.xml"]


@pytest.mark.parametrize("content", [None, "", "<parkdata>", "<parkdata></parkdata>"])
def test_leaves_a_record_it_cannot_use(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "ParkData.xml"
    if content is not None:
        path.write_text(content)
    assert not mark_unparked(path, NAME)
    assert (path.read_text() if path.exists() else None) == content
