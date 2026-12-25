"""Choosing destinations, saving frames into place and downloading them (ADR 0013).

The "external drive" is a directory on /dev/shm, a filesystem of its own, so the
check that a destination really is on its drive runs against real devices.
"""

import dataclasses
import io
import os
import shutil
import uuid
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from astropy.io import fits  # pyright: ignore[reportMissingTypeStubs]
from test_storage_layout import write_fits
from test_volumes import SD, FakeSystem, device_of

from nocs.equipment import Optics
from nocs.sites import Site
from nocs.state import StateStore
from nocs.storage import FrameFacts, FrameFilter, FrameUnavailableError, StorageError
from nocs.storage import service as storage_service
from nocs.storage.fits import ascii_text
from nocs.storage.service import (
    DriveBusyError,
    DriveChangedError,
    EjectUnavailableError,
    StorageService,
    SystemHelper,
)
from nocs.system.protocol import HelperError

_fits: Any = fits  # untyped library; see nocs.imaging.pipeline

SITE = Site(name="Lab", latitude=-30.2, longitude=-70.7, elevation=2400)
OPTICS = Optics(focal_length=400, aperture=80, reducer=0.8)


@pytest.fixture
def shm() -> Iterator[Path]:
    base = Path("/dev/shm")
    if not base.is_dir() or not os.access(base, os.W_OK):
        pytest.skip("needs a writable /dev/shm")
    path = base / f"nocs-test-{uuid.uuid4().hex}"
    path.mkdir()
    yield path
    shutil.rmtree(path, ignore_errors=True)


class Rig:
    def __init__(self, tmp_path: Path, shm: Path) -> None:
        self.tmp = tmp_path
        self.data = tmp_path / "data"
        self.config = tmp_path / "config"
        self.data.mkdir()
        if device_of(shm) == device_of(self.data):
            pytest.skip("/dev/shm is on the same filesystem as the test directory")
        self.search = shm
        self.usb = shm / "usb"
        self.usb.mkdir()
        self.system = FakeSystem(tmp_path / "fake")
        self.system.block("mmcblk0p2", device_of(self.data), "mmcblk0", bus=SD, uuid="ROOT")
        self.system.block("sda1", device_of(shm), "sda", uuid="USB-UUID", label="USB")
        self.system.mount(device_of(self.data), "/")
        self.system.mount(device_of(shm), self.usb, "exfat")
        self.store = StateStore()
        self.count = 0
        self.now = datetime(2026, 10, 31, 1, 5, tzinfo=UTC)
        """The service's clock: the night of the frames below, whatever today is."""

    def service(
        self, helper: SystemHelper | None = None, busy: Callable[[], list[str]] = list
    ) -> StorageService:
        return StorageService(
            self.store,
            self.config,
            self.data,
            self.data,
            lambda: SITE.longitude,
            paths=self.system.paths,
            search=(self.search,),
            now=lambda: self.now,
            helper=helper,
            busy=busy,
        )

    def frame(self, frame_type: str = "light", start: str = "2026-10-31T01:00:00") -> FrameFacts:
        """A frame as the capture service hands it over, in its incoming directory."""
        self.count += 1
        incoming = self.data / "incoming"
        incoming.mkdir(exist_ok=True)
        source = incoming / f"main_camera_{self.count}.fits"
        write_fits(source, DATE_OBS=start, FILTER="Ha", CCD_TEMP=-9.6, FOCALLEN=320.0)
        return FrameFacts(
            source=source,
            frame_type=frame_type,
            exposure=300,
            arrived=datetime(2026, 10, 31, 1, 5, tzinfo=UTC),
            camera="CCD Simulator",
            gain=100,
            offset=10,
            binning=1,
            temperature=-9.6,
            cooler_target=-10,
            filter="Red",
            profile="sim",
            site=SITE,
            optics=OPTICS,
            ambient=11.234,
            humidity=63.0,
        )

    @property
    def state(self) -> Any:
        return self.store.get(("storage",))


@pytest.fixture
def rig(tmp_path: Path, shm: Path) -> Rig:
    return Rig(tmp_path, shm)


@pytest.fixture
async def service(rig: Rig) -> AsyncIterator[StorageService]:
    service = rig.service()
    await service.refresh()
    yield service
    await service.close()


