"""The rig behind a running sequence: each step through a service's in-job function.

Everything happens inside the sequence's job, which holds the main camera, the
filter wheel, the focuser and the mount (ADR 0031). Cooling and power outputs
take no lock. Guiding runs under the job's hold of the mount, so the sequence
stops it before every slew and park.

Before retrying a device that failed, the rig restarts its driver, then (next
time) power cycles the output that feeds it, never the mount's (ADR 0030).
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass, replace
from typing import Literal, Protocol

import anyio

from nocs.calibration.flats import FlatFilter, FlatPlan, FlatsError, KeptFlat
from nocs.calibration.master import MasterKind
from nocs.devices import Coordinates, DeviceError, FrameType
from nocs.devices.camera import Range, Region, SensorInfo
from nocs.equipment import Role
from nocs.filters.service import FilterWheelNotReadyError
from nocs.focus.autofocus import AutofocusError, AutofocusOptions
from nocs.focus.service import FocuserNotReadyError
from nocs.focus.sweep import Problem
from nocs.guiding import (
    GuidingError,
    GuidingNotReadyError,
    NotSettledError,
    Phd2ConnectionError,
    Phd2Error,
    Settle,
)
from nocs.imaging.capture import FRAME_TYPES, CameraNotReadyError, CameraSettings, Captured
from nocs.jobs import JobContext, JobManager, ResourceBusyError
from nocs.mount.service import MountNotReadyError, PointingError
from nocs.pointing import CenteringError, CenterOptions, FrameSolve, SolveOptions, offset
from nocs.sequence.model import (
    Action,
    Aim,
    Autofocus,
    Center,
    Cool,
    Dither,
    ExposurePlan,
    Flats,
    Flip,
    Guide,
    Outputs,
    Park,
    PlanRow,
    Recenter,
    SelectFilter,
    Slew,
    Target,
    Unpark,
    Warm,
)
from nocs.sequence.runner import FlatKept, FrameResult, StepError
from nocs.solving import SolveError
from nocs.state import Json, StateStore
from nocs.storage import SavedFrame, StorageError
from nocs.storage.environment import number
from nocs.storage.layout import UNTITLED

log = logging.getLogger(__name__)

CAMERA = Role.MAIN_CAMERA
FOCUS_FACTS = ("position", "hfr", "start_position", "start_hfr", "temperature", "filter")
"""What a sequence's events keep of an autofocus run."""
COOLING_TOLERANCE = 1.0
"""°C from the target that count as there."""
LOST_SHARE = 0.1
"""A guided frame counts unless its star was lost in more than this share of its guide
frames: one lost now and then (noise, a plane) leaves a long sub unharmed, and failing
for it threw away every few frames and, three in a row, the night (soak test, 2026-11-01)."""
WARM_TOLERANCE = 2.0
WARM_TARGET = 15.0
"""°C to warm to before switching the cooler off, when the ambient is unknown."""
DEFAULT_RAMP = 3.0
"""°C per minute assumed to estimate how long cooling may take."""
COOLING_MARGIN = 600.0
"""Seconds of patience beyond that estimate."""
NEAR = 0.5
"""Degrees from where the mount points within which a catalog object names the frame."""
POLL = 5.0
GUIDE_AGAIN = 300.0
"""Seconds before a timelapse looks again for a PHD2 that was not there."""
BIAS_EXPOSURE = 0.001
"""Seconds of a bias when the driver does not say its shortest exposure."""


class CameraDevice(Protocol):
    @property
    def can_cool(self) -> bool: ...
    @property
    def sensor(self) -> SensorInfo: ...
    @property
    def temperature(self) -> float | None: ...
    @property
    def gain(self) -> float | None: ...
    @property
    def offset(self) -> float | None: ...
    @property
    def binning(self) -> tuple[int, int]: ...
    @property
    def exposure_range(self) -> Range | None: ...


