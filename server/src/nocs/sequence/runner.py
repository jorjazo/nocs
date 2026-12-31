"""Runs a sequence step by step: conditions, triggers, pausing, stopping, prompts.

The runner knows the tree, not the devices: an ``Executor`` carries out each
action and takes each frame. Between steps come the **safe points**, where a
stop or a pause asked for takes effect and the conditions of every enclosing
container are checked; before each frame, the triggers too. After each step the
progress goes to a ``Checkpoint``, from which a run can be resumed after a
restart: *start* runs again, finished containers are skipped, plans go on from
their counts, and the actions of unfinished containers run again.

A **prompt** stops the run as a pause does, until the user says the rig is ready
for the next kind of frames; a run resumed after a restart asks again. An **aim**
takes what the camera has framed as the target of containers that name none, once
per run; after one that does not solve (a timelapse's), the first that does looks again.

A **schedule** takes a plan's targets from a ``Scheduler``: the first in priority
that is up with frames left runs in a container of its own (``<schedule>.<target
id>``), built from the schedule's ``each``. Before a frame, once ``every`` minutes
went by or a line ended, it asks again, and leaves the target (never a frame in
progress) when another comes first or the target changed. A target chosen by hand
(``look_again``) is taken at once, the step in progress dropped. The scheduler keeps the
frames each line has, across runs: a target chosen again takes only what is left.

*End* always runs, once *targets* is done, stopped with ``run_end`` or failed.
Cancelling the task that runs the sequence stops it at once, without *end*.
"""

from __future__ import annotations

import functools
import logging
import statistics
import threading
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol, TypeGuard

import anyio
from pydantic import AwareDatetime, Field, ValidationError

from nocs.equipment.profiles import write_atomic
from nocs.sequence import sky
from nocs.sequence.model import (
    Action,
    Aim,
    Autofocus,
    Center,
    Condition,
    Container,
    DitherTrigger,
    ExposurePlan,
    FailureKind,
    Flats,
    Flip,
    FlipTrigger,
    FocusMemory,
    Guide,
    Node,
    PathKey,
    PlanRow,
    Policy,
    Prompt,
    RecenterTrigger,
    Schedule,
    SelectFilter,
    Sequence,
    SequenceModel,
    Slew,
    Target,
    TrackingLimitTrigger,
    Trigger,
    UntilDawn,
    UntilTime,
    Wait,
    WhileAbove,
    frame_class,
    key,
)
from nocs.state import Json

log = logging.getLogger(__name__)

CLOUD_STARS = 3
"""A light frame with fewer stars than this (or a quarter of its row's recent ones) is
taken under clouds."""
GOOD_FRAMES = 5
WAIT_POLL = 30.0
"""Seconds between looks at the sky (or the clock) while a ``Wait`` waits."""
WAIT_STEP = 5.0
"""Seconds between safe points while a policy waits."""
FRAME_OVERHEAD = 3.0
"""Seconds a frame takes beyond its exposure, to tell whether it ends before a flip."""
GUARD_POLL = 30.0
GUARD_MARGIN = 15.0
"""Minutes past the flip point after which the meridian guard stops tracking (ADR 0033)."""
GOES_ON: dict[str, Json] = {"kind": "storage", "goes_on": True}
"""Data of a failure to write what the run does not need: it is told, and it goes on."""
SAVE_WAITING = timedelta(minutes=5)
"""How often a run that waits for a target says in its checkpoint that it is alive."""
SKIP_TARGET = timedelta(minutes=15)
"""How long a schedule leaves a target out after it was given up, or ended without a frame."""


@dataclass(frozen=True, slots=True)
class FrameResult:
    stars: int | None = None
    hfr: float | None = None
    frame: int | None = None
    """The saved frame's catalog id."""
    since_exposure: float = 0.0
    """Seconds since its exposure ended, which count in the delay before the next."""
    unguided: str | None = None
    """Why it, and those that follow, go without the guiding asked for; said once."""


class StepError(Exception):
    """A step failed with a kind of failure the recovery policies know (ADR 0032);
    ``role`` names the device behind a ``device`` failure, when it is known."""

    def __init__(
        self, kind: FailureKind, message: str, *, role: str | None = None, frame: int | None = None
    ) -> None:
        super().__init__(message)
        self.kind: FailureKind = kind
        self.role = role
        self.frame = frame
        """The catalog id of a frame kept although it failed (under clouds)."""


@dataclass(frozen=True, slots=True)
class Choice:
    """A plan's target a ``Scheduler`` chose, with the frames its lines still need."""

    key: str
    """The target's id: its container's place under the schedule (no dots)."""
    target: Target
    rows: list[PlanRow]
    """One per line with frames left, ``count`` being what is left, in the lines' order."""
    lines: list[str]
    """Each row's line id."""
    done: list[int]
    """Each row's line's frames taken before (other nights included)."""
    revision: str
    """Changes when the target or its lines change: the schedule takes it afresh."""


class Scheduler(Protocol):
    """A plan's targets, in priority, and the frames each line has."""

    def choose(self, now: datetime, skipped: Collection[str]) -> Choice | None:
        """The first target in priority that is up at ``now`` with frames left, of those
        not ``skipped``; ``None`` when there is none."""
        ...

    def pending(self) -> bool:
        """Some target has frames left (up or not)."""
        ...

    def unchanged(self, choice: Choice) -> bool:
        """``choice``'s target is still in the plan as it was chosen, with frames left."""
        ...

    async def taken(self, choice: Choice, row: int) -> None:
        """A frame of ``choice``'s ``row`` was kept: count it in its line."""
        ...


type FlatKept = Callable[[int | None, float], None]
"""Told of each flat a flats step keeps: its catalog id (or None) and exposure."""


class Executor(Protocol):
    """Carries out the sequence's steps on the rig."""

    async def action(self, action: Action, target: Target | None) -> dict[str, Json] | None:
        """Carry out one action; what came of it goes to the session's events."""
        ...

    async def frame(self, plan: ExposurePlan, row: PlanRow, target: Target | None) -> FrameResult:
        """Take and keep one frame of ``row``; the wheel already holds its filter."""
        ...

    async def flats(self, action: Flats, kept: FlatKept) -> dict[str, Json]:
        """Take a flats step, calling ``kept`` with each flat kept (its catalog id and
        exposure); what came of it goes to the session's events. ``action`` never gets
        a ``Flats``."""
        ...

    async def paused(self) -> None:
        """The run has stopped at a safe point until resumed: lend the devices back."""
        ...

    async def resumed(self) -> None:
        """The run goes on after a pause, or stops: take the devices back."""
        ...

    def focuser_temperature(self) -> float | None: ...

    def pier_side(self) -> Literal["east", "west"] | None:
        """The side of the pier the mount is on; ``None`` when nothing says it."""
        ...

    def tracking(self) -> bool:
        """Whether the mount is known to track."""
        ...

    async def stop_tracking(self, *, stay: bool = False) -> str | None:
        """The meridian guard: the mount must not track into its pier (ADR 0033). ``stay``:
        it stays still from now on, and nothing guides it; what could not be done about
        the guiding, or ``None``."""
        ...

    async def recover(self, error: StepError, attempt: int) -> str | None:
        """Before retrying a ``device`` failure for the ``attempt``-th time, try to bring
        the device back (ADR 0030); what was done, or ``None``. Raising is reported
        and the retry goes on."""
        ...

    async def plan_ended(self, plan: ExposurePlan, frames: list[int]) -> dict[str, Json] | None:
        """An exposure plan ended (done, or cut short): keep what its frames make, its
        lights' stack or its master; ``frames`` are the catalog ids it saved this run.
        What came of it goes to the session's events; raising is reported, never fatal."""
        ...