async def test_state_lists_destinations(rig: Rig, service: StorageService) -> None:
    state = rig.state
    assert [d["id"] for d in state["destinations"]] == ["internal", "USB-UUID"]
    internal, usb = state["destinations"]
    assert (internal["system"], internal["sd"], internal["internal"]) == (True, True, True)
    assert (usb["label"], usb["fs"], usb["system"], usb["path"]) == (
        "USB",
        "exfat",
        False,
        str(rig.usb),
    )
    assert (state["choice"], state["destination"], state["error"]) == ("auto", "USB-UUID", None)


async def test_the_profile_names_the_telescope_over_the_driver(
    rig: Rig, service: StorageService
) -> None:
    facts = rig.frame()
    # INDI's CCD driver writes the mount's name as the telescope.
    facts.source.unlink()
    write_fits(facts.source, DATE_OBS="2026-10-31T01:00:00", TELESCOP="Telescope Simulator")
    named = service.save(
        replace(facts, optics=OPTICS.model_copy(update={"telescope": "Askar FRA400"}))
    )
    with _fits.open(named.path) as hdus:
        assert hdus[0].header["TELESCOP"] == "Askar FRA400"
    facts = rig.frame()
    facts.source.unlink()
    write_fits(facts.source, DATE_OBS="2026-10-31T01:10:00", TELESCOP="Telescope Simulator")
    unnamed = service.save(facts)
    with _fits.open(unnamed.path) as hdus:
        assert hdus[0].header["TELESCOP"] == "Telescope Simulator"


async def test_automatic_saves_to_the_external_drive(rig: Rig, service: StorageService) -> None:
    await service.set_target("M 31")
    facts = rig.frame()
    saved = service.save(facts)
    assert saved.destination == "USB-UUID"
    assert (
        str(saved.relative)
        == "2026-10-30/Light/M_31/Ha/20261031-010000_Light_Ha_300s_-10C_0001.fits"
    )
    assert saved.path == rig.usb / "NOCS" / saved.relative
    assert not facts.source.exists()
    with _fits.open(saved.path) as hdus:
        header = hdus[0].header
        assert header["OBJECT"] == "M 31"
        assert header["SWCREATE"].startswith("NOCS ")
        assert (header["SITENAME"], header["SITEELEV"]) == ("Lab", 2400)
        assert header["FOCALLEN"] == 320.0  # the driver's value stays
        assert (header["APTDIA"], header["FOCRATIO"], header["SET-TEMP"]) == (80, 4.0, -10)
        assert (header["AMBTEMP"], header["HUMIDITY"]) == (11.23, 63.0)
        assert "DEWPOINT" not in header  # not known: left out
        assert header["FILTER"] == "Ha"

    [located] = service.frames(FrameFilter())
    row = located.row
    assert (row.id, row.target, row.filter, row.volume, row.volume_label) == (
        saved.id,
        "M 31",
        "Ha",
        "USB-UUID",
        "USB",
    )
    assert (row.width, row.height, row.temperature) == (64, 48, -9.6)
    assert located.path == saved.path
    service.set_metrics(saved.id, 120, 1.8)
    again = service.frame(saved.id)
    assert again is not None
    assert (again.row.stars, again.row.hfr) == (120, 1.8)

    # Calibration frames ignore the target; the sequence restarts per folder.
    flat = service.save(rig.frame("flat"))
    assert str(flat.relative).startswith("2026-10-30/Flat/Ha/")
    second = service.save(rig.frame())
    assert second.relative.name.endswith("_0002.fits")


async def test_a_frame_may_name_its_own_target(rig: Rig, service: StorageService) -> None:
    await service.set_target("M 31")
    service.save(replace(rig.frame(), target="ngc 253"))
    await service.set_target("NGC 253")
    saved = service.save(replace(rig.frame(), target="m 31"))
    assert str(saved.relative).startswith("2026-10-30/Light/M_31/")
    flat = service.save(replace(rig.frame("flat"), target="M 31"))
    assert str(flat.relative).startswith("2026-10-30/Flat/")
    # A sequence's target is the same object as the one typed before, whatever its case.
    assert [r.row.target for r in service.frames(FrameFilter())] == [None, "M 31", "ngc 253"]


