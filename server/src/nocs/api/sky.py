"""Tonight's sky at the active site: the almanac and targets' visibility."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Annotated, Literal, overload

import anyio.to_thread
import numpy as np
from fastapi import APIRouter, HTTPException, Query, Request, status

from nocs.api.auth import identity
from nocs.api.schemas import (
    Almanac,
    MoonNight,
    PointedBody,
    SkyMatch,
    SkyPointing,
    SkyVisibility,
    TargetVisibility,
    TimeInterval,
)
from nocs.api.targets import catalog_object
from nocs.clock import Clock
from nocs.devices import Coordinates, Location
from nocs.mount.coords import jnow_to_j2000
from nocs.sites import Site
from nocs.sky import (
    Floats,
    Interval,
    Night,
    Target,
    horizon_altitude,
    night,
    tonight,
    visibility,
)
from nocs.sky.bodies import Body, position, separation
from nocs.sky.ephemeris import illumination, sky
from nocs.targets import bundled_catalog, loaded_catalog
from nocs.targets.catalog import separation as catalog_separation
from nocs.targets.text import fold

MAX_TARGETS = 50
MAX_POINTED = 5
FOLLOWED_REACH = 5.0
"""Degrees beyond the frame a body the mount follows at its rate may be: the finder
centres a disc by its brightness without a sync, leaving the coordinates a degree or
two off; a rate set by hand and left after a go to elsewhere names nothing."""
BODY = "body:"
"""Before a body's name, where a target is asked for."""
SEARCHED = 200
"""Catalog matches looked at for the ones above the horizon."""

BODY_NAMES: dict[Body, tuple[str, ...]] = {
    Body.SUN: ("sun", "sol"),
    Body.MOON: ("moon", "luna"),
    Body.MERCURY: ("mercury", "mercurio"),
    Body.VENUS: ("venus",),
    Body.MARS: ("mars", "marte"),
    Body.JUPITER: ("jupiter",),
    Body.SATURN: ("saturn", "saturno"),
    Body.URANUS: ("uranus", "urano"),
    Body.NEPTUNE: ("neptune", "neptuno"),
}
"""What a search finds the Sun, the Moon and the planets by, in the app's languages
(folded)."""

type Resolver = Callable[[str], Target | None]
"""Finds a target by name (e.g. a catalog id), or None if there is none."""