# -- checkpoint ---------------------------------------------------------------------


class PlanProgress(SequenceModel):
    done: list[int]
    """Frames taken per row."""
    row: int | None = None
    """The row of the batch in progress."""
    in_batch: int = 0
    frames: list[int] = Field(default_factory=list[int])
    """Catalog ids of the frames saved, for the plan's master or stack."""
    kept: bool = False
    """A timelapse's end was seen to: its video was asked for, if it makes one."""


class Checkpoint(SequenceModel):
    """Where a run is, written after every step."""

    version: int = 1
    run: str
    sequence: str = ""
    """The sequence's id, to find its definition after a restart."""
    digest: str
    """The sequence's: a checkpoint is never resumed on another definition."""
    started: AwareDatetime
    restarts: int = 0
    finished: list[PathKey] = Field(default_factory=list[PathKey])
    """Containers done (in the current iteration of their parents)."""
    iterations: dict[PathKey, int] = Field(default_factory=dict[PathKey, int])
    plans: dict[PathKey, PlanProgress] = Field(default_factory=dict[PathKey, PlanProgress])
    focus: FocusMemory = Field(default_factory=FocusMemory)
    since_dither: int = 0
    """Frames taken since the last dither (or the start)."""
    since_recenter: int = 0
    """Frames taken since the pointing was last checked or centred."""
    pointed_ha: float | None = None
    """The target's hour angle when the mount last went to it: negative, east of the
    meridian, it flips once the target crosses (ADR 0033). Kept negative for a target in
    ``unflipped``: its flip is still due."""
    pointed: Target | None = None
    """That target."""
    pointed_side: str | None = None
    """The side of the pier the mount was on in its last frame of it before the meridian
    (just pointed, it may still report the one it left). The flip leaves this one: a
    centring in between may have crossed already."""
    unflipped: dict[str, str | None] = Field(default_factory=dict[str, str | None])
    """Targets whose flip was tried and is not known to have worked, by where they are,
    with the side of the pier to leave (None while the mount has not said one): wherever
    it goes meanwhile, pointed at one again it still has to flip."""
    aimed: Target | None = None
    """What an ``aim`` found the camera framed: the target of containers naming none."""
    aim_solves: bool = True
    """Whether that aim was one that solves: after one that does not (a timelapse's), the
    next that does looks again."""
    still: bool = False
    """A timelapse's limit stopped the tracking: the camera looks at a fixed place, whatever
    became of its target, until the mount is pointed again."""
    ending: bool = False
    """*End* has begun: a resumed run goes straight to it."""
    saved: AwareDatetime | None = None
    """When this was written: the run was interrupted after it (long after, if paused)."""
    ended: AwareDatetime | None = None


class CheckpointFile:
    """The checkpoint of the run in progress, in one file replaced atomically."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._writing = threading.Lock()
        self._cleared = 0

    def load(self) -> Checkpoint | None:
        try:
            return Checkpoint.model_validate_json(self._path.read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, ValidationError) as e:
            log.warning("ignoring an unreadable sequence checkpoint %s: %s", self._path, e)
            return None

    async def save(self, checkpoint: Checkpoint) -> None:
        data = checkpoint.model_dump_json(indent=1)
        asked = self._cleared

        def write() -> None:
            # A cancelled run leaves its write to the thread: it must not bring back a
            # file cleared meanwhile, which a restart would resume.
            with self._writing:
                if asked == self._cleared:
                    write_atomic(self._path, data)

        await anyio.to_thread.run_sync(write)

    def clear(self) -> None:
        with self._writing:
            self._cleared += 1
            self._path.unlink(missing_ok=True)


# -- plans --------------------------------------------------------------------------


def next_row(plan: ExposurePlan, progress: PlanProgress) -> int | None:
    """The row of the next frame, or ``None`` when the plan is done."""
    left = [i for i, row in enumerate(plan.rows) if progress.done[i] < row.count]
    if not left:
        return None
    if plan.order == "in_turn":
        return left[0]
    current = progress.row
    if current in left and progress.in_batch < plan.batch:
        return current
    first = 0 if current is None else current + 1
    return min(left, key=lambda i: (i - first) % len(plan.rows))


def count_frame(plan: ExposurePlan, progress: PlanProgress, row: int) -> None:
    if progress.row != row or progress.in_batch >= plan.batch:
        progress.row = row
        progress.in_batch = 0
    progress.done[row] += 1
    progress.in_batch += 1


# -- events and status --------------------------------------------------------------


class RunState(StrEnum):
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    STOPPING = "stopping"
    ENDING = "ending"
    FINISHED = "finished"


class Outcome(StrEnum):
    COMPLETED = "completed"
    STOPPED = "stopped"
    FAILED = "failed"


class EventKind(StrEnum):
    STARTED = "started"
    RESUMED_AFTER_RESTART = "resumed_after_restart"
    ACTION = "action"
    FRAME = "frame"
    PROMPT = "prompt"
    """The run waits for the user to ready the rig for another kind of frames."""
    TRIGGER = "trigger"
    CONDITION = "condition"
    PAUSED = "paused"
    RESUMED = "resumed"
    FAILED = "failed"
    RECOVERY = "recovery"
    """Something the recovery did: a driver restarted, a power cycle, the meridian guard."""
    RECOVERED = "recovered"
    """A step that failed went through at a later attempt: its policy's retries (or the
    user, after a ``pause``) got the run past the failures."""
    SKIPPED = "skipped"
    TARGET = "target"
    """A schedule took a target (``data.target``, its id), or waits for one to rise
    (``data.target`` None); ``data.why`` says why."""
    ENDING = "ending"
    ENDED = "ended"


@dataclass(frozen=True, slots=True)
class Event:
    time: datetime
    kind: EventKind
    message: str
    path: PathKey | None = None
    data: dict[str, Json] = field(default_factory=dict[str, Json])


@dataclass(frozen=True, slots=True)
class _Done[T]:
    value: T


class _Stop(Exception):
    def __init__(self, run_end: bool) -> None:
        self.run_end = run_end


class _Skip(Exception):
    """A policy gave the step up."""


class _SkipTarget(Exception):
    """A policy gave the step's target up."""


class _Preempt(Exception):
    """A schedule leaves its target: another comes first (``priority``), it changed or left
    the plan (``changed``), or another was chosen by hand (``asked``)."""

    def __init__(self, why: str) -> None:
        self.why = why


class _ConditionEnded(Exception):
    def __init__(self, container: PathKey, condition: Condition) -> None:
        self.container = container
        self.condition = condition


@dataclass(slots=True)
class _Scope:
    path: PathKey
    container: Container
    target: Target | None


@dataclass(slots=True)
class _Gap:
    """A delay between two frames of a plan."""

    path: PathKey
    until: datetime
    seen: datetime
    """The latest look at the clock."""

    def left(self, now: datetime) -> float:
        """Seconds left; a clock set back takes the end back with it."""
        if now < self.seen:
            self.until -= self.seen - now
        self.seen = now
        return max((self.until - now).total_seconds(), 0.0)


@dataclass(slots=True)
class _Scheduled:
    """The target a schedule is taking."""

    choice: Choice
    schedule: Schedule
    container: Container
    path: PathKey
    """Its container's."""
    plan: PathKey
    """Its exposure plan's."""
    looked: datetime
    """When the schedule last asked for the first target."""
    row: int | None = None
    """The row of the last frame, or of the last look."""
    frames: int = 0
    skipped: bool = False


# -- runner -------------------------------------------------------------------------


