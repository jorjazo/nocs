"""Mount control by role: state, go to, sync, tracking, park, home, time and site, slew pads.

State under ``("mount",)`` while the mount role is ready, ``None`` otherwise::

    {device, ra, dec, ra_j2000, dec_j2000, alt, az, slewing, tracking, track_mode,
     track_modes, parked, parking, can_park, can_home, homing, pier_side, moving,
     moved_by, slew_rate, slew_rates, slew_rate_labels, time, site, site_check, limits,
     sun_acknowledged}

Go to, park and home run as jobs that lock the mount; cancelling one aborts the
motion. Manual motion goes through slew pads (``nocs.mount.pad``).

Whenever the mount becomes ready, NOCS sends it the site and then the time (as
soon as a client has reported its clock): the lab's ZWO AM7 refuses every go to
after power-on until it gets them, and the site its driver shows is only the
driver's saved configuration (ADR 0015). Go to waits for both. The site is the box's
active one (ADR 0038), sent again whenever it changes.

After trying to send both, NOCS unparks a mount found parked if the owner has just
connected it. One that is ready again in any other way (indiserver or its driver
restarted) stays parked: the end of a night parks it, and some mounts track as soon as
they are unparked.

A go to within ``SUN_AVOIDANCE`` of the Sun while it is up waits for the owner to
acknowledge the Sun's warning, which lasts until the site's local date changes
(ADR 0049). The Sun and Moon finder tracks at the body's rate (``track_body``); the
next go to that is not the finder's puts the rate it replaced back.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import date, datetime, timedelta
from pathlib import Path as FilePath
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio

from nocs.clock import Clock
from nocs.devices import Coordinates, DeviceError, Location, Mount, UnparkRefusedError
from nocs.equipment import DriverRestartError, EquipmentService, Role
from nocs.equipment.service import IndiConnection
from nocs.indi import IndiClient, IndiEvent, PropertyDefined, PropertyUpdated
from nocs.indi.park_data import mark_unparked
from nocs.jobs import JobContext, JobFunction, JobManager, ResourceBusyError
from nocs.mount.coords import (
    horizontal_to_jnow,
    j2000_to_jnow,
    jnow_to_horizontal,
    jnow_to_j2000,
)
from nocs.mount.pad import Pad
from nocs.sites import Site, SiteService
from nocs.sky.bodies import Body, position, separation
from nocs.state import Json, Path, StateStore

log = logging.getLogger(__name__)

ROOT: Path = ("mount",)
RESOURCE = Role.MOUNT.value
AFTERWARDS_SETTLE = 2.0
"""Seconds a go to waits after the slew before what comes ``afterwards``."""
HORIZON = 0.0
"""Lowest altitude a go to may aim at without ``force``, degrees."""
SITE_TOLERANCE = 0.1
"""Degrees the mount's site may differ from the active site before NOCS says so."""
PROPERTY_WAIT = 10.0
"""Seconds to wait for a property drivers define just after the mount is ready."""
PARKED_WAIT = 2.0
"""Seconds a mount just connected may take to say it is parked: drivers define
``TELESCOPE_PARK`` first and load whether it was parked after."""
SETTLE_TIMEOUT = 300.0
"""Seconds a slew may still go on after the go to that started it."""
SYNC_WATCH = 2.5
"""Seconds NOCS watches the position after a sync: the AM5 (and the AM7 behind its
driver) reported a sync near its home position at once and went back at its next
poll, about a second later."""
SYNC_KEPT = 1.0
"""Arcminutes the position may stray from a sync before NOCS says it was not kept;
the simulators reported 0.05-0.2'."""
SUN_AVOIDANCE = 20.0
"""Degrees from the Sun within which a go to needs the Sun's warning acknowledged."""
SUN_UP = -1.0
"""The Sun's (geometric) altitude above which it shines on the rig, degrees."""

type Frame = Literal["j2000", "jnow"]

_WATCHED = frozenset(
    {
        "EQUATORIAL_EOD_COORD",
        "HORIZONTAL_COORD",
        "TELESCOPE_TRACK_STATE",
        "TELESCOPE_TRACK_MODE",
        "TELESCOPE_PARK",
        "TELESCOPE_HOME",
        "TELESCOPE_PIER_SIDE",
        "TELESCOPE_MOTION_NS",
        "TELESCOPE_MOTION_WE",
        "TELESCOPE_SLEW_RATE",
        "TIME_UTC",
        "GEOGRAPHIC_COORD",
        "ALTITUDE_LIMIT_CONTROL",
        "ALTITUDE_LOWER_LIMIT",
        "ALTITUDE_UPPER_LIMIT",
        "MERIDIAN_FLIP",
        "MERIDIAN_LIMIT",
    }
)


