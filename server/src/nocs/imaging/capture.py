"""Camera control by role: settings, cooling, and exposures run as jobs.

State layout under ``("cameras",)``, one entry per connected camera role::

    {device, exposing, remaining, temperature, can_cool, cooler, cooler_power, target, ramp,
     exposure, gain, gain_range, offset, offset_range, binning, max_binning, region,
     crop, crops, frame_type, sensor, bayer, field, last_frame, preview}

``field`` is what a frame covers with the role's optical train (the imaging train
for the main camera, the guiding one for the guide camera), binning and region.

The main camera reads out its profile's crop (``nocs.devices.crop``) for every
exposure NOCS takes, whatever region it was left with (the Video view's), so lights,
flats and darks always come at the same size.

INDI has no exposure time to keep, only the one of each exposure: NOCS keeps it
per role (the last one set or used), so every client shows the same.

Frames come either saved by the driver into a directory nocsd can read
(``UPLOAD_LOCAL``, main camera only) or as BLOBs (ADR 0012); either way each becomes a file that is
handed to storage when saved (main camera only, ADR 0013), analysed in the imaging
worker, and deleted afterwards when it was only for a preview (loop mode).

Workflows that run in a job of their own (autofocus, solving) take frames with
``take`` and measure their stars with ``measure``, without previews or saving.

Each camera gets its own INDI connection for images (BLOB only, for that device),
opened at the first exposure, so a frame of tens of megabytes never holds up
the connection that carries the state of every device.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path as FsPath
from pathlib import PurePosixPath
from typing import Any, Protocol, cast

import anyio

from nocs.clock import Clock
from nocs.devices import Camera, Coordinates, DeviceError, FilterWheel, Frame, FrameType, Mount
from nocs.devices.camera import Region
from nocs.devices.crop import Crop, crop_region, crops, reads, whole
from nocs.equipment import EquipmentService, Role
from nocs.equipment.service import IndiConnection
from nocs.guiding import GuidingError, GuidingNotReadyError, Settle
from nocs.imaging.disc import Disc
from nocs.imaging.pipeline import FrameAnalysis, StarMetrics
from nocs.imaging.worker import ImageWorker
from nocs.indi import BlobMode, IndiClient, IndiEvent, PropertyDefined, PropertyUpdated
from nocs.jobs import JobContext, JobManager
from nocs.sites import Site
from nocs.solving import field_of_view
from nocs.stacking.frames import Offered
from nocs.state import Json, Path, StateStore
from nocs.storage import FrameFacts, StorageError, StorageService
from nocs.storage.environment import number
from nocs.storage.layout import night_of

log = logging.getLogger(__name__)

ROOT: Path = ("cameras",)
CAMERA_ROLES = (Role.MAIN_CAMERA, Role.GUIDE_CAMERA)
SAVING_ROLES = (Role.MAIN_CAMERA,)
"""Guide camera frames are only previews; PHD2 takes its own (ADR 0013)."""
LOCAL_UPLOAD_ROLES = (Role.MAIN_CAMERA,)
"""Roles whose driver may save frames itself (``UPLOAD_LOCAL``). The guide camera
always sends BLOBs: the upload mode is the device's, and PHD2 needs them (ADR 0012).
Its frames are small."""
EXPOSURE_DEFAULT = 2.0
MAX_EXPOSURE = 7200.0

FRAME_TYPES: dict[str, FrameType] = {
    "light": FrameType.LIGHT,
    "dark": FrameType.DARK,
    "bias": FrameType.BIAS,
    "flat": FrameType.FLAT,
}
FRAME_TYPE_NAMES = {value: name for name, value in FRAME_TYPES.items()}

# Properties that feed the camera state; updates to others are ignored.
_WATCHED = frozenset(
    {
        "CCD_EXPOSURE",
        "CCD_TEMPERATURE",
        "CCD_COOLER",
        "CCD_COOLER_POWER",
        "CCD_TEMP_RAMP",
        "CCD_CONTROLS",
        "CCD_GAIN",
        "CCD_OFFSET",
        "CCD_BINNING",
        "CCD_FRAME",
        "CCD_FRAME_TYPE",
        "CCD_INFO",
        "CCD_CFA",
        "CCD_VIDEO_STREAM",
        "STREAMING_EXPOSURE",
        "STREAM_FULL_DEPTH",
    }
)

type ImageConnector = Callable[[str], Awaitable[IndiClient]]


class CameraNotReadyError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class CameraSettings:
    exposure: float | None = None
    gain: float | None = None
    offset: float | None = None
    binning: int | None = None
    crop: Crop | None = None
    """Main camera only: kept in the active profile."""
    frame_type: FrameType | None = None


@dataclass(frozen=True, slots=True)
class UploadDirs:
    """Where drivers save frames themselves (``UPLOAD_LOCAL``), as indiserver and nocsd see it."""

    driver: PurePosixPath
    local: FsPath

    def to_local(self, driver_path: str) -> FsPath:
        return self.local / PurePosixPath(driver_path).relative_to(self.driver)


@dataclass(frozen=True, slots=True)
class Shot:
    """One exposure, on disk."""

    path: FsPath
    size: int
    frame_type: FrameType
    taken: datetime
    exposure: float
    bayer: str | None


@dataclass(frozen=True, slots=True)
class KeptFrame:
    """The main camera's frame behind its preview, kept to solve it (Explore's
    "Solve this frame") until a newer frame replaces it."""

    shot: Shot
    owned: bool
    """A preview's file, which NOCS deletes when it is replaced; else a saved frame."""
    pointing: Coordinates | None
    """Where the mount said it pointed (J2000) when the frame arrived."""
    stars: int
    hfr: float | None
    frame_id: int | None = None
    """The saved frame's id in the catalog; ``None`` for a preview's file."""
    facts: FrameFacts | None = None
    """What storage needs, read as a preview's frame arrived: saving it later
    (Explore's "Save") must not take the filter or the gain as they are by then."""


@dataclass(frozen=True, slots=True)
class ShownSaved:
    """The frame on screen, saved (``save_shown``)."""

    id: int
    path: FsPath
    relative: str
    """Below ``<destination>/NOCS/``."""
    destination: str
    taken: datetime
    """Mid-exposure, as a plate solution of it says."""


