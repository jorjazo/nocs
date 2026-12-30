"""Sequences for the API: their definitions, and the one that runs.

State under ``("sequence",)``::

    run:    the run in progress or the last one (``Runner.status``), or None
    events: its most recent events, oldest first: {time, kind, message, path, data}
    master: the run's latest master of a calibration group (``nocs.calibration.groups``)
    resuming: id of the sequence a restart interrupted, while the rig comes back, or None

While a run is active (anything but finished) Explore takes no frames, and a run does
not start while Explore takes them: the two views exclude each other. A run holds the
live stack on, so that each group of lights keeps its stack.

A run is a job of kind ``sequence`` that holds the main camera, the filter
wheel, the focuser and the mount until it ends. Pausing lends them back
(``JobManager.suspend``); resuming takes them again or is refused, naming what
holds them. The checkpoint goes to ``<data dir>/sequence/run.json`` after every
step and is removed when the run ends; the run and all its events go to the
catalog. When nocsd starts and finds a checkpoint, ``recover`` resumes the run.

The plan runs as the sequence ``plan`` (``start_plan``), kept with the others but
not listed with them, nor written through them; its schedule takes the targets from
the ``scheduler``. Stopping a plan never runs its end: only a plan that ends by itself
(dawn, every target done) parks and warms.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Protocol, cast

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

from nocs.clock import Clock
from nocs.equipment import Role
from nocs.jobs import JobContext, JobManager, ResourceBusyError
from nocs.sequence.model import Sequence, Template, needs_site
from nocs.sequence.rig import Parts, RigExecutor, take_back
from nocs.sequence.runner import (
    Checkpoint,
    CheckpointFile,
    Event,
    Outcome,
    Runner,
    RunState,
    Scheduler,
)
from nocs.sequence.sky import Place
from nocs.sequence.store import SequenceError, SequenceStore
from nocs.sequence.template import Estimate, estimate, expand
from nocs.state import Json, Path, StateStore
from nocs.storage import Session, SessionEvent

log = logging.getLogger(__name__)

ROOT: Path = ("sequence",)
RESOURCES = (
    Role.MAIN_CAMERA.value,
    Role.FILTER_WHEEL.value,
    Role.FOCUSER.value,
    Role.MOUNT.value,
)
EXPLORE_KINDS = ("loop", "expose")
"""Jobs of Explore's that keep a sequence from starting."""
KEEP_EVENTS = 50
MAX_RESTARTS = 3
"""Restarts of nocsd in one run after which it only runs *end* (ADR 0032)."""
RECOVERY_WAIT = 600.0
"""Seconds a restarted nocsd waits for the rig and the time before it only runs *end*."""
PLAN_ID = "plan"
"""The sequence the plan runs as (``nocs.plan``)."""
TOUR_ID = "tour"
"""The sequence a night's list runs as when it stacks (``nocs.tour``)."""
TOUR_RESUMES = timedelta(minutes=15)
"""A night's list goes on after a restart only when it was interrupted this recently: the
box switched off at the end of the night must not move the telescope the next time."""
OWNED = {PLAN_ID: "the plan", TOUR_ID: "the night's list"}
"""Sequences that are something else's: never listed, nor written through here."""


class SequenceBusyError(Exception):
    """A sequence runs, or none does, when the command needs the other."""


class SequenceFailedError(Exception):
    pass


class Recorder(Protocol):
    """Where runs and their events are kept: the catalog. Every method blocks."""

    def start_session(self, session: Session) -> int | None: ...
    def end_session(self, session_id: int, ended: str, outcome: str, error: str | None) -> None: ...
    def add_session_events(self, session_id: int, events: list[SessionEvent]) -> None: ...