class MountNotReadyError(Exception):
    pass


class PointingError(Exception):
    """A go to that NOCS refuses: below the horizon, or the sky position is unknown."""


class SyncNotKeptError(PointingError):
    """The mount took a sync and then went back to where it thought it pointed."""


class SunWarningError(PointingError):
    """A go to near the Sun before the owner acknowledged the Sun's warning today."""


class _Positioned(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def coordinates(self) -> Coordinates: ...


async def check_sync_kept(
    mount: _Positioned, synced: Coordinates, watch: float = SYNC_WATCH, every: float = 0.25
) -> None:
    """Raise SyncNotKeptError if the mount's JNow position leaves ``synced`` within
    ``watch`` seconds (a tracking mount keeps it)."""
    for _ in range(max(1, round(watch / every))):
        if _arcmin(mount.coordinates, synced) > SYNC_KEPT:
            break
        await anyio.sleep(every)
    off = _arcmin(mount.coordinates, synced)
    if off > SYNC_KEPT:
        where = f"{off:.1f}'" if off < 60 else f"{off / 60:.1f}°"
        raise SyncNotKeptError(
            f"{mount.name} did not keep the sync: it went back {where} from it "
            "(some mounts ignore syncs near their home position; try away from the pole)"
        )


def near_sun(target: Coordinates, site: Location, when: datetime) -> float | None:
    """Degrees from JNow ``target`` to the Sun when the Sun is up and closer than
    ``SUN_AVOIDANCE``; ``None`` otherwise."""
    sun = position(Body.SUN, site, when)
    if sun.alt <= SUN_UP:
        return None
    away = separation(target, sun.jnow)
    return away if away < SUN_AVOIDANCE else None


def local_date(longitude: float, when: datetime) -> date:
    """The local mean solar date at ``longitude`` (degrees east): the Sun's warning lasts
    until it changes."""
    return (when + timedelta(hours=longitude / 15)).date()


def _arcmin(a: Coordinates, b: Coordinates) -> float:
    return separation(a, b) * 60


class MountService:
    def __init__(
        self,
        store: StateStore,
        jobs: JobManager,
        equipment: EquipmentService,
        bridge: IndiConnection,
        clock: Clock,
        sites: SiteService,
        park_data: FilePath | None = None,
    ) -> None:
        """``park_data`` is where the drivers record what is parked (``ParkData.xml``), if
        nocsd can write it."""
        self._store = store
        self._jobs = jobs
        self._equipment = equipment
        self._clock = clock
        self._sites = sites
        self._park_data = park_data
        self._unparking = anyio.Lock()
        self._client: IndiClient | None = bridge.client
        self._remove_listener = lambda: None
        self._device: str | None = None
        self._published: dict[str, Json] | None = None
        self._pads: set[Pad] = set()
        self._mover: Pad | None = None
        self._site_sent = False
        """The mount got the site since it last became ready."""
        self._time_sent = False
        """The mount got NOCS's time since it last became ready (after the site)."""
        self._to_unpark = False
        """The owner just connected the mount, and has not parked it since."""
        self._tasks: set[asyncio.Task[object]] = set()
        self._changes: set[anyio.Event] = set()
        """Set when a property the state shows changes (``settle``)."""
        self._sun_acknowledged: datetime | None = None
        """When the owner acknowledged the Sun's warning."""
        self.not_stopped: str | None = None
        """Why the mount may still be moving after its last slew was cancelled: it has not
        confirmed the abort. ``abort`` tries again."""
        self._body_rate: str | None = None
        """The tracking rate that a body's (``track_body``) replaced, to put back."""

        store.set(ROOT, None)
        self._unwatch_bridge = bridge.watch(self._on_client)
        self._unwatch_equipment = equipment.add_listener(self._refresh)
        self._unwatch_clock = clock.add_listener(self._on_clock)
        self._unwatch_sites = sites.add_listener(self._on_site)
        self._on_client(bridge.client)

    # -- commands ---------------------------------------------------------

    def mount(self) -> Mount:
        if self._client is None or self._device is None:
            raise MountNotReadyError("the mount is not connected")
        return Mount(self._client, self._device)

    def goto(
        self,
        ra: float,
        dec: float,
        frame: Frame = "j2000",
        *,
        force: bool = False,
        afterwards: JobFunction | None = None,
    ) -> str:
        """Slew to equatorial coordinates and track there; returns the job id.

        RA in hours, Dec in degrees. Refused below the horizon when the site and the
        time are known, unless ``force``. ``afterwards`` runs in the job once the mount
        is there (guiding again); its result is the job's ``afterwards``.
        """
        mount = self._check_goto(ra, dec, frame, force)
        self._jobs.check_free([RESOURCE])

        async def run(context: JobContext) -> Json:
            target = await self._goto(context, mount, ra, dec, frame)
            result: dict[str, Json] = {"ra": target.ra, "dec": target.dec}
            if afterwards is not None:
                await self.settle(AFTERWARDS_SETTLE)
                result["afterwards"] = await afterwards(context)
            return result

        return self._jobs.start("goto", [RESOURCE], run)

    def check_goto(
        self, ra: float, dec: float, *, force: bool = False, frame: Frame = "j2000"
    ) -> None:
        """Raise what a go to ``ra``, ``dec`` would raise now, but for a busy mount (for
        jobs that go to later, so they are refused at once)."""
        self._check_goto(ra, dec, frame, force)

    async def slew(
        self,
        context: JobContext,
        ra: float,
        dec: float,
        *,
        force: bool = False,
        frame: Frame = "j2000",
        body_rate: bool = False,
    ) -> Coordinates:
        """Go to ``ra``, ``dec`` (J2000 unless ``frame``) inside ``context``'s job, which
        must hold the mount, and track there; returns the JNow position sent. Refused
        as ``goto``. A body's rate (``track_body``) is kept with ``body_rate``, and
        replaced by the one it replaced otherwise."""
        if self._jobs.holder(RESOURCE) != context.id:
            raise RuntimeError(f"job {context.id} does not hold the mount")
        mount = self._check_goto(ra, dec, frame, force)
        return await self._goto(context, mount, ra, dec, frame, body_rate=body_rate)

    async def settle(self, seconds: float, timeout: float = SETTLE_TIMEOUT) -> None:
        """Wait until the mount has stopped slewing, then ``seconds`` more for it to
        come to rest."""
        try:
            with anyio.fail_after(timeout):
                while self.mount().slewing:
                    changed = anyio.Event()
                    self._changes.add(changed)
                    try:
                        await changed.wait()
                    finally:
                        self._changes.discard(changed)
        except TimeoutError:
            raise PointingError(f"the mount was still slewing after {timeout:g} s") from None
        await anyio.sleep(seconds)

    def check_horizontal(self, alt: float, az: float) -> None:
        """Raise what ``goto_horizontal`` would raise now, but for a busy mount."""
        self._check_horizontal(alt, az)

    def goto_horizontal(self, alt: float, az: float) -> str:
        """Point at a place in the local sky (the zenith for flats) and stop tracking there."""
        mount, site = self._check_horizontal(alt, az)
        self._jobs.check_free([RESOURCE])

        async def run(context: JobContext) -> Json:
            await self._restore_rate(mount)
            target = horizontal_to_jnow(alt, az, site, self._clock.now())
            context.progress(None, f"slewing to altitude {alt:g}°, azimuth {az:g}°")

            async def slew() -> None:
                await mount.goto(target.ra, target.dec, track=False)
                # Some drivers track after any slew; a fixed point of the sky must not move.
                if mount.tracking:
                    await mount.set_tracking(False)

            await self._slew(mount, slew())
            return {"ra": target.ra, "dec": target.dec}

        return self._jobs.start("goto", [RESOURCE], run)

    @property
    def sun_acknowledged(self) -> bool:
        """Whether the owner acknowledged the Sun's warning today (the site's date)."""
        when = self._sun_acknowledged
        return when is not None and self._local_date(when) == self._local_date(self._clock.now())

    def acknowledge_sun(self) -> None:
        """The owner read the Sun's warning: go to near the Sun until the date changes."""
        self._sun_acknowledged = self._clock.now()
        log.warning(
            "the Sun's warning was acknowledged for %s", self._local_date(self._sun_acknowledged)
        )
        self._publish()

    def position(self) -> Coordinates:
        """Where the mount says it points, J2000 (converted from JNow now)."""
        position = self.mount().coordinates
        return jnow_to_j2000(position.ra, position.dec, self._clock.now())

    def position_jnow(self) -> Coordinates:
        """Where the mount says it points, JNow, as it says it."""
        return self.mount().coordinates

    def parked(self) -> bool:
        return self.mount().parked

    def track_modes(self) -> list[str]:
        """Tracking rates the mount offers (``sidereal``, ``lunar``, ``solar``…)."""
        return self.mount().track_modes

    def site(self) -> Location | None:
        """Where the rig is: the active site, or else the mount's."""
        return self._site()

    async def sync(
        self,
        ra: float,
        dec: float,
        when: datetime | None = None,
        *,
        job: str | None = None,
        check: bool = True,
    ) -> Coordinates:
        """Tell the mount it points at J2000 ``ra``, ``dec``; returns the JNow sent.

        ``when`` is the time the position is for (a solved frame's mid-exposure),
        else now. Refused while the mount is parked, slewing or not tracking (the
        sky would have moved since), or locked by a job other than ``job``. Logs a
        warning when the mount goes back from the sync within a few seconds, unless
        ``check`` is false.
        """
        if not 0 <= ra < 24 or not -90 <= dec <= 90:
            raise ValueError(f"coordinates out of range: RA {ra} h, Dec {dec}°")
        if job is None:
            self._jobs.check_free([RESOURCE])
        elif self._jobs.holder(RESOURCE) != job:
            raise RuntimeError(f"job {job} does not hold the mount")
        mount = self.mount()
        if mount.parked:
            raise ValueError(f"{mount.name} is parked: unpark it first")
        if mount.slewing:
            raise PointingError(f"{mount.name} is slewing")
        if not mount.tracking:
            raise PointingError(f"{mount.name} is not tracking: switch tracking on and solve again")
        jnow = j2000_to_jnow(ra, dec, when or self._clock.now())
        log.info("syncing %s to RA %s, Dec %s (J2000)", mount.name, _hms(ra), _dms(dec))
        await mount.sync(jnow.ra, jnow.dec)
        if check:
            # Only a warning: the telescope simulator also reports its old position
            # again after a sync, yet aims its next go to by it.
            try:
                await check_sync_kept(mount, jnow)
            except SyncNotKeptError as e:
                log.warning("%s", e)
        return jnow

    async def set_tracking(
        self, on: bool | None, mode: str | None = None, *, job: str | None = None
    ) -> None:
        """Switch tracking and its rate; refused while a job other than ``job`` holds the mount."""
        self._check_holder(job)
        mount = self.mount()
        if mode is not None:
            await mount.set_track_mode(mode)
            self._body_rate = None  # chosen: not to be put back
        if on is not None:
            if on and mount.parked:
                raise ValueError(f"{mount.name} is parked")
            await mount.set_tracking(on)

    async def track_body(self, mode: str | None, *, job: str) -> None:
        """Track at a body's rate (``lunar``, ``solar``; the mount's own when ``None``)
        inside ``job``, which holds the mount. The next go to without ``body_rate``, or
        ``restore_rate``, puts the rate it replaced back."""
        self._check_holder(job)
        mount = self.mount()
        if mount.parked:
            raise ValueError(f"{mount.name} is parked")
        if mode is not None and mode != mount.track_mode:
            if self._body_rate is None:
                self._body_rate = mount.track_mode
            await mount.set_track_mode(mode)
        await mount.set_tracking(True)

    async def restore_rate(self, *, job: str) -> None:
        """Put back the tracking rate that ``track_body`` replaced, if any."""
        self._check_holder(job)
        await self._restore_rate(self.mount())

    def park(self) -> str:
        mount = self.mount()
        if not mount.can_park:
            raise DeviceError(f"{mount.name} cannot park")
        self._jobs.check_free([RESOURCE])

        async def run(context: JobContext) -> Json:
            await self.park_in(context)
            return None

        return self._jobs.start("park", [RESOURCE], run)

    async def park_in(self, context: JobContext) -> None:
        """Park inside ``context``'s job, which must hold the mount."""
        self._check_holder(context.id)
        mount = self.mount()
        if not mount.can_park:
            raise DeviceError(f"{mount.name} cannot park")
        self._to_unpark = False
        context.progress(None, "parking")
        await self._slew(mount, mount.park())

    async def unpark(self, *, job: str | None = None) -> None:
        """Unpark; refused while a job other than ``job`` holds the mount."""
        self._check_holder(job)
        async with self._unparking:  # a second request waits for the driver's restart
            mount = self.mount()
            try:
                await mount.unpark()
            except UnparkRefusedError:
                if not await self._unpark_restarting(mount):
                    raise

    async def _unpark_restarting(self, mount: Mount) -> bool:
        """Unpark a mount whose driver says it refuses (``UnparkRefusedError``): record it
        as unparked and restart the driver, which reads that and asks the mount again.

        Returns whether it is unparked: a mount that says it is parked stays so.
        """
        if self._park_data is None or not await anyio.to_thread.run_sync(
            mark_unparked, self._park_data, mount.name
        ):
            return False
        log.warning("%s refuses to unpark: restarting its driver as unparked", mount.name)
        await self._equipment.settled()  # it may be connecting, and unparked for that
        try:
            await self._equipment.restart_driver(Role.MOUNT)
        except DriverRestartError as e:
            raise DeviceError(f"{mount.name} refuses to unpark, and {e}") from e
        mount = self.mount()
        try:
            await mount.client.wait_for(lambda _: mount.parked, PARKED_WAIT)
        except TimeoutError:
            return True
        return False

    def home(self) -> str:
        mount = self._ready_to_slew()
        if not mount.can_home:
            raise DeviceError(f"{mount.name} cannot go home")

        async def run(context: JobContext) -> Json:
            context.progress(None, "going home")
            await self._slew(mount, mount.home())
            return None

        return self._jobs.start("home", [RESOURCE], run)

    async def abort(self) -> None:
        """Stop everything the mount is doing, whoever started it."""
        for pad in list(self._pads):
            pad.interrupt("the mount was stopped")
        job = self._jobs.job_holding(RESOURCE)
        if job is not None:
            self._jobs.cancel(job)  # the job aborts the slew itself as well
        await self._abort(self.mount())

    async def send_time(self) -> None:
        """Set the mount's clock from the time NOCS trusts."""
        if not self._clock.known:
            raise PointingError("the time is unknown until a client reports its clock")
        mount = self.mount()
        if await self._defined(mount, "TIME_UTC"):
            now = self._clock.now()
            await mount.set_time(now, self._utc_offset(now))
        else:
            log.info("%s has no clock to set", mount.name)
        self._time_sent = True
        self._publish()

    async def send_site(self, site: Site | None = None) -> None:
        """Set the mount's site (the one given, or the usual one) and then its time again."""
        self._jobs.check_free([RESOURCE])
        await self._send_site(_location(site) if site is not None else None)
        if self._clock.known:
            await self.send_time()

    def pad(self, client: str) -> Pad:
        """A slew pad for one client; ``close_pad`` when the client is gone."""
        pad = Pad(self, client)
        self._pads.add(pad)
        return pad

    def close_pad(self, pad: Pad) -> None:
        self._pads.discard(pad)

    async def close(self) -> None:
        self._unwatch_bridge()
        self._unwatch_equipment()
        self._unwatch_clock()
        self._unwatch_sites()
        self._remove_listener()
        for pad in list(self._pads):
            await pad.stop("nocsd is stopping")
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.wait(self._tasks)

    # -- PadHost ------------------------------------------------------------

    def reserve(self, pad: Pad) -> str:
        token = self._jobs.reserve("move", [RESOURCE])
        self._mover = pad
        self._publish()
        return token

    def release(self, pad: Pad, token: str) -> None:
        self._jobs.release(token)
        if self._mover is pad:
            self._mover = None
        self._publish()

    # -- internals: commands ------------------------------------------------

    async def _send_site(self, location: Location | None = None) -> None:
        """Send ``location``, or the active site, or else what the driver has saved."""
        mount = self.mount()
        if await self._defined(mount, "GEOGRAPHIC_COORD"):
            location = location or self._site()
            if location is None:
                raise PointingError("the site is unknown: choose the site")
            await mount.set_location(location)
        else:
            log.info("%s has no site to set", mount.name)
        self._site_sent = True
        self._publish()

    async def _defined(self, mount: Mount, name: str) -> bool:
        """Whether the driver defines ``name``, which it may do just after the mount is ready."""
        try:
            await mount.client.wait_for_property(mount.name, name, PROPERTY_WAIT)
        except TimeoutError:
            return False
        return True

    def _require_site_and_time(self) -> None:
        if not self._site_sent:
            raise PointingError(
                "the mount has not received the site yet: choose the site, or connect again"
            )
        if not self._time_sent:
            raise PointingError(
                "the mount has not received the time yet: a client must report its clock first"
            )

    def _check_horizontal(self, alt: float, az: float) -> tuple[Mount, Location]:
        if not HORIZON <= alt <= 90 or not 0 <= az < 360:
            raise ValueError(f"altitude must be {HORIZON:g}..90° and azimuth 0..360°")
        mount = self.mount()
        if mount.parked:
            raise ValueError(f"{mount.name} is parked: unpark it first")
        self._require_site_and_time()
        site = self._site()
        assert site is not None  # the mount got one
        aim = horizontal_to_jnow(alt, az, site, self._clock.now())
        self._check_sun(aim.ra, aim.dec)
        return mount, site

    def _check_goto(self, ra: float, dec: float, frame: Frame, force: bool) -> Mount:
        if not 0 <= ra < 24 or not -90 <= dec <= 90:
            raise ValueError(f"coordinates out of range: RA {ra} h, Dec {dec}°")
        mount = self.mount()
        if mount.parked:
            raise ValueError(f"{mount.name} is parked: unpark it first")
        self._require_site_and_time()
        jnow = j2000_to_jnow(ra, dec, self._clock.now()) if frame == "j2000" else None
        self._check_horizon(jnow.ra if jnow else ra, jnow.dec if jnow else dec, force)
        self._check_sun(jnow.ra if jnow else ra, jnow.dec if jnow else dec)
        return mount

    async def _goto(
        self,
        context: JobContext,
        mount: Mount,
        ra: float,
        dec: float,
        frame: Frame,
        *,
        body_rate: bool = False,
    ) -> Coordinates:
        if not body_rate:
            await self._restore_rate(mount)
        # Converted when the slew starts: a job may start it a while after the check.
        target = j2000_to_jnow(ra, dec, self._clock.now()) if frame == "j2000" else None
        to = target or Coordinates(ra, dec)
        context.progress(None, f"slewing to RA {_hms(ra)}, Dec {_dms(dec)}")
        await self._slew(mount, mount.goto(to.ra, to.dec))
        return to

    def _check_holder(self, job: str | None) -> None:
        """Refuse when the mount is held, by anyone but ``job`` when given."""
        if job is None:
            self._jobs.check_free([RESOURCE])
        elif self._jobs.holder(RESOURCE) != job:
            raise RuntimeError(f"job {job} does not hold the mount")

    def _ready_to_slew(self) -> Mount:
        mount = self.mount()
        if mount.parked:
            raise ValueError(f"{mount.name} is parked: unpark it first")
        self._jobs.check_free([RESOURCE])
        return mount

    async def _slew(self, mount: Mount, motion: Coroutine[Any, Any, None]) -> None:
        """Run a slew; if the job is cancelled, abort the motion before giving up."""
        self.not_stopped = None
        try:
            await motion
        except asyncio.CancelledError:
            # Both shields: a sequence's step is cancelled by an anyio scope, which insists
            # until the task ends; a job by its task, which anyio's own does not stop.
            with anyio.CancelScope(shield=True):
                try:
                    await asyncio.shield(self._abort(mount))
                except (DeviceError, ConnectionError) as e:
                    log.error("%s: abort after cancelling failed: %s", mount.name, e)
            raise

    async def _abort(self, mount: Mount) -> None:
        """Stop the mount. ``not_stopped`` until it confirms it, even if nobody waits."""
        self.not_stopped = f"{mount.name} has not confirmed that it stopped"
        try:
            await mount.abort()
        except (DeviceError, ConnectionError) as e:
            self.not_stopped = str(e) or type(e).__name__
            raise
        self.not_stopped = None

    def _check_horizon(self, ra: float, dec: float, force: bool) -> None:
        site = self._site()
        if force or site is None or not self._clock.known:
            return
        altitude = jnow_to_horizontal(ra, dec, site, self._clock.now()).alt
        if altitude < HORIZON:
            raise PointingError(
                f"the target is {-altitude:.1f}° below the horizon; force the go to to slew anyway"
            )

    def _check_sun(self, ra: float, dec: float) -> None:
        site = self._site()
        if site is None or not self._clock.known or self.sun_acknowledged:
            return
        away = near_sun(Coordinates(ra, dec), site, self._clock.now())
        if away is not None:
            raise SunWarningError(
                f"the target is {away:.0f}° from the Sun, near the Sun: read and acknowledge "
                "the Sun's warning first"
            )

    def _utc_offset(self, when: datetime) -> float:
        """Hours the mount's local time is ahead of UTC: the active site's time zone's
        (ADR 0052), else the client's."""
        site = self._sites.active
        if site is not None:
            try:
                offset = when.astimezone(ZoneInfo(site.resolved_zone)).utcoffset()
            except (ZoneInfoNotFoundError, ValueError):
                offset = None
            if offset is not None:
                return offset.total_seconds() / 3600
        return self._clock.utc_offset or 0.0

    def _local_date(self, when: datetime) -> date:
        site = self._site()
        return local_date(site.longitude if site is not None else 0.0, when)

    async def _restore_rate(self, mount: Mount) -> None:
        """Put back the rate a body's replaced; a failure is only logged, so a go to (a
        meridian flip, say) does not fail for it."""
        rate, self._body_rate = self._body_rate, None
        if rate is None or rate == mount.track_mode:
            return
        log.info("%s: tracking at the %s rate again", mount.name, rate)
        try:
            await mount.set_track_mode(rate)
        except (DeviceError, ConnectionError, ValueError) as e:
            log.error("%s: could not track at the %s rate again: %s", mount.name, rate, e)

    def _site(self) -> Location | None:
        """Where the rig is: the active site, or else the mount's."""
        location = self._sites.location()
        if location is not None:
            return location
        if self._device is None or self._client is None:
            return None
        return Mount(self._client, self._device).location

    # -- internals: state -------------------------------------------------

    def _on_client(self, client: IndiClient | None) -> None:
        self._remove_listener()
        self._remove_listener = lambda: None
        self._client = client
        if client is not None:
            self._remove_listener = client.add_listener(self._on_event)
        self._refresh()

    def _refresh(self) -> None:
        """Follow the mount role as the equipment connects and disconnects."""
        name = self._equipment.ready_device(Role.MOUNT) if self._client is not None else None
        if name == self._device:
            self._publish()
            return
        self._device = name
        self._published = None
        self._body_rate = None  # another mount, or the same one connected again
        self._site_sent = False
        self._time_sent = False
        if name is None:
            self._store.set(ROOT, None)
            return
        self._publish()
        self._to_unpark = self._equipment.take_unpark()
        self._background(self._on_ready())

    async def _on_ready(self) -> None:
        mount = self.mount()
        if mount.motion.moving and self._mover is None:
            # Left moving by a nocsd that stopped mid-move, or by another client.
            log.warning("%s was moving with nobody at a pad: stopping it", mount.name)
            try:
                await mount.stop()
            except (DeviceError, ConnectionError) as e:
                log.error("%s: stop failed (%s); aborting", mount.name, e)
                try:
                    await mount.abort()
                except (DeviceError, ConnectionError) as e2:
                    log.critical("%s may still be moving: %s", mount.name, e2)
        await self._send_site_and_time()
        if self._to_unpark:
            await self._unpark_connected(mount)

    async def _unpark_connected(self, mount: Mount) -> None:
        """Unpark a mount the owner just connected, if it is parked; a failure is only logged."""
        try:
            if not await self._defined(mount, "TELESCOPE_PARK"):
                return
            try:
                await mount.client.wait_for(lambda _: mount.parked, PARKED_WAIT)
            except TimeoutError:
                return
            if not self._to_unpark:
                return  # the owner parked it meanwhile
            await self.unpark()
            log.info("%s was parked: unparked on connecting", mount.name)
        except (DeviceError, ConnectionError, MountNotReadyError, ResourceBusyError) as e:
            log.warning("could not unpark %s on connecting: %s", mount.name, e)

    def _on_site(self) -> None:
        """The active site changed: the mount gets it. While someone moves it at a pad (a
        job holding it cannot happen: the sites refuse then), it gets none, and go to waits
        until it gets one (``PUT /api/mount/site``, or when it next becomes ready)."""
        self._publish()
        if self._device is not None:
            self._background(self._resend_site())

    async def _resend_site(self) -> None:
        try:
            await self.send_site()
        except (ResourceBusyError, MountNotReadyError, PointingError, DeviceError) as e:
            log.info("the mount keeps its site for now: %s", e)
            self._site_sent = False
            self._publish()

    def _on_clock(self) -> None:
        self._publish()
        if self._device is not None and not self._time_sent:
            self._background(self._send_site_and_time())

    async def _send_site_and_time(self) -> None:
        """Site first, then time (the order EKOS uses); failures are only logged."""
        try:
            if not self._site_sent:
                await self._send_site()
            if self._clock.known and not self._time_sent:
                await self.send_time()
        except (DeviceError, ConnectionError, MountNotReadyError, PointingError) as e:
            log.warning("could not send the mount its site and time: %s", e)

    def _on_event(self, event: IndiEvent) -> None:
        match event:
            case PropertyUpdated(property=prop) | PropertyDefined(property=prop) if (
                prop.device == self._device and prop.name in _WATCHED
            ):
                self._publish()
                for changed in self._changes:
                    changed.set()
            case _:
                pass

    def _publish(self) -> None:
        if self._device is None or self._client is None:
            return
        try:
            summary = self._summary(Mount(self._client, self._device))
        except (DeviceError, KeyError, TypeError) as e:
            log.debug("mount not publishable yet: %s", e)
            return
        previous = self._published
        if previous is None:
            self._store.set(ROOT, summary)
        else:
            changed = {k: v for k, v in summary.items() if previous.get(k) != v}
            if not changed:
                return
            with self._store.transaction():
                for key, value in changed.items():
                    self._store.set((*ROOT, key), value)
        self._published = summary

    def _summary(self, mount: Mount) -> dict[str, Json]:
        now = self._clock.now()
        position = mount.coordinates
        j2000 = jnow_to_j2000(position.ra, position.dec, now)
        horizontal = mount.horizontal
        site = self._site()
        if horizontal is None and site is not None and self._clock.known:
            horizontal = jnow_to_horizontal(position.ra, position.dec, site, now)
        motion = mount.motion
        mount_site = mount.location
        mount_time = mount.time
        altitude = mount.altitude_limits
        meridian = mount.meridian_limits
        return {
            "device": mount.name,
            "ra": position.ra,
            "dec": position.dec,
            "ra_j2000": j2000.ra,
            "dec_j2000": j2000.dec,
            "alt": horizontal.alt if horizontal else None,
            "az": horizontal.az if horizontal else None,
            "slewing": mount.slewing,
            "tracking": mount.tracking,
            "track_mode": mount.track_mode,
            "track_modes": list[Json](mount.track_modes),
            "parked": mount.parked,
            "parking": mount.parking,
            "can_park": mount.can_park,
            "can_home": mount.can_home,
            "homing": mount.homing,
            "pier_side": mount.pier_side.value,
            "moving": {
                "ns": motion.ns.value if motion.ns else None,
                "we": motion.we.value if motion.we else None,
            },
            "moved_by": self._mover.client if self._mover is not None else None,
            "slew_rate": mount.slew_rate,
            "slew_rates": list[Json](mount.slew_rates),
            "slew_rate_labels": list[Json](mount.slew_rate_labels),
            "time": mount_time.isoformat(timespec="seconds") if mount_time else None,
            "site": (
                {
                    "latitude": mount_site.latitude,
                    "longitude": mount_site.longitude,
                    "elevation": mount_site.elevation,
                }
                if mount_site
                else None
            ),
            "site_check": self._site_check(mount_site),
            "site_sent": self._site_sent,
            "time_sent": self._time_sent,
            "sun_acknowledged": self.sun_acknowledged,
            "limits": {
                "altitude": (
                    {"enabled": altitude.enabled, "lower": altitude.lower, "upper": altitude.upper}
                    if altitude
                    else None
                ),
                "meridian": (
                    {"flip": meridian.flip, "limit": meridian.limit} if meridian else None
                ),
            },
        }

    def _site_check(self, mount_site: Location | None) -> str:
        site = self._sites.active
        if site is None:
            return "no_site"
        if mount_site is None:
            return "unknown"
        longitude = abs((site.longitude - mount_site.longitude + 180) % 360 - 180)
        if abs(site.latitude - mount_site.latitude) > SITE_TOLERANCE or (
            longitude > SITE_TOLERANCE
        ):
            return "different"
        return "same"

    def _background(self, coro: Coroutine[Any, Any, object]) -> None:
        task: asyncio.Task[object] = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)  # keep a reference until it is done
        task.add_done_callback(self._tasks.discard)


def _location(site: Site) -> Location:
    return Location(site.latitude, site.longitude, site.elevation)


def _hms(hours: float) -> str:
    total = round(hours * 3600)
    return f"{total // 3600:02d}h{total // 60 % 60:02d}m{total % 60:02d}s"


def _dms(degrees: float) -> str:
    total = round(abs(degrees) * 3600)
    sign = "-" if degrees < 0 else "+"
    return f"{sign}{total // 3600:02d}°{total // 60 % 60:02d}'{total % 60:02d}\""