class Capture(Protocol):
    def camera(self, role: Role) -> CameraDevice: ...
    def frame_region(self, role: Role) -> Region: ...
    async def configure(
        self, role: Role, settings: CameraSettings, *, job: str | None = None
    ) -> None: ...
    async def set_cooling(
        self, role: Role, on: bool, target: float | None = None, ramp: float | None = None
    ) -> None: ...
    async def capture(
        self,
        context: JobContext,
        role: Role,
        seconds: float,
        frame_type: FrameType | None = None,
        *,
        save: bool,
        target: str | None = None,
        stack: bool = True,
    ) -> Captured: ...


class Filters(Protocol):
    async def select_in(self, context: JobContext, filter: int | str) -> Json: ...


class Focus(Protocol):
    def options(self) -> AutofocusOptions: ...
    async def run(self, context: JobContext, options: AutofocusOptions) -> dict[str, Json]: ...


class MountControl(Protocol):
    async def unpark(self, *, job: str | None = None) -> None: ...
    async def park_in(self, context: JobContext) -> None: ...
    async def set_tracking(
        self, on: bool | None, mode: str | None = None, *, job: str | None = None
    ) -> None: ...
    async def slew(
        self, context: JobContext, ra: float, dec: float, *, force: bool = False
    ) -> Coordinates: ...


class Guiding(Protocol):
    @property
    def guiding(self) -> bool: ...
    async def start(self, context: JobContext, *, recalibrate: bool = False) -> Json: ...
    def guide_pixels(self, main_pixels: float) -> float: ...
    async def dither(
        self,
        context: JobContext,
        pixels: float,
        *,
        settle: Settle | None = None,
        ra_only: bool = False,
    ) -> Json: ...
    async def stop(self) -> None: ...
    def guide_under(self, job_id: str | None) -> None: ...


class Centering(Protocol):
    @property
    def point(self) -> tuple[float, float] | None:
        """Where in the frame it puts targets; ``None``: the centre."""
        ...

    async def center(
        self,
        context: JobContext,
        ra: float,
        dec: float,
        options: CenterOptions,
        role: Role = Role.MAIN_CAMERA,
    ) -> dict[str, Json]: ...


class Pointing(Protocol):
    async def solve_frame(
        self, context: JobContext, options: SolveOptions, role: Role = Role.MAIN_CAMERA
    ) -> FrameSolve: ...


class Power(Protocol):
    async def set_output(
        self, output_id: str, *, on: bool | None = None, job: str | None = None
    ) -> None: ...


class Recovery(Protocol):
    async def restart_driver(self, role: Role) -> None: ...
    async def power_cycle(self, role: Role, *, job: str | None = None) -> None: ...


class FlatsTaker(Protocol):
    async def run(
        self,
        context: JobContext,
        plan: FlatPlan,
        *,
        kept: Callable[[KeptFlat], None] | None = None,
    ) -> dict[str, Json]: ...


class Stacker(Protocol):
    async def hold(self, on: bool) -> None: ...
    async def finish(self) -> list[SavedFrame]: ...


class Videos(Protocol):
    async def make(self, frames: list[int], *, fps: int) -> None:
        """Make a video of these saved frames, in its own time."""
        ...


class Masters(Protocol):
    def forget(self) -> None: ...
    async def keep(self, kind: MasterKind, frame_ids: list[int]) -> dict[str, Json] | None: ...


class Framing(Protocol):
    """What names and places what the camera has framed (an ``aim``)."""

    def last_goto(self) -> str | None:
        """The object of the last go to, if any."""
        ...

    def nearest(self, ra: float, dec: float, radius: float) -> str | None:
        """The catalog object nearest a J2000 point within ``radius`` degrees (blocks)."""
        ...

    def within(self, name: str, ra: float, dec: float, radius: float) -> bool:
        """Whether the catalog object ``name`` lies within ``radius`` degrees of a J2000
        point; False for a name the catalog does not know (blocks)."""
        ...

    def position(self) -> Coordinates | None:
        """Where the mount points, J2000."""
        ...


