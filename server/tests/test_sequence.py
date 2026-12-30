"""The sequence model and its runner, with a fake rig and a fake clock (ADR 0031)."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import anyio
import anyio.lowlevel
import pytest
from pydantic import ValidationError

from nocs.devices import Location
from nocs.sequence import (
    Checkpoint,
    CheckpointFile,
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
    SequenceError,
    SequenceStore,
    StepError,
    Target,
    sky,
)
from nocs.sequence.model import (
    Action,
    Autofocus,
    AutofocusTrigger,
    Cool,
    Flats,
    FlipTrigger,
    Park,
    Policy,
    SelectFilter,
    Slew,
    Unpark,
    UntilDawn,
    UntilTime,
    Wait,
    Warm,
    WhileAbove,
    needs_site,
)
from nocs.sequence.runner import FlatKept, PlanProgress, count_frame, next_row
from nocs.sequence.sky import Place
from nocs.state import Json

START = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
M42 = Target(name="M 42", ra=5.588, dec=-5.39)


class Rig:
    """Records what the runner asks for; a frame advances the clock by its exposure."""

    def __init__(self) -> None:
        self.time = START
        self.calls: list[str] = []
        self.temperature: float | None = 10.0
        self.hfr: Callable[[int], float | None] = lambda _: 2.0
        self.fail: set[str] = set()
        self.on_frame: Callable[[int], None] = lambda _: None
        self.gate: anyio.Event | None = None
        """When set, frames wait for it (to be dropped by a pause or stop ``now``)."""
        self.pauses = 0
        self.frames = 0
        self.stars: Callable[[int], int | None] = lambda _: 50
        self.errors: dict[str, list[StepError]] = {}
        """Failures to raise, in turn, for an action kind or ``frame``."""
        self.slept = 0.0
        self.ended: list[tuple[str, list[int]]] = []
        """Exposure plans that ended: their frame type and frames."""
        self.aim: dict[str, Json] = {"name": "M 42", "ra": M42.ra, "dec": M42.dec}
        self.side: Literal["east", "west"] | None = "west"
        """Of the pier the mount is on."""
        self.on_flip: Callable[[int], None] = lambda _: setattr(self, "side", "east")
        self.on_flat: Callable[[int], None] = lambda _: None
        self.tracks = True
        self.stays: list[bool] = []
        """Whether each stop of the tracking was for good."""

    async def sleep(self, seconds: float) -> None:
        self.slept += seconds
        self.time += timedelta(seconds=seconds)
        await anyio.lowlevel.checkpoint()

    def _raise(self, what: str) -> None:
        if errors := self.errors.get(what):
            raise errors.pop(0)

    def now(self) -> datetime:
        return self.time

    async def action(self, action: Action, target: Target | None) -> dict[str, Json] | None:
        name = action.kind
        if action.kind == "filter":
            name = f"filter {action.filter}"
        elif action.kind == "slew" and target is not None:
            name = f"slew {target.name}"
        self.calls.append(name)
        await anyio.lowlevel.checkpoint()
        if action.kind == "flip":
            self.on_flip(self.calls.count("flip"))
        if action.kind in self.fail:
            raise RuntimeError(f"{action.kind} failed")
        self._raise(action.kind)
        if action.kind in ("slew", "center", "flip"):
            self.tracks = True
        if action.kind == "autofocus":
            self.time += timedelta(minutes=3)
        if action.kind == "aim":
            return dict(self.aim)
        return None

    async def frame(self, plan: ExposurePlan, row: PlanRow, target: Target | None) -> FrameResult:
        if self.gate is not None:
            await self.gate.wait()
        await anyio.lowlevel.checkpoint()
        if "frame" in self.fail:
            raise RuntimeError("the camera timed out")
        self._raise("frame")
        self.frames += 1
        self.time += timedelta(seconds=row.exposure or 0)
        self.calls.append(f"{row.filter or '-'} {row.exposure or 0:g}")
        hfr = self.hfr(self.frames)
        self.on_frame(self.frames)
        return FrameResult(stars=self.stars(self.frames), hfr=hfr, frame=self.frames)

    async def flats(self, action: Flats, kept: FlatKept) -> dict[str, Json]:
        self.calls.append(f"flats {action.filter}")
        for done in range(1, action.count + 1):
            await anyio.lowlevel.checkpoint()
            self.frames += 1
            kept(self.frames, 2.5)
            self.on_flat(done)
            self._raise("flats")
        return {"frames": action.count}

    async def paused(self) -> None:
        self.pauses += 1
        self.calls.append("paused")

    async def resumed(self) -> None:
        self.calls.append("resumed")

    def pier_side(self) -> Literal["east", "west"] | None:
        return self.side

    def tracking(self) -> bool:
        return self.tracks

    async def stop_tracking(self, *, stay: bool = False) -> str | None:
        self.calls.append("stop tracking")
        self.stays.append(stay)
        self.tracks = False
        return None

    def focuser_temperature(self) -> float | None:
        return self.temperature

    async def recover(self, error: StepError, attempt: int) -> str | None:
        if error.role is None:
            return None
        self.calls.append(f"recover {error.role} {attempt}")
        return f"recovered {error.role}"

    async def plan_ended(self, plan: ExposurePlan, frames: list[int]) -> dict[str, Json] | None:
        self.ended.append((plan.frame_type, frames))
        return None


def target(*rows: PlanRow, batch: int = 5, **container: object) -> Container:
    plan = ExposurePlan(rows=list(rows), batch=batch)
    return Container.model_validate(
        {"name": "M 42", "target": M42, "children": [Slew(), plan], **container}
    )


def night(*targets: Container, **parts: object) -> Sequence:
    return Sequence.model_validate(
        {
            "name": "tonight",
            "start": Container(children=[Cool(temperature=-10), Unpark()]),
            "targets": Container(children=list(targets)),
            "end": Container(children=[Park(), Warm()]),
            **parts,
        }
    )


def row(filter: str | None, count: int, exposure: float = 60) -> PlanRow:
    return PlanRow(filter=filter, exposure=exposure, count=count)


def frames(rig: Rig) -> list[str]:
    return [c for c in rig.calls if c[0].isupper() or c[0] == "-"]


# -- the model ----------------------------------------------------------------------


def test_a_target_needs_both_coordinates() -> None:
    with pytest.raises(ValidationError):
        Target(name="M 42", ra=5.5)
    assert Target(name="somewhere").ra is None


def test_containers_and_sequences_are_checked() -> None:
    with pytest.raises(ValidationError, match="needs a condition"):
        Container(repeat=None, children=[Slew()])
    with pytest.raises(ValidationError, match="cannot repeat"):
        Container(repeat=2)
    with pytest.raises(ValidationError, match="runs once"):
        Sequence(name="x", end=Container(repeat=2, children=[Park()]))
    with pytest.raises(ValidationError, match="at least one reason"):
        AutofocusTrigger()
    with pytest.raises(ValidationError):
        Container.model_validate({"children": [{"kind": "teleport"}]})


def test_a_sequence_survives_json_and_its_digest_follows_it() -> None:
    sequence = night(
        target(
            row("L", 10),
            row("R", 5),
            triggers=[AutofocusTrigger(filter_change=True, temperature_change=1)],
            conditions=[UntilTime(time=START + timedelta(hours=6))],
        )
    )
    again = Sequence.model_validate_json(sequence.model_dump_json())
    assert again == sequence
    assert again.digest() == sequence.digest()
    changed = sequence.model_copy(update={"name": "tomorrow"})
    assert changed.digest() != sequence.digest()


def test_sequences_are_kept_as_files(tmp_path: Path) -> None:
    store = SequenceStore(tmp_path)
    assert store.load_all() == {}
    sequence = night(target(row("L", 10)))
    store.put("m42-lrgb", sequence)
    assert store.get("m42-lrgb") == sequence
    assert list(store.load_all()) == ["m42-lrgb"]
    (tmp_path / "sequences" / "broken.json").write_text("{")
    assert list(store.load_all()) == ["m42-lrgb"]
    assert store.delete("m42-lrgb")
    assert not store.delete("m42-lrgb")
    assert store.get("m42-lrgb") is None
    with pytest.raises(SequenceError):
        store.get("../profiles/x")


# -- plans --------------------------------------------------------------------------


def order(plan: ExposurePlan) -> list[int]:
    progress = PlanProgress(done=[0] * len(plan.rows))
    taken: list[int] = []
    while (index := next_row(plan, progress)) is not None:
        count_frame(plan, progress, index)
        taken.append(index)
    return taken


def test_batches_go_round_the_rows_until_each_is_done() -> None:
    plan = ExposurePlan(rows=[row("L", 7), row("R", 2), row("G", 4)], batch=3)
    assert order(plan) == [0, 0, 0, 1, 1, 2, 2, 2, 0, 0, 0, 2, 0]


def test_in_turn_takes_each_row_to_its_end() -> None:
    plan = ExposurePlan(rows=[row("L", 3), row("R", 2)], order="in_turn")
    assert order(plan) == [0, 0, 0, 1, 1]


# -- running ------------------------------------------------------------------------


async def test_a_night_runs_start_targets_and_end_in_order() -> None:
    rig = Rig()
    events: list[Event] = []
    sequence = night(target(row("L", 2), row("R", 1), batch=1))
    runner = Runner(sequence, rig, now=rig.now, on_event=events.append)
    assert await runner.run() is Outcome.COMPLETED
    assert rig.calls == [
        "cool",
        "unpark",
        "slew M 42",
        "filter L",
        "L 60",
        "filter R",
        "R 60",
        "filter L",
        "L 60",
        "park",
        "warm",
    ]
    assert runner.state is RunState.FINISHED
    assert events[0].kind is EventKind.STARTED
    assert events[-1].kind is EventKind.ENDED
    assert [e.data["row"] for e in events if e.kind is EventKind.FRAME] == [0, 1, 0]
    first = next(e for e in events if e.kind is EventKind.FRAME)
    assert first.message == "L 60 s 1/2"
    assert {k: first.data[k] for k in ("filter", "exposure", "done", "count")} == {
        "filter": "L",
        "exposure": 60,
        "done": 1,
        "count": 2,
    }
    status = runner.status()
    assert status["outcome"] == "completed"
    assert status["plans"] == {
        "targets.0.1": {
            "target": "M 42",
            "frame_type": "light",
            "timelapse": False,
            "rows": [
                {"filter": "L", "exposure": 60, "delay": 0, "count": 2, "done": 2},
                {"filter": "R", "exposure": 60, "delay": 0, "count": 1, "done": 1},
            ],
        }
    }


async def test_a_flats_step_counts_each_flat_as_it_is_kept() -> None:
    rig = Rig()
    events: list[Event] = []
    flats = Container(children=[Flats(filter="Ha", count=3)])
    sequence = night(flats, recovery={"other": Policy(retries=1, wait=0)})
    runner = Runner(sequence, rig, now=rig.now, on_event=events.append)
    seen: list[Json] = []

    def look(_: int) -> None:
        plans = runner.status()["plans"]
        assert isinstance(plans, dict)
        step = plans["targets.0.0"]
        assert isinstance(step, dict)
        assert isinstance(step["rows"], list)
        [row] = step["rows"]
        assert isinstance(row, dict)
        seen.append(row["done"])

    rig.on_flat = look
    rig.errors["flats"] = [StepError("other", "flats: the panel went dark")]
    assert await runner.run() is Outcome.COMPLETED
    assert seen == [1, 1, 2, 3]  # the retry takes them all again
    taken = [e for e in events if e.kind is EventKind.FRAME]
    assert [e.message for e in taken] == [f"Ha flat {n}/3" for n in (1, 1, 2, 3)]
    assert {k: taken[1].data[k] for k in ("frame_type", "filter", "exposure", "id")} == {
        "frame_type": "flat",
        "filter": "Ha",
        "exposure": 2.5,
        "id": 2,
    }
    rows = runner.status()["plans"]
    assert isinstance(rows, dict)
    assert rows["targets.0.0"] == {
        "target": None,
        "frame_type": "flat",
        "rows": [{"filter": "Ha", "exposure": None, "count": 3, "done": 3}],
    }


async def test_a_repeated_container_takes_its_plan_again() -> None:
    rig = Rig()
    sequence = night(target(row("L", 2), repeat=3))
    assert await Runner(sequence, rig, now=rig.now).run() is Outcome.COMPLETED
    assert rig.calls.count("slew M 42") == 3
    assert len(frames(rig)) == 6


async def test_a_condition_ends_its_container_after_the_frame_in_progress() -> None:
    rig = Rig()
    until = UntilTime(time=START + timedelta(minutes=5))
    events: list[Event] = []
    sequence = night(target(row("L", 100), conditions=[until]))
    assert await Runner(sequence, rig, now=rig.now, on_event=events.append).run() is (
        Outcome.COMPLETED
    )
    assert len(frames(rig)) == 5  # 60 s each: the fifth ends at 00:05
    assert rig.calls[-2:] == ["park", "warm"]
    assert any(
        e.kind is EventKind.CONDITION
        and e.path == "targets.0"
        and e.data == {"condition": "until_time"}
        for e in events
    )
    assert any(e.kind is EventKind.ACTION and e.data == {"filter": "L"} for e in events)


async def test_an_outer_condition_ends_the_containers_inside_it() -> None:
    rig = Rig()
    sequence = night(
        targets=Container(
            conditions=[UntilTime(time=START + timedelta(minutes=3))],
            children=[target(row("L", 100)), target(row("R", 100))],
        ),
    )
    assert await Runner(sequence, rig, now=rig.now).run() is Outcome.COMPLETED
    assert frames(rig) == ["L 60"] * 3
    assert rig.calls.count("slew M 42") == 1


# -- triggers -----------------------------------------------------------------------


async def test_autofocus_follows_the_filter() -> None:
    rig = Rig()
    sequence = night(
        target(
            row("L", 2),
            row("R", 2),
            batch=2,
            triggers=[AutofocusTrigger(filter_change=True)],
        )
    )
    await Runner(sequence, rig, now=rig.now).run()
    assert rig.calls[2:-2] == [
        "slew M 42",
        "filter L",
        "autofocus",
        "L 60",
        "L 60",
        "filter R",
        "autofocus",
        "R 60",
        "R 60",
    ]


async def test_an_autofocus_instruction_counts_for_the_triggers() -> None:
    rig = Rig()
    plan = ExposurePlan(rows=[row("L", 2)])
    focused = Container(
        target=M42,
        triggers=[AutofocusTrigger(filter_change=True)],
        children=[Slew(), SelectFilter(filter="L"), Autofocus(), plan],
    )
    await Runner(night(focused), rig, now=rig.now).run()
    assert rig.calls[2:-2] == ["slew M 42", "filter L", "autofocus", "L 60", "L 60"]


async def test_autofocus_on_temperature_frames_and_time() -> None:
    rig = Rig()

    def cooler(frame: int) -> None:
        if frame == 2:
            rig.temperature = 8.5

    rig.on_frame = cooler
    trigger = AutofocusTrigger(filter_change=True, temperature_change=1)
    await Runner(night(target(row("L", 4), triggers=[trigger])), rig, now=rig.now).run()
    assert frames_between_focus(rig) == [2, 2]

    rig = Rig()
    trigger = AutofocusTrigger(filter_change=True, frames=3)
    await Runner(night(target(row("L", 7), triggers=[trigger])), rig, now=rig.now).run()
    assert frames_between_focus(rig) == [3, 3, 1]

    rig = Rig()
    trigger = AutofocusTrigger(filter_change=True, minutes=10)
    plan = row("L", 6, exposure=300)
    await Runner(night(target(plan, triggers=[trigger])), rig, now=rig.now).run()
    assert frames_between_focus(rig) == [2, 2, 2]


async def test_autofocus_when_the_stars_grow() -> None:
    rig = Rig()
    rig.hfr = lambda n: 2.0 if n <= 5 else 2.5
    trigger = AutofocusTrigger(filter_change=True, hfr_increase=0.15, hfr_frames=3)
    await Runner(night(target(row("L", 12), triggers=[trigger])), rig, now=rig.now).run()
    # Two frames at 2.5 after five at 2.0: the median of the last three grew by 25 %.
    assert frames_between_focus(rig) == [7, 5]


def frames_between_focus(rig: Rig) -> list[int]:
    counts: list[int] = []
    for call in rig.calls:
        if call == "autofocus":
            counts.append(0)
        elif counts and (call[0].isupper() or call[0] == "-"):
            counts[-1] += 1
    return counts


# -- pausing and stopping -----------------------------------------------------------


async def test_a_pause_waits_for_the_frame_lends_the_rig_and_selects_the_filter_again() -> None:
    rig = Rig()
    runner = Runner(night(target(row("L", 4))), rig, now=rig.now)
    rig.on_frame = lambda n: runner.pause() if n == 2 else None
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.run)
        while runner.state is not RunState.PAUSED:
            await anyio.lowlevel.checkpoint()
        assert len(frames(rig)) == 2
        assert rig.pauses == 1
        runner.resume()
    assert runner.state is RunState.FINISHED
    assert rig.calls[3:10] == ["filter L", "L 60", "L 60", "paused", "resumed", "filter L", "L 60"]
    assert len(frames(rig)) == 4


async def test_a_pause_now_drops_the_frame_and_takes_it_again() -> None:
    rig = Rig()
    rig.gate = anyio.Event()
    runner = Runner(night(target(row("L", 2))), rig, now=rig.now)
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.run)
        while runner.status()["current"] != "targets.0.1" or rig.calls[-1] != "filter L":
            await anyio.lowlevel.checkpoint()
        await anyio.lowlevel.checkpoint()
        # The monitor shows what the run is doing: a frame of the plan.
        assert runner.status()["step"] == {"kind": "expose", "frame_type": "light"}
        runner.pause(now=True)
        while runner.state is not RunState.PAUSED:
            await anyio.lowlevel.checkpoint()
        assert frames(rig) == []
        rig.gate.set()
        runner.resume()
    assert frames(rig) == ["L 60", "L 60"]


async def test_resuming_before_the_pause_takes_effect_cancels_it() -> None:
    rig = Rig()
    runner = Runner(night(target(row("L", 3))), rig, now=rig.now)

    def flip(n: int) -> None:
        if n == 1:
            runner.pause()
            runner.resume()

    rig.on_frame = flip
    assert await runner.run() is Outcome.COMPLETED
    assert rig.pauses == 0


async def test_a_stop_runs_the_end_unless_told_not_to() -> None:
    rig = Rig()
    runner = Runner(night(target(row("L", 10))), rig, now=rig.now)
    rig.on_frame = lambda n: runner.stop() if n == 3 else None
    assert await runner.run() is Outcome.STOPPED
    assert len(frames(rig)) == 3
    assert rig.calls[-2:] == ["park", "warm"]

    rig = Rig()
    runner = Runner(night(target(row("L", 10))), rig, now=rig.now)
    rig.on_frame = lambda n: runner.stop(run_end=False) if n == 3 else None
    assert await runner.run() is Outcome.STOPPED
    assert rig.calls[-1] == "L 60"


async def test_a_paused_run_can_be_stopped() -> None:
    rig = Rig()
    runner = Runner(night(target(row("L", 10))), rig, now=rig.now)
    rig.on_frame = lambda n: runner.pause() if n == 1 else None
    async with anyio.create_task_group() as tg:

        async def run() -> None:
            assert await runner.run() is Outcome.STOPPED

        tg.start_soon(run)
        while runner.state is not RunState.PAUSED:
            await anyio.lowlevel.checkpoint()
        runner.stop()
    assert rig.calls[-4:] == ["paused", "resumed", "park", "warm"]


async def test_a_failure_runs_the_end_and_every_end_step_is_tried() -> None:
    rig = Rig()
    rig.fail = {"slew", "park"}
    events: list[Event] = []
    runner = Runner(night(target(row("L", 10))), rig, now=rig.now, on_event=events.append)
    assert await runner.run() is Outcome.FAILED
    assert rig.calls[-3:] == ["slew M 42", "park", "warm"]
    failed = [(e.path, e.message) for e in events if e.kind is EventKind.FAILED]
    assert failed == [("targets.0.0", "slew failed"), ("end.0", "park failed")]
    assert runner.status()["error"] == "slew failed"


async def test_cancelling_the_run_skips_the_end() -> None:
    rig = Rig()
    rig.gate = anyio.Event()
    runner = Runner(night(target(row("L", 10))), rig, now=rig.now)
    with anyio.move_on_after(0.05):
        await runner.run()
    assert "park" not in rig.calls


# -- checkpoints --------------------------------------------------------------------


async def test_a_run_resumes_from_its_checkpoint_repeating_actions_not_frames() -> None:
    rig = Rig()
    saved: list[Checkpoint] = []

    async def save(checkpoint: Checkpoint) -> None:
        saved.append(checkpoint.model_copy(deep=True))

    first = target(row("L", 2))
    sequence = night(first, target(row("L", 2), row("R", 3), batch=2))
    runner = Runner(sequence, rig, now=rig.now, save=save)
    crashed = anyio.Event()

    def crash(n: int) -> None:
        if n == 5:
            crashed.set()
            rig.gate = anyio.Event()  # the next frame never ends

    rig.on_frame = crash
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.run)
        await crashed.wait()
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    checkpoint = saved[-1]
    assert checkpoint.finished == ["start", "targets.0"]
    assert checkpoint.plans["targets.1.1"].done == [2, 1]

    rig = Rig()
    events: list[Event] = []
    resumed = Runner(sequence, rig, now=rig.now, checkpoint=checkpoint, on_event=events.append)
    assert await resumed.run() is Outcome.COMPLETED
    assert rig.calls == [
        "cool",
        "unpark",
        "slew M 42",
        "filter R",
        "R 60",
        "R 60",
        "park",
        "warm",
    ]
    assert resumed.checkpoint.restarts == 1
    assert events[0].kind is EventKind.RESUMED_AFTER_RESTART
    with pytest.raises(ValueError, match="ended"):
        Runner(sequence, rig, now=rig.now, checkpoint=resumed.checkpoint)


async def test_a_run_that_was_ending_resumes_with_the_end() -> None:
    rig = Rig()
    sequence = night(target(row("L", 2)))
    checkpoint = Checkpoint(run="r", digest=sequence.digest(), started=START, ending=True)
    assert await Runner(sequence, rig, now=rig.now, checkpoint=checkpoint).run() is (
        Outcome.COMPLETED
    )
    assert rig.calls == ["park", "warm"]


def test_a_checkpoint_is_not_resumed_on_another_sequence() -> None:
    rig = Rig()
    sequence = night(target(row("L", 2)))
    checkpoint = Checkpoint(run="r", digest=sequence.digest(), started=START)
    other = night(target(row("L", 3)))
    with pytest.raises(ValueError, match="another version"):
        Runner(other, rig, now=rig.now, checkpoint=checkpoint)


async def test_the_checkpoint_file(tmp_path: Path) -> None:
    file = CheckpointFile(tmp_path / "sequence" / "run.json")
    assert file.load() is None
    checkpoint = Checkpoint(run="r", digest="d", started=START, finished=["start"])
    checkpoint.focus.add_hfr("L", 2.0)
    await file.save(checkpoint)
    assert file.load() == checkpoint
    (tmp_path / "sequence" / "run.json").write_text("{")
    assert file.load() is None
    file.clear()
    file.clear()
    assert file.load() is None


# -- recovery (ADR 0032) ------------------------------------------------------------


def run(sequence: Sequence, rig: Rig, events: list[Event] | None = None) -> Runner:
    return Runner(
        sequence,
        rig,
        now=rig.now,
        sleep=rig.sleep,
        on_event=(events.append if events is not None else None),
    )


def failures(events: list[Event]) -> list[tuple[str | None, Any, Any]]:
    return [
        (e.path, e.data.get("kind"), e.data.get("then"))
        for e in events
        if e.kind is EventKind.FAILED
    ]


async def test_frames_under_clouds_are_taken_again_after_a_wait() -> None:
    rig = Rig()
    rig.stars = lambda n: 2 if n in (3, 4) else 50  # a cloud passes over frames 3 and 4
    events: list[Event] = []
    assert await run(night(target(row("L", 4))), rig, events).run() is Outcome.COMPLETED
    assert len(frames(rig)) == 6
    assert rig.slept == 600
    assert failures(events) == [("targets.0.1", "clouds", "retry")] * 2
    counted = [e.data["id"] for e in events if e.kind is EventKind.FRAME]
    assert counted == [1, 2, 5, 6]
    # The frames under the cloud were kept: the report marks them.
    assert [e.data["frame"] for e in events if e.kind is EventKind.FAILED] == [3, 4]
    # The frame taken after the cloud got the run past both failures.
    recovered = [e for e in events if e.kind is EventKind.RECOVERED]
    assert [(e.path, e.data) for e in recovered] == [
        ("targets.0.1", {"kind": "clouds", "failures": 2})
    ]
    assert events.index(recovered[0]) < next(
        i for i, e in enumerate(events) if e.kind is EventKind.FRAME and e.data["id"] == 5
    )


async def test_a_guide_star_lost_and_found_again_is_recovered() -> None:
    rig = Rig()
    rig.errors["frame"] = [StepError("guiding", "PHD2 is not guiding (LostLock)")]
    events: list[Event] = []
    assert await run(night(target(row("L", 2))), rig, events).run() is Outcome.COMPLETED
    assert failures(events) == [("targets.0.1", "guiding", "retry")]
    assert rig.slept == 10
    kinds = [e.kind for e in events if e.kind in (EventKind.FAILED, EventKind.RECOVERED)]
    assert kinds == [EventKind.FAILED, EventKind.RECOVERED]
    assert [e.message for e in events if e.kind is EventKind.RECOVERED] == ["guiding"]


async def test_clouds_until_the_condition_ends_the_target() -> None:
    rig = Rig()
    rig.stars = lambda n: 50 if n == 1 else 0
    until = UntilTime(time=START + timedelta(hours=1))
    events: list[Event] = []
    sequence = night(target(row("L", 100), conditions=[until]))
    assert await run(sequence, rig, events).run() is Outcome.COMPLETED
    assert rig.now() >= until.time
    assert any(e.kind is EventKind.CONDITION for e in events)
    assert rig.calls[-2:] == ["park", "warm"]


async def test_a_device_that_keeps_failing_ends_the_session_parked() -> None:
    rig = Rig()
    rig.errors["frame"] = [StepError("device", "the camera timed out", role="main_camera")] * 3
    events: list[Event] = []
    runner = run(night(target(row("L", 4))), rig, events)
    assert await runner.run() is Outcome.FAILED
    assert failures(events) == [
        ("targets.0.1", "device", "retry"),
        ("targets.0.1", "device", "retry"),
        ("targets.0.1", "device", "end"),
    ]
    assert rig.slept == 120
    assert rig.calls[-2:] == ["park", "warm"]
    assert runner.status()["error"] == "the camera timed out"
    # Before each retry the rig tried to bring the camera back (ADR 0030).
    assert [c for c in rig.calls if c.startswith("recover")] == [
        "recover main_camera 1",
        "recover main_camera 2",
    ]
    assert [e.message for e in events if e.kind is EventKind.RECOVERY] == [
        "recovered main_camera"
    ] * 2
    # The step never went through: nothing was recovered.
    assert not any(e.kind is EventKind.RECOVERED for e in events)


async def test_a_failed_autofocus_is_skipped_and_waits_for_the_next_reason() -> None:
    rig = Rig()
    rig.errors["autofocus"] = [StepError("focus", "a bad fit")]
    events: list[Event] = []
    trigger = AutofocusTrigger(filter_change=True, frames=3)
    await run(night(target(row("L", 6), triggers=[trigger])), rig, events).run()
    assert [e.message for e in events if e.kind is EventKind.SKIPPED] == ["autofocus"]
    assert frames_between_focus(rig) == [3, 3]
    assert not any(e.kind is EventKind.RECOVERED for e in events)  # skipped, not recovered


async def test_a_target_the_solver_cannot_find_is_skipped() -> None:
    rig = Rig()
    rig.errors["slew"] = [StepError("solve", "no solution")] * 2
    other = Container(
        target=Target(name="NGC 253", ra=0.79, dec=-25.29),
        children=[Slew(), ExposurePlan(rows=[row("R", 1)])],
    )
    events: list[Event] = []
    assert await run(night(target(row("L", 2)), other), rig, events).run() is Outcome.COMPLETED
    assert [e.message for e in events if e.kind is EventKind.SKIPPED] == ["target M 42"]
    assert frames(rig) == ["R 60"]


async def test_a_policy_may_pause_for_the_user() -> None:
    rig = Rig()
    rig.errors["frame"] = [StepError("storage", "the drive is full")]
    sequence = night(target(row("L", 2)), recovery={"storage": Policy(then="pause")})
    runner = run(sequence, rig)
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.run)
        for _ in range(1000):
            if runner.state is RunState.PAUSED:
                break
            await anyio.lowlevel.checkpoint()
        assert runner.state is RunState.PAUSED
        runner.resume()
    assert runner.status()["outcome"] == "completed"
    assert len(frames(rig)) == 2


async def test_a_stop_takes_effect_while_waiting_for_the_sky() -> None:
    rig = Rig()
    rig.stars = lambda n: 0
    runner = run(night(target(row("L", 2))), rig)

    async def sleep(seconds: float) -> None:
        await rig.sleep(seconds)
        if rig.slept >= 60:
            runner.stop()

    runner._sleep = sleep  # pyright: ignore[reportPrivateUsage]
    assert await runner.run() is Outcome.STOPPED
    assert rig.slept == 60
    assert rig.calls[-2:] == ["park", "warm"]


# -- the night's sky (phase 5.9) ----------------------------------------------------

DIAGUITAS = Place(Location(-30.0277, -70.6733, 700))
NGC_253 = Target(name="NGC 253", ra=0.7927, dec=-25.288)


def at_site(sequence: Sequence, rig: Rig, events: list[Event] | None = None) -> Runner:
    return Runner(
        sequence,
        rig,
        now=rig.now,
        sleep=rig.sleep,
        place=lambda: DIAGUITAS,
        on_event=(events.append if events is not None else None),
    )


async def test_until_dawn_ends_the_night() -> None:
    rig = Rig()
    rig.time = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)  # 03:00 at the site
    dawn = sky.dawn(DIAGUITAS, rig.time, "astronomical")
    plan = ExposurePlan(rows=[row("L", 100, exposure=300)])
    tonight = Container(target=NGC_253, conditions=[UntilDawn()], children=[plan])
    events: list[Event] = []
    assert await at_site(night(tonight), rig, events).run() is Outcome.COMPLETED
    taken = len(frames(rig))
    assert taken == math.ceil(
        (dawn - datetime(2026, 11, 1, 6, 0, tzinfo=UTC)).total_seconds() / 300
    )
    assert rig.time >= dawn
    assert any(e.kind is EventKind.CONDITION for e in events)


async def test_waiting_for_dusk() -> None:
    rig = Rig()
    rig.time = datetime(2026, 10, 31, 20, 0, tzinfo=UTC)  # 17:00, the Sun is up
    events: list[Event] = []
    sequence = night(
        Container(
            target=NGC_253, children=[Wait(dusk="astronomical"), ExposurePlan(rows=[row("L", 1)])]
        )
    )
    await at_site(sequence, rig, events).run()
    [waited] = [e for e in events if e.message == "wait"]
    first = rig.time - timedelta(seconds=60)  # when the frame started
    assert sky.dark(DIAGUITAS, first, "astronomical")
    assert not sky.dark(DIAGUITAS, first - timedelta(seconds=31), "astronomical")
    assert isinstance(waited.data["waited"], int)
    assert waited.data["waited"] > 3 * 3600


async def test_a_target_is_imaged_while_it_is_high_enough() -> None:
    rig = Rig()
    # NGC 253 sets through the night of 2026-11-01 at the site; wait until it rises
    # above 60° first, then image it while above 40°.
    rig.time = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    plan = ExposurePlan(rows=[row("L", 1000, exposure=300)])
    tonight = Container(
        target=NGC_253,
        conditions=[WhileAbove(altitude=40)],
        children=[Wait(altitude=60), plan],
    )
    await at_site(night(tonight), rig).run()
    assert frames(rig)
    altitude, _ = sky.altitude(DIAGUITAS, NGC_253.ra or 0, NGC_253.dec or 0, rig.time)
    assert 38 < altitude < 40.5  # it set below 40° during the last frame


async def test_the_sky_needs_the_site() -> None:
    rig = Rig()
    sequence = night(Container(target=NGC_253, conditions=[UntilDawn()], children=[Slew()]))
    assert needs_site(sequence)
    assert not needs_site(night(target(row("L", 1))))
    runner = Runner(sequence, rig, now=rig.now)
    assert await runner.run() is Outcome.FAILED
    assert "site is unknown" in str(runner.status()["error"])


# -- meridian flip (ADR 0033) ----------------------------------------------------------


def before_the_meridian(minutes: float) -> Target:
    """A target ``minutes`` east of the meridian at Diaguitas at ``START``."""
    ha0 = sky.hour_angle(DIAGUITAS, 0.0, -20.0, START)
    return Target(name="West soon", ra=(ha0 + minutes / 60) % 24, dec=-20.0)


def flipping(target: Target, *rows: PlanRow) -> Sequence:
    plan = ExposurePlan(rows=list(rows))
    imaging = Container(
        name=target.name,
        target=target,
        triggers=[FlipTrigger(after=5)],
        children=[Slew(), plan],
    )
    return night(imaging)


async def test_a_target_crossing_the_meridian_flips_once_past_it() -> None:
    rig = Rig()
    events: list[Event] = []
    sequence = flipping(before_the_meridian(2), row("L", 12))
    assert await at_site(sequence, rig, events).run() is Outcome.COMPLETED
    taken = [c for c in rig.calls if c == "flip" or c.startswith("L ")]
    # 60 s frames from about 2 min before the meridian: the 7th or 8th would end past
    # +5 min (J2000 coordinates, a slightly faster sidereal clock).
    assert taken.index("flip") in (6, 7)
    assert taken.count("flip") == 1
    assert len(frames(rig)) == 12
    [trigger] = [e for e in events if e.kind is EventKind.TRIGGER]
    assert trigger.message.startswith("flip: +4")


async def test_a_long_frame_waits_for_the_meridian_then_flips() -> None:
    rig = Rig()
    events: list[Event] = []
    sequence = flipping(before_the_meridian(2), row("L", 2, exposure=600))
    assert await at_site(sequence, rig, events).run() is Outcome.COMPLETED
    assert [c for c in rig.calls if c == "flip" or c.startswith("L ")] == [
        "flip",
        "L 600",
        "L 600",
    ]
    assert 120 <= rig.slept <= 150  # until the meridian, in looks of 30 s
    triggers = [e.message for e in events if e.kind is EventKind.TRIGGER]
    assert triggers[0].startswith("flip: waiting 2.")
    assert triggers[1].startswith("flip: +0")


async def test_a_target_west_of_the_meridian_never_flips() -> None:
    rig = Rig()
    sequence = flipping(before_the_meridian(-30), row("L", 10, exposure=300))
    assert await at_site(sequence, rig).run() is Outcome.COMPLETED
    assert "flip" not in rig.calls


async def test_a_flip_that_fails_twice_ends_the_session() -> None:
    rig = Rig()
    still = StepError("flip", "the mount is still on the west side of the pier")
    rig.errors["flip"] = [still, still]
    events: list[Event] = []
    sequence = flipping(before_the_meridian(2), row("L", 12))
    assert await at_site(sequence, rig, events).run() is Outcome.FAILED
    assert rig.calls[-2:] == ["park", "warm"]
    assert [e.data.get("then") for e in events if e.kind is EventKind.FAILED][:2] == [
        "retry",
        "end",
    ]


async def test_the_guard_works_between_the_tries_of_a_flip_that_fails() -> None:
    rig = Rig()
    events: list[Event] = []
    rig.errors["flip"] = [StepError("device", "no answer")] * 1000

    async def sleep(seconds: float) -> None:
        await rig.sleep(seconds)
        await anyio.sleep(0.002)

    async def guard_sleep(seconds: float) -> None:
        await anyio.sleep(0.001)

    sequence = flipping(before_the_meridian(2), row("L", 12))
    sequence.recovery["device"] = Policy(retries=None, wait=30)
    runner = Runner(
        sequence,
        rig,
        now=rig.now,
        sleep=sleep,
        place=lambda: DIAGUITAS,
        on_event=events.append,
        guard_sleep=guard_sleep,
    )
    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(runner.run)
            # Each try may leave it tracking again.
            while rig.calls.count("stop tracking") < 2:  # noqa: ASYNC110
                await anyio.sleep(0.001)
            runner.stop(run_end=False, now=True)
    first = rig.calls.index("stop tracking")
    assert "flip" in rig.calls[:first]
    assert "flip" in rig.calls[first:]


def twice(target: Target, *rows: PlanRow) -> Sequence:
    """The target, and the same one again; a flip is given up after two tries."""
    imaging = flipping(target, *rows).targets.children[0]
    assert isinstance(imaging, Container)
    sequence = night(imaging, imaging)
    sequence.recovery["flip"] = Policy(retries=1, then="skip_target")
    return sequence


async def test_a_mount_that_does_not_cross_never_takes_frames_past_the_flip() -> None:
    """Given up and taken again past the meridian, it is on the same side of the pier."""
    rig = Rig()
    rig.on_flip = lambda _: None
    assert await at_site(twice(before_the_meridian(2), row("L", 12)), rig).run() is (
        Outcome.COMPLETED
    )
    assert rig.calls.count("flip") == 4
    first = rig.calls.index("flip")
    assert not [c for c in rig.calls[first:] if c.startswith("L ")]


async def test_a_flip_is_asked_again_when_the_mount_did_not_cross_or_a_cloud_came() -> None:
    rig = Rig()
    rig.side = "west"
    # It crosses at the first try, but a cloud keeps its centring from ending; then again.
    cloud = StepError("solve", "no stars")
    rig.errors["flip"] = [cloud]
    rig.on_flip = lambda _: setattr(rig, "side", "east")
    events: list[Event] = []
    sequence = flipping(before_the_meridian(2), row("L", 12))
    run = at_site(sequence, rig, events)
    assert await run.run() is Outcome.COMPLETED
    assert rig.calls.count("flip") == 2  # crossed already: the second one is no failure
    assert len(frames(rig)) == 12
    assert run.checkpoint.unflipped == {}
    assert [e.data["kind"] for e in events if e.kind is EventKind.FAILED] == ["solve"]


async def test_the_side_to_leave_is_the_one_before_the_meridian() -> None:
    # A centring crossed before the flip was due: the flip finds it done.
    rig = Rig()
    rig.side = "west"
    rig.on_frame = lambda n: setattr(rig, "side", "east") if n == 3 else None
    sequence = flipping(before_the_meridian(2), row("L", 12))
    assert await at_site(sequence, rig).run() is Outcome.COMPLETED
    assert rig.calls.count("flip") == 1
    # Just pointed, the mount still says the side it left: a flip is no less one.
    rig = Rig()
    rig.side = "east"
    rig.on_frame = lambda n: setattr(rig, "side", "west") if n == 1 else None
    rig.on_flip = lambda _: setattr(rig, "side", "east")
    sequence = flipping(before_the_meridian(2), row("L", 12))
    assert await at_site(sequence, rig).run() is Outcome.COMPLETED
    assert rig.calls.count("flip") == 1
    # One that never says its side cannot show that it crossed.
    rig = Rig()
    rig.side = None
    rig.on_flip = lambda _: None
    assert await at_site(sequence, rig).run() is Outcome.FAILED
    # The mount says nothing as the flip comes due, then does not cross: not a flip.
    rig = Rig()
    rig.side = "west"
    rig.on_frame = lambda n: setattr(rig, "side", None) if n == 3 else None
    rig.errors["flip"] = [StepError("device", "no answer")]
    rig.on_flip = lambda n: setattr(rig, "side", "west") if n == 2 else None
    sequence = twice(before_the_meridian(2), row("L", 12))
    sequence.recovery["device"] = Policy(retries=2)
    assert await at_site(sequence, rig).run() is Outcome.COMPLETED
    first = rig.calls.index("flip")
    assert not [c for c in rig.calls[first:] if c.startswith("L ")]


async def test_a_tap_or_a_restart_does_not_forget_a_flip_that_failed() -> None:
    """The run is left between two tries, as a tap on a list's target leaves it, and goes
    on from its checkpoint: pointed at again, the target still has to flip."""
    rig = Rig()
    rig.side = "west"
    sequence = flipping(before_the_meridian(2), row("L", 12))
    sequence.recovery["flip"] = Policy(retries=None, wait=30)
    run = at_site(sequence, rig)
    rig.on_flip = lambda n: run.stop(run_end=False) if n == 2 else None
    assert await run.run() is Outcome.STOPPED
    assert list(run.checkpoint.unflipped.values()) == ["west"]

    left = run.checkpoint.model_copy(deep=True, update={"ended": None})
    again = Rig()
    again.time, again.side = rig.time, "west"
    again.on_flip = lambda _: setattr(again, "side", "east")
    resumed = Runner(
        sequence,
        again,
        now=again.now,
        sleep=again.sleep,
        place=lambda: DIAGUITAS,
        checkpoint=left,
    )
    assert await resumed.run() is Outcome.COMPLETED
    assert again.calls[:5] == ["cool", "unpark", "slew West soon", "filter L", "flip"]
    assert resumed.checkpoint.unflipped == {}


async def test_a_crash_in_the_middle_of_a_flip_does_not_forget_it() -> None:
    rig = Rig()
    kept: list[Checkpoint] = []

    async def save(checkpoint: Checkpoint) -> None:
        kept.append(checkpoint.model_copy(deep=True))

    crash: list[Checkpoint] = []
    rig.on_flip = lambda _: crash.append(kept[-1])
    sequence = flipping(before_the_meridian(2), row("L", 12))
    runner = Runner(sequence, rig, now=rig.now, sleep=rig.sleep, place=lambda: DIAGUITAS, save=save)
    await runner.run()
    assert list(crash[0].unflipped.values()) == ["west"]

    # The mount never got across: gone to again, now west of the meridian, it still flips.
    again = Rig()
    again.time = rig.time
    resumed = Runner(
        sequence,
        again,
        now=again.now,
        sleep=again.sleep,
        place=lambda: DIAGUITAS,
        checkpoint=crash[0],
    )
    assert await resumed.run() is Outcome.COMPLETED
    first = again.calls.index("flip")
    assert not [c for c in again.calls[:first] if c.startswith("L ")]


async def test_a_mount_that_refuses_to_stop_is_asked_until_it_does() -> None:
    rig = Rig()
    events: list[Event] = []
    asked = 0

    async def stop_tracking(*, stay: bool = False) -> str | None:
        nonlocal asked
        asked += 1
        if asked < 4:
            raise StepError("device", "no answer")
        rig.calls.append("stop tracking")
        return None

    rig.stop_tracking = stop_tracking

    async def guard_sleep(seconds: float) -> None:
        await anyio.sleep(0.001)

    runner = Runner(
        flipping(before_the_meridian(2), row("L", 3)),
        rig,
        now=rig.now,
        sleep=rig.sleep,
        place=lambda: DIAGUITAS,
        on_event=events.append,
        guard_sleep=guard_sleep,
    )
    rig.on_frame = lambda n: runner.pause() if n == 1 else None
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(runner.run)
            while runner.state is not RunState.PAUSED:
                await anyio.lowlevel.checkpoint()
            rig.time += timedelta(minutes=30)
            while "stop tracking" not in rig.calls:  # noqa: ASYNC110
                await anyio.sleep(0.001)
            await anyio.sleep(0.01)
            assert asked == 4
            runner.stop(run_end=False, now=True)
    said = [e.message for e in events if e.kind is EventKind.RECOVERY]
    assert ["tracking on" in m for m in said] == [True, False]


async def test_the_guard_says_every_refusal_once() -> None:
    rig = Rig()
    events: list[Event] = []

    async def stop_tracking(*, stay: bool = False) -> str | None:
        raise StepError("device", "no answer")

    rig.stop_tracking = stop_tracking

    async def guard_sleep(seconds: float) -> None:
        await anyio.sleep(0.001)

    runner = Runner(
        flipping(before_the_meridian(2), row("L", 3)),
        rig,
        now=rig.now,
        sleep=rig.sleep,
        place=lambda: DIAGUITAS,
        on_event=events.append,
        guard_sleep=guard_sleep,
    )
    rig.on_frame = lambda n: runner.pause() if n == 1 else None

    def said() -> int:
        return sum(e.kind is EventKind.RECOVERY for e in events)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(runner.run)
            while runner.state is not RunState.PAUSED:
                await anyio.lowlevel.checkpoint()
            for times in (1, 2):
                rig.time += timedelta(minutes=30)
                while said() < times:  # noqa: ASYNC110 (a fake rig, no event to wait on)
                    await anyio.sleep(0.001)
                await anyio.sleep(0.01)
                assert said() == times
                rig.time -= timedelta(minutes=30)  # as with another target, before its own
                await anyio.sleep(0.01)
            runner.stop(run_end=False, now=True)


async def test_a_checkpoint_that_cannot_be_written_does_not_end_the_run() -> None:
    rig = Rig()
    events: list[Event] = []

    async def full(checkpoint: Checkpoint) -> None:
        raise OSError("no space left on device")

    runner = Runner(
        night(target(row("L", 3))),
        rig,
        now=rig.now,
        sleep=rig.sleep,
        save=full,
        on_event=events.append,
    )
    assert await runner.run() is Outcome.COMPLETED
    assert len(frames(rig)) == 3
    [said] = [e for e in events if e.kind is EventKind.FAILED]
    assert said.data == {"kind": "storage", "goes_on": True}
    assert "no space left" in said.message


async def test_the_guard_stops_tracking_a_paused_run_past_the_meridian() -> None:
    rig = Rig()
    events: list[Event] = []
    polls = anyio.Event()

    async def guard_sleep(seconds: float) -> None:
        polls.set()
        await anyio.sleep(0.001)

    runner = Runner(
        flipping(before_the_meridian(2), row("L", 3)),
        rig,
        now=rig.now,
        sleep=rig.sleep,
        place=lambda: DIAGUITAS,
        on_event=events.append,
        guard_sleep=guard_sleep,
    )
    rig.on_frame = lambda n: runner.pause() if n == 1 else None
    async with anyio.create_task_group() as tg:
        tg.start_soon(runner.run)
        while runner.state is not RunState.PAUSED:
            await anyio.lowlevel.checkpoint()
        await polls.wait()
        assert "stop tracking" not in rig.calls
        rig.time += timedelta(minutes=30)  # left paused well past the flip point
        while "stop tracking" not in rig.calls:  # noqa: ASYNC110 (a fake rig, no event to wait on)
            await anyio.sleep(0.001)
        assert rig.stays == [False]  # its flip is still to come
        runner.resume()
    assert [e.data for e in events if e.kind is EventKind.RECOVERY] == [{"guard": True}]
    assert "flip" in rig.calls  # resumed: past the flip point, it flips first