def sky_router(
    site: Callable[[], Site | None],
    clock: Callable[[], Clock],
    resolve: Resolver | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/sky")

    async def night_at(day: date | None) -> tuple[Site, Night]:
        where = site()
        if where is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "no site is active: choose the site")
        location = Location(where.latitude, where.longitude, where.elevation)
        day = day or tonight(location, clock().now())
        return where, await anyio.to_thread.run_sync(night, location, day)

    @router.get("/tonight")
    async def almanac(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        date: Annotated[date | None, Query(description="The night's first date.")] = None,
    ) -> Almanac:
        where, n = await night_at(_checked(date))
        moon = n.sky.moon
        return Almanac(
            night=n.date.isoformat(),
            site=where if identity(request).role == "owner" else None,
            start=_iso(n.span.start),
            end=_iso(n.span.end),
            sunset=_iso(n.sunset),
            sunrise=_iso(n.sunrise),
            civil=_interval(n.twilights["civil"]),
            nautical=_interval(n.twilights["nautical"]),
            astronomical=_interval(n.twilights["astronomical"]),
            darkness=n.darkness,
            dark=_interval(n.dark),
            dark_moonless=[_span(i) for i in n.dark_moonless],
            sun_lowest=_iso(n.lowest[0]),
            sun_lowest_altitude=round(n.lowest[1], 2),
            times=[_iso(float(t)) for t in n.sky.times],
            sun_altitude=_rounded(n.sky.sun.alt),
            moon=MoonNight(
                rise=_iso(n.moon.rise),
                set=_iso(n.moon.set),
                up=[_span(i) for i in n.moon.up],
                fraction=round(n.moon.fraction, 3),
                phase=round(n.moon.phase, 1),
                altitude=_rounded(n.apparent(moon.alt)),
                azimuth=_rounded(moon.az),
            ),
        )

    @router.get("/pointing")
    async def pointing(  # pyright: ignore[reportUnusedFunction]
        ra: Annotated[float, Query(ge=0, lt=24, description="J2000, hours.")],
        dec: Annotated[float, Query(ge=-90, le=90, description="J2000, degrees.")],
        radius: Annotated[float, Query(gt=0, le=10, description="Degrees.")],
        follows: Annotated[
            Literal["sun", "moon"] | None,
            Query(
                description="The body the mount tracks at its rate (solar, lunar): in the "
                "frame when within some degrees of it, which a disc centred by its "
                "brightness leaves the coordinates off."
            ),
        ] = None,
    ) -> SkyPointing:
        """What a frame around a point shows: the Sun, the Moon or a planet, and catalog
        objects (Tonight's "Pointing" card and the Visitors view: what the mount points
        at)."""
        where, now = site(), clock().now()

        def find() -> SkyPointing:
            catalog = loaded_catalog() or bundled_catalog()
            near = catalog.near(ra, dec, radius)
            near.sort(key=lambda t: catalog_separation(ra, dec, t.ra, t.dec))
            followed = None if follows is None else Body(follows)
            found = None if where is None else _body_at(where, now, ra, dec, radius, followed)
            body = None
            if found is not None:
                body, away = found
                # A planet in a corner of a wide field is not what it is of: the
                # catalog object nearer the centre is.
                if body.name not in ("sun", "moon") and near:
                    nearest = near[0]
                    if catalog_separation(ra, dec, nearest.ra, nearest.dec) < away:
                        body = None
            return SkyPointing(body=body, objects=[catalog_object(t) for t in near[:MAX_POINTED]])

        return await anyio.to_thread.run_sync(find)

    @router.get("/search")
    async def search_up(  # pyright: ignore[reportUnusedFunction]
        q: Annotated[str, Query(min_length=1, max_length=100)],
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
    ) -> list[SkyMatch]:
        """Objects matching ``q`` that are above the horizon at the active site now, the Sun
        and the Moon among them, best match first (Explore's go to, ADR 0054)."""
        where = site()
        if where is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "no site is active: choose the site")
        now = clock().now()
        location = Location(where.latitude, where.longitude, where.elevation)
        return await anyio.to_thread.run_sync(lambda: _search_up(q, limit, location, now))

    @router.get("/visibility")
    async def target_visibility(  # pyright: ignore[reportUnusedFunction]
        target: Annotated[
            list[str],
            Query(
                min_length=1,
                max_length=MAX_TARGETS,
                description='"RA,Dec" (J2000 hours and degrees, e.g. "0.88,-72.8") '
                "or a catalog id (NGC 292), or body:saturn for the Moon or a planet, where it "
                "is in the middle of that night.",
            ),
        ],
        date: Annotated[date | None, Query(description="The night's first date.")] = None,
        min_altitude: Annotated[float, Query(ge=-10, le=90)] = 30.0,
    ) -> SkyVisibility:
        # The first catalog lookup loads the catalog (0.36 s on the Pi 5).
        fixed = await anyio.to_thread.run_sync(
            lambda: [None if t.startswith(BODY) else _target(t, resolve) for t in target]
        )
        where, n = await night_at(_checked(date))
        middle = datetime.fromtimestamp(float(n.sky.times[len(n.sky.times) // 2]), UTC)
        location = Location(where.latitude, where.longitude, where.elevation)
        targets = [
            t if t is not None else _body_target(name, location, middle)
            for name, t in zip(target, fixed, strict=True)
        ]
        results = await anyio.to_thread.run_sync(
            lambda: visibility(n, targets, min_altitude=min_altitude, horizon=where.horizon)
        )
        return SkyVisibility(
            night=n.date.isoformat(),
            min_altitude=min_altitude,
            darkness=n.darkness,
            dark=_interval(n.dark),
            times=[_iso(float(t)) for t in n.sky.times],
            targets=[
                TargetVisibility(
                    target=name,
                    ra=t.ra,
                    dec=t.dec,
                    altitude=_rounded(v.altitude),
                    azimuth=_rounded(v.azimuth),
                    horizon=_rounded(horizon_altitude(where.horizon, v.azimuth)),
                    transit=_iso(v.transit),
                    transit_altitude=round(v.transit_altitude, 2),
                    above_minimum=round(v.above_minimum),
                    above_horizon=round(v.above_horizon),
                    windows=[_span(w) for w in v.windows],
                    best=_interval(v.best),
                    observable=round(v.observable),
                    moon_separation=round(v.moon_separation, 1),
                    moon_separation_min=None
                    if v.moon_separation_min is None
                    else round(v.moon_separation_min, 1),
                )
                for name, t, v in zip(target, targets, results, strict=True)
            ],
        )

    return router


def _body_target(text: str, site: Location, when: datetime) -> Target:
    """``"body:saturn"``: where it is at ``when``, near enough for that night's curve."""
    try:
        body = Body(text.removeprefix(BODY))
    except ValueError as e:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"{text!r} is not the Moon or a planet"
        ) from e
    jnow = position(body, site, when).jnow
    at = jnow_to_j2000(jnow.ra, jnow.dec, when)
    return Target(at.ra, at.dec)


def _target(text: str, resolve: Resolver | None) -> Target:
    """``"RA,Dec"``, or a name the resolver knows."""
    parts = text.split(",")
    if len(parts) == 2:
        try:
            ra, dec = float(parts[0]), float(parts[1])
        except ValueError:
            pass
        else:
            if not (0 <= ra < 24 and -90 <= dec <= 90):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"{text!r}: RA is 0..24 h and Dec -90..90°",
                )
            return Target(ra, dec)
    found = resolve(text) if resolve is not None else None
    if found is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{text!r} is not RA,Dec (J2000 hours and degrees)"
            + (" nor a known object" if resolve is not None else ""),
        )
    return found


