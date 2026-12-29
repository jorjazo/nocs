"""The eyepiece's place in the main camera's frame, for a telescope one looks through
that is pointed with a camera on a guide scope.

The two never point quite alike, but the difference hardly changes: ``mark`` is asked
with an object in the middle of the eyepiece (brought there with NOCS's pad or the
mount's own hand controller, it does not matter), takes a frame and keeps where in it the
object is. From then on go and centre puts targets there instead of in the frame's
centre (``CenterOptions.point``, and the finder for the Sun and the Moon), and syncs tell
the mount what the eyepiece sees. Marking again replaces it: flexure and a mirror that shifts move
it a little through the night.

The place is kept as fractions of the frame's width and height, which binning does not
change, one per equipment profile, in ``<config dir>/eyepiece.json`` and in the state
under ``("eyepiece",)``::

    {<profile id>: {x, y, target, offset, marked}}
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Protocol

import anyio
from pydantic import BaseModel, ConfigDict, Field, RootModel, ValidationError

from nocs.clock import Clock
from nocs.devices import Coordinates, FrameType, Location
from nocs.equipment import Role
from nocs.equipment.profiles import set_aside, write_atomic
from nocs.imaging import Disc, Shot
from nocs.jobs import JobContext, JobManager
from nocs.mount.coords import jnow_to_j2000
from nocs.pointing.solve import PointingError, PointingService, SolveOptions, offset
from nocs.sky.bodies import Body, position
from nocs.state import Json, StateStore
from nocs.state import Path as StatePath

log = logging.getLogger(__name__)

ROOT: StatePath = ("eyepiece",)
FILE_NAME = "eyepiece.json"
CAMERA = Role.MAIN_CAMERA
MOON_EXPOSURE = 0.01
"""Seconds of the frame that shows where the Moon is: no star shows next to it."""


class EyepiecePlace(BaseModel):
    """Where the eyepiece looks in the main camera's frame."""

    model_config = ConfigDict(extra="forbid")

    x: float = Field(ge=0, le=1, description="Of the frame's width, from its first column.")
    y: float = Field(ge=0, le=1, description="Of the frame's height, from its first row.")
    target: str | None = Field(default=None, description="What was in the eyepiece.")
    offset: float | None = Field(
        default=None, description="Arcminutes from the frame's centre; None by the Moon."
    )
    marked: datetime


class _Places(RootModel[dict[str, EyepiecePlace]]):
    pass


class Frames(Protocol):
    async def take(
        self,
        context: JobContext,
        role: Role,
        seconds: float,
        frame_type: FrameType | None = None,
        label: str = "",
    ) -> Shot: ...
    async def disc(self, shot: Shot, radius: float) -> Disc: ...
    async def show(self, role: Role, shot: Shot) -> None: ...


class Mounts(Protocol):
    async def sync(
        self,
        ra: float,
        dec: float,
        when: datetime | None = None,
        *,
        job: str | None = None,
        check: bool = True,
    ) -> Coordinates: ...