class NothingToSaveError(Exception):
    """No frame of the camera is on screen to save, or it is saved already."""


def hold_frame(source: FsPath, held: FsPath) -> None:
    """Keep ``source``'s data under ``held`` while it is saved, so that a newer frame
    replacing (and deleting) it meanwhile does not lose it: a hard link, or a copy when
    the kernel refuses to link a file another user wrote (``fs.protected_hardlinks``:
    indiserver in a container, as in development and CI; on the box both run as nocs).
    """
    try:
        os.link(source, held)
    except PermissionError:
        shutil.copyfile(source, held)


type Namer = Callable[[float, float, float], str | None]
"""The catalog object nearest a J2000 point (hours, degrees) within a radius (degrees)."""


def solved_name(solution: Json, shot: Shot, namer: Namer) -> str | None:
    """The catalog object nearest the centre of ``shot``'s plate solution (the state's
    ``solver.last``) within half its field, when the solution is of that frame."""
    if not isinstance(solution, dict):
        return None
    taken, ra, dec = solution.get("taken"), solution.get("ra"), solution.get("dec")
    fov = solution.get("fov")
    if not isinstance(taken, str) or not isinstance(ra, float | int):
        return None
    if not isinstance(dec, float | int) or not isinstance(fov, list):
        return None
    sizes = [float(v) for v in fov if isinstance(v, float | int)]
    try:
        solved = datetime.fromisoformat(taken)
    except ValueError:
        return None
    middle = shot.taken - timedelta(seconds=shot.exposure / 2)
    if not sizes or abs((solved - middle).total_seconds()) > 1.5:
        return None  # a solution of another frame
    return namer(float(ra), float(dec), min(sizes) / 2)


@dataclass(frozen=True, slots=True)
class Captured:
    result: dict[str, Json]
    """What the expose job returns: the frame's file, id and destination when saved."""
    stars: int | None
    hfr: float | None


def image_connector(host: str, port: int) -> ImageConnector:
    """Opens the connection that receives one camera's images and nothing else."""

    async def connect(device: str) -> IndiClient:
        client = IndiClient(host, port)
        await client.connect(device=device)
        try:
            # BLOB mode applies to properties the server knows the client has seen.
            await client.wait_for_property(device, "CCD1")
            await client.enable_blob(device, BlobMode.ONLY, "CCD1")
        except BaseException:
            await client.close()
            raise
        return client

    return connect


def camera_summary(camera: Camera) -> dict[str, Json]:
    """The camera state published to clients (without NOCS's own fields)."""
    sensor = camera.sensor
    region = camera.region
    gain_range = camera.gain_range
    offset_range = camera.offset_range
    binning = camera.binning
    return {
        "device": camera.name,
        "exposing": camera.exposing,
        "remaining": camera.exposure_remaining,
        "temperature": camera.temperature,
        "can_cool": camera.can_cool,
        "cooler": camera.cooler_on,
        "cooler_power": camera.cooler_power,
        "ramp": camera.temperature_ramp,
        "gain": camera.gain,
        "gain_range": {"min": gain_range.min, "max": gain_range.max} if gain_range else None,
        "offset": camera.offset,
        "offset_range": (
            {"min": offset_range.min, "max": offset_range.max} if offset_range else None
        ),
        "binning": [binning[0], binning[1]],
        "max_binning": camera.max_binning,
        "region": {
            "x": region.x,
            "y": region.y,
            "width": region.width,
            "height": region.height,
        },
        "frame_type": FRAME_TYPE_NAMES[camera.frame_type],
        "sensor": {
            "width": sensor.width,
            "height": sensor.height,
            "pixel_size": sensor.pixel_size_x,
            "bits": sensor.bits_per_pixel,
        },
        "bayer": camera.bayer_pattern,
        "video": _video_summary(camera),
    }


def _video_summary(camera: Camera) -> dict[str, Json] | None:
    """What the camera's video stream allows (the Video view), or ``None`` without one."""
    if not camera.can_stream:
        return None
    exposure = camera.stream_exposure_range
    return {
        "exposure_range": {"min": exposure.min, "max": exposure.max} if exposure else None,
        "depths": list[Json](camera.video_depths),
    }


MAX_SERIES = 1000


class Guider(Protocol):
    """Dithering and guiding figures for frames (``GuidingService``)."""

    @property
    def guiding(self) -> bool: ...

    def guide_pixels(self, main_pixels: float) -> float: ...

    async def dither(
        self, context: JobContext, pixels: float, *, settle: Settle | None, ra_only: bool
    ) -> Json: ...

    def frame_guiding(self, start: float, end: float) -> dict[str, Json] | None: ...


class Stacker(Protocol):
    """The live stack (``LiveStackService``, ADR 0040)."""

    @property
    def on(self) -> bool: ...

    async def offer(self, frame: Offered) -> None: ...


@dataclass(frozen=True, slots=True)
class DitherPlan:
    """Dither before every ``every``-th frame of a series, while PHD2 guides (ADR 0024)."""

    every: int
    pixels: float
    """Main camera pixels (converted to the guide camera's)."""
    settle: Settle = field(default_factory=Settle)
    ra_only: bool = False


class _Labeled:
    """A job's context whose messages say which frame of a series they are about."""

    def __init__(self, context: JobContext, label: str) -> None:
        self.id = context.id
        self._context = context
        self._label = label

    def progress(self, fraction: float | None, message: str | None = None) -> None:
        self._context.progress(fraction, f"{self._label}{message}" if message else message)


def _exposure_resources(role: Role) -> list[str]:
    """What an exposure locks: a filter change or a focuser move would spoil a main frame.

    Loops lock only the camera, so focusing and changing filters while looping work.
    """
    if role is Role.MAIN_CAMERA:
        return [role.value, Role.FILTER_WHEEL.value, Role.FOCUSER.value]
    return [role.value]


def _check_exposure(seconds: float) -> None:
    if not 0 <= seconds <= MAX_EXPOSURE:
        raise ValueError(f"exposure must be 0..{MAX_EXPOSURE:g} s")