async def test_names_are_never_reused(rig: Rig, service: StorageService) -> None:
    await service.set_template("{type}_{exposure}s")
    first = service.save(rig.frame())
    assert first.path.name == "Light_300s.fits"
    assert service.save(rig.frame()).path.name == "Light_300s_2.fits"
    assert first.path.is_file()


async def test_a_night_that_started_on_a_drive_never_falls_back(
    rig: Rig, service: StorageService
) -> None:
    service.save(rig.frame())
    rig.system.unmount(rig.usb)
    await service.refresh()
    assert "USB" in rig.state["error"]
    facts = rig.frame()
    with pytest.raises(StorageError, match="USB"):
        service.save(facts)
    assert facts.source.exists()
    kept = service.keep_unsaved(facts.source)
    assert kept is not None
    assert kept.parent == rig.data / "unsaved"
    assert not facts.source.exists()

    # The next night starts afresh: no drive, so internal.
    saved = service.save(rig.frame(start="2026-10-31T23:00:00"))
    assert saved.destination == "internal"
    assert saved.path.is_relative_to(rig.data / "NOCS" / "2026-10-31")


async def test_explicit_choices(rig: Rig, service: StorageService) -> None:
    await service.choose("internal")
    assert (rig.state["choice"], rig.state["destination"]) == ("internal", "internal")
    assert service.save(rig.frame()).destination == "internal"
    with pytest.raises(StorageError):
        await service.choose("NOT-MOUNTED")

    await service.choose("USB-UUID")
    rig.system.unmount(rig.usb)
    with pytest.raises(StorageError, match="USB is not mounted"):
        service.save(rig.frame())
    rig.system.mount(device_of(rig.usb), rig.usb, "exfat")
    assert service.save(rig.frame()).destination == "USB-UUID"

    # Kept across restarts, with the target and template.
    await service.set_target("NGC 7000")
    await service.set_template("{target}_{seq}")
    restarted = rig.service()
    await restarted.refresh()
    assert (rig.state["choice"], rig.state["target"], rig.state["template"]) == (
        "USB-UUID",
        "NGC 7000",
        "{target}_{seq}",
    )
    assert restarted.save(rig.frame()).path.name == "NGC_7000_0001.fits"
    await restarted.close()


async def test_empty_mount_point_is_refused(rig: Rig, service: StorageService) -> None:
    # The mount table says a drive is at the mount point, but the directory is on
    # another filesystem: never write to whatever is underneath.
    rig.system.block("sdb1", (8, 17), "sdb", uuid="GHOST")
    ghost = rig.search / "ghost"
    ghost.mkdir()
    rig.system.mount((8, 17), ghost)
    await service.choose("GHOST")
    with pytest.raises(StorageError, match="no longer mounted"):
        service.save(rig.frame())


async def test_free_space_reserve(
    rig: Rig, service: StorageService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage_service, "RESERVE", 1 << 60)
    with pytest.raises(StorageError, match="full"):
        service.save(rig.frame())
    await service.refresh()
    assert "full" in rig.state["error"]


async def test_bad_commands(service: StorageService) -> None:
    with pytest.raises(ValueError, match="unknown field"):
        await service.set_template("{nope}")
    with pytest.raises(ValueError, match="letters"):
        await service.set_target("///")
    await service.set_target("")
    assert service.target is None


async def test_zip_of_a_night(rig: Rig, service: StorageService) -> None:
    await service.set_target("M31")
    saved = [service.save(rig.frame()), service.save(rig.frame("dark"))]
    frames = service.frames(FrameFilter())
    size, chunks = service.zip(frames)
    data = b"".join(chunks)
    assert len(data) == size
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert sorted(archive.namelist()) == sorted(str(s.relative) for s in saved)
        assert archive.read(str(saved[0].relative)) == saved[0].path.read_bytes()

    saved[1].path.unlink()
    size, chunks = service.zip(service.frames(FrameFilter()))
    data = b"".join(chunks)
    assert len(data) == size
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert str(saved[1].relative) in archive.read("MISSING.txt").decode()

    # The same name on two drives (a night split between them) is kept twice.
    await service.set_template("{type}_{seq}")
    on_usb = service.save(rig.frame("bias"))
    await service.choose("internal")
    on_internal = service.save(rig.frame("bias"))
    assert on_usb.relative == on_internal.relative
    found = service.frames(FrameFilter(frame_type="bias"))
    size, chunks = service.zip(found)
    with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as archive:
        assert sorted(archive.namelist()) == [
            "2026-10-30/Bias/Bias_0001.fits",
            "2026-10-30/Bias/Bias_0001_2.fits",
        ]

    rig.system.unmount(rig.usb)
    with pytest.raises(FrameUnavailableError, match="USB"):
        service.zip(service.frames(FrameFilter()))
    with pytest.raises(FrameUnavailableError):
        service.frame_file(saved[0].id)
    with pytest.raises(KeyError):
        service.frame_file(9999)