@dataclass(frozen=True, slots=True)
class Parts:
    """The services a sequence drives; ``None`` for what the rig lacks."""

    capture: Capture
    filters: Filters | None
    focus: Focus | None
    mount: MountControl | None
    guiding: Guiding | None
    power: Power | None
    recovery: Recovery | None = None
    centering: Centering | None = None
    pointing: Pointing | None = None
    flats: FlatsTaker | None = None
    stacking: Stacker | None = None
    masters: Masters | None = None
    framing: Framing | None = None
    videos: Videos | None = None


def take_back(jobs: JobManager, job: str, guiding: Guiding | None) -> None:
    """Take a paused sequence's devices back; ``ResourceBusyError`` while one is in use."""
    if guiding is not None:
        guiding.guide_under(job)  # PHD2 guides under the sequence's hold of the mount again
    jobs.resume(job)


@contextlib.contextmanager
def _classified(role: Role | None = None) -> Generator[None]:
    """Turn the rig's failures into the kinds the recovery policies know (ADR 0032);
    a device failure names ``role``, the device the step drives."""
    try:
        yield
    except StepError:
        raise
    except AutofocusError as e:
        clouds = e.problem in (Problem.NO_STARS, Problem.TOO_FEW_STARS)
        raise StepError("clouds" if clouds else "focus", f"autofocus: {e}") from e
    except (GuidingError, GuidingNotReadyError, Phd2Error, Phd2ConnectionError) as e:
        raise StepError("guiding", str(e) or type(e).__name__) from e
    except (SolveError, CenteringError) as e:
        raise StepError("solve", str(e) or type(e).__name__) from e
    except FlatsError as e:
        raise StepError("other", f"flats: {e}") from e
    except StorageError as e:
        raise StepError("storage", str(e) or type(e).__name__) from e
    except (
        DeviceError,
        TimeoutError,
        ConnectionError,
        CameraNotReadyError,
        FilterWheelNotReadyError,
        FocuserNotReadyError,
        MountNotReadyError,
        PointingError,
    ) as e:
        role_name = role.value if role is not None else None
        raise StepError("device", str(e) or type(e).__name__, role=role_name) from e


def _aim(target: Target | None) -> tuple[float, float]:
    if target is None or target.ra is None or target.dec is None:
        raise ValueError("this step needs a target with coordinates")
    return target.ra, target.dec


def _role(action: Action) -> Role | None:
    """The device an action drives, for a device failure."""
    match action:
        case Cool() | Warm():
            return CAMERA
        case Unpark() | Park() | Slew():
            return Role.MOUNT
        case Flip():
            return Role.MOUNT
        case Center() | Recenter():
            return None  # a failure to solve or centre is the solver's ("solve")
        case SelectFilter():
            return Role.FILTER_WHEEL
        case Autofocus():
            return Role.FOCUSER
        case Dither():
            return None  # PHD2's, a guiding failure
        case Outputs():
            return Role.POWER
        case Flats():
            return CAMERA
        case _:
            return None