class EyepieceService:
    def __init__(
        self,
        store: StateStore,
        jobs: JobManager,
        pointing: PointingService,
        frames: Frames,
        mount: Mounts,
        clock: Clock,
        config_dir: Path,
        *,
        profile: Callable[[], str | None],
        site: Callable[[], Location | None],
    ) -> None:
        self._store = store
        self._jobs = jobs
        self._pointing = pointing
        self._frames = frames
        self._mount = mount
        self._clock = clock
        self._path = config_dir / FILE_NAME
        self._profile = profile
        self._site = site
        self._places = self._load()
        self._publish()

    def point(self) -> tuple[float, float] | None:
        """The active profile's place for the eyepiece, for centring; ``None``: not marked."""
        place = self._places.get(self._profile() or "")
        return (place.x, place.y) if place is not None else None

    def mark(
        self,
        name: str | None = None,
        *,
        at: Coordinates | None = None,
        body: Body | None = None,
    ) -> str:
        """The object at ``at`` (J2000), or ``body``, is in the middle of the eyepiece now:
        find it in a frame, keep its place and sync the mount to it, in a job; returns the
        job id."""
        if (at is None) == (body is None):
            raise ValueError(
                "say what is in the eyepiece: its coordinates, or a planet or the Moon"
            )
        if body is Body.SUN:
            raise ValueError("the Sun cannot mark the eyepiece")
        if body is not None and self._site() is None:
            raise PointingError("the site is unknown: choose the site")
        profile = self._profile()
        if profile is None:
            raise PointingError("no equipment profile is active")
        if body is not Body.MOON:
            self._pointing.check(SolveOptions(), CAMERA)
        resources = self._pointing.resources(CAMERA)
        self._jobs.check_free(resources)

        async def job(context: JobContext) -> Json:
            if body is Body.MOON:
                place = await self._by_disc(context, name)
            else:
                place = await self._by_stars(context, name, at, body)
            await self._keep({**self._places, profile: place})
            log.info("the eyepiece looks at %.3f, %.3f of the frame", place.x, place.y)
            return place.model_dump(mode="json")

        return self._jobs.start("eyepiece", resources, job)

    async def forget(self) -> None:
        """Targets go to the frame's centre again with the active profile."""
        profile = self._profile()
        await self._keep({k: v for k, v in self._places.items() if k != profile})

    # -- internals ----------------------------------------------------------

    async def _by_stars(
        self, context: JobContext, name: str | None, at: Coordinates | None, body: Body | None
    ) -> EyepiecePlace:
        solved = await self._pointing.solve_frame(context, SolveOptions(), CAMERA)
        if at is None:
            assert body is not None
            at = self._body(body, solved.taken)
        solution = solved.result.solution
        away = offset(solution.ra, solution.dec, at.ra, at.dec).angle
        try:
            x, y = solution.place(at.ra, at.dec)
        except ValueError:
            x = y = -1.0
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise PointingError(
                f"{name or 'the object'} is not in the camera's frame, {away:.0f} arcminutes "
                "from its centre: is that what the eyepiece shows?"
            )
        await self._mount.sync(at.ra, at.dec, solved.taken, job=context.id, check=False)
        return EyepiecePlace(x=x, y=y, target=name, offset=round(away, 2), marked=self._clock.now())

    async def _by_disc(self, context: JobContext, name: str | None) -> EyepiecePlace:
        now = self._clock.now()
        site = self._site()
        width = self._store.get(("cameras", CAMERA.value, "field", "width"))
        if site is None or not isinstance(width, int | float) or width <= 0:
            raise PointingError("the camera's field or the site is unknown")
        radius = position(Body.MOON, site, now).semidiameter / width
        shot = await self._frames.take(context, CAMERA, MOON_EXPOSURE, FrameType.LIGHT)
        try:
            disc = await self._frames.disc(shot, radius)
        except BaseException:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(lambda: shot.path.unlink(missing_ok=True))
            raise
        await self._frames.show(CAMERA, shot)
        if not disc.found or disc.x is None or disc.y is None:
            raise PointingError("the Moon is not in the camera's frame")
        x, y = (disc.x + 0.5) / disc.width, (disc.y + 0.5) / disc.height
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise PointingError("the Moon's centre is not in the camera's frame")
        at = self._body(Body.MOON, now)
        await self._mount.sync(at.ra, at.dec, now, job=context.id, check=False)
        return EyepiecePlace(x=x, y=y, target=name, marked=self._clock.now())

    def _body(self, body: Body, when: datetime) -> Coordinates:
        site = self._site()
        if site is None:
            raise PointingError("the site is unknown: choose the site")
        jnow = position(body, site, when).jnow
        return jnow_to_j2000(jnow.ra, jnow.dec, when)

    def _load(self) -> dict[str, EyepiecePlace]:
        try:
            return _Places.model_validate_json(self._path.read_bytes()).root
        except FileNotFoundError:
            return {}
        except (OSError, ValidationError) as e:
            set_aside(self._path, e)
            return {}

    async def _keep(self, places: dict[str, EyepiecePlace]) -> None:
        """Written first: a place that cannot be kept is not used either."""
        data = _Places(places).model_dump_json(indent=2) + "\n"
        await anyio.to_thread.run_sync(write_atomic, self._path, data)
        self._places = places
        self._publish()

    def _publish(self) -> None:
        self._store.set(
            ROOT, {key: place.model_dump(mode="json") for key, place in self._places.items()}
        )