class Runner:
    def __init__(
        self,
        sequence: Sequence,
        executor: Executor,
        *,
        now: Callable[[], datetime],
        checkpoint: Checkpoint | None = None,
        save: Callable[[Checkpoint], Awaitable[None]] | None = None,
        on_event: Callable[[Event], None] | None = None,
        on_change: Callable[[], None] | None = None,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        place: Callable[[], sky.Place | None] = lambda: None,
        guard_sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        scheduler: Scheduler | None = None,
    ) -> None:
        """Run ``sequence`` afresh, or from ``checkpoint`` after a restart; a sequence with
        a ``schedule`` takes its targets from ``scheduler``."""
        self._sequence = sequence
        self._scheduler = scheduler
        self._scheduled: _Scheduled | None = None
        self._skipped: dict[str, datetime] = {}
        """Targets a schedule leaves out, until when."""
        self._uncounted = False
        """A frame could not be counted in the plan (said once)."""
        self._unsaved = False
        """The checkpoint could not be written (said once, until it can again)."""
        self._sleep = sleep
        self._guard_sleep = guard_sleep
        """The guard's own clock: real time, even when the steps' waits are faked."""
        self._place = place
        self._reported: BaseException | None = None
        """The failure that ended the session, already in the events."""
        self._stars: dict[tuple[PathKey, int], list[int]] = {}
        """Star counts of a plan row's recent good frames, to tell clouds."""
        self._executor = executor
        self._now = now
        self._save_to = save
        self._on_event: Callable[[Event], None] = on_event or _ignore
        self._on_change = on_change or (lambda: None)
        self._resumed = checkpoint is not None
        if checkpoint is None:
            run = uuid.uuid4().hex[:12]
            checkpoint = Checkpoint(run=run, digest=sequence.digest(), started=now())
        else:
            if checkpoint.digest != sequence.digest():
                raise ValueError("the checkpoint belongs to another version of the sequence")
            if checkpoint.ended is not None:
                raise ValueError("that run has ended")
            checkpoint = checkpoint.model_copy(deep=True)
            checkpoint.restarts += 1
            # *start* gets the rig ready (cooling, unparking, guiding): again after a restart.
            checkpoint.finished = [
                p for p in checkpoint.finished if p != "start" and not p.startswith("start.")
            ]
        self._checkpoint = checkpoint
        self._state = RunState.RUNNING
        self._outcome: Outcome | None = None
        self._error: str | None = None
        self._scopes: list[_Scope] = []
        self._current: PathKey | None = None
        self._step: anyio.CancelScope | None = None
        self._nap: anyio.CancelScope | None = None
        """A wait under way, which ``look_again`` ends."""
        self._look_asked = False
        self._pause_asked = False
        self._stop_asked: bool | None = None
        """``run_end`` of a stop asked for, until it takes effect."""
        self._resume = anyio.Event()
        self._filter: str | None = None
        """The filter the runner last selected; ``None`` when it does not know."""
        self._flipping = False
        self._failing = False
        """A failure ends the run: what is left is to keep what it has."""
        self._waiting_meridian = False
        self._guarded = checkpoint.still
        """The guard stopped tracking: once per pointing and per try of a flip, and again
        when something moves a mount that a timelapse's limit keeps still."""
        self._guiding_on: str | None = None
        """Why PHD2 still guides a mount the guard keeps still: tried again."""
        self._gap: _Gap | None = None
        """The delay the next frame waits for."""
        self._prompt: Prompt | None = None
        """The prompt the run waits on."""
        self._flats: dict[PathKey, int] = {}
        """Flats kept by each flats step in its latest attempt (a retry starts again at
        0). Not in the checkpoint: after a restart the step is taken from the start."""

    # -- control --------------------------------------------------------------------

    @property
    def state(self) -> RunState:
        return self._state

    @property
    def checkpoint(self) -> Checkpoint:
        return self._checkpoint

    def pause(self, *, now: bool = False) -> None:
        """Pause at the next safe point; ``now`` drops the step in progress (a frame)."""
        if self._state is not RunState.RUNNING:
            return
        self._pause_asked = True
        self._resume = anyio.Event()
        self._set_state(RunState.PAUSING)
        if now and self._step is not None:
            self._step.cancel()

    @property
    def ending(self) -> bool:
        """It takes nothing new any more: stopped, failed, or at its end."""
        over = (RunState.STOPPING, RunState.ENDING, RunState.FINISHED)
        return self._failing or self._state in over

    def abandon(self, outcome: Outcome, error: str | None = None) -> None:
        """The run is over without its end: the user cancelled it (the mount's stop, its
        job), or it broke."""
        self._scopes.clear()
        self._outcome, self._error = outcome, error
        self._checkpoint.ended = self._now()
        self._set_state(RunState.FINISHED)
        self._event(EventKind.ENDED, outcome.value, data={"error": error})

    def resume(self) -> None:
        if self._state is RunState.PAUSING:
            self._pause_asked = False
            self._resume.set()  # the pause may be under way already
            self._set_state(RunState.RUNNING)
        elif self._state is RunState.PAUSED:
            self._resume.set()

    def stop(self, *, run_end: bool = True, now: bool = False) -> None:
        """Stop at the next safe point, then run *end* unless ``run_end`` is false."""
        if self._state not in (RunState.RUNNING, RunState.PAUSING, RunState.PAUSED):
            return
        self._stop_asked = run_end
        self._set_state(RunState.STOPPING)
        self._resume.set()
        if now and self._step is not None:
            self._step.cancel()

    def look_again(self) -> None:
        """The scheduler's choice changed by hand: leave the target being taken now, its
        step in progress (a frame, a slew) dropped, and take what it chooses."""
        self._skipped.clear()
        self._look_asked = True
        if self._scheduled is not None and self._step is not None:
            self._step.cancel()
        if self._nap is not None:
            self._nap.cancel()

    # -- running --------------------------------------------------------------------

    async def run(self) -> Outcome:
        outcome = Outcome.FAILED
        async with anyio.create_task_group() as group:
            group.start_soon(self._guard)
            try:
                outcome = await self._run()
            finally:
                group.cancel_scope.cancel()
        return outcome

    async def _run(self) -> Outcome:
        checkpoint = self._checkpoint
        if self._resumed:
            self._event(EventKind.RESUMED_AFTER_RESTART, f"restart {checkpoint.restarts}")
        else:
            self._event(EventKind.STARTED, self._sequence.name)
        outcome, run_end = Outcome.COMPLETED, True
        try:
            if not checkpoint.ending:
                await self._container(self._sequence.start, ("start",), None)
                await self._container(self._sequence.targets, ("targets",), None)
        except _Stop as stop:
            outcome, run_end = Outcome.STOPPED, stop.run_end
        except Exception as e:
            log.info("sequence %s failed: %s", self._sequence.name, e)
            outcome, self._error = Outcome.FAILED, str(e) or type(e).__name__
            if e is not self._reported:
                self._event(EventKind.FAILED, self._error, self._current)
        self._scopes.clear()
        self._stop_asked, self._pause_asked = None, False
        await self.keep_timelapses()
        if run_end:
            await self._end()
        self._outcome = outcome
        checkpoint.ended = self._now()
        await self._save()
        self._set_state(RunState.FINISHED)
        self._event(EventKind.ENDED, outcome.value, data={"error": self._error})
        return outcome

    async def _end(self) -> None:
        self._set_state(RunState.ENDING)
        self._checkpoint.ending = True
        await self._save()
        self._event(EventKind.ENDING, "end of session")
        # Every step of *end* is tried, whatever happened to the one before. Pauses
        # and stops are not taken now.
        end = self._sequence.end
        for i, child in enumerate(end.children):
            path = ("end", str(i))
            try:
                if isinstance(child, Container):
                    await self._container(child, path, end.target)
                elif isinstance(child, ExposurePlan):
                    await self._plan(child, path, end.target)
                elif isinstance(child, Wait):
                    await self._wait_for(child, path, end.target)
                elif isinstance(child, Prompt | Schedule):
                    continue  # nobody may be there to answer: the end never asks
                else:
                    await self._action(child, path, end.target)
            except Exception as e:
                log.info("end of session step %s failed: %s", key(path), e)
                self._event(EventKind.FAILED, str(e) or type(e).__name__, key(path))
        self._current = None

    async def _container(
        self, container: Container, path: tuple[str, ...], target: Target | None
    ) -> None:
        here = key(path)
        checkpoint = self._checkpoint
        if here in checkpoint.finished:
            return
        scope = _Scope(here, container, container.target or target or checkpoint.aimed)
        self._scopes.append(scope)
        try:
            iteration = checkpoint.iterations.get(here, 0)
            while container.repeat is None or iteration < container.repeat:
                for i, child in enumerate(container.children):
                    child_path = (*path, str(i))
                    await self._safe_point()
                    if isinstance(child, Container):
                        await self._container(child, child_path, scope.target)
                    elif isinstance(child, ExposurePlan):
                        await self._plan(child, child_path, scope.target)
                    elif isinstance(child, Wait):
                        await self._wait_for(child, child_path, scope.target)
                    elif isinstance(child, Prompt):
                        await self._ask(child, child_path)
                    elif isinstance(child, Schedule):
                        await self._schedule(child, child_path)
                    else:
                        await self._action(child, child_path, scope.target)
                iteration += 1
                self._forget_inside(here)
                checkpoint.iterations[here] = iteration
                await self._save()
        except _ConditionEnded as ended:
            if ended.container != here:
                raise
            self._event(
                EventKind.CONDITION,
                f"{ended.condition.kind} ended it",
                here,
                {"condition": ended.condition.kind},
            )
            await self.keep_timelapses(here)
            self._forget_inside(here)
        except _SkipTarget:
            if container.target is None:
                raise
            self._event(EventKind.SKIPPED, f"target {container.target.name}", here)
            await self.keep_timelapses(here)
            self._forget_inside(here)
            if self._scheduled is not None and self._scheduled.path == here:
                self._scheduled.skipped = True
        finally:
            self._scopes.pop()
        checkpoint.iterations.pop(here, None)
        checkpoint.finished.append(here)
        await self._save()

    def _forget_inside(self, container: PathKey) -> None:
        """Clear the progress of what lies inside ``container`` for its next iteration."""
        checkpoint = self._checkpoint
        prefix = container + "."
        checkpoint.finished = [p for p in checkpoint.finished if not p.startswith(prefix)]
        for mapping in (checkpoint.iterations, checkpoint.plans, self._flats):
            for p in [p for p in mapping if p.startswith(prefix)]:
                del mapping[p]

    async def _action(self, action: Action, path: tuple[str, ...], target: Target | None) -> bool:
        """Carry out an action; ``False`` when a policy gave it up."""
        here = key(path)
        aimed = self._checkpoint.aimed is not None
        if isinstance(action, Aim) and aimed and (self._checkpoint.aim_solves or not action.solve):
            # Once per run: after a restart (or between groups) the framing stays.
            return True
        if (
            isinstance(action, Slew)
            and action.above is not None
            and _located(target)
            and not self._high(target, action.above, self._now())
        ):
            self._event(EventKind.SKIPPED, action.kind, here, {"low": True})
            return False
        if isinstance(action, Flats):
            step = functools.partial(self._take_flats, action, here)
        elif isinstance(action, Flip) and target is not None:
            step = functools.partial(self._cross, action, target)
        else:
            step = functools.partial(self._executor.action, action, target)
        try:
            optional = isinstance(action, Autofocus | Guide) and action.optional
            while (done := await self._attempt(here, step, optional=optional)) is None:
                await self._safe_point()  # dropped by a pause or a stop: they take effect here
        except _Skip:
            self._event(EventKind.SKIPPED, action.kind, here)
            if isinstance(action, Autofocus):
                self._focused()  # the triggers try again at their next reason, not now
            await self._save()
            return False
        data = dict(done.value or {})
        if isinstance(action, SelectFilter):
            self._filter = action.filter
            data["filter"] = action.filter
        elif isinstance(action, Autofocus):
            self._focused()
        elif isinstance(action, Guide):
            data["on"] = action.on
        elif isinstance(action, Aim):
            target = self._aimed(data)
            self._checkpoint.aim_solves = action.solve
        if isinstance(action, Center | Slew | Flip | Aim):
            self._checkpoint.since_recenter = 0  # pointed afresh
            if isinstance(action, Flip) and target is not None:
                self._checkpoint.unflipped.pop(_place_of(target), None)
            self._pointed_at(target)
        self._event(EventKind.ACTION, action.kind, here, data)
        await self._save()
        return True

    async def _cross(self, action: Flip, target: Target) -> dict[str, Json] | None:
        """One attempt at a flip: it worked when the mount is not on the side of the pier
        it had before the meridian, which a try that failed later may have left already."""
        checkpoint, place = self._checkpoint, _place_of(target)
        before = checkpoint.unflipped.get(place)
        if before is None:
            if place not in checkpoint.unflipped and checkpoint.pointed == target:
                before = checkpoint.pointed_side
            before = before or self._executor.pier_side()
            checkpoint.unflipped[place] = before
            await self._save()
        done = await self._executor.action(action, target)
        side = self._executor.pier_side()
        if side is None:
            raise StepError("flip", "the mount does not say which side of the pier it is on")
        if side == before:
            raise StepError("flip", f"the mount is still on the {before} side of the pier")
        return done

    async def _take_flats(self, action: Flats, path: PathKey) -> dict[str, Json]:
        """One attempt at a flats step: each flat kept counts in its progress and the
        session's events, as an exposure plan's frames do."""
        self._flats[path] = 0
        self._on_change()

        def kept(frame: int | None, exposure: float) -> None:
            done = self._flats[path] = self._flats.get(path, 0) + 1
            label = f"flat {done}/{action.count}"
            self._event(
                EventKind.FRAME,
                f"{action.filter} {label}" if action.filter else label,
                path,
                {
                    "row": 0,
                    "frame_type": "flat",
                    "filter": action.filter,
                    "exposure": round(exposure, 4),
                    "done": done,
                    "count": action.count,
                    "stars": None,
                    "hfr": None,
                    "id": frame,
                },
            )
            self._on_change()

        return await self._executor.flats(action, kept)

    async def _plan(self, plan: ExposurePlan, path: tuple[str, ...], target: Target | None) -> None:
        here = key(path)
        progress = self._checkpoint.plans.setdefault(here, PlanProgress(done=[0] * len(plan.rows)))
        if next_row(plan, progress) is None:
            return  # done before a restart: its stack or master is kept already
        try:
            await self._frames(plan, path, target, progress)
        except Exception:
            await self._plan_ended(plan, here, progress)
            raise
        await self._plan_ended(plan, here, progress)

    async def keep_timelapses(self, inside: PathKey = "targets") -> None:
        """Ask for the videos still owed: those of timelapses cut short outside their own
        plan (a condition after a restart, an end without the rest, a cancelled run)."""
        for path, plan in _timelapses(self._sequence.targets, ("targets",)):
            progress = self._checkpoint.plans.get(path)
            if progress is None or progress.kept or not progress.frames:
                continue
            if path.startswith(f"{inside}."):
                await self._plan_ended(plan, path, progress)

    async def _plan_ended(self, plan: ExposurePlan, path: PathKey, progress: PlanProgress) -> None:
        try:
            data = await self._executor.plan_ended(plan, list(progress.frames))
        except Exception as e:
            log.warning("sequence %s: after plan %s: %s", self._sequence.name, path, e)
            self._event(EventKind.FAILED, f"after the frames: {e}", path, GOES_ON)
            return
        if plan.timelapse is not None:
            progress.kept = True
            await self._save()
        if data:
            self._event(EventKind.ACTION, "kept", path, data)

    async def _frames(
        self,
        plan: ExposurePlan,
        path: tuple[str, ...],
        target: Target | None,
        progress: PlanProgress,
    ) -> None:
        here = key(path)
        while (index := next_row(plan, progress)) is not None:
            row = plan.rows[index]
            await self._safe_point()
            self._look(here, index)
            # After each of these steps, back to the safe point: a pause there may
            # have let someone change the filter or move the focuser.
            if row.filter is not None and row.filter != self._filter:
                if not await self._action(SelectFilter(filter=row.filter), path, target):
                    return
                continue
            if await self._trigger(here, row, target):
                continue
            if (left := self._delay_left(here)) > 0:
                # Triggers are looked at meanwhile: a flip goes in the gap.
                self._current = here
                self._on_change()
                await self._wait(min(left, WAIT_POLL))
                continue
            self._gap = None
            frame = functools.partial(self._frame, here, plan, index, target)
            try:
                done = await self._attempt(here, frame)
            except _Skip:
                self._event(EventKind.SKIPPED, "the rest of the plan", here)
                return
            if done is None:
                continue  # dropped by a pause or a stop
            result = done.value
            count_frame(plan, progress, index)
            left = row.delay - result.since_exposure
            following = next_row(plan, progress)
            # A row's delay is between its frames, and before another's it takes turns with.
            if left > 0 and (
                following == index or (following is not None and plan.order != "in_turn")
            ):
                now = self._now()
                self._gap = _Gap(here, now + timedelta(seconds=left), now)
            if result.unguided is not None:
                self._event(
                    EventKind.FAILED,
                    f"going on without guiding: {result.unguided}",
                    here,
                    {"kind": "guiding", "goes_on": True},
                )
            if result.frame is not None:
                progress.frames.append(result.frame)
            done_count, row_count = progress.done[index], row.count
            scheduled = self._scheduled
            if scheduled is not None and scheduled.plan == here:
                scheduled.row = index
                scheduled.frames += 1
                # The line's frames, other nights' too, not this visit's.
                done_count += scheduled.choice.done[index]
                row_count += scheduled.choice.done[index]
                await self._count(scheduled.choice, index)
            focus = self._checkpoint.focus
            past = self._minutes_past(target)
            if past is not None and past < 0 and (side := self._executor.pier_side()) is not None:
                self._checkpoint.pointed_side = side
            focus.frames += 1
            self._checkpoint.since_dither += 1
            self._checkpoint.since_recenter += 1
            if result.hfr is not None and plan.timelapse is None:  # its stars may trail
                focus.add_hfr(row.filter, result.hfr)
            exposure = f"{row.exposure:g} s" if row.exposure is not None else plan.frame_type
            label = f"{exposure} {done_count}/{row_count}"
            self._event(
                EventKind.FRAME,
                f"{row.filter} {label}" if row.filter else label,
                here,
                {
                    "row": index,
                    "frame_type": plan.frame_type,
                    "filter": row.filter,
                    "exposure": row.exposure,
                    "done": done_count,
                    "count": row_count,
                    "stars": result.stars,
                    "hfr": result.hfr,
                    "id": result.frame,
                },
            )
            await self._save()
            self._on_change()

    def _delay_left(self, path: PathKey) -> float:
        """Seconds the plan's next frame still waits."""
        if self._gap is None or self._gap.path != path:
            return 0.0
        return self._gap.left(self._now())

    async def _frame(
        self, path: PathKey, plan: ExposurePlan, index: int, target: Target | None
    ) -> FrameResult:
        """Take one frame; a light frame with too few stars fails as clouds (ADR 0032),
        but a timelapse's, which shows the clouds."""
        result = await self._executor.frame(plan, plan.rows[index], target)
        if plan.frame_type != "light" or plan.timelapse is not None or result.stars is None:
            return result
        good = self._stars.setdefault((path, index), [])
        least = max(CLOUD_STARS, statistics.median(good) / 4) if good else CLOUD_STARS
        if result.stars < least:
            message = f"{result.stars} stars, fewer than {least:g}"
            raise StepError("clouds", message, frame=result.frame)
        good.append(result.stars)
        del good[:-GOOD_FRAMES]
        return result

    async def _attempt[T](
        self, path: PathKey, step: Callable[[], Awaitable[T]], *, optional: bool = False
    ) -> _Done[T] | None:
        """Run a step under the recovery policies (ADR 0032); ``None`` when a pause or a
        stop dropped it. An ``optional`` one the sky fails is skipped at once, and one that
        fails for anything else, once its tries are over.

        Raises ``_Skip`` or ``_SkipTarget`` when the policy gives the step or its target
        up, and the failure itself when it ends the session. *End* tries each step once.
        """
        tries = 0
        failed: list[FailureKind] = []
        while True:
            try:
                done = await self._run_step(path, step)
            except Exception as e:
                if self._state is RunState.ENDING:
                    raise
                kind: FailureKind = e.kind if isinstance(e, StepError) else "other"
                policy = self._sequence.policy(kind)
                if optional:
                    at_once = kind in ("clouds", "focus", "guiding")
                    policy = Policy(
                        retries=0 if at_once else policy.retries, wait=policy.wait, then="skip"
                    )
                again = policy.retries is None or tries < policy.retries
                data: dict[str, Json] = {
                    "kind": kind,
                    "attempt": tries + 1,
                    "then": "retry" if again else policy.then,
                }
                if isinstance(e, StepError) and e.frame is not None:
                    data["frame"] = e.frame  # kept, and marked in the report (ADR 0032)
                self._event(EventKind.FAILED, str(e) or type(e).__name__, path, data)
                failed.append(kind)
                await self._save()  # still at it, however long it fails
                if again:
                    tries += 1
                    if isinstance(e, StepError) and e.kind == "device":
                        await self._recover(e, tries, path)
                    await self._wait(policy.wait)
                    continue
                match policy.then:
                    case "skip":
                        raise _Skip from e
                    case "skip_target":
                        raise _SkipTarget from e
                    case "pause":
                        self.pause()
                        await self._safe_point()
                        tries = 0
                    case "end":
                        self._failing = True
                        self._reported = e
                        raise
            else:
                if done is not None and failed:
                    recovered: dict[str, Json] = {"kind": failed[-1], "failures": len(failed)}
                    self._event(EventKind.RECOVERED, failed[-1], path, recovered)
                return done

    async def _recover(self, error: StepError, attempt: int, path: PathKey) -> None:
        try:
            done = await self._executor.recover(error, attempt)
        except Exception as e:
            self._event(EventKind.RECOVERY, f"recovery failed: {e}", path, {"role": error.role})
        else:
            if done is not None:
                self._event(EventKind.RECOVERY, done, path, {"role": error.role})

    async def _wait(self, seconds: float) -> None:
        """Wait, letting stops, pauses and conditions that end take effect meanwhile."""
        while seconds > 0:
            await self._safe_point()
            chunk = min(seconds, WAIT_STEP)
            with anyio.CancelScope() as nap:
                self._nap = nap
                try:
                    await self._sleep(chunk)
                finally:
                    self._nap = None
            if self._look_asked and self._scheduled is None:
                return  # the schedule waits for a target: it asks again now
            seconds -= chunk
        await self._safe_point()

    async def _trigger(self, path: PathKey, row: PlanRow, target: Target | None) -> bool:
        """Fire the first trigger that is due before this frame; whether one was.

        A meridian flip goes before anything else, and may wait for the meridian.
        """
        triggers = [t for scope in self._scopes for t in scope.container.triggers]
        flip = next((t for t in triggers if isinstance(t, FlipTrigger)), None)
        if flip is not None and await self._flip(flip, path, row, target):
            return True
        for trigger in triggers:
            # None for the flip, seen to above, and for the limit, the guard's.
            reason = self._due(trigger, row)
            if reason is None:
                continue
            self._event(EventKind.TRIGGER, f"{trigger.kind}: {reason}", path)
            here = tuple(path.split("."))
            # Counted from now whether it worked or was given up: never twice in a row.
            if isinstance(trigger, DitherTrigger):
                self._checkpoint.since_dither = 0
                await self._action(trigger.dither, here, target)
            elif isinstance(trigger, RecenterTrigger):
                self._checkpoint.since_recenter = 0
                await self._action(trigger.recenter, here, target)
            else:
                await self._action(Autofocus(), here, target)
            return True
        return False

    async def _flip(
        self, trigger: FlipTrigger, path: PathKey, row: PlanRow, target: Target | None
    ) -> bool:
        """Flip, or wait for the meridian, when the frame would end past the flip point;
        whether it did either (ADR 0033)."""
        ha = self._minutes_past(target)
        if ha is None:
            return False
        frame = ((row.exposure or 0) + FRAME_OVERHEAD) / 60
        if ha + frame <= trigger.after:
            self._waiting_meridian = False
            return False
        if ha < 0:
            # Too close to flip after this frame, too early to flip now: wait.
            if not self._waiting_meridian:
                self._waiting_meridian = True
                self._event(
                    EventKind.TRIGGER, f"flip: waiting {-ha:.1f} min for the meridian", path
                )
            self._current = path
            await self._wait(min(-ha * 60, WAIT_POLL))
            return True
        self._waiting_meridian = False
        self._event(EventKind.TRIGGER, f"flip: {ha:+.1f} min past the meridian", path)
        self._flipping = True
        try:
            await self._action(trigger.flip, tuple(path.split(".")), target)
        finally:
            self._flipping = False
        return True

    def _minutes_past(self, target: Target | None) -> float | None:
        """Minutes the target is past the meridian, when a flip is still due: the mount went
        to it east of the meridian, or its last flip is not known to have worked; else None
        (nothing to flip)."""
        checkpoint = self._checkpoint
        if checkpoint.pointed_ha is None or checkpoint.pointed_ha >= 0:
            return None
        if target is None or target.ra is None or target.dec is None:
            return None
        if checkpoint.pointed is not None and checkpoint.pointed != target:
            return None
        return sky.hour_angle(self._where(), target.ra, target.dec, self._now()) * 60

    def _pointed_at(self, target: Target | None) -> None:
        checkpoint = self._checkpoint
        place = self._place()
        if place is None or target is None or target.ra is None or target.dec is None:
            checkpoint.pointed_ha, checkpoint.pointed = None, None
            return
        ha = sky.hour_angle(place, target.ra, target.dec, self._now())
        if _place_of(target) in checkpoint.unflipped:
            # Not proof of the other side of the pier: flip, and guard, as before.
            ha = min(ha, -1 / 3600)
        checkpoint.pointed_ha = ha
        checkpoint.pointed_side = None
        checkpoint.pointed = target
        checkpoint.still = False
        self._guarded, self._guiding_on = False, None

    async def _guard(self) -> None:
        """Stop tracking a target well past its flip point with no flip under way, paused
        included: a mount tracking into its pier is what must never happen (ADR 0033). Where
        frames never flip it, past their own limit."""
        refused = False
        while True:
            await self._guard_sleep(GUARD_POLL)
            if self._state in (RunState.ENDING, RunState.FINISHED):
                continue
            if self._flipping and self._step is not None:
                continue  # a try moves the mount; between tries it tracks: guarded then
            limit = self._tracking_limit()
            stay = limit is not None
            if limit is None:
                limit = max((t.after + GUARD_MARGIN for t in self._flip_triggers()), default=None)
            if limit is None:
                continue
            try:
                ha = self._minutes_past(self._checkpoint.pointed)
            except ValueError:
                continue
            if ha is None or ha <= limit:
                refused = False  # the next one is another refusal, to be said
                continue
            if self._guarded and not (stay and self._moves_again()):
                continue
            self._guarded = True
            message = f"{ha:.0f} min past the meridian without a flip: tracking stopped"
            try:
                guiding_on = await self._executor.stop_tracking(stay=stay)
            except Exception as e:
                self._guarded = False  # at every look, until it stops
                if refused:
                    continue  # said already
                refused = True
                message = f"{ha:.0f} min past the meridian without a flip; tracking on: {e}"
            else:
                refused = False
                again, self._guiding_on = self._guiding_on is not None, guiding_on
                if stay:
                    self._checkpoint.still = True
                    await self._save()
                if again:
                    continue  # said already
                if guiding_on is not None:
                    message = f"{message}; {guiding_on}"
            log.warning("sequence %s: %s", self._sequence.name, message)
            self._event(EventKind.RECOVERY, message, self._current, {"guard": True})

    def _tracking_limit(self) -> float | None:
        """Minutes past the meridian at which the frames being taken stop tracking."""
        triggers = (t for scope in self._scopes for t in scope.container.triggers)
        return max((t.after for t in triggers if isinstance(t, TrackingLimitTrigger)), default=None)

    def _stays(self) -> bool:
        """Whether a timelapse goes on where its limit stopped the tracking."""
        return self._checkpoint.still and self._tracking_limit() is not None

    def _moves_again(self) -> bool:
        """Whether something moves the mount the limit stopped: its tracking, on again after
        a restart or by hand, or PHD2. By hand during a pause is up to the user."""
        if self._guiding_on is not None:
            return True
        return (
            self._checkpoint.still and self._state is RunState.RUNNING and self._executor.tracking()
        )

    def _flip_triggers(self) -> list[FlipTrigger]:
        found: list[FlipTrigger] = []

        def walk(container: Container) -> None:
            found.extend(t for t in container.triggers if isinstance(t, FlipTrigger))
            for child in container.children:
                if isinstance(child, Container):
                    walk(child)

        def walk_all(container: Container) -> None:
            walk(container)
            for child in container.children:
                if isinstance(child, Schedule):
                    walk(child.each)  # a target the schedule left keeps its guard
                elif isinstance(child, Container):
                    walk_all(child)

        walk_all(self._sequence.targets)
        return found

    def _due(self, trigger: Trigger, row: PlanRow) -> str | None:
        if isinstance(trigger, DitherTrigger):
            return trigger.due(self._checkpoint.since_dither)
        if isinstance(trigger, RecenterTrigger):
            return trigger.due(self._checkpoint.since_recenter)
        if isinstance(trigger, FlipTrigger | TrackingLimitTrigger):
            return None
        return trigger.due(
            self._checkpoint.focus,
            filter=row.filter if row.filter is not None else self._filter,
            temperature=self._executor.focuser_temperature(),
            now=self._now(),
            started=self._checkpoint.started,
        )

    def _focused(self) -> None:
        self._checkpoint.focus = FocusMemory(
            time=self._now(),
            filter=self._filter,
            temperature=self._executor.focuser_temperature(),
        )

    async def _run_step[T](
        self, path: PathKey, step: Callable[[], Awaitable[T]]
    ) -> _Done[T] | None:
        """Run one step, which a pause or a stop asked for ``now`` may drop (``None``)."""
        self._current = path
        with anyio.CancelScope() as scope:
            self._step = scope
            self._on_change()
            if self._flipping:
                self._guarded = False  # each try may leave the mount tracking again
            try:
                return _Done(await step())
            finally:
                self._step = None
        return None

    async def _safe_point(self) -> None:
        while True:
            if self._stop_asked is not None:
                raise _Stop(self._stop_asked)
            if not self._pause_asked:
                break
            await self._pause()
        if self._look_asked and self._scheduled is not None:
            raise _Preempt("asked")
        now = self._now()
        for scope in self._scopes:
            for condition in scope.container.conditions:
                if not self._holds(condition, scope.target, now):
                    raise _ConditionEnded(scope.path, condition)

    def _holds(self, condition: Condition, target: Target | None, now: datetime) -> bool:
        match condition:
            case UntilTime():
                return condition.holds(now)
            case UntilDawn():
                return now < sky.dawn(self._where(), now, condition.darkness)
            case WhileAbove():
                return self._above(target, condition.altitude, now)

    def _above(self, target: Target | None, minimum: float, now: datetime) -> bool:
        if self._stays():
            return True
        if not _located(target):
            if self._checkpoint.aimed is not None:
                return True  # framed where nothing says where: the altitude is unknown
            raise ValueError("an altitude needs a target with coordinates")
        return self._high(target, minimum, now)

    def _high(self, target: Target, minimum: float, now: datetime) -> bool:
        assert target.ra is not None
        assert target.dec is not None
        altitude, horizon = sky.altitude(self._where(), target.ra, target.dec, now)
        return altitude >= max(minimum, horizon)

    def _where(self) -> sky.Place:
        place = self._place()
        if place is None:
            raise ValueError("the site is unknown: choose the site")
        return place

    async def _wait_for(self, wait: Wait, path: tuple[str, ...], target: Target | None) -> None:
        """Wait until the time, the dusk or the altitude, through safe points."""

        def ready() -> bool:
            now = self._now()
            if wait.time is not None:
                return now >= wait.time
            if wait.dusk is not None:
                return sky.dark(self._where(), now, wait.dusk)
            assert wait.altitude is not None
            return self._above(target, wait.altitude, now)

        here = key(path)
        self._current = here
        started = self._now()
        while not ready():
            self._on_change()
            await self._wait(WAIT_POLL)
        waited = (self._now() - started).total_seconds()
        self._event(EventKind.ACTION, "wait", here, {"waited": round(waited)})
        await self._save()

    async def _ask(self, prompt: Prompt, path: tuple[str, ...]) -> None:
        """Stop, as a pause does, until the user says the rig is ready."""
        here = key(path)
        self._current = here
        self._prompt = prompt
        self._event(EventKind.PROMPT, prompt.frame_type, here, {"frame_type": prompt.frame_type})
        self._pause_asked = True
        self._resume = anyio.Event()
        self._set_state(RunState.PAUSING)
        try:
            await self._safe_point()
        finally:
            self._prompt = None
            self._on_change()
        self._event(EventKind.ACTION, "prompt", here, {"frame_type": prompt.frame_type})
        await self._save()

    def _aimed(self, found: dict[str, Json]) -> Target:
        """The target an aim found, for every container that names none."""
        ra, dec, name = found.get("ra"), found.get("dec"), found.get("name")
        coordinates = isinstance(ra, int | float) and isinstance(dec, int | float)
        aimed = Target(
            name=name if isinstance(name, str) and name else "Untitled",
            ra=float(ra) if coordinates and isinstance(ra, int | float) else None,
            dec=float(dec) if coordinates and isinstance(dec, int | float) else None,
        )
        self._checkpoint.aimed = aimed
        for scope in self._scopes:
            if scope.container.target is None:
                scope.target = aimed
        return aimed

    # -- schedules ------------------------------------------------------------------

    async def _schedule(self, schedule: Schedule, path: tuple[str, ...]) -> None:
        """Take the plan's targets until none has frames left; with none up, wait."""
        here = key(path)
        scheduler = self._scheduler
        if scheduler is None:
            raise ValueError("this sequence takes a plan's targets, and there is no plan")
        waiting = False
        why = "start"
        while True:
            await self._safe_point()
            now = self._now()
            self._look_asked = False
            choice = scheduler.choose(now, self._left_out(now))
            if choice is None:
                if not scheduler.pending():
                    return
                if not waiting:
                    waiting = True
                    self._event(EventKind.TARGET, "none up", here, {"target": None, "why": "none"})
                self._current = here
                self._on_change()
                saved = self._checkpoint.saved
                if saved is None or now - saved >= SAVE_WAITING:
                    await self._save()
                await self._wait(WAIT_POLL)
                continue
            waiting = False
            why = await self._take(schedule, path, choice, why)

    async def _take(
        self, schedule: Schedule, path: tuple[str, ...], choice: Choice, why: str
    ) -> str:
        """Take ``choice`` until it is done, sets, fails or another comes first; why the
        next target is taken."""
        children = list(schedule.each.children)
        if schedule.focus_first and self._checkpoint.focus.time is None:
            children.append(Autofocus())
        children.append(ExposurePlan(rows=choice.rows, order="in_turn", save=schedule.save))
        container = schedule.each.model_copy(
            update={"name": choice.target.name, "target": choice.target, "children": children}
        )
        inner = (*path, choice.key)
        here = key(inner)
        # Taken before in this run: its frames are the scheduler's, not the checkpoint's.
        self._forget_inside(here)
        checkpoint = self._checkpoint
        checkpoint.finished = [p for p in checkpoint.finished if p != here]
        checkpoint.iterations.pop(here, None)
        scheduled = _Scheduled(
            choice, schedule, container, here, f"{here}.{len(children) - 1}", self._now()
        )
        # Its rows are what is left: a row's index may be another line's than last time.
        for row_key in [k for k in self._stars if k[0] == scheduled.plan]:
            del self._stars[row_key]
        self._scheduled = scheduled
        data: dict[str, Json] = {"target": choice.key, "name": choice.target.name, "why": why}
        self._event(EventKind.TARGET, choice.target.name, here, data)
        try:
            await self._container(container, inner, None)
        except _Preempt as preempt:
            return preempt.why
        finally:
            self._scheduled = None
            self._on_change()
        if scheduled.skipped or scheduled.frames == 0:
            # Given up, or set before a frame: the others first for a while.
            until = self._now() + SKIP_TARGET
            self._skipped[choice.key] = until
            left_out: dict[str, Json] = {
                "target": choice.key,
                "name": choice.target.name,
                "why": "left_out",
                "until": until.isoformat(timespec="seconds"),
            }
            self._event(EventKind.TARGET, choice.target.name, here, left_out)
        return "next"

    def _look(self, plan: PathKey, index: int) -> None:
        """Before a frame of a schedule's target: once its minutes went by or a line ended,
        leave the target when another comes first, or when it changed."""
        scheduled = self._scheduled
        if scheduled is None or scheduled.plan != plan or self._scheduler is None:
            return
        if not self._scheduler.unchanged(scheduled.choice):
            raise _Preempt("changed")  # edited, done, or gone from the plan: before any frame
        now = self._now()
        line_ended = scheduled.row is not None and scheduled.row != index
        minutes = (now - scheduled.looked).total_seconds() / 60
        if not line_ended and minutes < scheduled.schedule.every:
            return
        scheduled.looked, scheduled.row = now, index
        choice = self._scheduler.choose(now, self._left_out(now))
        if choice is None:
            return  # nothing up: this one's own conditions say when it sets
        if choice.key != scheduled.choice.key:
            raise _Preempt("priority")

    async def _count(self, choice: Choice, row: int) -> None:
        assert self._scheduler is not None
        try:
            await self._scheduler.taken(choice, row)
        except OSError as e:  # the frame is kept: only the plan's count on disk is behind
            message = f"cannot count a frame of {choice.target.name} in the plan: {e}"
            log.warning("sequence %s: %s", self._sequence.name, message)
            if not self._uncounted:
                self._uncounted = True
                self._event(EventKind.FAILED, message, self._current, GOES_ON)

    def _left_out(self, now: datetime) -> set[str]:
        for target in [t for t, until in self._skipped.items() if until <= now]:
            del self._skipped[target]
        return set(self._skipped)

    async def _pause(self) -> None:
        self._pause_asked = False
        await self._save()
        await self._executor.paused()
        # Paused once the rig is lent back, unless resumed or stopped meanwhile.
        if not self._resume.is_set():
            self._set_state(RunState.PAUSED)
            self._event(EventKind.PAUSED, "paused", self._current)
            await self._resume.wait()
        await self._executor.resumed()
        if self._stop_asked is None:
            self._set_state(RunState.RUNNING)
            self._event(EventKind.RESUMED, "resumed", self._current)
        # Someone may have used the rig meanwhile.
        self._filter = None

    # -- reporting ------------------------------------------------------------------

    def status(self) -> dict[str, Json]:
        """The run as the state shows it."""
        checkpoint = self._checkpoint
        rows: dict[str, Json] = {}
        for path, node, target in _work(self._sequence):
            finished = path in checkpoint.finished or _inside_finished(path, checkpoint.finished)
            name = target.name if target is not None else None
            if name is None and checkpoint.aimed is not None:
                name = checkpoint.aimed.name
            if isinstance(node, Flats):
                rows[path] = {
                    "target": name,
                    "frame_type": "flat",
                    "rows": [
                        {
                            "filter": node.filter,
                            "exposure": None,
                            "count": node.count,
                            "done": node.count if finished else self._flats.get(path, 0),
                        }
                    ],
                }
                continue
            progress = checkpoint.plans.get(path)
            done = progress.done if progress is not None else [0] * len(node.rows)
            if finished:
                done = [row.count for row in node.rows]
            rows[path] = {
                "target": name,
                "frame_type": node.frame_type,
                "timelapse": node.timelapse is not None,
                "rows": [
                    {
                        "filter": row.filter,
                        "exposure": row.exposure,
                        "delay": row.delay,
                        "count": row.count,
                        "done": done[i],
                    }
                    for i, row in enumerate(node.rows)
                ],
            }
        scheduled = self._scheduled
        if scheduled is not None:
            progress = checkpoint.plans.get(scheduled.plan)
            choice = scheduled.choice
            rows[scheduled.plan] = {
                "target": choice.target.name,
                "frame_type": "light",
                "rows": [
                    {
                        "filter": row.filter,
                        "exposure": row.exposure,
                        "count": row.count + choice.done[i],
                        "done": choice.done[i] + (progress.done[i] if progress else 0),
                    }
                    for i, row in enumerate(choice.rows)
                ],
            }
        return {
            "run": checkpoint.run,
            "sequence": checkpoint.sequence,
            "name": self._sequence.name,
            "state": self._state.value,
            "started": checkpoint.started.isoformat(timespec="seconds"),
            "restarts": checkpoint.restarts,
            "current": self._current,
            "step": self._describe(self._current),
            "plans": rows,
            "outcome": self._outcome.value if self._outcome is not None else None,
            "error": self._error,
            "next_frame": self._next_frame(),
            "prompt": frame_class(self._prompt.frame_type) if self._prompt is not None else None,
            "target": scheduled.choice.key if scheduled is not None else None,
        }

    def _next_frame(self) -> str | None:
        """When the frame that waits for its delay starts."""
        gap = self._gap
        if gap is None or self._state is not RunState.RUNNING or self._current != gap.path:
            return None
        if self._step is not None or gap.left(self._now()) <= 0:
            return None
        return gap.until.isoformat(timespec="milliseconds")

    def _describe(self, path: PathKey | None) -> dict[str, Json] | None:
        """The node at ``path``, as the monitor shows it (an exposure plan by its kind)."""
        node = self._node(path)
        if node is None or isinstance(node, Container):
            return None
        if isinstance(node, ExposurePlan):
            return {"kind": node.kind, "frame_type": node.frame_type}
        return node.model_dump(mode="json")

    def _node(self, path: PathKey | None) -> Node | None:
        if not path:
            return None
        scheduled = self._scheduled
        node: Node | None
        if scheduled is not None and (path + ".").startswith(scheduled.path + "."):
            # Inside the target a schedule takes: its container is not in the tree.
            node = scheduled.container
            rest = path[len(scheduled.path) :].split(".")[1:]
        else:
            first, *rest = path.split(".")
            parts = {"start": self._sequence.start, "targets": self._sequence.targets}
            node = parts.get(first, self._sequence.end if first == "end" else None)
        for part in rest:
            if not isinstance(node, Container) or not part.isdigit():
                return None
            children = node.children
            node = children[int(part)] if int(part) < len(children) else None
        return node

    def _set_state(self, state: RunState) -> None:
        self._state = state
        self._on_change()

    def _event(
        self,
        kind: EventKind,
        message: str,
        path: PathKey | None = None,
        data: dict[str, Json] | None = None,
    ) -> None:
        self._on_event(Event(self._now(), kind, message, path, data or {}))

    async def _save(self) -> None:
        """Write the checkpoint. One that cannot be written costs only resuming from here
        after a restart: the run goes on."""
        if self._save_to is None:
            return
        self._checkpoint.saved = self._now()
        try:
            await self._save_to(self._checkpoint)
        except OSError as e:
            log.warning("sequence %s: cannot keep where it is: %s", self._sequence.name, e)
            if not self._unsaved:
                self._unsaved = True
                message = f"cannot keep where the run is, to go on after a restart: {e}"
                self._event(EventKind.FAILED, message, self._current, GOES_ON)
        else:
            self._unsaved = False