async def test_unusable_catalog_refuses_to_save(rig: Rig) -> None:
    import sqlite3

    rig.data.mkdir(exist_ok=True)
    with sqlite3.connect(rig.data / "catalog.sqlite") as raw:
        raw.execute("PRAGMA user_version = 999")
    service = rig.service()
    await service.refresh()
    assert "catalog" in rig.state["error"]
    with pytest.raises(StorageError, match="newer"):
        service.save(rig.frame())
    await service.close()


async def test_wrong_system_clock_is_corrected(rig: Rig, service: StorageService) -> None:
    """A Pi that booted two days behind: start, night and header follow the client (ADR 0015)."""
    facts = rig.frame(start="2026-10-29T01:00:00.250")
    facts = dataclasses.replace(facts, clock_correction=2 * 86400.0)
    saved = service.save(facts)
    assert saved.started == datetime(2026, 10, 31, 1, 0, 0, 250000, tzinfo=UTC)
    assert str(saved.relative).startswith("2026-10-30/Light/")
    header = _fits.getheader(saved.path)
    assert header["DATE-OBS"] == "2026-10-31T01:00:00.250"
    assert header["CLOCKCOR"] == 172800.0


async def test_trusted_clock_leaves_the_driver_time(rig: Rig, service: StorageService) -> None:
    saved = service.save(rig.frame(start="2026-10-31T01:00:00"))
    header = _fits.getheader(saved.path)
    assert header["DATE-OBS"] == "2026-10-31T01:00:00"
    assert "CLOCKCOR" not in header


# -- mounting and ejecting through nocs-system (ADR 0027) -----------------------


class FakeHelper:
    """nocs-system as storage sees it: what it offers and what it was asked."""

    def __init__(self, *ops: str) -> None:
        self.ops = set(ops)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.timeouts: list[float] = []
        self.fail: str | None = None
        self.hook: Callable[[], Awaitable[dict[str, object]]] | None = None
        """What nocs-system does meanwhile, and its answer."""

    def offers(self, op: str) -> bool:
        return op in self.ops

    async def perform(
        self, op: str, args: dict[str, object], *, timeout: float = 10.0
    ) -> dict[str, object]:
        self.calls.append((op, args))
        self.timeouts.append(timeout)
        if self.fail is not None:
            raise HelperError("failed", self.fail)
        return await self.hook() if self.hook is not None else {}


BOTH = ("storage.mount", "storage.eject")


async def test_a_plugged_in_drive_is_mounted_once(rig: Rig) -> None:
    helper = FakeHelper(*BOTH)
    service = rig.service(helper)
    rig.system.plug("sdb1", (8, 17), "sdb", uuid="NEW-1", label="NIGHTS")
    await service.refresh()
    await service.refresh()
    assert helper.calls == [("storage.mount", {"device": "/dev/sdb1"})]
    assert rig.state["unmounted"] == [
        {
            "device": "/dev/sdb1",
            "label": "NIGHTS",
            "fs": "exfat",
            "error": None,
            "disk": "sdb",
            "formattable": False,
        }
    ]
    await service.close()


async def test_a_drive_that_cannot_be_mounted_says_why(rig: Rig) -> None:
    helper = FakeHelper(*BOTH)
    helper.fail = "systemd-mount: bad superblock"
    service = rig.service(helper)
    rig.system.plug("sdb1", (8, 17), "sdb", fs="ntfs", uuid="NEW-1")
    await service.refresh()
    assert rig.state["unmounted"][0]["error"] == "systemd-mount: bad superblock"
    await service.close()