def _checked(day: date | None) -> date | None:
    """ERFA's leap seconds and models are good for these years."""
    if day is not None and not 1960 <= day.year <= 2100:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "the date is out of range")
    return day


@overload
def _iso(t: float) -> str: ...
@overload
def _iso(t: float | None) -> str | None: ...
def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(round(t), UTC).isoformat(timespec="seconds")


def _span(i: Interval) -> TimeInterval:
    return TimeInterval(start=_iso(i.start), end=_iso(i.end))


def _interval(i: Interval | None) -> TimeInterval | None:
    return _span(i) if i is not None else None


def _rounded(values: Floats) -> list[float]:
    return [round(v, 1) for v in values.tolist()]


def _search_up(query: str, limit: int, site: Location, now: datetime) -> list[SkyMatch]:
    """``search_up``'s work, off the event loop (the catalog, ERFA)."""
    found: list[SkyMatch] = []
    words = fold(query)
    for body, names in BODY_NAMES.items():
        # Two letters at least: "m" is for Messier, not the Moon.
        if len(words) >= 2 and any(name.startswith(words) for name in names):
            seen = position(body, site, now)
            # Judged on the altitude as reported: 0.004° rounds to 0.0, not up.
            if (altitude := round(seen.alt, 2)) > 0:
                found.append(
                    SkyMatch(
                        object=None,
                        body=body.value,
                        matched=body.value,
                        frame="jnow",
                        ra=seen.jnow.ra,
                        dec=seen.jnow.dec,
                        altitude=altitude,
                        azimuth=round(seen.az, 2),
                    )
                )
    matches = (loaded_catalog() or bundled_catalog()).search(query, SEARCHED)
    if matches:
        chart = sky(site, [now.timestamp()])
        ras = np.array([[m.target.ra] for m in matches])
        decs = np.array([[m.target.dec] for m in matches])
        seen = chart.star(ras, decs)
        for match, alt, az in zip(matches, seen.alt[:, 0], seen.az[:, 0], strict=True):
            if len(found) >= limit:
                break
            if (altitude := round(float(alt), 2)) > 0:
                found.append(
                    SkyMatch(
                        object=catalog_object(match.target),
                        body=None,
                        matched=match.matched,
                        frame="j2000",
                        ra=match.target.ra,
                        dec=match.target.dec,
                        altitude=altitude,
                        azimuth=round(float(az), 2),
                    )
                )
    return found[:limit]


def _body_at(
    where: Site, now: datetime, ra: float, dec: float, radius: float, follows: Body | None
) -> tuple[PointedBody, float] | None:
    """The first body whose disc reaches within ``radius`` of a J2000 point (the Sun,
    the Moon, then the planets), or ``follows`` within ``FOLLOWED_REACH`` more, with its
    distance from the point (degrees)."""
    location = Location(where.latitude, where.longitude, where.elevation)
    point = Coordinates(ra, dec)
    for body in (follows,) if follows is not None else tuple(Body):
        seen = position(body, location, now)
        j2000 = jnow_to_j2000(seen.jnow.ra, seen.jnow.dec, now)
        away = separation(j2000, point)
        reach = radius + seen.semidiameter + (FOLLOWED_REACH if follows is not None else 0)
        if away > reach:
            continue
        lit = None
        if body is Body.MOON:
            chart = sky(location, [now.timestamp()])
            lit = round(float(illumination(chart.sun.geocentric, chart.moon.geocentric)[0][0]), 3)
        facts = PointedBody(
            name=body.value,
            diameter=round(seen.semidiameter * 7200, 1),
            distance=round(seen.distance),
            illuminated=lit,
        )
        return facts, away
    return None
