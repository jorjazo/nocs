"""Solve and sync: take a frame, solve it, and tell the mount where it points.

``PointingService.solve_frame`` works inside any job that holds the camera (and the
mount, to keep it still), so centring, polar alignment and re-centring call it from
their own; ``start`` runs it in a ``solve`` job of its own for the API. A solve:

1. reads where the mount says it points (J2000), the hint and the reference for
   the offset;
2. takes a frame (a light, never saved nor previewed) of the profile's solving
   exposure (``solving.exposure``, 2 s by default: not the camera's, which may be
   a long light's) and measures its stars in the imaging worker, whose HFR
   chooses ASTAP's downsampling (ADR 0018);
3. solves it near the hint, then over the whole sky;
4. with ``sync``, syncs the mount to the solution, converted to JNow at the
   frame's mid-exposure (ADR 0015).

The frame is deleted afterwards. The solution, with the mount's position, the
offset between the two and whether the mount was synced, goes to ``solver.last``;
``sync`` syncs the mount to it later, if the mount has not moved since.

``start_kept`` solves the frame behind the main camera's preview instead (Live
view's "Solve this frame"), with the mount's position recorded when it arrived; a
saved frame's solution is also kept with it in the catalog (``nocs.pointing.saved``).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path as FsPath
from typing import Protocol

import anyio

from nocs.devices import Coordinates, DeviceError, FrameType
from nocs.equipment import Role
from nocs.imaging import KeptFrame, Shot, StarMetrics
from nocs.jobs import JobContext, JobManager
from nocs.mount.service import MountNotReadyError, PointingError
from nocs.solving import Hint, SolveResult, separation
from nocs.state import Json, StateStore

log = logging.getLogger(__name__)

MOVED = 1.0
"""Arcminutes the mount may have moved since a frame for a later sync to its solution."""
MAX_EXPOSURE = 600.0
EXPOSURE = 2.0
"""Seconds of a solve's frame when nothing says otherwise (``Solving.exposure``)."""


class CameraDevice(Protocol):
    """What a solve needs of a camera (``nocs.devices.Camera``)."""

    @property
    def binning(self) -> tuple[int, int]: ...
    @property
    def max_binning(self) -> int: ...
    async def set_binning(self, x: int, y: int | None = None) -> None: ...


class Frames(Protocol):
    """Frames inside a job (``CaptureService``)."""

    def camera(self, role: Role) -> CameraDevice: ...
    async def take(
        self,
        context: JobContext,
        role: Role,
        seconds: float,
        frame_type: FrameType | None = None,
        label: str = "",
    ) -> Shot: ...
    async def measure(self, shot: Shot, *, discard: bool = True) -> StarMetrics: ...
    def kept(self, role: Role = Role.MAIN_CAMERA) -> KeptFrame | None: ...


class Solver(Protocol):
    """``SolverService``."""

    def check(self, fov: float | None) -> object: ...
    async def solve(
        self,
        image: FsPath,
        *,
        fov: float | None,
        hint: Hint | None,
        hfr: float | None = None,
        blind: bool = True,
    ) -> SolveResult: ...
    def annotate(self, result: SolveResult, fields: dict[str, Json]) -> dict[str, Json]: ...


class Recorder(Protocol):
    """Keeps the solutions of saved frames (``SavedFrames``)."""

    async def record(self, frame_id: int, path: FsPath, result: SolveResult) -> None: ...


class Mounts(Protocol):
    """The mount role (``MountService``)."""

    def position(self) -> Coordinates: ...
    async def sync(
        self,
        ra: float,
        dec: float,
        when: datetime | None = None,
        *,
        job: str | None = None,
        check: bool = True,
    ) -> Coordinates: ...