async def test_without_the_helper_nothing_is_mounted(rig: Rig) -> None:
    helper = FakeHelper()
    service = rig.service(helper)
    rig.system.plug("sdb1", (8, 17), "sdb", uuid="NEW-1")
    await service.refresh()
    assert helper.calls == []
    assert [d["ejectable"] for d in rig.state["destinations"]] == [False, False]
    with pytest.raises(EjectUnavailableError):
        await service.eject("USB-UUID")
    await service.close()


async def test_eject_and_do_not_mount_it_again(rig: Rig, shm: Path) -> None:
    helper = FakeHelper(*BOTH)
    service = rig.service(helper)
    nights = shm / "nights"
    nights.mkdir()
    rig.system.plug("sdb1", (8, 17), "sdb", uuid="NIGHTS-1", label="NIGHTS")
    rig.system.mount((8, 17), nights, "exfat")
    await service.refresh()
    assert helper.calls == []
    usb = next(d for d in rig.state["destinations"] if d["id"] == "NIGHTS-1")
    assert (usb["removable"], usb["ejectable"]) == (True, True)

    await service.eject("NIGHTS-1")
    assert helper.calls == [("storage.eject", {"mount_point": str(nights)})]
    rig.system.unmount(nights)  # as nocs-system did; the drive stays plugged in
    await service.refresh()
    await service.refresh()
    assert helper.calls == [("storage.eject", {"mount_point": str(nights)})]
    await service.close()


async def test_eject_waits_for_frames_and_jobs(rig: Rig) -> None:
    helper = FakeHelper(*BOTH)
    jobs = ["expose"]
    service = rig.service(helper, busy=lambda: jobs)
    await service.refresh()
    with pytest.raises(DriveBusyError, match="expose running"):
        await service.eject("USB-UUID")
    service._writing["USB-UUID"] += 1  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(DriveBusyError, match="being saved"):
        await service.eject("USB-UUID", force=True)
    service._writing["USB-UUID"] -= 1  # pyright: ignore[reportPrivateUsage]
    await service.eject("USB-UUID", force=True)
    assert [op for op, _ in helper.calls] == ["storage.eject"]
    with pytest.raises(StorageError, match="no drive"):
        await service.eject("internal", force=True)
    await service.close()


ALL = (*BOTH, "storage.format")


async def test_format_a_drive_and_forget_its_frames(rig: Rig) -> None:
    helper = FakeHelper(*ALL)
    service = rig.service(helper)
    await service.refresh()
    internal, usb = rig.state["destinations"]
    assert (internal["disk"], internal["formattable"]) == (None, False)
    assert (usb["disk"], usb["formattable"]) == ("sda", True)
    [disk] = rig.state["disks"]
    assert (disk["name"], disk["size"], disk["drives"]) == ("sda", 1000000 * 512, ["USB"])
    await service.choose("USB-UUID")
    service.save(rig.frame())
    service.save(rig.frame())
    assert service.catalog is not None
    assert len(service.catalog.nights()) == 1

    async def formatting() -> dict[str, object]:
        # Unmounted while nocs-system erases it: NOCS must not mount it meanwhile.
        rig.system.unmount(rig.usb)
        await service.refresh()
        assert [op for op, _ in helper.calls] == ["storage.format"]
        (rig.system.paths.by_uuid / "USB-UUID").unlink()
        (rig.system.paths.by_uuid / "NEW-UUID").symlink_to("../../sda1")
        rig.system.mount(device_of(rig.search), rig.usb, "exfat")
        return {"mount_point": str(rig.usb), "device": "/dev/sda1"}

    helper.hook = formatting
    await service.format("sda", " Nights ", disk["identity"])
    assert helper.calls == [
        (
            "storage.format",
            {"disk": "/dev/sda", "label": "Nights", "identity": disk["identity"]},
        )
    ]
    assert helper.timeouts == [storage_service.FORMAT_TIMEOUT]
    assert service.frames(FrameFilter()) == []
    assert service.catalog.nights() == []
    assert (rig.state["choice"], rig.state["destination"]) == ("NEW-UUID", "NEW-UUID")
    await service.close()