class SequenceService:
    def __init__(
        self,
        store: StateStore,
        jobs: JobManager,
        definitions: SequenceStore,
        checkpoint: CheckpointFile,
        clock: Clock,
        parts: Callable[[], Parts],
        *,
        recorder: Recorder | None = None,
        profile: Callable[[], str | None] = lambda: None,
        place: Callable[[], Place | None] = lambda: None,
        scheduler: Scheduler | None = None,
        tour: Scheduler | None = None,
        tour_over: Callable[[bool, str | None], Awaitable[None]] | None = None,
    ) -> None:
        """``scheduler``: the plan's targets; ``tour``: the night's list's; ``tour_over``:
        called when the telescope stops following a list, because its run ended or
        another one starts (``True``: only if it is the one from before a restart), with
        why when it stopped by itself."""
        self._store = store
        self._jobs = jobs
        self._definitions = definitions
        self._checkpoint = checkpoint
        self._clock = clock
        self._parts = parts
        self._recorder = recorder
        self._profile = profile
        self._place = place
        schedulers = {PLAN_ID: scheduler, TOUR_ID: tour}
        self._tour_over = tour_over
        self._schedulers = {key: s for key, s in schedulers.items() if s is not None}
        self._runner: Runner | None = None
        self._job: str | None = None
        self._running: str | None = None
        """Id of the sequence the run belongs to."""
        self._dropped: str | None = None
        """The run the owner said not to resume, even if its file cannot be removed."""
        self._events: list[Json] = []
        self._record: MemoryObjectSendStream[Event] | None = None
        store.set(ROOT, {"run": None, "events": [], "master": None, "resuming": None})

    # -- definitions ----------------------------------------------------------------

    def all(self) -> dict[str, Sequence]:
        found = self._definitions.load_all()
        return {key: value for key, value in found.items() if key not in OWNED}

    def get(self, sequence_id: str) -> Sequence | None:
        if sequence_id in OWNED:
            return None
        return self._definitions.get(sequence_id)

    def put(self, sequence_id: str, sequence: Sequence) -> None:
        _not_the_plan(sequence_id)
        self._check_not_running(sequence_id)
        self._definitions.put(sequence_id, sequence)

    def put_template(self, sequence_id: str, template: Template) -> Sequence:
        """Build a sequence from a template and keep it under ``sequence_id``."""
        sequence = expand(template)
        self.put(sequence_id, sequence)
        return sequence

    def estimate(self, template: Template) -> Estimate:
        frame = None
        try:
            region = self._parts().capture.frame_region(Role.MAIN_CAMERA)
            frame = region.width, region.height
        except Exception as e:  # no camera, or not ready: no size on disk
            log.debug("no frame size for the estimate: %s", e)
        return estimate(template, frame=frame, place=self._place(), now=self._clock.now())

    def delete(self, sequence_id: str) -> bool:
        _not_the_plan(sequence_id)
        self._check_not_running(sequence_id)
        return self._definitions.delete(sequence_id)

    # -- running --------------------------------------------------------------------

    @property
    def active(self) -> bool:
        """A run holds the rig, or waits paused or on a prompt: Explore takes no frames."""
        return self._job is not None

    @property
    def running_plan(self) -> bool:
        return self._running == PLAN_ID

    @property
    def running_tour(self) -> bool:
        return self._running == TOUR_ID

    @property
    def takes_taps(self) -> bool:
        """The night's list runs and is not ending: another target may be tapped."""
        return self.running_tour and (self._runner is None or not self._runner.ending)

    def forget_interrupted_tour(self) -> None:
        """The list a restart interrupted is not to be resumed: the owner said otherwise."""
        if self._job is not None:
            return
        checkpoint = self._checkpoint.load()
        if checkpoint is not None and checkpoint.sequence == TOUR_ID:
            self._dropped = checkpoint.run
            self._clear_checkpoint()
            self._resuming(None)

    def start(self, sequence_id: str) -> str:
        """Run a sequence as a job; returns the job id."""
        sequence = self.get(sequence_id)
        if sequence is None:
            raise KeyError(sequence_id)
        return self._start_checked(sequence_id, sequence)

    def start_plan(self, sequence: Sequence) -> str:
        """Run the plan (its sequence, from ``nocs.plan.expand``) as a job."""
        return self._start_owned(PLAN_ID, sequence)

    def start_tour(self, sequence: Sequence) -> str:
        """Run a night's list (its sequence, from ``nocs.tour.expand``) as a job."""
        return self._start_owned(TOUR_ID, sequence)

    def look_again(self, *, resume: bool = True) -> str:
        """The night's list has another target now, or its target changed: go to it at
        once, resuming if paused (unless not to ``resume``); returns the run's job."""
        if self._job is not None and self._runner is None:
            return self._job  # it starts, and asks for its target then
        runner = self._active()
        assert self._job is not None
        if resume and runner.state in (RunState.PAUSING, RunState.PAUSED):
            self.resume()
        runner.look_again()
        return self._job

    def _start_owned(self, sequence_id: str, sequence: Sequence) -> str:
        if sequence_id not in self._schedulers:
            raise ValueError(f"there is no {sequence_id}")
        if self._running is not None:
            raise SequenceBusyError(f"sequence {self._running} is running")
        self._definitions.put(sequence_id, sequence)
        return self._start_checked(sequence_id, sequence)

    def _start_checked(self, sequence_id: str, sequence: Sequence) -> str:
        if any(kind in EXPLORE_KINDS for kind in self._jobs.active()):
            raise SequenceBusyError("Explore is taking frames: stop it before a sequence starts")
        if needs_site(sequence) and self._place() is None:
            raise ValueError("this sequence asks about the sky: choose the site")
        self._parts().capture.camera(Role.MAIN_CAMERA)  # refused now, not in the job
        return self._start(sequence_id, sequence, None)

    async def take_over_guiding(self, *, timeout: float = 30.0) -> bool:
        """Stop guiding that was started by hand, which holds the mount, so a sequence can
        start; its own guide step starts PHD2 again under its job. Whether it stopped it."""
        guiding = self._parts().guiding
        if guiding is None or not guiding.guiding:
            return False
        if self._jobs.job_holding(Role.MOUNT.value) is not None:
            return False  # a job uses the mount: starting is refused as it should be
        log.info("stopping guiding to start a sequence")
        await guiding.stop()
        with anyio.move_on_after(timeout):
            while True:
                try:
                    self._jobs.check_free([Role.MOUNT.value])
                    break
                except ResourceBusyError:
                    await anyio.sleep(0.2)
        return True

    def pause(self, *, now: bool = False) -> None:
        self._active().pause(now=now)

    def resume(self) -> None:
        """Take the rig back and go on; ``ResourceBusyError`` while something else holds it."""
        runner = self._active()
        assert self._job is not None
        take_back(self._jobs, self._job, self._parts().guiding)  # refused now if it cannot
        runner.resume()

    def stop(self, *, run_end: bool = True, now: bool = False) -> None:
        # A plan the user stops leaves the rig as it is: its end is for a night it ends.
        self._active().stop(run_end=run_end and self._running not in OWNED, now=now)

    async def recover(
        self,
        connect: Callable[[], None],
        ready: Callable[[], bool],
        *,
        wait: float = RECOVERY_WAIT,
        poll: float = 2.0,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    ) -> str | None:
        """Resume a run that a restart of nocsd interrupted (ADR 0032); its job id.

        Connects the rig and waits up to ``wait`` seconds until ``ready`` (the roles
        and the time); after that, after ``MAX_RESTARTS``, or when the definition
        changed, only *end* runs. A night's list is resumed only while people may still
        be there: one interrupted longer ago than ``TOUR_RESUMES``, or for which only
        *end* would run, is over.
        """
        checkpoint = self._checkpoint.load()
        if checkpoint is None or checkpoint.ended is not None:
            return None
        sequence = self._definitions.get(checkpoint.sequence) if checkpoint.sequence else None
        if sequence is None:
            message = "cannot resume run %s: sequence %r is gone"
            log.warning(message, checkpoint.run, checkpoint.sequence)
            self._clear_checkpoint()
            return None
        tour = checkpoint.sequence == TOUR_ID
        if tour and self._clock.known and self._tour_is_old(checkpoint):
            return await self._forget_tour(checkpoint)
        reason = None
        if checkpoint.restarts >= MAX_RESTARTS:
            reason = f"restarted {checkpoint.restarts} times"
        elif checkpoint.digest != sequence.digest():
            reason = "the sequence changed since"
        self._resuming(checkpoint.sequence)
        try:
            connect()
            waited = 0.0
            while not ready() and waited < wait:
                await sleep(poll)
                waited += poll
        finally:
            self._resuming(None)
        current = self._checkpoint.load()
        dropped = current is None or current.run != checkpoint.run
        if self._job is not None or dropped or self._dropped == checkpoint.run:
            message = "run %s: not resumed, it was dropped or another one started meanwhile"
            log.info(message, checkpoint.run)
            return None
        if reason is None and not ready():
            reason = f"the rig or the time was not ready after {wait:g} s"
        # Asked again: without a clock of its own, the box knew the time only now.
        if tour and (reason is not None or self._tour_is_old(checkpoint)):
            return await self._forget_tour(checkpoint, reason)
        if reason is not None:
            log.warning("run %s: only running the end of the session: %s", checkpoint.run, reason)
            checkpoint = checkpoint.model_copy(update={"ending": True, "digest": sequence.digest()})
        else:
            log.info("resuming run %s of sequence %s", checkpoint.run, checkpoint.sequence)
        try:
            return self._start(checkpoint.sequence, sequence, checkpoint)
        except (ResourceBusyError, SequenceBusyError) as e:  # someone uses the rig already
            log.warning("run %s: not resumed: %s", checkpoint.run, e)
            if tour:
                await self._forget_tour(checkpoint, str(e))
            return None

    def _tour_is_old(self, checkpoint: Checkpoint) -> bool:
        saved = checkpoint.saved
        return saved is None or abs(self._clock.now() - saved) > TOUR_RESUMES

    async def _forget_tour(self, checkpoint: Checkpoint, reason: str | None = None) -> None:
        message = "run %s: the night's list is over, not resuming it: %s"
        log.warning(message, checkpoint.run, reason or "interrupted too long ago")
        self._clear_checkpoint()
        await self._end_tour(restored=True, why=reason)

    async def _end_tour(self, *, restored: bool = False, why: str | None = None) -> None:
        if self._tour_over is not None:
            await self._tour_over(restored, why)

    def _resuming(self, sequence_id: str | None) -> None:
        self._store.set((*ROOT, "resuming"), sequence_id)

    def _clear_checkpoint(self) -> None:
        try:
            self._checkpoint.clear()
        except OSError as e:
            log.warning("cannot remove the checkpoint of the run: %s", e)

    def _start(self, sequence_id: str, sequence: Sequence, checkpoint: Checkpoint | None) -> str:
        if self._job is not None:
            raise SequenceBusyError(f"sequence {self._running} is running")
        parts = self._parts()
        self._jobs.check_free(RESOURCES)

        async def run(context: JobContext) -> Json:
            return await self._run(context, sequence_id, sequence, parts, checkpoint)

        self._job = self._jobs.start("sequence", RESOURCES, run)
        self._running = sequence_id
        self._resuming(None)
        return self._job

    async def _run(
        self,
        context: JobContext,
        sequence_id: str,
        sequence: Sequence,
        parts: Parts,
        checkpoint: Checkpoint | None,
    ) -> Json:
        self._events = []
        executor = RigExecutor(context, self._jobs, self._store, parts)
        runner = Runner(
            sequence,
            executor,
            now=self._clock.now,
            checkpoint=checkpoint,
            save=self._checkpoint.save,
            on_event=self._on_event,
            on_change=self._publish,
            place=self._place,
            scheduler=self._schedulers.get(sequence_id),
        )
        runner.checkpoint.sequence = sequence_id
        self._runner = runner
        send, receive = anyio.create_memory_object_stream[Event](math.inf)
        self._record = send
        outcome = Outcome.FAILED
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(self._write, receive, sequence_id, sequence, runner)
                try:
                    if parts.masters is not None:
                        parts.masters.forget()
                    if parts.stacking is not None:
                        await parts.stacking.hold(True)
                    if sequence_id != TOUR_ID:
                        await self._end_tour()  # an eyepiece's list the telescope leaves now
                    outcome = await runner.run()
                except asyncio.CancelledError:
                    if not self._jobs.closing:  # by the user, not nocsd stopping: it is over
                        runner.abandon(Outcome.STOPPED)
                    raise
                except Exception as e:
                    # Not a step that failed, which the runner deals with: something broke.
                    # Over and said so, or it would look as if it went on.
                    log.exception("sequence %s broke", sequence_id)
                    runner.abandon(Outcome.FAILED, _said(e))
                    raise
                finally:
                    self._record = None
                    send.close()
            error = runner.status()["error"] if outcome is Outcome.FAILED else None
            await self._over(sequence_id, why=str(error) if error is not None else None)
        except asyncio.CancelledError:
            if not self._jobs.closing:
                with anyio.CancelScope(shield=True):
                    await runner.keep_timelapses()
                await self._over(sequence_id)
            raise
        except Exception as e:
            outcome = Outcome.FAILED
            await runner.keep_timelapses()
            await self._over(sequence_id, why=_said(e))
        finally:
            if parts.guiding is not None:
                parts.guiding.guide_under(None)
            try:
                if parts.stacking is not None:
                    await parts.stacking.hold(False)
            except Exception:
                log.exception("the live stack could not be let go")
            finally:  # cancelled once more while the stack is saved, too
                self._publish()
                self._runner = None
                self._job = None
                self._running = None
        status = runner.status()
        if outcome is Outcome.FAILED:
            raise SequenceFailedError(str(status["error"]))
        return status

    async def _over(self, sequence_id: str, *, why: str | None = None) -> None:
        """The run is not to be resumed, and the telescope follows its night's list no more."""
        self._clear_checkpoint()
        if sequence_id == TOUR_ID:
            await self._end_tour(why=why)

    async def _write(
        self,
        events: MemoryObjectReceiveStream[Event],
        sequence_id: str,
        sequence: Sequence,
        runner: Runner,
    ) -> None:
        """Keep the run and its events in the catalog; a catalog that fails costs only that.
        A run that is cancelled or breaks is kept to its end too."""
        with anyio.CancelScope(shield=True):
            await self._keep(events, sequence_id, sequence, runner)

    async def _keep(
        self,
        events: MemoryObjectReceiveStream[Event],
        sequence_id: str,
        sequence: Sequence,
        runner: Runner,
    ) -> None:
        recorder = self._recorder
        checkpoint = runner.checkpoint
        session = Session(
            run=checkpoint.run,
            sequence=sequence_id,
            name=sequence.name,
            profile=self._profile(),
            started=checkpoint.started.isoformat(timespec="seconds"),
            ended=None,
            outcome=None,
            error=None,
            restarts=checkpoint.restarts,
            definition=sequence.model_dump_json(),
        )
        session_id: int | None = None
        if recorder is not None:
            session_id = await _quietly(lambda: recorder.start_session(session))
        async with events:
            async for event in events:
                batch = [event, *_ready(events)]
                if recorder is not None and session_id is not None:
                    rows = [_row(e) for e in batch]
                    add = functools.partial(recorder.add_session_events, session_id, rows)
                    await _quietly(add)
        status = runner.status()
        outcome = status["outcome"]
        if recorder is not None and session_id is not None and isinstance(outcome, str):
            ended = self._clock.now().isoformat(timespec="seconds")
            error = status["error"] if isinstance(status["error"], str) else None
            await _quietly(lambda: recorder.end_session(session_id, ended, outcome, error))

    def _active(self) -> Runner:
        if self._runner is None:
            raise SequenceBusyError("no sequence is running")
        return self._runner

    def _check_not_running(self, sequence_id: str) -> None:
        if self._running == sequence_id:
            raise SequenceBusyError(f"sequence {sequence_id} is running: stop it first")

    # -- state ----------------------------------------------------------------------

    def _on_event(self, event: Event) -> None:
        self._events.append(
            {
                "time": event.time.isoformat(timespec="seconds"),
                "kind": event.kind.value,
                "message": event.message,
                "path": event.path,
                "data": event.data,
            }
        )
        del self._events[:-KEEP_EVENTS]
        self._store.set((*ROOT, "events"), self._events)
        if self._record is not None:
            self._record.send_nowait(event)

    def _publish(self) -> None:
        if self._runner is not None:
            self._store.set((*ROOT, "run"), self._runner.status())