def _located(target: Target | None) -> TypeGuard[Target]:
    return target is not None and target.ra is not None and target.dec is not None


def _timelapses(
    container: Container, path: tuple[str, ...]
) -> Iterator[tuple[PathKey, ExposurePlan]]:
    for i, child in enumerate(container.children):
        if isinstance(child, Container):
            yield from _timelapses(child, (*path, str(i)))
        elif isinstance(child, ExposurePlan) and child.timelapse is not None:
            yield key((*path, str(i))), child


def _place_of(target: Target) -> str:
    return f"{target.ra},{target.dec}"


def _ignore(_: Event) -> None:
    pass


def _work(sequence: Sequence) -> list[tuple[PathKey, ExposurePlan | Flats, Target | None]]:
    """Every exposure plan and flats step, with its place and target, in the tree's order."""
    found: list[tuple[PathKey, ExposurePlan | Flats, Target | None]] = []

    def walk(container: Container, path: tuple[str, ...], target: Target | None) -> None:
        target = container.target or target
        for i, child in enumerate(container.children):
            child_path = (*path, str(i))
            if isinstance(child, Container):
                walk(child, child_path, target)
            elif isinstance(child, ExposurePlan | Flats):
                found.append((key(child_path), child, target))

    for part in ("start", "targets", "end"):
        walk(getattr(sequence, part), (part,), None)
    return found


def _inside_finished(path: PathKey, finished: list[PathKey]) -> bool:
    return any(path.startswith(f + ".") for f in finished)