@dataclass(frozen=True, slots=True)
class SolveOptions:
    exposure: float | None = None
    """Seconds; the profile's solving exposure when ``None``."""
    binning: int | None = None
    """For this frame only; the camera's current binning when ``None``."""
    sync: bool = False
    check_sync: bool = True
    """Fail when the mount goes back from the sync. Centring checks with its next
    frame instead: the telescope simulator reports its old position again after a
    sync, yet aims by it."""
    blind: bool = True
    """Search the whole sky when the frame is not where the mount says."""
    point: tuple[float, float] | None = None
    """The place of the frame that counts as where the rig points, as fractions of its
    width and height (``Solution.at``): an eyepiece's, when the camera is on a guide
    scope. ``None``: the frame's centre."""

    def check(self) -> None:
        if self.exposure is not None and not 0 < self.exposure <= MAX_EXPOSURE:
            raise ValueError(f"the exposure must be 0..{MAX_EXPOSURE:g} s")
        if self.binning is not None and self.binning < 1:
            raise ValueError("the binning must be at least 1")


@dataclass(frozen=True, slots=True)
class Offset:
    """Where a frame is from where the mount thought it pointed, arcminutes."""

    angle: float
    """On the sky."""
    ra: float
    """Along the RA axis on the sky (scaled by cos Dec), east positive."""
    dec: float
    """North positive."""


def offset(ra: float, dec: float, to_ra: float, to_dec: float) -> Offset:
    """From (``ra``, ``dec``) to (``to_ra``, ``to_dec``): RA in hours, Dec in degrees."""
    hours = (to_ra - ra + 12) % 24 - 12
    return Offset(
        angle=separation(ra, dec, to_ra, to_dec) * 60,
        ra=hours * 15 * 60 * math.cos(math.radians(dec)),
        dec=(to_dec - dec) * 60,
    )


@dataclass(frozen=True, slots=True)
class FrameSolve:
    result: SolveResult
    taken: datetime
    """Mid-exposure."""
    mount: Coordinates | None
    """Where the mount said it pointed (J2000) as the frame started; ``None`` without one."""
    offset: Offset | None
    """From ``mount`` to ``pointed``."""
    stars: int
    hfr: float | None
    synced: bool = False
    point: tuple[float, float] | None = None
    """``SolveOptions.point`` of the solve."""

    @property
    def pointed(self) -> Coordinates:
        """Where the rig points, J2000: the frame's centre, or its ``point``."""
        solution = self.result.solution
        if self.point is None:
            return Coordinates(solution.ra, solution.dec)
        return Coordinates(*solution.at(*self.point))


def _measured(solved: FrameSolve) -> FrameSolve:
    """With its offset from where the mount said it pointed."""
    if solved.mount is None:
        return solved
    at = solved.pointed
    return replace(solved, offset=offset(solved.mount.ra, solved.mount.dec, at.ra, at.dec))


