# Starlette's TestClient is typed against `httpx2`; see test_api.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Timelapses: a group of lights neither stacked, solved nor centred, the delay between
frames, and the video made of them."""

from __future__ import annotations

import json
import math
import shutil
import stat
import threading
import time
from collections.abc import Callable
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, cast

import anyio
import cv2
import numpy as np
import pytest
from astropy.io import fits  # pyright: ignore[reportMissingTypeStubs]
from fastapi.testclient import TestClient
from owner import pair_owner
from pydantic import ValidationError
from test_calibration_library import row as catalog_row
from test_sequence import DIAGUITAS, START, Rig, at_site, before_the_meridian, frames
from test_sequence_service import Recorder, service_on, until
from test_sequence_service import Rig as ServiceRig

from nocs.api.app import create_app
from nocs.api.schemas import TimelapseState
from nocs.config import Settings
from nocs.guiding import GuidingError, GuidingNotReadyError, NotSettledError
from nocs.imaging import movie
from nocs.imaging.movie import Measured
from nocs.imaging.pipeline import Stretch
from nocs.jobs import JobContext, JobManager
from nocs.sequence import (
    Checkpoint,
    Container,
    Event,
    EventKind,
    ExposurePlan,
    FrameResult,
    Outcome,
    PlanRow,
    Runner,
    RunState,
    Sequence,
    StepError,
)
from nocs.sequence.model import (
    Aim,
    Autofocus,
    FlipTrigger,
    Group,
    Guide,
    Slew,
    Template,
    Timelapse,
    TrackingLimitTrigger,
    Unpark,
    Wait,
    needs_site,
)
from nocs.sequence.rig import RigExecutor
from nocs.sequence.runner import PlanProgress
from nocs.sequence.template import estimate, expand, segments
from nocs.state import Json, StateStore
from nocs.storage import FrameRow, FrameUnavailableError, SavedFrame, StorageError, StorageService
from nocs.timelapse import TimelapseService

_fits: Any = fits


def lapse(count: int = 3, **fields: Any) -> Group:
    timelapse = fields.pop("timelapse", Timelapse())
    return Group(exposure=10, count=count, timelapse=timelapse, **fields)


def template(*groups: Group, **fields: object) -> Template:
    return Template.model_validate({"name": "Dusk", "groups": list(groups), **fields})


def kinds(sequence: Sequence, index: int = 0) -> list[str]:
    segment = sequence.targets.children[index]
    assert isinstance(segment, Container)
    return [c.kind for c in segment.children]


# -- the template -------------------------------------------------------------------


def test_a_timelapse_neither_solves_nor_centres() -> None:
    made = expand(template(lapse(delay=5), guide=True, center=True, recenter_every=5))
    assert made.start.children == []  # the mount stays as it is, parked too
    [segment] = made.targets.children
    assert isinstance(segment, Container)
    dusk, aim, high, imaging = segment.children
    assert dusk == Wait(dusk="astronomical")
    assert aim == Aim(solve=False)
    assert high == Wait(altitude=30)
    assert isinstance(imaging, Container)
    guide, focus, plan = imaging.children
    assert guide == Guide(on=True, optional=True)
    assert segment.triggers == []
    assert focus == Autofocus(optional=True)
    assert isinstance(plan, ExposurePlan)
    assert plan.timelapse == Timelapse()
    assert plan.rows[0].delay == 5
    # Between frames, only the flip: no autofocus, dither, nor look at the pointing.
    assert imaging.triggers == [FlipTrigger()]


def test_without_the_flip_a_timelapse_stops_tracking_past_the_meridian() -> None:
    bare = {"start_at_dusk": False, "until_dawn": False, "min_altitude": None}
    made = expand(template(lapse(), flip=False, flip_after=8, **bare))
    [segment] = made.targets.children
    assert isinstance(segment, Container)
    imaging = segment.children[-1]
    assert isinstance(imaging, Container)
    assert (segment.triggers, imaging.triggers) == ([TrackingLimitTrigger(after=8)], [])
    assert needs_site(made)


def test_each_timelapse_is_a_segment_of_its_own() -> None:
    light = Group(filter="L", exposure=60, count=5)
    cut = list(segments(template(light, light, lapse(), lapse(), light)))
    assert [len(s.groups) for s in cut] == [2, 1, 1, 1]
    assert expand(template(lapse(), light)).start.children == [Unpark()]


def test_lights_solve_what_a_timelapse_only_pointed_at() -> None:
    light = Group(filter="L", exposure=60, count=5)
    made = expand(template(lapse(), light, start_at_dusk=False, min_altitude=None))
    # The timelapse may have stopped tracking: back to it, then solved.
    assert kinds(made, 1) == ["slew", "aim", "container"]
    lights = made.targets.children[1]
    assert isinstance(lights, Container)
    assert lights.children[:2] == [Slew(), Aim()]
    flat = Group(frame_type="flat", exposure=1, count=5)
    made = expand(template(light, flat, lapse(), start_at_dusk=False, min_altitude=None))
    assert kinds(made, 2) == ["prompt", "aim", "slew", "container"]  # back from the panel
    made = expand(template(light, lapse(), start_at_dusk=False, min_altitude=None))
    assert kinds(made, 1) == ["aim", "container"]
    # Nothing goes to a target before it is high enough.
    made = expand(template(lapse(), light, lapse(), flat, lapse(), light, start_at_dusk=False))
    assert kinds(made, 1) == ["wait", "slew", "aim", "container"]
    assert kinds(made, 4) == ["prompt", "aim", "wait", "slew", "container"]
    assert kinds(made, 5) == ["aim", "wait", "slew", "container"]


def test_a_timelapse_focuses_through_its_own_filter() -> None:
    made = expand(template(lapse(filter="L"), start_at_dusk=False, min_altitude=None))
    [segment] = made.targets.children
    assert isinstance(segment, Container)
    imaging = segment.children[-1]
    assert isinstance(imaging, Container)
    assert [c.kind for c in imaging.children] == ["filter", "autofocus", "expose"]


def test_only_lights_have_a_delay_or_are_a_timelapse() -> None:
    dark = Group(frame_type="dark", exposure=10, count=2, delay=30, timelapse=Timelapse())
    assert (dark.delay, dark.timelapse) == (0, None)
    with pytest.raises(ValidationError):
        Group(exposure=1, count=1, delay=-1)
    with pytest.raises(ValidationError):
        Timelapse(fps=0)


def test_a_delay_counts_in_the_estimate_once_it_is_longer_than_the_overhead() -> None:
    assert estimate(template(lapse(10))).duration == 10 * 13
    assert estimate(template(lapse(10, delay=2))).duration == 10 * 13
    assert estimate(template(lapse(10, delay=20))).duration == 10 * 30


# -- the runner ---------------------------------------------------------------------


def plain(*rows: PlanRow, timelapse: Timelapse | None = None) -> Sequence:
    plan = ExposurePlan(rows=list(rows), order="in_turn", timelapse=timelapse)
    return Sequence(name="lapse", targets=Container(children=[plan]))


class Stamped(Rig):
    """Notes when each frame starts; reading and saving one takes ``overhead``."""

    def __init__(self, overhead: float = 3) -> None:
        super().__init__()
        self.starts: list[float] = []
        self.overhead = overhead

    async def frame(self, plan: ExposurePlan, row: PlanRow, target: Any) -> FrameResult:
        self.starts.append((self.time - START).total_seconds())
        result = await super().frame(plan, row, target)
        self.time += timedelta(seconds=self.overhead)
        return replace(result, since_exposure=self.overhead)


def quick(sequence: Sequence, rig: Rig, **more: Any) -> Runner:
    return Runner(sequence, rig, now=rig.now, sleep=rig.sleep, **more)


async def test_the_delay_runs_from_the_end_of_an_exposure() -> None:
    rig = Stamped()
    rows = (
        PlanRow(exposure=10, count=3, delay=20),
        PlanRow(exposure=10, count=2, delay=1),
    )
    seen: list[Json] = []
    runner = quick(plain(*rows), rig, on_change=lambda: seen.append(runner.status()["next_frame"]))
    assert await runner.run() is Outcome.COMPLETED
    # 10 s + 20 s, the 3 s of overhead within; none after a row's last frame; and a delay
    # shorter than the overhead costs nothing.
    assert rig.starts == [0, 30, 60, 73, 86]
    assert "2026-11-01T00:00:30.000+00:00" in seen
    assert seen[-1] is None


async def test_a_stop_takes_effect_during_a_delay() -> None:
    rig = Stamped()
    sequence = plain(PlanRow(exposure=10, count=3, delay=3600))
    runner = quick(sequence, rig)
    sleep = rig.sleep

    async def stopping(seconds: float) -> None:
        if rig.slept > 60:
            runner.stop(now=True)
        await sleep(seconds)

    runner._sleep = stopping  # pyright: ignore[reportPrivateUsage]
    assert await runner.run() is Outcome.STOPPED
    assert rig.starts == [0]
    assert rig.slept < 120


async def test_setting_the_clock_back_does_not_hold_the_next_frame() -> None:
    rig = Stamped()
    set_back = False

    async def sleep(seconds: float) -> None:
        nonlocal set_back
        await rig.sleep(seconds)
        if not set_back:
            set_back = True
            rig.time -= timedelta(hours=1)

    runner = Runner(plain(PlanRow(exposure=10, count=2, delay=60)), rig, now=rig.now, sleep=sleep)
    assert await runner.run() is Outcome.COMPLETED
    assert rig.slept <= 90  # the look during which it happened is lost, no more


async def test_rows_that_take_turns_keep_their_delay() -> None:
    rig = Stamped()
    rows = [PlanRow(exposure=10, count=2, delay=50) for _ in range(2)]
    plan = ExposurePlan(rows=rows, batch=1)
    sequence = Sequence(name="x", targets=Container(children=[plan]))
    assert await quick(sequence, rig).run() is Outcome.COMPLETED
    assert rig.starts == [0, 60, 120, 180]


@pytest.mark.parametrize(
    "odd",
    [
        {"frame_type": "dark"},
        {"save": False},
        {"rows": [PlanRow(exposure=1, count=1), PlanRow(exposure=2, count=1)]},
    ],
)
def test_a_timelapse_is_one_row_of_saved_lights(odd: dict[str, Any]) -> None:
    plain_plan = {"rows": [PlanRow(exposure=1, count=2)], "timelapse": Timelapse()}
    assert ExposurePlan.model_validate(plain_plan)
    with pytest.raises(ValidationError, match="a timelapse is"):
        ExposurePlan.model_validate({**plain_plan, **odd})


async def test_clouds_do_not_stop_a_timelapse() -> None:
    rig = Rig()
    rig.stars = lambda n: 0
    row = PlanRow(exposure=10, count=4)
    runner = quick(plain(row, timelapse=Timelapse()), rig)
    assert await runner.run() is Outcome.COMPLETED
    assert len(frames(rig)) == 4
    assert rig.slept == 0


async def test_a_timelapse_goes_on_without_the_focus_or_guiding_it_cannot_have() -> None:
    rig = Rig()
    rig.errors["autofocus"] = [StepError("clouds", "no stars")]
    rig.errors["guide"] = [StepError("guiding", "no guide star")]
    events: list[Event] = []
    children = expand(
        template(lapse(), guide=True, start_at_dusk=False, until_dawn=False, min_altitude=None)
    )
    runner = quick(children, rig, on_event=events.append, place=lambda: DIAGUITAS)
    assert await runner.run() is Outcome.COMPLETED
    assert [rig.calls.count(c) for c in ("autofocus", "guide")] == [1, 2]  # one switches it off
    assert len(frames(rig)) == 3
    assert rig.slept == 0
    skipped = [e.message for e in events if e.kind is EventKind.SKIPPED]
    assert skipped == ["guide", "autofocus"]


async def test_a_device_that_fails_an_optional_step_is_still_recovered() -> None:
    rig = Rig()
    rig.errors["autofocus"] = [StepError("device", "no answer", role="focuser")]
    sequence = Sequence(name="x", targets=Container(children=[Autofocus(optional=True)]))
    assert await quick(sequence, rig).run() is Outcome.COMPLETED
    assert rig.calls == ["autofocus", "recover focuser 1", "autofocus"]
    # One that never comes back costs the step, not the night.
    rig.errors["autofocus"] = [StepError("device", "no answer", role="focuser")] * 20
    assert await quick(sequence, rig).run() is Outcome.COMPLETED


async def test_lights_aim_again_after_a_timelapse_which_does_not_after_lights() -> None:
    row = PlanRow(exposure=1, count=1)

    async def aims(*solve: bool) -> int:
        rig = Rig()
        children = [n for s in solve for n in (Aim(solve=s), ExposurePlan(rows=[row]))]
        sequence = Sequence(name="x", targets=Container(children=list(children)))
        assert await quick(sequence, rig).run() is Outcome.COMPLETED
        return rig.calls.count("aim")

    assert await aims(False, False) == 1
    assert await aims(False, True, True) == 2
    assert await aims(True, False, True) == 1


async def limited(rig: Rig, minutes: float, *after: Group) -> tuple[list[Event], Runner]:
    """A timelapse without a flip of a target ``minutes`` before the meridian."""
    events: list[Event] = []
    target = before_the_meridian(minutes)
    rig.aim = {"name": target.name, "ra": target.ra, "dec": target.dec}
    row = Group(exposure=60, count=40, timelapse=Timelapse())
    groups = [row, *after]
    made = expand(template(*groups, flip=False, until_dawn=False, start_at_dusk=False, focus=None))
    runner = at_site(made, rig, events)

    async def guard_sleep(_: float) -> None:
        await anyio.lowlevel.checkpoint()

    runner._guard_sleep = guard_sleep  # pyright: ignore[reportPrivateUsage]
    assert await runner.run() is Outcome.COMPLETED
    return events, runner


async def test_tracking_stops_past_the_meridian_and_the_timelapse_goes_on() -> None:
    rig = Rig()
    events, _ = await limited(rig, 10)
    assert rig.calls.count("stop tracking") == 1
    assert len(frames(rig)) == 40
    before = rig.calls[: rig.calls.index("stop tracking")]
    assert 14 <= len([c for c in before if c.startswith("-")]) <= 17  # 10 + 5 minutes
    assert [e.data["guard"] for e in events if e.kind is EventKind.RECOVERY] == [True]
    assert "flip" not in rig.calls


async def test_a_timelapse_after_the_limit_does_not_wait_for_its_target() -> None:
    rig = Rig()
    # Ten hours later the target is under the horizon; the camera, where it was.
    long = Group(exposure=3600, count=10, timelapse=Timelapse())
    _, runner = await limited(rig, 10, long, lapse(3))
    assert len(frames(rig)) == 53
    assert rig.slept < 3600
    assert runner.checkpoint.still


async def test_a_restart_after_the_limit_goes_on_at_once() -> None:
    target = before_the_meridian(-60 * 9)
    rig = Rig()
    row = Group(exposure=60, count=3, timelapse=Timelapse())
    made = expand(template(row, flip=False, until_dawn=False, start_at_dusk=False, focus=None))
    first = at_site(made, rig)
    kept = first.checkpoint.model_copy(update={"aimed": target, "aim_solves": False})
    kept.still = True
    runner = quick(made, rig, place=lambda: DIAGUITAS, checkpoint=kept)
    assert await runner.run() is Outcome.COMPLETED
    assert len(frames(rig)) == 3
    assert rig.slept == 0


async def test_lights_after_a_timelapse_wait_for_the_target_before_going_to_it() -> None:
    rig = Rig()
    long = Group(exposure=3600, count=10, timelapse=Timelapse())
    _, runner = await limited(rig, 10, long, Group(exposure=60, count=1))
    slew = rig.calls.index(next(c for c in rig.calls if c.startswith("slew")))
    assert rig.calls.index("aim", slew) > slew
    assert rig.slept > 3600  # until it rose again
    assert not runner.checkpoint.still


def one(target_minutes: float, *groups: Group, **more: Any) -> tuple[Rig, Sequence]:
    """A rig framing a target ``target_minutes`` before the meridian, without the flip."""
    rig = Rig()
    target = before_the_meridian(target_minutes)
    rig.aim = {"name": target.name, "ra": target.ra, "dec": target.dec}
    asked = {"flip": False, "until_dawn": False, "start_at_dusk": False, "focus": None, **more}
    return rig, expand(template(*groups, **asked))


async def eager(_: float) -> None:
    await anyio.lowlevel.checkpoint()


async def test_a_tracking_that_comes_back_past_the_limit_is_stopped_again() -> None:
    rig, made = one(10, Group(exposure=60, count=40, timelapse=Timelapse()))

    def again(frame: int) -> None:
        if frame == 30:
            assert not rig.tracks
            rig.tracks = True  # by hand, or a driver that restarted

    rig.on_frame = again
    runner = quick(made, rig, place=lambda: DIAGUITAS, guard_sleep=eager)
    assert await runner.run() is Outcome.COMPLETED
    assert rig.stays == [True, True]
    assert not rig.tracks
    # The same, had the box restarted meanwhile.
    kept = Checkpoint(
        run="r",
        digest=made.digest(),
        started=START,
        aimed=before_the_meridian(-60),
        aim_solves=False,
        pointed=before_the_meridian(-60),
        pointed_ha=-1.0,
        still=True,
    )
    rig = Rig()
    assert rig.tracks
    runner = quick(made, rig, place=lambda: DIAGUITAS, guard_sleep=eager, checkpoint=kept)
    assert await runner.run() is Outcome.COMPLETED
    assert rig.stays == [True]


async def test_the_limit_holds_while_paused_and_leaves_the_user_the_mount() -> None:
    rig, made = one(2, Group(exposure=60, count=3, timelapse=Timelapse()), min_altitude=None)

    async def guard_sleep(_: float) -> None:
        await anyio.sleep(0.001)

    runner = quick(made, rig, place=lambda: DIAGUITAS, guard_sleep=guard_sleep)
    rig.on_frame = lambda n: runner.pause() if n == 1 else None
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(runner.run)
            while runner.state is not RunState.PAUSED:
                await anyio.lowlevel.checkpoint()
            assert rig.stays == []
            rig.time += timedelta(minutes=30)
            while not rig.stays:  # noqa: ASYNC110 (a fake rig, no event to wait on)
                await anyio.sleep(0.001)
            rig.tracks = True  # the user moves it by hand
            await anyio.sleep(0.02)
            assert rig.stays == [True]
            rig.on_frame = lambda _: None
            rig.gate = anyio.Event()
            runner.resume()
            while len(rig.stays) < 2:  # noqa: ASYNC110
                await anyio.sleep(0.001)
            rig.gate.set()
    assert rig.stays == [True, True]


async def test_darks_after_a_timelapse_keep_its_limit() -> None:
    dark = Group(frame_type="dark", exposure=60, count=40)
    flat = Group(frame_type="flat", exposure=1, count=2)
    light = Group(exposure=60, count=2)
    rig, made = one(10, lapse(2), dark, flat, light, lapse(2))
    limits = [bool(c.triggers) for c in made.targets.children if isinstance(c, Container)]
    assert limits == [True, True, False, False, True]
    rig, made = one(10, lapse(2), dark)
    runner = quick(made, rig, place=lambda: DIAGUITAS, guard_sleep=eager)
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.run)
        while runner.state is not RunState.PAUSED:  # it asks to cover the telescope
            await anyio.lowlevel.checkpoint()
        runner.resume()
    assert rig.stays == [True]


async def test_after_a_panel_a_timelapse_goes_back_only_to_what_is_up() -> None:
    flat = Group(frame_type="flat", exposure=1, count=2)
    for hours, back in ((1, True), (9, False)):
        long = Group(exposure=3600, count=hours, timelapse=Timelapse())
        rig, made = one(10, long, flat, lapse(2), min_altitude=None)
        runner = quick(made, rig, place=lambda: DIAGUITAS, guard_sleep=eager)
        async with anyio.create_task_group() as tg:
            tg.start_soon(runner.run)
            while runner.state is not RunState.FINISHED:
                if runner.state is RunState.PAUSED:
                    runner.resume()
                await anyio.lowlevel.checkpoint()
        assert any(c.startswith("slew") for c in rig.calls) is back
        assert len(frames(rig)) == hours + 4


async def test_guiding_that_does_not_stop_is_said_once_and_tried_again() -> None:
    rig, made = one(10, Group(exposure=60, count=40, timelapse=Timelapse()))
    asked = 0

    async def stop_tracking(*, stay: bool = False) -> str | None:
        nonlocal asked
        asked += 1
        rig.tracks = False
        return "guiding goes on: no answer" if asked < 3 else None

    rig.stop_tracking = stop_tracking
    events: list[Event] = []
    runner = quick(made, rig, place=lambda: DIAGUITAS, guard_sleep=eager, on_event=events.append)
    assert await runner.run() is Outcome.COMPLETED
    assert asked == 3
    [said] = [e.message for e in events if e.kind is EventKind.RECOVERY]
    assert said.endswith("tracking stopped; guiding goes on: no answer")


async def test_frames_without_their_guiding_are_said() -> None:
    rig = Rig()
    frame = rig.frame

    async def unguided(plan: ExposurePlan, row: PlanRow, target: Any) -> FrameResult:
        result = await frame(plan, row, target)
        return replace(result, unguided="PHD2 is not there") if rig.frames == 2 else result

    rig.frame = unguided
    events: list[Event] = []
    row = PlanRow(exposure=1, count=3)
    runner = quick(plain(row, timelapse=Timelapse()), rig, on_event=events.append)
    assert await runner.run() is Outcome.COMPLETED
    [said] = [e for e in events if e.kind is EventKind.FAILED]
    assert said.message == "going on without guiding: PHD2 is not there"


@pytest.mark.parametrize("ending", [True, False])
async def test_a_run_that_cannot_go_back_to_its_timelapse_asks_for_its_video(ending: bool) -> None:
    """After a restart: only the end runs, or dawn ended the lights before their plan."""
    rig, made = one(60, lapse(9), until_dawn=True)
    kept = Checkpoint(
        run="r",
        digest=made.digest(),
        started=START,
        aimed=before_the_meridian(60),
        aim_solves=False,
        ending=ending,
        plans={"targets.0.2.0": PlanProgress(done=[4], frames=[1, 2, 3, 4])},
    )
    rig.time = datetime(2026, 11, 1, 12, tzinfo=UTC)  # morning
    runner = quick(made, rig, place=lambda: DIAGUITAS, checkpoint=kept)
    assert await runner.run() is Outcome.COMPLETED
    assert rig.ended == [("light", [1, 2, 3, 4])]


async def test_a_timelapse_s_stars_say_nothing_of_the_focus() -> None:
    rig = Rig()
    runner = quick(plain(PlanRow(exposure=1, count=3), timelapse=Timelapse()), rig)
    assert await runner.run() is Outcome.COMPLETED
    assert runner.checkpoint.focus == Checkpoint(run="", digest="", started=START).focus.model_copy(
        update={"frames": 3}
    )


async def test_a_cancelled_run_keeps_its_timelapse_s_video() -> None:
    rig = Rig()
    runner = quick(plain(PlanRow(exposure=1, count=9), timelapse=Timelapse()), rig)
    with anyio.CancelScope() as scope:

        def cancel(frame: int) -> None:
            if frame == 4:
                scope.cancel()

        rig.on_frame = cancel
        await runner.run()
    assert rig.ended == []
    await runner.keep_timelapses()
    await runner.keep_timelapses()  # once
    [(_, taken)] = rig.ended
    assert taken[:3] == [1, 2, 3]


async def test_a_timelapse_west_of_the_meridian_keeps_tracking() -> None:
    rig = Rig()
    await limited(rig, -30)
    assert "stop tracking" not in rig.calls


async def test_a_flip_goes_in_the_gap_between_two_frames() -> None:
    rig = Stamped()
    target = before_the_meridian(2)
    rig.aim = {"name": target.name, "ra": target.ra, "dec": target.dec}
    group = Group(exposure=10, count=3, delay=900, timelapse=Timelapse())
    made = expand(template(group, until_dawn=False, start_at_dusk=False, focus=None))
    assert await at_site(made, rig).run() is Outcome.COMPLETED
    assert rig.calls.count("flip") == 1
    assert "stop tracking" not in rig.calls
    assert rig.starts[1] - rig.starts[0] == pytest.approx(910, abs=1)


# -- the rig ------------------------------------------------------------------------


@dataclass
class Videos:
    asked: list[tuple[list[int], int]] = field(default_factory=list[tuple[list[int], int]])

    async def make(self, frames: list[int], *, fps: int) -> None:
        self.asked.append((frames, fps))


async def with_rig(
    use: Callable[[ServiceRig, RigExecutor, Videos], Any], *, tracking: bool | None = True
) -> None:
    store = StateStore()
    jobs = JobManager(store)
    rig = ServiceRig(jobs, store)
    store.set(("mount",), {"tracking": tracking})
    videos = Videos()

    async def run(context: JobContext) -> Json:
        parts = replace(rig.parts(), videos=videos)
        await use(rig, RigExecutor(context, jobs, store, parts), videos)
        return None

    job = jobs.start("sequence", ("main_camera", "mount"), run)
    await jobs.wait(job)
    assert store.get(("jobs", job, "state")) == "succeeded", store.get(("jobs", job))


LAPSE = ExposurePlan(rows=[PlanRow(exposure=1, count=2)], timelapse=Timelapse(fps=24))


async def test_a_timelapse_s_frames_stay_out_of_the_stack_and_make_a_video() -> None:
    async def use(rig: ServiceRig, executor: RigExecutor, videos: Videos) -> None:
        await executor.frame(LAPSE, LAPSE.rows[0], None)
        assert await executor.plan_ended(LAPSE, [4, 5]) == {"video": 2}
        assert videos.asked == [([4, 5], 24)]
        assert rig.stacks == [False]
        assert rig.extras.stacking == []
        assert await executor.plan_ended(LAPSE, [4]) is None  # one frame is no video
        silent = LAPSE.model_copy(update={"timelapse": Timelapse(video=False)})
        assert await executor.plan_ended(silent, [4, 5]) is None
        assert len(videos.asked) == 1
        lights = ExposurePlan(rows=LAPSE.rows)
        await executor.frame(lights, lights.rows[0], None)
        assert rig.stacks == [False, True]

    await with_rig(use)


async def test_a_timelapse_aims_where_the_mount_points_without_solving() -> None:
    async def tracked(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        aimed = await executor.action(Aim(solve=False), None)
        assert aimed is not None
        assert aimed["name"] == "M 42"
        assert isinstance(aimed["ra"], float)
        rig.extras.goto = None
        assert (await executor.action(Aim(solve=False), None) or {})["name"] == "NGC 1976"
        assert not any(c.startswith("solve") for c in rig.calls)

    async def still(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        # The Earth turns under it: no place in the sky, so no flip nor altitude.
        assert await executor.action(Aim(solve=False), None) == {
            "name": "M 42",
            "ra": None,
            "dec": None,
        }
        assert await executor.action(Guide(on=True, optional=True), None) == {
            "skipped": "the mount does not track"
        }
        assert "guide" not in rig.calls

    await with_rig(tracked)
    await with_rig(still, tracking=False)


async def test_a_timelapse_never_waits_for_the_guide_star() -> None:
    async def use(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        await executor.action(Guide(on=True, optional=True), None)
        rig.store.set(("guiding", "app_state"), "LostLock")
        rig.frame_guiding = [{"lost": 9, "steps": 1}]
        await executor.frame(LAPSE, LAPSE.rows[0], None)  # neither failed nor restarted
        assert rig.calls.count("guide") == 1
        rig.guiding = False  # a flip stopped it: once more
        await executor.frame(LAPSE, LAPSE.rows[0], None)
        assert rig.calls.count("guide") == 2

        async def fails(*_: Any, **__: Any) -> Json:
            rig.calls.append("no star")
            raise GuidingError("no star")

        rig.guiding = False
        rig.start = fails
        for _i in range(3):
            await executor.frame(LAPSE, LAPSE.rows[0], None)
        assert rig.calls.count("no star") == 1

    await with_rig(use)


async def test_a_phd2_that_does_not_answer_is_not_the_camera_s_fault() -> None:
    async def use(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        start = rig.start

        async def silent(*_: Any, **__: Any) -> Json:
            raise TimeoutError

        rig.start = silent
        with pytest.raises(StepError) as failed:
            await executor.action(Guide(on=True, optional=True), None)
        assert failed.value.kind == "guiding"
        rig.start = start
        await executor.action(Guide(on=True, optional=True), None)
        rig.guiding = False  # a flip stopped it
        rig.start = silent
        await executor.frame(LAPSE, LAPSE.rows[0], None)

    await with_rig(use)


async def test_nothing_guides_a_mount_that_stays_still() -> None:
    async def use(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        await executor.action(Guide(on=True, optional=True), None)
        await executor.stop_tracking(stay=True)
        assert not rig.guiding
        await executor.frame(LAPSE, LAPSE.rows[0], None)
        assert rig.calls.count("guide") == 1

    await with_rig(use)


async def test_the_limit_reached_while_guiding_starts_does_not_end_the_sequence() -> None:
    async def use(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        starting = anyio.Event()

        async def calibrating(*_: Any, **__: Any) -> Json:
            starting.set()
            await anyio.sleep_forever()

        async def stop() -> None:
            raise AssertionError("PHD2's service would cancel the job that starts it")

        rig.start, rig_stop, rig.stop = calibrating, rig.stop, stop
        failures: list[StepError] = []

        async def guide() -> None:
            try:
                await executor.action(Guide(on=True, optional=True), None)
            except StepError as e:
                failures.append(e)

        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:
                tg.start_soon(guide)
                await starting.wait()
                assert await executor.stop_tracking(stay=True) is None
        assert [(e.kind, str(e)) for e in failures] == [("guiding", "the mount stopped tracking")]
        assert "tracking False" in rig.calls
        rig.stop = rig_stop

    await with_rig(use)


async def test_a_phd2_that_went_away_is_looked_for_again(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 1000.0
    monkeypatch.setattr("nocs.sequence.rig.time.monotonic", lambda: clock)

    async def use(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        nonlocal clock
        await executor.action(Guide(on=True, optional=True), None)
        start = rig.start

        async def away(*_: Any, **__: Any) -> Json:
            rig.calls.append("away")
            raise GuidingNotReadyError("PHD2 is not reachable")

        rig.guiding, rig.start = False, away
        said = [(await executor.frame(LAPSE, LAPSE.rows[0], None)).unguided for _ in range(2)]
        assert said == ["PHD2 is not reachable", None]
        clock += 301
        assert (await executor.frame(LAPSE, LAPSE.rows[0], None)).unguided is None
        assert rig.calls.count("away") == 2
        rig.start = start
        clock += 301
        await executor.frame(LAPSE, LAPSE.rows[0], None)
        assert rig.guiding
        # Not on a mount that stands still.
        rig.guiding = False
        rig.store.set(("mount", "tracking"), False)
        await executor.frame(LAPSE, LAPSE.rows[0], None)
        assert not rig.guiding

    await with_rig(use)


async def test_guiding_that_does_not_settle_goes_on() -> None:
    async def use(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        async def windy(*_: Any, **__: Any) -> Json:
            rig.guiding = True
            raise NotSettledError("PHD2 did not settle; it goes on guiding")

        rig.start = windy
        assert await executor.action(Guide(on=True, optional=True), None) == {"settled": False}
        rig.guiding = False
        result = await executor.frame(LAPSE, LAPSE.rows[0], None)
        assert result.unguided is None
        assert rig.guiding
        assert "stop guiding" not in rig.calls

    await with_rig(use)


async def test_the_tracking_stops_before_the_guiding_whatever_phd2_does() -> None:
    async def use(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        async def stop() -> None:
            rig.calls.append("PHD2 hangs")
            raise TimeoutError

        await executor.action(Guide(on=True, optional=True), None)
        rig.stop = stop
        assert await executor.stop_tracking() is None
        assert "PHD2 hangs" not in rig.calls
        said = await executor.stop_tracking(stay=True)
        assert said == "guiding goes on: PHD2 does not answer"
        assert rig.calls[-2:] == ["tracking False", "PHD2 hangs"]

    await with_rig(use)


async def test_reading_the_frame_counts_in_the_delay() -> None:
    async def use(rig: ServiceRig, executor: RigExecutor, _: Videos) -> None:
        capture = rig.capture

        async def slow(*args: Any, **more: Any) -> Any:
            await anyio.sleep(0.08)
            return await capture(*args, **more)

        rig.capture = slow
        row = PlanRow(exposure=0.02, count=2)
        plan = ExposurePlan(rows=[row], timelapse=Timelapse())
        result = await executor.frame(plan, row, None)
        assert 0.05 <= result.since_exposure < 1

    await with_rig(use)


async def test_the_mount_s_stop_keeps_the_video(tmp_path: Path) -> None:
    store = StateStore()
    jobs = JobManager(store)
    rig = ServiceRig(jobs, store)
    videos = Videos()
    parts = replace(rig.parts(), videos=videos)
    rig.parts = lambda: parts
    service = service_on(tmp_path, store, jobs, rig, Recorder())
    service.put("dusk", Sequence(name="dusk", targets=Container(children=[LAPSE])))
    rig.hold_from = 3
    plan = LAPSE.model_copy(update={"rows": [PlanRow(exposure=1, count=9)]})
    service.put("dusk", Sequence(name="dusk", targets=Container(children=[plan])))
    job = service.start("dusk")
    await until(lambda: rig.taken == 3)
    jobs.cancel(job)
    await jobs.wait(job)
    assert videos.asked == [([1, 2], 24)]


# -- the pictures -------------------------------------------------------------------


def write(path: Path, sky: float, *, bayer: str | None = "RGGB", width: int = 64) -> Path:
    rng = np.random.default_rng(int(sky))
    data = np.clip(rng.normal(sky, 20, (48, width)), 0, 65535).astype(np.uint16)
    header = _fits.Header()
    if bayer:
        header["BAYERPAT"] = bayer
    _fits.PrimaryHDU(data=data, header=header).writeto(path)
    return path


@pytest.mark.parametrize(("bayer", "channels"), [("RGGB", 3), (None, 1)])
def test_a_frame_is_measured_and_pictured(tmp_path: Path, bayer: str | None, channels: int) -> None:
    path = str(write(tmp_path / "a.fits", 1000, bayer=bayer, width=65))
    measured = movie.measure(path)
    assert (measured.width, measured.height) == (64, 48)  # even, as H.264 needs
    assert len(measured.stretch) == channels
    jpeg = movie.picture(path, measured.stretch)
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_UNCHANGED)
    assert image is not None
    assert image.shape[:2] == (48, 64)
    assert np.median(image) == pytest.approx(64, abs=8)  # a quarter grey, as the preview
    with pytest.raises(ValueError, match="channels"):
        movie.picture(path, measured.stretch * 2)


def series(levels: list[float]) -> list[tuple[Stretch, ...]]:
    return [(Stretch(level, level * 1.1),) for level in levels]


def test_a_flash_does_not_move_the_stretch() -> None:
    levels = [0.01] * 100
    levels[50] = 0.5
    slow = movie.smooth(series(levels))
    assert [s.shadows for (s,) in slow] == pytest.approx([0.01] * 100, rel=1e-3)
    assert [s.midtones for (s,) in slow] == pytest.approx([0.011] * 100, rel=1e-3)


def test_noise_in_the_measure_is_smoothed_and_a_twilight_followed() -> None:
    rng = np.random.default_rng(1)
    dusk = [0.5 * math.exp(-i / 40) for i in range(200)]
    slow = movie.smooth(series([v * float(rng.normal(1, 0.03)) for v in dusk]))
    found = np.array([s.midtones for (s,) in slow])
    expected = np.array(dusk) * 1.1
    assert np.abs(found / expected - 1).max() < 0.05
    steps = np.diff(np.log(found))
    assert np.abs(steps + 1 / 40).max() < 0.01  # 3 % of noise, not from frame to frame


@pytest.mark.parametrize("count", [0, 1, 2, 3, 4, 12])
def test_short_series_are_smoothed_too(count: int) -> None:
    slow = movie.smooth(series([0.02] * count))
    assert [s.shadows for (s,) in slow] == pytest.approx([0.02] * count, rel=1e-3)


# -- the video ----------------------------------------------------------------------


@dataclass
class Library:
    root: Path
    count: int
    away: int = 0
    """Looks for a frame that find its drive unplugged."""
    saved: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    full: bool = False

    def check_timelapse(self, first: FrameRow, size: int) -> None:
        if self.full:
            raise StorageError("the drive is full")

    def frame_file(self, frame_id: int) -> tuple[FrameRow, Path]:
        if self.away:
            self.away -= 1
            raise FrameUnavailableError("the drive is not mounted")
        if not 1 <= frame_id <= self.count:
            raise KeyError(frame_id)
        name = f"{frame_id}.fits"
        row = replace(
            catalog_row("light"), id=frame_id, path=PurePosixPath(name), target="Dusk", exposure=10
        )
        return row, self.root / name

    def save_timelapse(
        self, source: Path, first: FrameRow, *, exposure: float, width: int, height: int
    ) -> SavedFrame:
        kept = self.root / "video.mp4"
        shutil.copy(source, kept)
        self.saved.append({"first": first.id, "exposure": exposure, "size": (width, height)})
        path = PurePosixPath("2026-12-30/Timelapse/Dusk/video.mp4")
        return SavedFrame(77, kept, path, "internal", kept.stat().st_size, datetime.now(UTC))


@dataclass
class Worker:
    dies: int = 0
    measured: int = 0

    async def movie_measure(self, fits_path: str) -> Measured:
        await anyio.lowlevel.checkpoint()
        self.measured += 1
        if self.dies:
            self.dies -= 1
            raise BrokenProcessPool
        return movie.measure(fits_path)

    async def movie_picture(self, fits_path: str, stretch: tuple[Stretch, ...]) -> bytes:
        await anyio.lowlevel.checkpoint()
        return movie.picture(fits_path, stretch)


def fake_ffmpeg(tmp_path: Path, script: str) -> str:
    path = tmp_path / "ffmpeg"
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


KEEPS = 'for last; do :; done; cat > "$last"'
"""An ffmpeg that writes what it reads to its last argument."""


@dataclass
class Studio:
    service: TimelapseService
    store: StateStore
    library: Library
    data: Path
    worker: Worker

    def state(self, name: str) -> Any:
        return self.store.get(("timelapse", name))

    async def until(self, done: Callable[[], bool]) -> None:
        """Run the service until something shows."""
        with anyio.fail_after(30):
            async with anyio.create_task_group() as group:
                group.start_soon(self.service.run)
                while not done():  # noqa: ASYNC110 (what is waited for is the state)
                    await anyio.sleep(0.01)
                group.cancel_scope.cancel()


def studio(tmp_path: Path, ffmpeg: str | None, frames: int = 4) -> Studio:
    tmp_path.mkdir(exist_ok=True)
    for i in range(1, frames + 1):
        if not (tmp_path / f"{i}.fits").exists():
            write(tmp_path / f"{i}.fits", 1000 + i)
    store = StateStore()
    library = Library(tmp_path, frames)

    async def sleep(_: float) -> None:
        await anyio.lowlevel.checkpoint()

    data = tmp_path / "data"
    worker = Worker()
    service = TimelapseService(
        store, worker, lambda: library, data, ffmpeg=lambda: ffmpeg, sleep=sleep
    )
    return Studio(service, store, library, data, worker)


def why_failed(place: Studio) -> list[tuple[str | None, str]]:
    return [(f["target"], f["message"]) for f in place.state("failed")]


def left_over(place: Studio) -> list[str]:
    return sorted(p.name for p in (place.data / "timelapse").iterdir())


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_a_video_is_made_of_the_frames(tmp_path: Path) -> None:
    place = studio(tmp_path, shutil.which("ffmpeg"), frames=12)
    await place.service.make(list(range(1, 13)), fps=25)
    await place.until(lambda: place.state("last") is not None)
    last = place.state("last")
    assert (last["frames"], last["fps"], last["target"]) == (12, 25, "Dusk")
    assert last["url"] == "/api/frames/77/file"
    assert place.state("failed") == []
    assert place.library.saved == [{"first": 1, "exposure": 120, "size": (64, 48)}]
    video = cv2.VideoCapture(str(tmp_path / "video.mp4"))
    assert video.get(cv2.CAP_PROP_FRAME_COUNT) == 12
    assert video.get(cv2.CAP_PROP_FPS) == 25
    code = int(video.get(cv2.CAP_PROP_FOURCC))
    assert code.to_bytes(4, "little") in (b"avc1", b"h264")
    ok, image = video.read()
    assert ok
    assert np.median(image) == pytest.approx(64, abs=12)
    assert left_over(place) == ["queue.json"]
    assert json.loads((place.data / "timelapse" / "queue.json").read_text()) == []


async def test_frames_gone_unreadable_or_of_another_size_are_left_out(tmp_path: Path) -> None:
    (tmp_path / "2.fits").write_bytes(b"not a frame")
    write(tmp_path / "3.fits", 1000, width=32)
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS), frames=5)
    await place.service.make([1, 2, 3, 4, 5, 99], fps=30)
    await place.until(lambda: place.state("last") is not None)
    assert place.state("last")["frames"] == 3
    assert (tmp_path / "video.mp4").read_bytes().count(b"\xff\xd8\xff") == 3


@pytest.mark.parametrize(
    ("script", "why"),
    [
        ("echo 'no such codec' >&2; exit 1", "ffmpeg failed: no such codec"),
        ("cat > /dev/null; echo 'disk full' >&2; exit 1", "ffmpeg failed: disk full"),
        (None, "ffmpeg is not installed"),
    ],
)
async def test_a_video_that_cannot_be_made_says_why(
    tmp_path: Path, script: str | None, why: str
) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, script) if script is not None else None
    place = studio(tmp_path, ffmpeg)
    await place.service.make([1, 2, 3, 4], fps=30)
    await place.until(lambda: place.state("failed") and place.state("building") is None)
    assert why_failed(place) == [("Dusk", why)]
    assert place.state("building") is None
    assert place.library.saved == []
    await place.until(lambda: left_over(place) == ["queue.json"])


async def test_a_video_waits_for_its_drive_and_is_given_up_in_the_end(tmp_path: Path) -> None:
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    place.library.away = 3
    await place.service.make([1, 2, 3, 4], fps=30)
    await place.until(lambda: place.state("last") is not None)
    assert place.state("away") is None

    place = studio(tmp_path / "other", fake_ffmpeg(tmp_path, KEEPS))
    place.library.away = 10_000
    await place.service.make([1, 2, 3, 4], fps=30)
    await place.until(lambda: place.library.away < 9_900)
    assert (place.state("away"), place.state("waiting")) == ("the drive is not mounted", 1)
    assert place.state("failed") == []
    [request] = place.service._requests  # pyright: ignore[reportPrivateUsage]
    assert request.starts == 0
    request.asked -= timedelta(days=8)
    await place.until(lambda: place.state("failed") != [])
    assert why_failed(place) == [(None, "the drive is not mounted")]
    assert place.state("away") is None


async def test_the_worker_may_die_once_and_a_full_drive_is_said_first(tmp_path: Path) -> None:
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    place.worker.dies = 1
    await place.service.make([1, 2, 3, 4], fps=30)
    await place.until(lambda: place.state("last") is not None)
    assert place.state("failed") == []
    place.library.full = True
    before = place.worker.measured
    await place.service.make([1, 2, 3, 4], fps=30)
    await place.until(lambda: place.state("failed") != [])
    assert why_failed(place) == [("Dusk", "the drive is full")]
    assert place.worker.measured == before


async def test_a_restart_goes_on_with_the_videos_it_owes(tmp_path: Path) -> None:
    stuck = studio(tmp_path, fake_ffmpeg(tmp_path, "sleep 60"))
    await stuck.service.make([1, 2, 3, 4], fps=30)
    await stuck.service.make([1, 2], fps=30)

    def encoding() -> bool:
        building = stuck.state("building")
        return building is not None and building["progress"] > 0.4

    await stuck.until(encoding)
    queue = json.loads((stuck.data / "timelapse" / "queue.json").read_text())
    assert [(q["frames"], q["starts"]) for q in queue] == [([1, 2, 3, 4], 0), ([1, 2], 0)]
    assert left_over(stuck) == ["queue.json"]
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    await place.until(lambda: len(place.library.saved) == 2)
    assert place.state("waiting") == 0


async def test_a_video_that_keeps_killing_nocs_is_given_up(tmp_path: Path) -> None:
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    (place.data / "timelapse").mkdir(parents=True)
    queue = place.data / "timelapse" / "queue.json"
    queue.write_text(
        json.dumps([{"frames": [1, 2], "fps": 30, "starts": 3, "asked": START.isoformat()}])
    )
    await place.until(lambda: place.state("failed") != [])
    [(_, why)] = why_failed(place)
    assert "every time" in why
    assert place.library.saved == []


async def test_a_failed_video_is_kept_until_it_is_tried_again_or_discarded(tmp_path: Path) -> None:
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    place.library.full = True
    await place.service.make([1, 2, 3, 4], fps=30)
    await place.until(lambda: place.state("failed") != [])
    # It survives a restart, and a video made after it.
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    await place.service.make([1, 2], fps=30)
    await place.until(lambda: place.state("last") is not None)
    [failed] = place.state("failed")
    assert (failed["target"], failed["frames"]) == ("Dusk", 4)
    with pytest.raises(KeyError):
        await place.service.retry("other")
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    async with anyio.create_task_group() as tg:
        tg.start_soon(place.service.run)
        while not place.state("failed"):  # noqa: ASYNC110
            await anyio.sleep(0.01)
        await place.service.retry(failed["id"])
        assert place.state("failed") == []
        while place.state("last") is None:  # noqa: ASYNC110
            await anyio.sleep(0.01)
        assert place.state("last")["frames"] == 4
        place.library.full = True
        await place.service.make([1, 2], fps=30)
        while not place.state("failed"):  # noqa: ASYNC110
            await anyio.sleep(0.01)
        await place.service.discard(place.state("failed")[0]["id"])
        assert place.state("failed") == []
        await place.service.close()
    assert json.loads((place.data / "timelapse" / "queue.json").read_text()) == []


async def test_a_drive_unplugged_midway_leaves_no_short_video(tmp_path: Path) -> None:
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    measure = place.worker.movie_measure

    async def unplugged(fits_path: str) -> Measured:
        if place.worker.measured == 2:
            for i in range(1, 5):
                (tmp_path / f"{i}.fits").unlink()
            place.library.away = 10_000
        return await measure(fits_path)

    place.worker.movie_measure = unplugged
    await place.service.make([1, 2, 3, 4], fps=30)
    await place.until(lambda: place.library.away < 9_990 and place.library.away > 0)
    assert place.state("away") == "the drive is not mounted"
    assert (place.state("last"), place.state("failed")) == (None, [])
    [request] = place.service._requests  # pyright: ignore[reportPrivateUsage]
    assert request.starts == 0


async def test_a_frame_that_always_kills_the_worker_is_not_tried_all_night(tmp_path: Path) -> None:
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    place.worker.dies = 100
    await place.service.make([1, 2, 3, 4], fps=30)
    await place.until(lambda: place.state("failed") != [])
    assert place.worker.measured == 3


async def test_one_video_that_waits_lets_the_others_pass(tmp_path: Path) -> None:
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    frame_file = place.library.frame_file

    def one_away(frame_id: int) -> tuple[FrameRow, Path]:
        if frame_id == 1:
            raise FrameUnavailableError("the drive is not mounted")
        return frame_file(frame_id)

    place.library.frame_file = one_away
    await place.service.make([1, 2], fps=30)
    await place.service.make([3, 4], fps=30)
    await place.until(lambda: place.state("last") is not None and place.state("waiting") == 1)
    assert place.state("away") == "the drive is not mounted"


async def test_the_size_of_most_frames_wins_and_the_loss_is_told(tmp_path: Path) -> None:
    write(tmp_path / "1.fits", 1000, width=32)
    broken = tmp_path / "2.fits"
    broken.write_bytes(b"SIMPLE  =                    T" + b" " * 2850)
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS), frames=5)
    await place.service.make([1, 2, 3, 4, 5], fps=30)
    await place.until(lambda: place.state("last") is not None)
    assert (place.state("last")["frames"], place.state("last")["asked"]) == (3, 5)


async def test_the_video_uses_the_smoothed_stretch(tmp_path: Path) -> None:
    for i in range(1, 9):
        write(tmp_path / f"{i}.fits", 3000 if i == 4 else 1000)
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS), frames=8)
    used: list[tuple[Stretch, ...]] = []

    async def picture(fits_path: str, stretch: tuple[Stretch, ...]) -> bytes:
        used.append(stretch)
        return movie.picture(fits_path, stretch)

    place.worker.movie_picture = picture
    await place.service.make(list(range(1, 9)), fps=30)
    await place.until(lambda: place.state("last") is not None)
    own = [movie.measure(str(tmp_path / f"{i}.fits")).stretch for i in range(1, 9)]
    assert used == movie.smooth(own)
    assert used != own


async def test_a_video_being_saved_as_nocs_stops_is_not_made_twice(tmp_path: Path) -> None:
    place = studio(tmp_path, fake_ffmpeg(tmp_path, KEEPS))
    save = place.library.save_timelapse
    saving = threading.Event()

    def slow(*args: Any, **more: Any) -> SavedFrame:
        saving.set()
        time.sleep(0.1)
        return save(*args, **more)

    place.library.save_timelapse = slow
    await place.service.make([1, 2, 3, 4], fps=30)
    async with anyio.create_task_group() as tg:
        tg.start_soon(place.service.run)
        await anyio.to_thread.run_sync(saving.wait)
        await place.service.close()
    assert len(place.library.saved) == 1
    assert json.loads((place.data / "timelapse" / "queue.json").read_text()) == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_nocsd_makes_the_videos_it_owes_with_its_own_worker(tmp_path: Path) -> None:
    data = tmp_path / "data"
    settings = Settings(
        indi_host="127.0.0.1",
        indi_port=1,
        config_dir=tmp_path / "config",
        data_dir=data,
        storage_dir=data,
    )
    storage = StorageService(StateStore(), settings.config_dir, data, data, lambda: None)
    await storage.start()
    source = write(tmp_path / "frame.fits", 1000)
    first = replace(
        catalog_row("light"),
        target="Dusk",
        filter=None,
        night="2026-12-29",
        started="2026-12-30T01:00:00+00:00",
    )
    # Any saved file the catalog knows will do as a frame.
    ids = [
        storage.save_timelapse(source, first, exposure=1, width=64, height=48).id for _ in range(3)
    ]
    await storage.close()
    asked = datetime.now(UTC).isoformat()
    (data / "timelapse").mkdir(parents=True)
    (data / "timelapse" / "queue.json").write_text(
        json.dumps(
            [
                {"frames": ids, "fps": 30, "asked": asked},
                {"id": "lost", "frames": [998, 999], "fps": 30, "asked": asked},
            ]
        )
    )
    with TestClient(create_app(settings)) as client:
        pair_owner(client)
        deadline = time.monotonic() + 40
        while True:
            videos = client.get("/api/state").json()["state"]["timelapse"]
            if videos["last"] is not None and videos["failed"]:
                break
            assert time.monotonic() < deadline, videos
            await anyio.sleep(0.1)
        assert videos["last"]["frames"] == 3
        assert videos["failed"][0]["message"] == "its frames are gone"
        assert client.post("/api/timelapse/none/retry").status_code == 404
        assert client.post("/api/timelapse/lost/retry").status_code == 202
        while not client.get("/api/state").json()["state"]["timelapse"]["failed"]:
            assert time.monotonic() < deadline
            await anyio.sleep(0.1)
        assert client.delete("/api/timelapse/lost").status_code == 204
        assert client.delete("/api/timelapse/lost").status_code == 404
        assert client.get("/api/state").json()["state"]["timelapse"]["failed"] == []


# -- storage and the API ------------------------------------------------------------


async def test_a_video_goes_beside_its_night_s_frames_and_is_served(tmp_path: Path) -> None:
    data = tmp_path / "data"
    settings = Settings(
        indi_host="127.0.0.1",
        indi_port=1,
        config_dir=tmp_path / "config",
        data_dir=data,
        storage_dir=data,
    )
    source = tmp_path / "new.mp4"
    source.write_bytes(b"a video")
    first = replace(
        catalog_row("light"),
        target="Dusk",
        filter=None,
        night="2026-12-29",
        started="2026-12-30T01:00:00+00:00",
        exposure=10,
    )
    storage = StorageService(StateStore(), settings.config_dir, data, data, lambda: None)
    await storage.start()
    saved = [
        storage.save_timelapse(source, first, exposure=120, width=1920, height=1280)
        for _ in range(2)
    ]
    await storage.close()
    with TestClient(create_app(settings)) as client:
        pair_owner(client)
        assert saved[0].path != saved[1].path  # never over another
        assert saved[0].relative.parts[:3] == ("2026-12-29", "Timelapse", "Dusk")
        assert saved[0].path.read_bytes() == b"a video"
        [frame, _] = client.get("/api/frames").json()
        assert (frame["frame_type"], frame["exposure"], frame["width"]) == ("timelapse", 120, 1920)
        assert frame["target"] == "Dusk"
        played = client.get(frame["video_url"], headers={"Range": "bytes=2-6"})
        assert (played.status_code, played.content) == (206, b"video")
        assert played.headers["content-type"] == "video/mp4"
        assert played.headers["content-disposition"].startswith("inline")
        got = client.get(frame["url"])
        assert got.headers["content-type"] == "video/mp4"
        assert got.headers["content-disposition"].startswith("attachment")
        assert client.get("/api/frames/999/video").status_code == 404
        [night] = client.get("/api/nights").json()
        assert client.get(night["zip_url"]).status_code == 200


def test_the_state_fits_its_schema() -> None:
    store = StateStore()
    TimelapseService(store, Worker(), lambda: cast(Any, None), Path("/nowhere"))
    TimelapseState.model_validate(store.get(("timelapse",)))
