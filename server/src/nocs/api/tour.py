"""The nights' lists and the eyepiece's place (``tour`` and ``eyepiece`` in the state).

``go`` is the one tap: whatever the telescope was doing for a list gives way to the new
target. A list that stacks runs as the sequence ``tour`` (paused through
``/api/sequence``); one for the eyepiece is a ``center`` or ``find`` job for each target.
``stop`` ends either.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

import anyio
from fastapi import APIRouter, HTTPException, Response, status

from nocs.api.finder import finder_errors
from nocs.api.schemas import EyepieceMarkRequest, JobStarted, TourGoRequest
from nocs.api.sequences import sequence_errors
from nocs.api.solver import solver_errors
from nocs.devices import Coordinates, Location
from nocs.finder import FinderOptions, FinderService
from nocs.jobs import JobManager
from nocs.mount.coords import jnow_to_j2000
from nocs.mount.service import MountNotReadyError, MountService
from nocs.pointing import CenteringService, CenterOptions
from nocs.pointing.eyepiece import EyepieceService
from nocs.sequence.service import SequenceService
from nocs.sky.bodies import Body, position
from nocs.tour import NightList, TourService, TourTarget, expand

GIVES_WAY = ("loop", "center", "find", "goto", "solve", "eyepiece")
"""Jobs a tap ends: Explore's loop, and any go to, centring, solve or eyepiece measurement
under way."""
GIVE_WAY_TIME = 35.0
"""Seconds they get to end: a mount may take 30 to confirm that it stopped."""


def tour_router(
    tours: Callable[[], TourService],
    sequences: Callable[[], SequenceService],
    centering: Callable[[], CenteringService],
    finder: Callable[[], FinderService],
    mount: Callable[[], MountService],
    eyepiece: Callable[[], EyepieceService],
    jobs: Callable[[], JobManager],
    site: Callable[[], Location | None],
) -> APIRouter:
    router = APIRouter(prefix="/api")
    turn = anyio.Lock()
    """One tap at a time, in order: the last one is where the telescope goes."""

    @router.put("/tours/{list_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def put(list_id: str, body: NightList) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Keep a night's list; when each target was visited stays the server's."""
        if body.id != list_id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "the ids differ")
        before = tours().get(list_id)
        current = tours().current
        followed = current is not None and current[0].id == list_id
        if followed and before is not None and before.mode != body.mode:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "the telescope follows this list: stop it first"
            )
        if followed and current is not None and body.target(current[1].id) is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "the telescope is on that target: stop it first"
            )
        await _kept(tours().put(body))
        now = tours().current
        if (
            current is not None
            and followed
            # Another tap meanwhile goes to its own target already.
            and now is not None
            and (now[0].id, now[1].id) == (list_id, current[1].id)
            and body.mode == "stack"
            and _taken_as(current[1]) != _taken_as(body.target(current[1].id))
        ):
            _take_again()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    def _take_again() -> None:
        """The target the run is on was edited: at once, even while it waits to try what
        failed again; a paused run stays paused."""
        if sequences().takes_taps:
            sequences().look_again(resume=False)

    @router.delete("/tours/{list_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete(list_id: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        current = tours().current
        if current is not None and current[0].id == list_id:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "the telescope follows this list: stop it first"
            )
        try:
            await _kept(tours().delete(list_id))
        except KeyError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no list {list_id!r}") from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/tours/{list_id}/go", status_code=status.HTTP_202_ACCEPTED)
    async def go(list_id: str, body: TourGoRequest) -> JobStarted:  # pyright: ignore[reportUnusedFunction]
        """Go to a target of the list now, leaving the one before, and stack it or leave it
        in the eyepiece as the list says."""
        async with turn:
            return await _go(list_id, body)

    async def _go(list_id: str, body: TourGoRequest) -> JobStarted:
        try:
            night, target = tours().find(list_id, body.target)
        except KeyError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no target {body.target!r}") from e
        if sequences().active and not sequences().running_tour:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "a sequence or the plan is running: stop it first"
            )
        at = _where(target)
        with solver_errors():
            if mount().mount().parked:
                await mount().unpark()
            # Refused before anything stops: the target before goes on.
            mount().check_goto(at.ra, at.dec)
        if night.mode == "stack":
            return await _stack(night, target)
        return await _to_eyepiece(night, target, at)

    async def _stack(night: NightList, target: TourTarget) -> JobStarted:
        service = sequences()
        following = tours().current
        if service.takes_taps and following is not None and following[0].id == night.id:
            async with _selected(night, target):
                with sequence_errors():
                    return JobStarted(job=service.look_again())
        if service.running_tour:
            await _end_run()
        await _give_way()
        async with _selected(night, target):
            with sequence_errors():
                await service.take_over_guiding()
                return JobStarted(job=service.start_tour(expand(night)))

    @asynccontextmanager
    async def _selected(night: NightList, target: TourTarget) -> AsyncGenerator[None]:
        """The target is the current one, unless going there is refused."""
        undo = await _kept(tours().select(night.id, target.id))
        try:
            yield
        except BaseException:
            with anyio.CancelScope(shield=True):
                await undo()
            raise

    async def _to_eyepiece(night: NightList, target: TourTarget, at: Coordinates) -> JobStarted:
        if sequences().running_tour:
            await _end_run()
        sequences().forget_interrupted_tour()
        await _give_way()
        with sequence_errors():
            await sequences().take_over_guiding()
        async with _selected(night, target):
            if target.body == "moon":
                with finder_errors():
                    job = finder().start(FinderOptions(Body.MOON))
            else:
                with solver_errors():
                    job = centering().start(at.ra, at.dec, CenterOptions())
            tours().goes_in(job)
        return JobStarted(job=job)

    async def _end_run() -> None:
        if sequences().takes_taps:  # else it ends already, keeping what it has
            with sequence_errors():
                sequences().stop(run_end=False, now=True)
        with anyio.move_on_after(GIVE_WAY_TIME * 2):  # its stack is saved first
            for job in jobs().running(("sequence",)):
                await jobs().wait(job)
        if sequences().active:
            raise HTTPException(status.HTTP_409_CONFLICT, "the list before is still ending")

    async def _give_way() -> list[str]:
        """The jobs that outlive their time: they still hold the mount or the camera, which
        whatever wants them next is refused for."""
        ending = [job for job in jobs().running(GIVES_WAY) if jobs().cancel(job)]
        with anyio.move_on_after(GIVE_WAY_TIME):
            for job in ending:
                await jobs().wait(job)
        still = jobs().running(GIVES_WAY)
        return [job for job in ending if job in still]

    def _where(target: TourTarget) -> Coordinates:
        """The target's J2000 coordinates, a planet's as of now."""
        if target.body is None:
            assert target.ra is not None
            assert target.dec is not None
            return Coordinates(target.ra, target.dec)
        return _body(Body(target.body))

    def _body(body: Body) -> Coordinates:
        place = site()
        if place is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "the site is unknown: choose the site"
            )
        now = tours().now()
        jnow = position(body, place, now).jnow
        return jnow_to_j2000(jnow.ra, jnow.dec, now)

    @router.post("/tour/stop", status_code=status.HTTP_204_NO_CONTENT)
    async def stop() -> Response:  # pyright: ignore[reportUnusedFunction]
        """Follow the list no more: the stack is saved, or the way to the target ends where
        the telescope is. The mount goes on tracking, unless a slew was cut short: it may
        not track then. Refused while the mount does not confirm that it stopped, unless it
        is not connected any more: there is nothing to ask then."""
        async with turn:
            current = tours().current
            sequences().forget_interrupted_tour()
            moving: list[str] = []
            if sequences().running_tour:
                await _end_run()
            elif current is not None and current[0].mode == "eyepiece":
                moving = await _give_way()
            await _stopped(moving)
            await tours().clear()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    async def _stopped(moving: list[str]) -> None:
        if moving:
            raise HTTPException(
                status.HTTP_504_GATEWAY_TIMEOUT,
                "the mount does not confirm that it stopped: look at it, and stop it again",
            )
        if mount().not_stopped is not None:
            with solver_errors(), contextlib.suppress(MountNotReadyError):
                await mount().abort()

    @router.post("/eyepiece", status_code=status.HTTP_202_ACCEPTED)
    async def mark(body: EyepieceMarkRequest) -> JobStarted:  # pyright: ignore[reportUnusedFunction]
        """The object is in the middle of the eyepiece now: remember where the camera sees
        it, and centre there from now on."""
        async with turn:
            await _give_way()
            with solver_errors():
                if body.body is not None:
                    return JobStarted(job=eyepiece().mark(body.name, body=Body(body.body)))
                assert body.ra is not None
                assert body.dec is not None
                return JobStarted(job=eyepiece().mark(body.name, at=Coordinates(body.ra, body.dec)))

    @router.delete("/eyepiece", status_code=status.HTTP_204_NO_CONTENT)
    async def forget() -> Response:  # pyright: ignore[reportUnusedFunction]
        """Centre targets in the camera's frame again."""
        await _kept(eyepiece().forget())
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router


def _taken_as(target: TourTarget | None) -> object:
    """What of a target a run takes: a change starts it again."""
    if target is None:
        return None
    return target.model_dump(exclude={"visited", "name", "object"})


async def _kept[T](saving: Awaitable[T]) -> T:
    try:
        return await saving
    except OSError as e:
        raise HTTPException(
            status.HTTP_507_INSUFFICIENT_STORAGE, f"cannot write the lists: {e}"
        ) from e