class PointingService:
    def __init__(
        self,
        store: StateStore,
        jobs: JobManager,
        capture: Frames,
        solver: Solver,
        mount: Mounts,
        recorder: Recorder | None = None,
        exposure: Callable[[], float | None] | None = None,
    ) -> None:
        """``exposure`` gives the seconds of a frame a request leaves open: the active
        profile's solving exposure, ``EXPOSURE`` without one."""
        self._store = store
        self._jobs = jobs
        self._capture = capture
        self._solver = solver
        self._mount = mount
        self._recorder = recorder
        self._default_exposure = exposure
        self._last: FrameSolve | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def start(self, options: SolveOptions, role: Role = Role.MAIN_CAMERA) -> str:
        """Solve (and sync) in a job of its own (locking ``resources``); returns the job id."""
        self.check(options, role)

        async def job(context: JobContext) -> Json:
            solved = await self.solve_frame(context, options, role)
            return self._describe(solved)

        return self._jobs.start("solve", self.resources(role), job)

    def start_kept(
        self,
        role: Role = Role.MAIN_CAMERA,
        *,
        point: tuple[float, float] | None = None,
    ) -> str:
        """Solve the frame behind ``role``'s preview in a job of its own; returns its id.
        ``point`` as in ``SolveOptions``.

        It locks nothing: the frame is on disk already, and the solution is of the
        sky as it was then. A later ``sync`` checks that the mount has not moved since.
        """
        if self._capture.kept(role) is None:
            raise PointingError("no frame to solve: take one first")
        self._solver.check(self._fov(role))

        async def job(context: JobContext) -> Json:
            return self._describe(await self.solve_kept(context, role, point=point))

        return self._jobs.start("solve", [], job)

    def keep_saved(self, frame_id: int, path: FsPath, taken: datetime) -> None:
        """A frame solved on screen and saved afterwards (Explore's "Save", ADR 0054): keep
        its solution with it, when the last solve was of that very frame (``taken``,
        mid-exposure, computed as ``FrameSolve.taken`` is). In the background: the
        recorder draws the frame's image in the worker, which the save need not wait for."""
        last = self._last
        if last is None or self._recorder is None or last.taken != taken:
            return
        task = asyncio.get_running_loop().create_task(
            self._recorder.record(frame_id, path, last.result)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def solve_kept(
        self,
        context: JobContext,
        role: Role = Role.MAIN_CAMERA,
        *,
        point: tuple[float, float] | None = None,
    ) -> FrameSolve:
        """Solve the frame behind ``role``'s preview; raises SolveError or PointingError."""
        kept = self._capture.kept(role)
        if kept is None:
            raise PointingError("no frame to solve: take one first")
        shot = kept.shot
        image = shot.path
        if kept.owned:
            # A preview's file goes when a newer frame arrives: solve a link to it.
            image = shot.path.with_name(f"{shot.path.stem}.solving{shot.path.suffix}")
            try:
                await anyio.to_thread.run_sync(os.link, shot.path, image)
            except FileNotFoundError:
                raise PointingError("a newer frame replaced it: solve that one") from None
        try:
            context.progress(None, "solving")
            mount = kept.pointing
            hint = Hint(mount.ra, mount.dec) if mount is not None else None
            result = await self._solver.solve(image, fov=self._fov(role), hint=hint, hfr=kept.hfr)
        finally:
            if kept.owned:
                await anyio.to_thread.run_sync(lambda: image.unlink(missing_ok=True))
        if self._recorder is not None:
            # A saved light, or one saved while it was being solved: the framing chart
            # can show it under its target.
            now = self._capture.kept(role) if kept.frame_id is None else kept
            if now is not None and now.frame_id is not None and now.shot.taken == shot.taken:
                await self._recorder.record(now.frame_id, now.shot.path, result)
        solved = _measured(
            FrameSolve(
                result,
                taken=shot.taken - timedelta(seconds=shot.exposure / 2),
                mount=mount,
                offset=None,
                stars=kept.stars,
                hfr=kept.hfr,
                point=point,
            )
        )
        self._last = solved
        return solved

    def check(self, options: SolveOptions, role: Role = Role.MAIN_CAMERA) -> None:
        """Raise now what a solve with ``options`` would fail on in its job: no
        camera, a binning it lacks, no solver for its field, no mount for a sync."""
        options.check()
        camera = self._capture.camera(role)
        if options.binning is not None and options.binning > camera.max_binning:
            raise ValueError(f"binning must be 1..{camera.max_binning}")
        self._solver.check(self._fov(role))
        if options.sync:
            self._mount.position()  # MountNotReadyError without a mount

    @staticmethod
    def resources(role: Role = Role.MAIN_CAMERA) -> list[str]:
        """What a job that solves frames of ``role`` locks: what an exposure of the
        camera locks, and the mount, which must not move during the frame."""
        resources = [role.value, Role.MOUNT.value]
        if role is Role.MAIN_CAMERA:
            resources += [Role.FILTER_WHEEL.value, Role.FOCUSER.value]
        return resources

    async def solve_frame(
        self, context: JobContext, options: SolveOptions, role: Role = Role.MAIN_CAMERA
    ) -> FrameSolve:
        """Take a frame with ``role`` inside ``context``'s job, solve it and, with
        ``options.sync``, sync the mount to it; raises SolveError.

        The job must hold the camera, and the mount for a sync.
        """
        options.check()
        mount = self._mount_position()
        if options.sync and mount is None:
            raise MountNotReadyError("the mount is not connected")
        exposure = options.exposure or self.exposure()
        fov = self._fov(role)
        hint = Hint(mount.ra, mount.dec) if mount is not None else None

        camera = self._capture.camera(role)
        binning = camera.binning[0]
        rebin = options.binning is not None and options.binning != binning
        if rebin:
            assert options.binning is not None
            await camera.set_binning(options.binning)
        try:
            shot = await self._capture.take(context, role, exposure, FrameType.LIGHT)
        finally:
            if rebin:
                await restore_binning(camera, binning)
        try:
            context.progress(None, "measuring the stars")
            stars = await self._capture.measure(shot, discard=False)
            context.progress(None, "solving")
            result = await self._solver.solve(
                shot.path, fov=fov, hint=hint, hfr=stars.hfr, blind=options.blind
            )
        finally:
            await anyio.to_thread.run_sync(lambda: shot.path.unlink(missing_ok=True))

        solved = _measured(
            FrameSolve(
                result,
                taken=shot.taken - timedelta(seconds=shot.exposure / 2),
                mount=mount,
                offset=None,
                stars=stars.stars,
                hfr=stars.hfr,
                point=options.point,
            )
        )
        self._last = solved
        self._describe(solved)
        if options.sync:
            context.progress(None, "syncing the mount")
            solved = await self._sync(solved, job=context.id, check=options.check_sync)
        return solved

    async def sync(self) -> dict[str, Json]:
        """Sync the mount to the last solution, if it still points where it did then."""
        solved = self._last
        if solved is None:
            raise PointingError("no frame has been solved yet")
        if solved.synced:
            raise PointingError("the mount was already synced to this solution")
        if solved.mount is None:
            raise PointingError("the mount was not connected when the frame was taken")
        now = self._mount.position()
        moved = separation(now.ra, now.dec, solved.mount.ra, solved.mount.dec) * 60
        if moved > MOVED:
            raise PointingError(
                f"the mount moved {moved:.1f} arcminutes since the frame: solve again"
            )
        return self._describe(await self._sync(solved))

    # -- internals ----------------------------------------------------------

    async def _sync(
        self, solved: FrameSolve, job: str | None = None, check: bool = True
    ) -> FrameSolve:
        at = solved.pointed
        await self._mount.sync(at.ra, at.dec, solved.taken, job=job, check=check)
        synced = replace(solved, synced=True)
        if self._last is solved:
            self._last = synced
        self._describe(synced)
        return synced

    def _describe(self, solved: FrameSolve) -> dict[str, Json]:
        """The solution's summary for the state (``solver.last``) and the job's result."""
        mount = solved.mount
        off = solved.offset
        return self._solver.annotate(
            solved.result,
            {
                "taken": solved.taken.isoformat(timespec="seconds"),
                "mount": {"ra": mount.ra, "dec": mount.dec} if mount else None,
                "offset": {"angle": off.angle, "ra": off.ra, "dec": off.dec} if off else None,
                "synced": solved.synced,
            },
        )

    def _mount_position(self) -> Coordinates | None:
        try:
            return self._mount.position()
        except (MountNotReadyError, DeviceError, KeyError) as e:
            log.debug("solving without the mount's position: %s", e)
            return None

    def exposure(self) -> float:
        """Seconds of a solve's frame when its options name none."""
        value = self._default_exposure() if self._default_exposure is not None else None
        return value if value is not None else EXPOSURE

    def _fov(self, role: Role) -> float | None:
        """The frame's height in degrees, which binning does not change."""
        value = self._store.get(("cameras", role.value, "field", "height"))
        return float(value) if isinstance(value, int | float) else None


async def restore_binning(camera: CameraDevice, binning: int) -> None:
    """Set ``camera``'s binning back, even when cancelled; a failure is only logged."""
    try:
        with anyio.CancelScope(shield=True):
            await camera.set_binning(binning)
    except (DeviceError, ConnectionError) as e:
        log.error("could not restore the binning to %d: %s", binning, e)