class CaptureService:
    def __init__(
        self,
        store: StateStore,
        jobs: JobManager,
        equipment: EquipmentService,
        bridge: IndiConnection,
        connect_images: ImageConnector,
        worker: ImageWorker,
        storage: StorageService,
        data_dir: FsPath,
        uploads: UploadDirs | None = None,
        clock: Clock | None = None,
        site: Callable[[], Site | None] = lambda: None,
    ) -> None:
        self._store = store
        self._site = site
        self._jobs = jobs
        self._equipment = equipment
        self._connect_images = connect_images
        self._worker = worker
        self._storage = storage
        self._uploads = uploads
        self._clock = clock
        self._incoming_dir = data_dir / "incoming"
        self._client: IndiClient | None = bridge.client
        self._remove_listener = lambda: None
        self._devices: dict[Role, str] = {}
        """Camera roles that are ready, and their INDI device."""
        self._published: dict[Role, dict[str, Json]] = {}
        self._targets: dict[Role, float | None] = {}
        self._exposures: dict[Role, float] = {}
        self._last_frames: dict[Role, Json] = {}
        self._previews: dict[Role, Json] = {}
        self._images: dict[Role, IndiClient] = {}
        self._tasks: set[asyncio.Task[object]] = set()
        self._guider: Guider | None = None
        self._stacker: Stacker | None = None
        self._used_by: dict[Role, str] = {}
        """Cameras another client drives (PHD2), whose frames NOCS only previews."""
        self._following: dict[Role, asyncio.Task[None]] = {}
        self._kept: dict[Role, KeptFrame] = {}
        self._pointing: Callable[[], Coordinates | None] = lambda: None
        self._namer: Namer = lambda _ra, _dec, _radius: None
        self._saving: defaultdict[Role, anyio.Lock] = defaultdict(anyio.Lock)

        # Frames left by a previous run (stopped mid-exposure) are of no use now.
        for leftover in self._incoming_dir.glob("*"):
            leftover.unlink(missing_ok=True)
        store.set(ROOT, {})
        self._unwatch_bridge = bridge.watch(self._on_client)
        self._unwatch_equipment = equipment.add_listener(self._refresh)
        self._on_client(bridge.client)

    # -- commands ---------------------------------------------------------

    def camera(self, role: Role) -> Camera:
        name = self._devices.get(role)
        if self._client is None or name is None:
            raise CameraNotReadyError(f"{role.value} is not connected")
        return Camera(self._client, name, self._images.get(role))

    async def configure(
        self, role: Role, settings: CameraSettings, *, job: str | None = None
    ) -> None:
        """Change exposure settings; refused while a job (other than ``job``) uses the camera."""
        if job is None:
            self._jobs.check_free([role.value])
        elif self._jobs.holder(role.value) != job:
            raise RuntimeError(f"job {job} does not hold the {role.value}")
        camera = self.camera(role)
        if settings.exposure is not None:
            _check_exposure(settings.exposure)
            self._set_exposure(role, settings.exposure)
        if settings.binning is not None:
            if not 1 <= settings.binning <= camera.max_binning:
                raise ValueError(f"binning must be 1..{camera.max_binning}")
            await camera.set_binning(settings.binning)
        if settings.crop is not None and role is not Role.MAIN_CAMERA:
            raise ValueError("only the main camera has a crop")
        if settings.gain is not None:
            await camera.set_gain(settings.gain)
        if settings.offset is not None:
            await camera.set_offset(settings.offset)
        if settings.frame_type is not None:
            await camera.set_frame_type(settings.frame_type)
        if settings.crop is not None:
            # Last, and kept only once the camera reads it out.
            region = crop_region(settings.crop, camera.sensor) if camera.can_crop else None
            if region is None:
                raise ValueError(f"{camera.name} has no {settings.crop.value} crop")
            if not reads(camera.region, region, camera.binning[0]):
                await camera.set_region(region)
            await self._equipment.keep_crop(settings.crop)
            self._publish(role)

    def crop(self, role: Role) -> Crop:
        """The crop ``role``'s exposures read out: the profile's, when the camera offers
        it; else the whole sensor."""
        if role is not Role.MAIN_CAMERA:
            return Crop.FULL
        profile = self._equipment.active_profile
        config = profile.devices.get(role) if profile is not None else None
        crop = config.crop if config is not None else None
        if crop is None or crop is Crop.FULL:
            return Crop.FULL
        camera = self.camera(role)
        if not camera.can_crop or crop_region(crop, camera.sensor) is None:
            return Crop.FULL
        return crop

    def frame_region(self, role: Role) -> Region:
        """The part of the sensor ``role``'s exposures read out, in unbinned pixels: the
        main camera's crop, or the region the guide camera has."""
        camera = self.camera(role)
        if role is not Role.MAIN_CAMERA or not camera.can_crop:
            return camera.region
        return crop_region(self.crop(role), camera.sensor) or whole(camera.sensor)

    async def _apply_crop(self, role: Role, camera: Camera) -> None:
        """Have the main camera read out its crop, unless it does already."""
        if role is not Role.MAIN_CAMERA or not camera.can_crop or camera.sensor.width <= 0:
            return
        wanted = self.frame_region(role)
        if not reads(camera.region, wanted, camera.binning[0]):
            log.debug("%s: reading out %s", camera.name, wanted)
            await camera.set_region(wanted)

    async def set_cooling(
        self, role: Role, on: bool, target: float | None = None, ramp: float | None = None
    ) -> None:
        """Cool to ``target`` °C (at most ``ramp`` °C/min), or switch the cooler off.

        Reaching the target can take many minutes; the state shows the progress.
        """
        camera = self.camera(role)
        if not camera.can_cool:
            raise DeviceError(f"{camera.name} has no cooler")
        if ramp is not None:
            await camera.set_temperature_ramp(ramp)
        if on:
            if target is None:
                raise ValueError("a target temperature is needed to cool")
            await camera.set_temperature(target)
            if camera.cooler_on is not None:
                await camera.set_cooler(True)
            self._targets[role] = target
        else:
            if camera.cooler_on is not None:
                await camera.set_cooler(False)
            self._targets[role] = None
        self._publish(role)

    def use_stacker(self, stacker: Stacker) -> None:
        """Where the main camera's lights go while live stacking is on."""
        self._stacker = stacker

    def use_guider(self, guider: Guider) -> None:
        """Where series dither, and where saved frames get their guiding figures."""
        self._guider = guider

    def use_pointing(self, position: Callable[[], Coordinates | None]) -> None:
        """Where the mount points (J2000), recorded with the frame kept for solving."""
        self._pointing = position

    def use_namer(self, namer: Namer) -> None:
        """What names a frame saved from the screen by its plate solution (ADR 0054)."""
        self._namer = namer

    async def save_shown(self, role: Role = Role.MAIN_CAMERA) -> ShownSaved:
        """Save the frame behind ``role``'s preview, as it was when it arrived (Explore's
        "Save", ADR 0054).

        Its name is the storage's target (the last go to); without one, the catalog
        object nearest the centre of the frame's plate solution, within its field.
        One save at a time: a second one finds the frame saved.
        """
        async with self._saving[role]:
            return await self._save_shown(role)

    async def _save_shown(self, role: Role) -> ShownSaved:
        kept = self.kept(role)
        if kept is None:
            raise NothingToSaveError("no frame on screen to save: take one first")
        if not kept.owned:
            raise NothingToSaveError("the frame on screen is saved already")
        if kept.facts is None:
            raise NothingToSaveError("the camera could not be read as that frame arrived")
        shot = kept.shot
        # Read on the event loop; the name is looked up in a thread (the catalog's first
        # use loads it, 0.36 s on the Pi 5).
        target = self._storage.target
        solution = self._store.get(("solver", "last"))
        # A newer frame may replace (and delete) the preview's file meanwhile: save a link.
        link = shot.path.with_name(f"{shot.path.stem}.saving{shot.path.suffix}")
        try:
            await anyio.to_thread.run_sync(hold_frame, shot.path, link)
        except FileNotFoundError:
            raise NothingToSaveError("a newer frame replaced it: save that one") from None
        try:
            name = None
            if not target:
                name = await anyio.to_thread.run_sync(solved_name, solution, shot, self._namer)
            facts = replace(kept.facts, source=link, target=name)
            saved = await anyio.to_thread.run_sync(self._storage.save, facts)
        except BaseException:
            await anyio.to_thread.run_sync(lambda: link.unlink(missing_ok=True))
            raise
        await anyio.to_thread.run_sync(self._storage.set_metrics, saved.id, kept.stars, kept.hfr)
        if self._kept.get(role) is kept:
            # The saved file is now the one behind the preview; the preview's own goes.
            self._kept[role] = replace(
                kept,
                shot=replace(shot, path=saved.path),
                owned=False,
                frame_id=saved.id,
            )
            self._publish(role)
            await anyio.to_thread.run_sync(lambda: shot.path.unlink(missing_ok=True))
        return ShownSaved(
            saved.id,
            saved.path,
            str(saved.relative),
            saved.destination,
            shot.taken - timedelta(seconds=shot.exposure / 2),
        )

    def kept(self, role: Role = Role.MAIN_CAMERA) -> KeptFrame | None:
        """The frame behind ``role``'s preview, if it is still on disk."""
        kept = self._kept.get(role)
        return kept if kept is not None and kept.shot.path.exists() else None

    def expose(
        self,
        role: Role,
        seconds: float,
        frame_type: FrameType | None = None,
        save: bool | None = None,
        count: int = 1,
        dither: DitherPlan | None = None,
    ) -> str:
        """Start an exposure job, of ``count`` frames; returns its id.

        Frames of the main camera are saved unless ``save`` is false; those of the
        guide camera never are. A series of the main camera dithers by ``dither``
        between its frames while PHD2 guides (ADR 0024).
        """
        _check_exposure(seconds)
        if save is None:
            save = role in SAVING_ROLES
        elif save and role not in SAVING_ROLES:
            raise ValueError(f"frames of the {role.value} are not saved, only previewed")
        if not 1 <= count <= MAX_SERIES:
            raise ValueError(f"a series is 1..{MAX_SERIES} frames")
        if dither is not None:
            if role is not Role.MAIN_CAMERA:
                raise ValueError("only series of the main camera dither")
            if dither.every < 1 or dither.pixels <= 0:
                raise ValueError("dithering needs a positive amount, every 1 frame or more")
        self.camera(role)  # fail now, not inside the job, if it is not connected

        async def run(context: JobContext) -> Json:
            if count == 1:
                return (await self.capture(context, role, seconds, frame_type, save=save)).result
            return await self._series(context, role, seconds, frame_type, save, count, dither)

        job_id = self._jobs.start("expose", _exposure_resources(role), run)
        self._set_exposure(role, seconds)
        return job_id

    def loop(self, role: Role, seconds: float, frame_type: FrameType | None = None) -> str:
        """Expose again and again, keeping only previews, until the job is cancelled."""
        _check_exposure(seconds)
        self.camera(role)

        async def run(context: JobContext) -> Json:
            count = 0
            while True:
                count += 1
                shot = await self.take(context, role, seconds, frame_type, f"frame {count}: ")
                # Analysis overlaps the next exposure; a frame still waiting for the
                # worker when the next one arrives is skipped.
                self._background(self._loop_frame(role, shot))

        job_id = self._jobs.start("loop", [role.value], run)
        self._set_exposure(role, seconds)
        return job_id

    async def _loop_frame(self, role: Role, shot: Shot) -> None:
        """A loop's frame: its preview, then the live stack (EAA's usual way to take
        frames: nothing saved, ADR 0040)."""
        analysis = await self._preview(role, shot, discard=True)
        if analysis is not None:
            await self._stack(role, shot, analysis, None, None, owned=True)

    async def take(
        self,
        context: JobContext,
        role: Role,
        seconds: float,
        frame_type: FrameType | None = None,
        label: str = "",
    ) -> Shot:
        """One exposure inside ``context``'s job, left in a file of its own for the caller.

        The job must hold the camera's role. The frame is neither saved nor
        previewed: the caller measures it (``measure``) or hands it on, and
        deletes it. Progress goes to the job, each message after ``label``.
        """
        _check_exposure(seconds)
        if self._jobs.holder(role.value) != context.id:
            raise RuntimeError(f"job {context.id} does not hold the {role.value}")
        return await self._take(context, role, seconds, frame_type, label)

    async def measure(self, shot: Shot, *, discard: bool = True) -> StarMetrics:
        """Star count and HFR of a frame from ``take``, deleting its file unless told not to."""
        try:
            return await self._worker.measure(str(shot.path), shot.bayer)
        finally:
            if discard:
                await anyio.to_thread.run_sync(lambda: shot.path.unlink(missing_ok=True))

    def follow(self, role: Role, by: str, exposure: Callable[[], float]) -> None:
        """Preview the frames ``by`` (PHD2) takes with this camera (ADR 0023).

        The caller keeps NOCS's own exposures away from the camera meanwhile.
        ``exposure`` says how long its frames are, in seconds.
        """
        self._used_by[role] = by
        self._publish(role)
        if role not in self._following:
            task = asyncio.get_running_loop().create_task(self._follow(role, exposure))
            self._following[role] = task

    def unfollow(self, role: Role) -> None:
        """Stop previewing another client's frames; the camera is NOCS's again."""
        self._used_by.pop(role, None)
        if (task := self._following.pop(role, None)) is not None:
            task.cancel()
        self._publish(role)

    async def release_images(self, role: Role) -> None:
        """Close the camera's image connection until the next exposure needs it: the
        Video view opens its own, and every BLOB would be parsed twice otherwise."""
        await self._close_images(role)

    async def close(self) -> None:
        for task in list(self._following.values()):
            task.cancel()
        self._unwatch_bridge()
        self._unwatch_equipment()
        self._remove_listener()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.wait(self._tasks)
        for role in list(self._images):
            await self._close_images(role)

    # -- internals: exposures ---------------------------------------------

    async def _series(
        self,
        context: JobContext,
        role: Role,
        seconds: float,
        frame_type: FrameType | None,
        save: bool,
        count: int,
        dither: DitherPlan | None,
    ) -> Json:
        frames: list[Json] = []
        dithers = 0
        warnings: list[Json] = []
        for index in range(count):
            label = f"frame {index + 1}/{count}: "
            if dither is not None and index > 0 and index % dither.every == 0:
                problem = await self._dither(context, dither, label)
                if problem is None:
                    dithers += 1
                else:
                    log.warning("%s%s", label, problem)
                    warnings.append(f"{label}{problem}")
            frame = await self.capture(context, role, seconds, frame_type, save=save, label=label)
            frames.append(frame.result)
        return {"frames": frames, "dithers": dithers, "warnings": warnings}

    async def _dither(self, context: JobContext, plan: DitherPlan, label: str) -> str | None:
        """Dither before a frame; what went wrong (the series goes on), or None."""
        guider = self._guider
        if guider is None or not guider.guiding:
            return "not dithering: PHD2 is not guiding"
        context.progress(None, f"{label}dithering")
        try:
            pixels = guider.guide_pixels(plan.pixels)
            labeled = cast(JobContext, _Labeled(context, label))
            await guider.dither(labeled, pixels, settle=plan.settle, ra_only=plan.ra_only)
        except (GuidingError, GuidingNotReadyError, ValueError, ConnectionError, TimeoutError) as e:
            return f"dither: {e}"
        return None

    async def capture(
        self,
        context: JobContext,
        role: Role,
        seconds: float,
        frame_type: FrameType | None = None,
        *,
        save: bool,
        target: str | None = None,
        label: str = "",
        stack: bool = True,
    ) -> Captured:
        """One exposure inside ``context``'s job, saved if asked and previewed, as ``expose``.

        ``target`` names a light frame's object instead of the storage's target (a
        sequence's frames); without ``stack`` a light stays out of the live stack. The
        star metrics are those of the preview, when it was made.
        """
        # PHD2 stamps guide steps with the system clock, not NOCS's corrected one.
        started = time.time()
        shot = await self.take(context, role, seconds, frame_type, label)
        ended = time.time()
        guiding = None
        if role is Role.MAIN_CAMERA and self._guider is not None:
            guiding = self._guider.frame_guiding(started, ended)
        return await self._finish(
            context,
            role,
            shot,
            save=save,
            target=target,
            label=label,
            guiding=guiding,
            stack=stack,
        )

    async def keep(self, context: JobContext, role: Role, shot: Shot, label: str = "") -> Captured:
        """Save and preview a frame from ``take`` that the caller chose to keep (a flat
        within its level), as ``capture`` does with its own."""
        if self._jobs.holder(role.value) != context.id:
            raise RuntimeError(f"job {context.id} does not hold the {role.value}")
        return await self._finish(
            context, role, shot, save=True, target=None, label=label, guiding=None
        )

    async def disc(self, shot: Shot, radius: float) -> Disc:
        """Where the Sun's or the Moon's disc is in a frame from ``take``, expected
        ``radius`` (a fraction of the frame's width) across; the file stays (ADR 0049)."""
        return await self._worker.disc(str(shot.path), shot.bayer, radius)

    async def show(self, role: Role, shot: Shot) -> None:
        """Make a frame from ``take`` the role's preview, which keeps its file until a
        newer frame replaces it; never raises."""
        await self._preview(role, shot, discard=True)

    async def level(self, shot: Shot) -> float:
        """A frame's level in ADU (its strongest Bayer channel's median); the file stays."""
        return await self._worker.level(str(shot.path), shot.bayer)

    async def _finish(
        self,
        context: JobContext,
        role: Role,
        shot: Shot,
        *,
        save: bool,
        target: str | None,
        label: str,
        guiding: dict[str, Json] | None,
        stack: bool = True,
    ) -> Captured:
        seconds = shot.exposure
        result: dict[str, Json] = {
            "exposure": seconds,
            "frame_type": FRAME_TYPE_NAMES[shot.frame_type],
            "format": shot.path.suffix,
            "size": shot.size,
            "time": shot.taken.isoformat(timespec="seconds"),
            "id": None,
            "path": None,
            "destination": None,
            "guiding": guiding,
        }
        frame_id: int | None = None
        if save:
            context.progress(None, f"{label}saving")
            facts = self._facts(role, shot, target)
            try:
                saved = await anyio.to_thread.run_sync(self._storage.save, facts)
            except Exception as e:
                kept = await anyio.to_thread.run_sync(self._storage.keep_unsaved, shot.path)
                if isinstance(e, StorageError) and kept is not None:
                    raise StorageError(f"{e} (the frame was kept in {kept})") from e
                raise
            shot = Shot(saved.path, shot.size, shot.frame_type, shot.taken, seconds, shot.bayer)
            frame_id = saved.id
            result |= {
                "id": saved.id,
                "path": str(saved.relative),
                "destination": saved.destination,
            }
        self._last_frames[role] = result
        self._publish(role)
        context.progress(None, f"{label}making the preview")
        analysis = await self._preview(role, shot, discard=not save, frame_id=frame_id)
        if frame_id is not None and analysis is not None:
            await anyio.to_thread.run_sync(
                self._storage.set_metrics, frame_id, analysis.stars, analysis.hfr
            )
        if frame_id is not None and guiding is not None:
            await anyio.to_thread.run_sync(self._storage.set_guiding, frame_id, guiding)
        if analysis is None:
            return Captured(result, None, None)
        if stack:
            await self._stack(role, shot, analysis, target, frame_id, owned=not save)
        return Captured(result, analysis.stars, analysis.hfr)

    async def _stack(
        self,
        role: Role,
        shot: Shot,
        analysis: FrameAnalysis,
        target: str | None,
        frame_id: int | None,
        *,
        owned: bool,
    ) -> None:
        """Offer a light of the main camera to the live stack, when it is on; never raises."""
        stacker = self._stacker
        if (
            stacker is None
            or not stacker.on
            or role is not Role.MAIN_CAMERA
            or shot.frame_type is not FrameType.LIGHT
        ):
            return
        try:
            facts = self._facts(role, shot, target)
            site = facts.site
            await stacker.offer(
                Offered(
                    path=shot.path,
                    owned=owned,
                    bayer=shot.bayer,
                    taken=shot.taken,
                    night=night_of(shot.taken, site.longitude if site is not None else None),
                    exposure=shot.exposure,
                    camera=facts.camera,
                    gain=facts.gain,
                    offset=facts.offset,
                    binning=facts.binning,
                    temperature=facts.temperature,
                    filter=facts.filter,
                    target=facts.target or self._storage.target,
                    rotation=facts.rotation,
                    stars=analysis.stars,
                    hfr=analysis.hfr,
                    frame_id=frame_id,
                    site=site,
                )
            )
        except Exception as e:  # the frame is taken whatever happens to its stacking
            log.warning("live stack: could not offer %s: %s", shot.path.name, e)

    def _facts(self, role: Role, shot: Shot, target: str | None = None) -> FrameFacts:
        """What storage needs to know about a frame, read now from the devices, the profile
        and the active site."""
        camera = self.camera(role)
        filter: str | None = None
        wheel = self._equipment.ready_device(Role.FILTER_WHEEL)
        if wheel is not None and self._client is not None:
            try:
                filter = FilterWheel(self._client, wheel).filter
            except (DeviceError, KeyError) as e:
                log.debug("no filter name for the frame: %s", e)
        profile = self._equipment.active_profile
        site = self._site() or self._mount_site()
        return FrameFacts(
            source=shot.path,
            frame_type=FRAME_TYPE_NAMES[shot.frame_type],
            exposure=shot.exposure,
            arrived=shot.taken,
            camera=camera.name,
            gain=camera.gain,
            offset=camera.offset,
            binning=camera.binning[0],
            temperature=camera.temperature,
            cooler_target=self._targets.get(role),
            filter=filter,
            profile=self._equipment.active,
            site=site,
            optics=profile.imaging if profile is not None else None,
            clock_correction=self._clock.correction if self._clock is not None else 0.0,
            ambient=number(self._store, ("weather", "temperature")),
            humidity=number(self._store, ("weather", "humidity")),
            dew_point=number(self._store, ("weather", "dew_point")),
            target=target,
            rotation=self._rotation(shot.taken, site),
        )

    def _rotation(self, taken: datetime, site: Site | None) -> float | None:
        """The camera's rotation from the latest plate solve, if it was this night's."""
        rotation = number(self._store, ("solver", "last", "rotation"))
        solved = self._store.get(("solver", "last", "time"))
        if rotation is None or not isinstance(solved, str):
            return None
        try:
            when = datetime.fromisoformat(solved)
        except ValueError:
            return None
        longitude = site.longitude if site is not None else None
        if night_of(when, longitude) != night_of(taken, longitude):
            return None
        return round(rotation, 2)

    def _mount_site(self) -> Site | None:
        """The site the mount has, when the box has no active site.

        The driver writes the mount's latitude and longitude in the header itself;
        this adds its elevation.
        """
        mount = self._equipment.ready_device(Role.MOUNT)
        if mount is None or self._client is None:
            return None
        try:
            location = Mount(self._client, mount).location
        except (DeviceError, KeyError) as e:
            log.debug("no site from the mount for the frame: %s", e)
            return None
        if location is None:
            return None
        return Site(
            latitude=location.latitude,
            longitude=location.longitude,
            elevation=location.elevation,
        )

    async def _take(
        self,
        context: JobContext,
        role: Role,
        seconds: float,
        frame_type: FrameType | None,
        label: str = "",
    ) -> Shot:
        """One exposure, left in a file of its own that nobody keeps yet."""
        name = self.camera(role).name
        client = self._client
        assert client is not None
        uploads = self._uploads if role in LOCAL_UPLOAD_ROLES else None
        if uploads is None:
            images = self._images.get(role)
            if images is None or not images.connected:
                context.progress(None, f"{label}opening the image connection")
                images = await self._connect_images(name)
                self._images[role] = images
            camera = Camera(client, name, images)
        else:
            camera = Camera(client, name)

        def on_event(event: IndiEvent) -> None:
            match event:
                case PropertyUpdated(property=prop) if (
                    prop.device == name and prop.name == "CCD_EXPOSURE"
                ):
                    remaining = camera.exposure_remaining
                    if remaining is not None and seconds > 0:
                        fraction = 1 - remaining / seconds
                        context.progress(fraction, f"{label}{remaining:.0f} s left")
                    elif remaining is None:
                        context.progress(None, f"{label}downloading")
                case _:
                    pass

        await self._apply_crop(role, camera)
        if uploads is not None:
            await anyio.to_thread.run_sync(self._clear_uploads, role)
        context.progress(0.0, f"{label}exposing {seconds:g} s")
        remove = client.add_listener(on_event)
        try:
            if uploads is not None:
                log.debug("%s: exposing %g s", role.value, seconds)
                written = await camera.expose_to_file(
                    seconds,
                    frame_type,
                    directory=str(uploads.driver),
                    prefix=f"{role.value}_XXX",
                )
                log.debug("%s: driver saved %s", role.value, written)
                path = await self._place(lambda: self._claim(uploads.to_local(written), role))
                log.debug("%s: claimed as %s", role.value, path.name)
                try:
                    size = (await anyio.to_thread.run_sync(path.stat)).st_size
                except BaseException:
                    path.unlink(missing_ok=True)  # cancelled: nobody will use it
                    raise
            else:
                frame = await camera.expose(seconds, frame_type)
                path = await self._place(lambda: self._write_incoming(frame, role))
                size = len(frame.data)
        finally:
            remove()
        used_type = frame_type if frame_type is not None else camera.frame_type
        taken = self._clock.now() if self._clock is not None else datetime.now(UTC)
        return Shot(path, size, used_type, taken, seconds, camera.bayer_pattern)

    async def _follow(self, role: Role, exposure: Callable[[], float]) -> None:
        """Turn each frame the camera sends into a preview, skipping to the newest."""
        latest: Frame | None = None
        arrived = asyncio.Event()

        def on_frame(frame: Frame) -> None:
            nonlocal latest
            latest = frame
            arrived.set()

        try:
            camera = await self._image_camera(role)
            stop = camera.watch_frames(on_frame, exposure)
        except (CameraNotReadyError, DeviceError, ConnectionError, TimeoutError) as e:
            log.warning(
                "cannot preview %s's frames of the %s: %s", self._used_by.get(role), role.value, e
            )
            return
        try:
            while True:
                await arrived.wait()
                arrived.clear()
                frame, latest = latest, None
                if frame is None:
                    continue
                path = await self._place(partial(self._write_incoming, frame, role))
                taken = self._clock.now() if self._clock is not None else datetime.now(UTC)
                shot = Shot(
                    path,
                    len(frame.data),
                    camera.frame_type,
                    taken,
                    frame.exposure,
                    camera.bayer_pattern,
                )
                await self._preview(role, shot, discard=True)
        finally:
            stop()

    async def _image_camera(self, role: Role) -> Camera:
        """The camera with its image connection, opening it if needed."""
        name = self.camera(role).name
        images = self._images.get(role)
        if images is None or not images.connected:
            images = await self._connect_images(name)
            self._images[role] = images
        assert self._client is not None
        return Camera(self._client, name, images)

    async def _preview(
        self, role: Role, shot: Shot, *, discard: bool, frame_id: int | None = None
    ) -> FrameAnalysis | None:
        """Analyse a frame in the worker and publish its preview; never raises."""
        # Read as the frame arrives: the worker takes a second or two, and after a loop
        # nothing keeps the binning, the gain or the filter from changing meanwhile.
        binning = self._binning(role)
        facts = self._kept_facts(role, shot) if role in SAVING_ROLES and discard else None
        analysis: FrameAnalysis | None = None
        try:
            analysis = await self._worker.analyze(role.value, str(shot.path), shot.bayer)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("no preview for %s: %s", shot.path.name, e)
            analysis = None
        finally:
            if discard and (role not in SAVING_ROLES or analysis is None):
                await anyio.to_thread.run_sync(lambda: shot.path.unlink(missing_ok=True))
        if analysis is None:
            return None  # failed, or a newer frame replaced it
        if role in SAVING_ROLES:
            await self._keep(
                role,
                KeptFrame(
                    shot,
                    discard,
                    self._pointing(),
                    analysis.stars,
                    analysis.hfr,
                    frame_id,
                    facts,
                ),
            )
        self._previews[role] = {
            "url": f"/api/previews/{FsPath(analysis.preview).name}",
            "width": analysis.width,
            "height": analysis.height,
            "color": analysis.color,
            "stars": analysis.stars,
            "hfr": analysis.hfr,
            "histogram": list[Json](analysis.histogram.counts),
            "histogram_start": analysis.histogram.start,
            "histogram_step": analysis.histogram.step,
            "minimum": analysis.histogram.minimum,
            "maximum": analysis.histogram.maximum,
            "histogram_full": list[Json](analysis.histogram.full),
            "stretch": [
                {"shadows": round(s.shadows, 6), "midtones": round(s.midtones, 6)}
                for s in analysis.stretch
            ],
            "frame_width": analysis.frame_width,
            "frame_height": analysis.frame_height,
            "binning": binning,
            "exposure": shot.exposure,
            "frame_type": FRAME_TYPE_NAMES[shot.frame_type],
            "time": shot.taken.isoformat(timespec="seconds"),
            "seconds": analysis.seconds,
        }
        self._publish(role)
        return analysis

    def _kept_facts(self, role: Role, shot: Shot) -> FrameFacts | None:
        """A preview's facts as it arrives, for saving it later; None if unreadable."""
        try:
            return self._facts(role, shot)
        except (CameraNotReadyError, DeviceError, KeyError) as e:
            log.debug("no facts kept for %s: %s", shot.path.name, e)
            return None

    def _binning(self, role: Role) -> int | None:
        """The camera's binning as a frame arrives: the frame's."""
        try:
            return self.camera(role).binning[0]
        except (CameraNotReadyError, DeviceError, KeyError):
            return None

    async def _keep(self, role: Role, frame: KeptFrame) -> None:
        """Keep the frame behind the new preview; delete the one it replaces."""
        previous = self._kept.get(role)
        self._kept[role] = frame
        if previous is not None and previous.owned and previous.shot.path != frame.shot.path:
            await anyio.to_thread.run_sync(lambda: previous.shot.path.unlink(missing_ok=True))

    async def _place(self, place: Callable[[], FsPath]) -> FsPath:
        """Run ``place``, which puts a frame in a file of its own, in a thread.

        The thread goes on when the exposure is cancelled meanwhile: what it leaves is
        deleted once it is done, without the cancellation waiting for it.
        """
        placing = asyncio.create_task(anyio.to_thread.run_sync(place))
        try:
            return await asyncio.shield(placing)
        except asyncio.CancelledError:
            self._background(self._discard_placed(placing))
            raise

    async def _discard_placed(self, placing: asyncio.Task[FsPath]) -> None:
        try:
            path = await placing
        except OSError as e:
            log.warning("a cancelled exposure's frame could not be written: %s", e)
            return
        log.debug("deleting %s, left by a cancelled exposure", path.name)
        await anyio.to_thread.run_sync(lambda: path.unlink(missing_ok=True))

    def _claim(self, path: FsPath, role: Role) -> FsPath:
        """Move a frame the driver saved out of the upload directory (blocking).

        Drivers number their files from what is in the directory, so a name can come
        back once files are moved away: each frame gets a unique name of its own at
        once, and the upload directory only ever holds frames being written. The
        target must not exist: ext4 flushes a file renamed over another one to disk
        first (auto_da_alloc), ~2 s for a 26 MP frame on a microSD.
        """
        self._incoming_dir.mkdir(parents=True, exist_ok=True)
        target = self._incoming_dir / f"{role.value}_{uuid.uuid4().hex}{path.suffix}"
        shutil.move(path, target)
        return target

    def _clear_uploads(self, role: Role) -> None:
        """Delete frames a driver saved after their exposure was cancelled (blocking).

        Only one exposure per camera runs at a time (the job lock) and finished
        frames are moved away at once, so before a new exposure any file of this
        camera in the upload directory is an orphan.
        """
        assert self._uploads is not None
        for orphan in self._uploads.local.glob(f"{role.value}_*"):
            log.info("deleting %s, left by a cancelled exposure", orphan.name)
            orphan.unlink(missing_ok=True)

    def _write_incoming(self, frame: Frame, role: Role) -> FsPath:
        """Put a BLOB in a file of its own (blocking: run in a thread)."""
        self._incoming_dir.mkdir(parents=True, exist_ok=True)
        extension = frame.format if frame.format.startswith(".") else f".{frame.format}"
        fd, name = tempfile.mkstemp(
            dir=self._incoming_dir, prefix=f"{role.value}_", suffix=extension
        )
        with os.fdopen(fd, "wb") as f:
            f.write(frame.data)
        return FsPath(name)

    def _background(self, coro: Coroutine[Any, Any, object]) -> None:
        task: asyncio.Task[object] = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)  # keep a reference until it is done
        task.add_done_callback(self._tasks.discard)

    async def _close_images(self, role: Role) -> None:
        images = self._images.pop(role, None)
        if images is not None:
            await images.close()

    # -- internals: state -------------------------------------------------

    def _on_client(self, client: IndiClient | None) -> None:
        self._remove_listener()
        self._remove_listener = lambda: None
        self._client = client
        if client is not None:
            self._remove_listener = client.add_listener(self._on_event)
        self._refresh()

    def _refresh(self) -> None:
        """Follow the camera roles as the equipment connects and disconnects."""
        for role in CAMERA_ROLES:
            name = self._equipment.ready_device(role) if self._client is not None else None
            if name == self._devices.get(role):
                continue
            if (images := self._images.pop(role, None)) is not None:
                # Useless now; closing it is async.
                self._background(images.close())
            if (following := self._following.pop(role, None)) is not None:
                following.cancel()
            self._published.pop(role, None)
            self._targets.pop(role, None)
            self._previews.pop(role, None)
            if name is None:
                self._devices.pop(role, None)
                self._store.delete((*ROOT, role.value))
            else:
                self._devices[role] = name
                self._publish(role)

    def _on_event(self, event: IndiEvent) -> None:
        match event:
            case PropertyUpdated(property=prop) | PropertyDefined(property=prop) if (
                prop.name in _WATCHED
            ):
                for role, name in self._devices.items():
                    if name == prop.device:
                        self._publish(role)
            case _:
                pass

    def _set_exposure(self, role: Role, seconds: float) -> None:
        self._exposures[role] = seconds
        self._publish(role)

    def _field(self, role: Role) -> dict[str, Json] | None:
        profile = self._equipment.active_profile
        optics = None
        if profile is not None:
            optics = profile.imaging if role is Role.MAIN_CAMERA else profile.guiding_optics
        if optics is None:
            return None
        camera = self.camera(role)
        binning = max(1, camera.binning[0])
        region = self.frame_region(role)
        field = field_of_view(
            optics, camera.sensor, binning, (region.width // binning, region.height // binning)
        )
        if field is None:
            return None
        return {
            "focal_length": field.focal_length,
            "scale": field.scale,
            "width": field.width,
            "height": field.height,
        }

    def _crops(self, role: Role) -> tuple[Json, Json]:
        """The crop ``role`` reads out and those it could, for the state."""
        camera = self.camera(role)
        if role is not Role.MAIN_CAMERA or not camera.can_crop:
            return None, []
        offered: list[Json] = [
            {"name": crop.value, "x": r.x, "y": r.y, "width": r.width, "height": r.height}
            for crop, r in crops(camera.sensor)
        ]
        return self.crop(role).value, offered

    def _publish(self, role: Role) -> None:
        try:
            summary = camera_summary(self.camera(role))
        except (CameraNotReadyError, DeviceError, KeyError, TypeError, StopIteration) as e:
            log.debug("camera %s not publishable yet: %s", role.value, e)
            return
        summary["target"] = self._targets.get(role)
        summary["crop"], summary["crops"] = self._crops(role)
        summary["field"] = self._field(role)
        summary["exposure"] = self._exposures.get(role, EXPOSURE_DEFAULT)
        summary["last_frame"] = self._last_frames.get(role)
        summary["preview"] = self._previews.get(role)
        kept = self.kept(role)
        summary["solvable"] = kept is not None
        summary["saved"] = kept is not None and not kept.owned
        summary["used_by"] = self._used_by.get(role)
        previous = self._published.get(role)
        path = (*ROOT, role.value)
        if previous is None:
            self._store.set(path, summary)
        else:
            changed = {k: v for k, v in summary.items() if previous.get(k) != v}
            if not changed:
                return
            with self._store.transaction():
                for key, value in changed.items():
                    self._store.set((*path, key), value)
        self._published[role] = summary