class RigExecutor:
    def __init__(
        self,
        context: JobContext,
        jobs: JobManager,
        store: StateStore,
        parts: Parts,
        *,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    ) -> None:
        self._context = context
        self._jobs = jobs
        self._store = store
        self._parts = parts
        self._sleep = sleep
        self._guided = False
        """The sequence asked for guiding: frames are taken guided."""
        self._gave_up_guiding = False
        """Guiding did not start for frames that go on without it, or their mount stopped
        tracking: not tried again until the sequence asks, the mount flips, or
        ``_guide_again``."""
        self._guide_again: float | None = None
        """When to try again after all, in ``time.monotonic``: PHD2 was not there."""
        self._unguided: str | None = None
        """Why guiding was given up, to be said with the next frame."""
        self._guide_start: anyio.CancelScope | None = None
        """A start of guiding under way."""
        self._recalibrate = False
        """The mount flipped: PHD2 calibrates again when it next starts guiding."""
        self._cooling: Cool | None = None
        """The cooling asked for, to ask again after the camera's driver restarts."""

    async def action(self, action: Action, target: Target | None) -> dict[str, Json] | None:
        with self._blamed(), _classified(_role(action)):
            return await self._action(action, target)

    async def frame(self, plan: ExposurePlan, row: PlanRow, target: Target | None) -> FrameResult:
        with self._blamed(), _classified(CAMERA):
            if plan.timelapse is None:
                await self._keep_guiding()
            else:
                await self._guide_if_it_can()
            result = await self._frame(plan, row, target)
        if self._unguided is not None:
            result = replace(result, unguided=self._unguided)
            self._unguided = None
        return result

    async def _action(self, action: Action, target: Target | None) -> dict[str, Json] | None:
        context, parts = self._context, self._parts
        match action:
            case Cool():
                self._cooling = action
                await parts.capture.set_cooling(CAMERA, True, action.temperature, action.ramp)
                if action.wait:
                    await self._reach(action.temperature, COOLING_TOLERANCE, action.ramp)
                return {"temperature": parts.capture.camera(CAMERA).temperature}
            case Warm():
                self._cooling = None
                await self._warm(action.ramp)
            case Unpark():
                await self._mount().unpark(job=context.id)
            case Park():
                await self._stop_guiding()
                mount = self._mount()
                try:
                    await mount.park_in(context)
                except DeviceError as e:  # it cannot park: at least stop it moving
                    log.info("not parking: %s; switching tracking off", e)
                    await mount.set_tracking(False, job=context.id)
            case Slew():
                if target is not None and target.ra is None:
                    return {"skipped": "where the framing is, is unknown"}
                ra, dec = _aim(target)
                await self._stop_guiding()
                await self._mount().slew(context, ra, dec)
            case Center():
                return await self._center(action, _aim(target))
            case Flip():
                return await self._flip(action, _aim(target))
            case Recenter():
                ra, dec = _aim(target)
                if parts.pointing is None:
                    raise ValueError("the rig cannot solve frames")
                # Where centring puts it, which an eyepiece's place moves off the centre.
                options = SolveOptions(
                    exposure=action.center.exposure, sync=False, point=self._point()
                )
                # A check that fails (a cloud, a satellite) costs the check, not the target.
                try:
                    solved = await parts.pointing.solve_frame(context, options)
                    at = solved.pointed
                    drift = offset(ra, dec, at.ra, at.dec).angle
                    done: dict[str, Json] = {"drift": round(drift, 2)}
                    if drift > action.drift:
                        done.update(await self._center(action.center, (ra, dec)))
                except (SolveError, CenteringError) as e:
                    return {"error": str(e) or type(e).__name__}
                return done
            case SelectFilter():
                if parts.filters is None:
                    raise ValueError("the rig has no filter wheel")
                await parts.filters.select_in(context, action.filter)
            case Autofocus():
                if parts.focus is None:
                    raise ValueError("the rig has no focuser")
                run = await parts.focus.run(context, parts.focus.options())
                return {k: run.get(k) for k in FOCUS_FACTS}
            case Guide():
                if parts.guiding is None:
                    raise ValueError("the rig has no guiding")
                self._guided = action.on
                self._gave_up_guiding, self._guide_again = False, None
                if action.on and action.optional:
                    if not self.tracking():
                        self._guided = False
                        return {"skipped": "the mount does not track"}
                    try:
                        await self._start_guiding()
                    except NotSettledError as e:
                        log.info("a timelapse is guided unsettled: %s", e)
                        return {"settled": False}
                    except Exception as e:
                        await self._give_up_guiding(e)
                        if isinstance(e, TimeoutError):  # PHD2's, not a device's
                            raise StepError("guiding", str(e) or "PHD2 does not answer") from e
                        raise
                elif action.on:
                    await self._start_guiding()
                else:
                    await self._stop_guiding()  # PHD2 may be someone else's when not guiding
            case Dither():
                guiding = parts.guiding
                if not self._guided or guiding is None or not guiding.guiding:
                    return {"skipped": "not guiding"}
                pixels = guiding.guide_pixels(action.pixels)
                settle = Settle(action.settle_pixels, action.settle_time, action.settle_timeout)
                await guiding.dither(context, pixels, settle=settle, ra_only=action.ra_only)
                return {"pixels": round(pixels, 2)}
            case Outputs():
                if parts.power is None:
                    raise ValueError("the rig has no power box")
                for output in action.outputs:
                    await parts.power.set_output(output, on=action.on, job=context.id)
            case Aim():
                return await (self._aim() if action.solve else self._as_it_points())
            case Flats():
                raise TypeError("a flats step goes through RigExecutor.flats")

    async def _frame(self, plan: ExposurePlan, row: PlanRow, target: Target | None) -> FrameResult:
        capture = self._parts.capture
        camera = capture.camera(CAMERA)
        settings = CameraSettings(
            gain=row.gain if row.gain is not None and row.gain != camera.gain else None,
            offset=row.offset if row.offset is not None and row.offset != camera.offset else None,
            binning=row.binning
            if row.binning is not None and row.binning != camera.binning[0]
            else None,
        )
        if settings != CameraSettings():
            await capture.configure(CAMERA, settings, job=self._context.id)
        exposure = row.exposure
        if exposure is None:  # a bias: the camera's shortest
            limits = camera.exposure_range
            exposure = limits.min if limits is not None and limits.min > 0 else BIAS_EXPOSURE
        began = time.monotonic()
        captured = await capture.capture(
            self._context,
            CAMERA,
            exposure,
            FRAME_TYPES[plan.frame_type],
            save=plan.save,
            target=target.name if target is not None and plan.frame_type == "light" else None,
            stack=plan.timelapse is None,
        )
        since = max(time.monotonic() - began - exposure, 0.0)
        guiding = captured.result.get("guiding")
        if self._guided and plan.timelapse is None and isinstance(guiding, dict):
            lost, steps = guiding.get("lost"), guiding.get("steps")
            if (
                isinstance(lost, int)
                and isinstance(steps, int)
                and lost > LOST_SHARE * (lost + steps)
            ):
                raise StepError(
                    "guiding", f"the guide star was lost in {lost} of {lost + steps} guide frames"
                )
        frame = captured.result.get("id")
        return FrameResult(
            stars=captured.stars,
            hfr=captured.hfr,
            frame=frame if isinstance(frame, int) else None,
            since_exposure=since,
        )

    async def _keep_guiding(self) -> None:
        """Guide again before a frame when the sequence guides and PHD2 does not (any more)."""
        guiding = self._parts.guiding
        if not self._guided or guiding is None:
            return
        if self._store.get(("guiding", "app_state")) == "Guiding":
            return
        if guiding.guiding:  # lost its star, or still calibrating
            await guiding.stop()
        self._context.progress(None, "guiding again")
        await self._start_guiding()

    async def _guide_if_it_can(self) -> None:
        """Guide again before a timelapse's frame after a flip stopped it, or PHD2 went
        away. PHD2 looks for a star it lost by itself, and frames never wait for it: one
        that fails to start is left at that, or tried again later if PHD2 was not there."""
        guiding = self._parts.guiding
        if not self._guided or guiding is None or guiding.guiding or not self.tracking():
            return
        if self._gave_up_guiding and (
            self._guide_again is None or time.monotonic() < self._guide_again
        ):
            return
        self._context.progress(None, "guiding again")
        said = self._gave_up_guiding
        try:
            await self._start_guiding()
        except NotSettledError as e:
            log.info("a timelapse is guided unsettled: %s", e)
        except Exception as e:  # whatever it is, not the camera's
            if not said:
                self._unguided = str(e) or type(e).__name__
            await self._give_up_guiding(e)
            return
        self._gave_up_guiding, self._guide_again = False, None

    async def _give_up_guiding(self, why: Exception) -> None:
        """Frames go on without guiding, which failed to start."""
        known = (GuidingError, GuidingNotReadyError, Phd2Error, Phd2ConnectionError)
        unexpected = not isinstance(why, (*known, TimeoutError, StepError))
        log.warning(
            "going on without guiding: %s", str(why) or type(why).__name__, exc_info=unexpected
        )
        away = isinstance(why, GuidingNotReadyError | Phd2ConnectionError)
        self._gave_up_guiding = True
        self._guide_again = time.monotonic() + GUIDE_AGAIN if away else None
        try:
            await self._stop_guiding()  # half started, it would still move the mount
        except Exception as e:
            log.warning("PHD2 did not stop: %s", str(e) or type(e).__name__)

    async def _start_guiding(self) -> None:
        guiding = self._parts.guiding
        assert guiding is not None
        with anyio.CancelScope() as scope:
            self._guide_start = scope
            try:
                await guiding.start(self._context, recalibrate=self._recalibrate)
            finally:
                self._guide_start = None
        if scope.cancelled_caught:
            raise StepError("guiding", "the mount stopped tracking")
        self._recalibrate = False

    async def plan_ended(self, plan: ExposurePlan, frames: list[int]) -> dict[str, Json] | None:
        """A group of lights keeps its stack; darks, bias and flats their master; a
        timelapse its video, made after this."""
        parts = self._parts
        if plan.timelapse is not None:
            if parts.videos is None or not plan.timelapse.video or len(frames) < 2:
                return None
            await parts.videos.make(frames, fps=plan.timelapse.fps)
            return {"video": len(frames)}
        if plan.frame_type == "light":
            if parts.stacking is None:
                return None
            saved = await parts.stacking.finish()
            if not saved:
                return None
            return {"stacks": [str(s.relative) for s in saved]}
        if parts.masters is None or not frames:
            return None
        return await parts.masters.keep(plan.frame_type, frames)

    async def paused(self) -> None:
        self._jobs.suspend(self._context.id)
        if self._parts.guiding is not None:
            self._parts.guiding.guide_under(None)  # NOCS holds the mount for PHD2 meanwhile

    async def resumed(self) -> None:
        take_back(self._jobs, self._context.id, self._parts.guiding)

    def focuser_temperature(self) -> float | None:
        return number(self._store, ("focuser", "temperature"))

    async def recover(self, error: StepError, attempt: int) -> str | None:
        recovery = self._parts.recovery
        if recovery is None or error.role is None:
            return None
        role = Role(error.role)
        if attempt == 1:
            await recovery.restart_driver(role)
            done = f"restarted the {role.value}'s driver"
        elif attempt == 2 and role is not Role.MOUNT:
            await recovery.power_cycle(role, job=self._context.id)
            done = f"power cycled the {role.value}"
        else:
            return None
        if role is CAMERA and (cool := self._cooling) is not None:
            # A restarted driver starts with its cooler off.
            await self._parts.capture.set_cooling(CAMERA, True, cool.temperature, cool.ramp)
        return done

    # -- internals --------------------------------------------------------------------

    @contextlib.contextmanager
    def _blamed(self) -> Generator[None]:
        """A step that fails while a device is unresponsive fails because of it, whichever
        step it was (a centring's exposure, an autofocus's move): a ``device`` failure of
        that role, so that the runner restarts its driver at once (ADR 0030)."""
        try:
            yield
        except Exception as e:
            role = self._unresponsive()
            if role is None or (
                isinstance(e, StepError) and e.kind == "device" and e.role == role.value
            ):
                raise
            message = f"{str(e) or type(e).__name__} (the {role.value} is not answering)"
            raise StepError("device", message, role=role.value) from e

    def _unresponsive(self) -> Role | None:
        devices = self._store.get(("equipment", "devices"))
        if not isinstance(devices, dict):
            return None
        for role, device in devices.items():
            if isinstance(device, dict) and device.get("status") == "unresponsive":
                return Role(role)
        return None

    async def _flip(self, action: Flip, aim: tuple[float, float]) -> dict[str, Json]:
        """Go to the target again on the other side of the pier (ADR 0033); whether it
        crossed is the runner's to check, against the side it had before the meridian."""
        await self._stop_guiding()
        self._gave_up_guiding = False
        done: dict[str, Json] = {}
        if action.center is not None:
            done.update(await self._center(action.center, aim))
        else:
            await self._mount().slew(self._context, *aim)
        done["pier_side"] = self.pier_side()
        if self._guided:
            # PHD2 turns its calibration for the new side when the mount reports one,
            # but whether Dec must be reversed too depends on the mount: on the
            # simulators Dec guiding ran away and no dither settled again (soak test,
            # 2026-11-01). Calibrating again is right on any mount.
            self._recalibrate = True
            done["calibration"] = "again"
        return done

    def pier_side(self) -> Literal["east", "west"] | None:
        side = self._store.get(("mount", "pier_side"))
        return side if side in ("east", "west") else None

    def tracking(self) -> bool:
        return self._store.get(("mount", "tracking")) is True

    async def stop_tracking(self, *, stay: bool = False) -> str | None:
        if stay:
            self._gave_up_guiding, self._guide_again = True, None
        mount = self._mount()
        try:
            await mount.set_tracking(False, job=self._context.id)
        except ResourceBusyError:
            await mount.set_tracking(False)  # paused: the sequence lent the mount
        if not stay:
            return None
        # PHD2 would push a mount that stands still after stars that leave.
        if self._guide_start is not None:
            # Not ``guiding.stop``, which cancels the job that starts it: the sequence.
            self._guide_start.cancel()
            return None
        try:
            await self._stop_guiding()
        except Exception as e:
            log.warning("PHD2 did not stop: %s", str(e) or type(e).__name__)
            return f"guiding goes on: {str(e) or 'PHD2 does not answer'}"
        return None

    async def _center(self, action: Center, aim: tuple[float, float]) -> dict[str, Json]:
        """Centre ``aim`` (3.3's centring); how many frames it took and how far it was."""
        centering = self._parts.centering
        if centering is None:
            raise ValueError("the rig cannot centre (no solver?)")
        await self._stop_guiding()
        options = CenterOptions(
            tolerance=action.tolerance,
            attempts=action.attempts,
            exposure=action.exposure,
            binning=action.binning,
        )
        run = await centering.center(self._context, *aim, options)
        attempts = run.get("attempts")
        error: Json = None
        if isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict):
            last = attempts[-1].get("error")
            error = last.get("angle") if isinstance(last, dict) else None
        count = len(attempts) if isinstance(attempts, list) else None
        return {"centered": True, "attempts": count, "error": error}

    async def _aim(self) -> dict[str, Json]:
        """What the camera has framed: where a frame of it was solved, or else where the
        mount points; named after the last go to, or the object nearest it."""
        parts = self._parts
        ra = dec = None
        radius = NEAR
        solved_here = False
        if parts.pointing is not None:
            try:
                options = SolveOptions(sync=False, point=self._point())
                solved = await parts.pointing.solve_frame(self._context, options)
            except (SolveError, CenteringError, ValueError) as e:
                log.info("aim: the frame did not solve (%s): taking the mount's position", e)
            else:
                solution = solved.result.solution
                ra, dec = solved.pointed.ra, solved.pointed.dec
                solved_here = True
                field = min(solution.width, solution.height) * solution.scale / 3600
                radius = max(field / 2, 0.05)
        framing = parts.framing
        if ra is None and framing is not None and (at := framing.position()) is not None:
            ra, dec = at.ra, at.dec
        # The last go to, unless a solved frame shows the camera framed something else
        # since (by hand); then the catalog object nearest what is framed.
        name = None
        if framing is not None:
            goto = framing.last_goto()
            if ra is not None and dec is not None:
                here = False
                if goto and solved_here:
                    here = await anyio.to_thread.run_sync(framing.within, goto, ra, dec, radius)
                if goto and (here or not solved_here):
                    name = goto
                else:
                    name = await anyio.to_thread.run_sync(framing.nearest, ra, dec, radius)
            name = name or goto
        return {"name": name or UNTITLED, "ra": ra, "dec": dec}

    async def _as_it_points(self) -> dict[str, Json]:
        """Where the mount points, without solving; nowhere when it does not track, as what
        is framed then does not follow the sky (nor is there a meridian to flip at)."""
        framing = self._parts.framing
        if framing is None:
            return {"name": UNTITLED, "ra": None, "dec": None}
        name = framing.last_goto()
        at = framing.position()
        if at is None or self._store.get(("mount", "tracking")) is not True:
            return {"name": name or UNTITLED, "ra": None, "dec": None}
        if name is None:
            name = await anyio.to_thread.run_sync(framing.nearest, at.ra, at.dec, NEAR)
        return {"name": name or UNTITLED, "ra": at.ra, "dec": at.dec}

    async def flats(self, action: Flats, kept: FlatKept) -> dict[str, Json]:
        with self._blamed(), _classified(_role(action)):
            return await self._flats(action, kept)

    async def _flats(self, action: Flats, kept: FlatKept) -> dict[str, Json]:
        """A panel's flats of one filter, each exposure found and each flat told to
        ``kept``; then the group's master (the job's message says so meanwhile)."""
        if self._parts.flats is None:
            raise ValueError("the rig cannot take flats")
        plan = FlatPlan(
            source="panel",
            filters=[FlatFilter(filter=action.filter, count=action.count)],
            gain=action.gain,
            offset=action.offset,
            binning=action.binning,
        )

        def told(flat: KeptFlat) -> None:
            kept(flat.frame, flat.exposure)

        done = await self._parts.flats.run(self._context, plan, kept=told)
        frames = done.get("frames")
        ids = [f for f in frames if isinstance(f, int)] if isinstance(frames, list) else []
        result: dict[str, Json] = {"frames": len(ids)}
        filters = done.get("filters")
        if isinstance(filters, list) and filters and isinstance(filters[0], dict):
            result["exposure"] = filters[0].get("exposure")
        masters = self._parts.masters
        if masters is not None and ids:
            self._context.progress(None, f"{action.filter or 'flats'}: the master flat")
            try:
                master = await masters.keep("flat", ids)
            except Exception as e:  # the flats are kept; the master is a bonus
                log.warning("flats master: %s", e)
                result["master_error"] = str(e) or type(e).__name__
            else:
                if master:
                    result.update(master)
            finally:
                self._context.progress(None)
        return result

    def _point(self) -> tuple[float, float] | None:
        """Where in the frame centring puts targets; ``None``: the centre."""
        centering = self._parts.centering
        return centering.point if centering is not None else None

    def _mount(self) -> MountControl:
        if self._parts.mount is None:
            raise ValueError("the rig has no mount")
        return self._parts.mount

    async def _stop_guiding(self) -> None:
        guiding = self._parts.guiding
        if guiding is not None and guiding.guiding:
            await guiding.stop()

    async def _reach(self, target: float, tolerance: float, ramp: float | None) -> None:
        """Wait until the sensor is within ``tolerance`` of ``target``, or give up and go on."""
        camera = self._parts.capture.camera(CAMERA)
        start = camera.temperature
        if start is None:
            return
        patience = abs(start - target) / (ramp or DEFAULT_RAMP) * 60 + COOLING_MARGIN
        waited = 0.0
        while (now := camera.temperature) is not None and abs(now - target) > tolerance:
            if waited >= patience:
                log.warning(
                    "the camera is at %.1f °C after %.0f s, not %.1f °C: going on",
                    now,
                    waited,
                    target,
                )
                return
            self._context.progress(None, f"sensor at {now:.1f} °C, going to {target:g} °C")
            await self._sleep(POLL)
            waited += POLL

    async def _warm(self, ramp: float | None) -> None:
        """Bring the sensor up to the ambient with the ramp, then switch the cooler off."""
        capture = self._parts.capture
        camera = capture.camera(CAMERA)
        if not camera.can_cool:
            return
        ambient = number(self._store, ("weather", "temperature"))
        target = ambient if ambient is not None else WARM_TARGET
        now = camera.temperature
        if now is not None and now < target - WARM_TOLERANCE:
            await capture.set_cooling(CAMERA, True, target, ramp)
            await self._reach(target, WARM_TOLERANCE, ramp)
        await capture.set_cooling(CAMERA, False)