def _not_the_plan(sequence_id: str) -> None:
    if (owner := OWNED.get(sequence_id)) is not None:
        raise SequenceError(f"that sequence is {owner}'s: edit {owner}")


def _said(error: BaseException) -> str:
    """What went wrong, without the task groups around it."""
    while isinstance(error, BaseExceptionGroup):
        error = cast(BaseExceptionGroup[BaseException], error).exceptions[0]
    return str(error) or type(error).__name__


def _ready(events: MemoryObjectReceiveStream[Event]) -> list[Event]:
    """The events already waiting, without waiting for more."""
    batch: list[Event] = []
    while True:
        try:
            batch.append(events.receive_nowait())
        except (anyio.WouldBlock, anyio.EndOfStream):
            return batch


def _row(event: Event) -> SessionEvent:
    return SessionEvent(
        time=event.time.isoformat(timespec="seconds"),
        kind=event.kind.value,
        message=event.message,
        path=event.path,
        data=json.dumps(event.data),
    )


async def _quietly[T](call: Callable[[], T]) -> T | None:
    try:
        return await anyio.to_thread.run_sync(call)
    except Exception:
        log.exception("cannot keep the sequence's session in the catalog")
        return None


__all__ = ["SequenceBusyError", "SequenceError", "SequenceFailedError", "SequenceService"]