async def test_a_blank_drive_can_be_formatted(rig: Rig) -> None:
    helper = FakeHelper(*ALL)
    helper.fail = "NOCS cannot use a blank drive"
    service = rig.service(helper)
    rig.system.plug("sdb1", (8, 17), "sdb", fs="", usage="")
    await service.refresh()
    [blank] = rig.state["unmounted"]
    assert (blank["disk"], blank["fs"], blank["formattable"]) == ("sdb", "", True)
    assert blank["error"] == "NOCS cannot use a blank drive"
    [_, disk] = rig.state["disks"]
    assert (disk["name"], disk["drives"]) == ("sdb", ["sdb1"])
    helper.fail = None
    await service.format("sdb", "", disk["identity"])
    assert helper.calls[-1] == (
        "storage.format",
        {"disk": "/dev/sdb", "label": "NOCS", "identity": disk["identity"]},
    )
    await service.close()


async def test_format_refuses_like_eject(rig: Rig) -> None:
    helper = FakeHelper(*ALL)
    jobs = ["sequence"]
    service = rig.service(helper, busy=lambda: jobs)
    await service.refresh()
    identity = rig.state["disks"][0]["identity"]
    with pytest.raises(DriveBusyError, match="sequence running"):
        await service.format("sda", "", identity)
    service._writing["USB-UUID"] += 1  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(DriveBusyError, match="being saved"):
        await service.format("sda", "", identity, force=True)
    service._writing["USB-UUID"] -= 1  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ValueError, match="at most 11"):
        await service.format("sda", "A" * 12, identity, force=True)
    with pytest.raises(StorageError, match="no USB drive"):
        await service.format("sdz", "", identity, force=True)
    with pytest.raises(StorageError, match="no USB drive"):
        await service.format("mmcblk0", "", identity, force=True)
    # Another drive under the same name since the client looked.
    with pytest.raises(DriveChangedError, match="not the drive shown"):
        await service.format("sda", "", "SanDisk/1000", force=True)
    assert helper.calls == []
    await service.close()


async def test_a_failed_format_forgets_only_what_it_erased(rig: Rig) -> None:
    helper = FakeHelper(*ALL)
    service = rig.service(helper)
    await service.refresh()
    service.save(rig.frame())
    identity = rig.state["disks"][0]["identity"]
    helper.fail = "sfdisk: bad"  # refused before it touched the drive: its frames stay
    with pytest.raises(HelperError):
        await service.format("sda", "", identity)
    assert service.catalog is not None
    assert len(service.frames(FrameFilter())) == 1

    async def erased() -> dict[str, object]:
        rig.system.unmount(rig.usb)
        (rig.system.paths.by_uuid / "USB-UUID").unlink()
        raise HelperError("failed", "mkfs.exfat: bad")

    helper.fail = None
    helper.hook = erased
    with pytest.raises(HelperError, match="mkfs"):
        await service.format("sda", "", identity)
    assert service.frames(FrameFilter()) == []
    await service.close()


async def test_format_needs_the_helper(rig: Rig) -> None:
    service = rig.service(FakeHelper(*BOTH))
    await service.refresh()
    assert [d["formattable"] for d in rig.state["destinations"]] == [False, False]
    with pytest.raises(EjectUnavailableError, match="cannot format"):
        await service.format("sda", "", "x")
    await service.close()


def test_header_text_is_printable_ascii() -> None:
    # FITS refuses anything else: a target or site with accents failed the save.
    assert ascii_text("M 42 · Gran Nebulosa de Orión") == "M 42 Gran Nebulosa de Orion"
    assert ascii_text("Viña del Mar") == "Vina del Mar"
    assert ascii_text("η Carinae") == "Carinae"
    assert ascii_text("NGC 253") == "NGC 253"


async def test_a_target_with_accents_is_saved(rig: Rig, service: StorageService) -> None:
    await service.set_target("M 42 · Gran Nebulosa de Orión")
    saved = service.save(rig.frame())
    assert "/Light/M_42_Gran_Nebulosa_de_Orión/" in str(saved.relative)  # the folder keeps them
    with _fits.open(saved.path) as hdus:
        assert hdus[0].header["OBJECT"] == "M 42 Gran Nebulosa de Orion"
