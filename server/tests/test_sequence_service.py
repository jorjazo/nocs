# Starlette's TestClient is typed against the `httpx2` package; with plain `httpx`
# installed its response types are unknown to pyright.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""A sequence as a job: its locks, pausing, its state, its checkpoint (ADR 0031)."""

from __future__ import annotations

import functools
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import anyio.lowlevel
import pytest
from fastapi.testclient import TestClient
from owner import pair_owner

from nocs.api.app import create_app
from nocs.calibration.flats import FlatPlan, KeptFlat
from nocs.calibration.master import MasterKind
from nocs.clock import Clock
from nocs.config import Settings
from nocs.devices import Coordinates, DeviceError, FrameType
from nocs.devices.camera import Range, Region, SensorInfo
from nocs.equipment import Role
from nocs.focus.autofocus import AutofocusOptions
from nocs.guiding import Settle
from nocs.imaging.capture import CameraSettings, Captured
from nocs.jobs import JobContext, JobManager, ResourceBusyError
from nocs.pointing import CenterOptions, FrameSolve, SolveOptions
from nocs.sequence import CheckpointFile, Container, ExposurePlan, PlanRow, Sequence, SequenceStore
from nocs.sequence.model import (
    Autofocus,
    Center,
    Cool,
    Dither,
    DitherTrigger,
    EndPlan,
    Flats,
    Flip,
    Group,
    Guide,
    Outputs,
    Park,
    Recenter,
    RecenterTrigger,
    Slew,
    Target,
    Template,
    Unpark,
    UntilDawn,
    Warm,
)
from nocs.sequence.rig import Parts
from nocs.sequence.runner import Checkpoint, Runner
from nocs.sequence.service import TOUR_ID, SequenceBusyError, SequenceService
from nocs.sequence.template import expand
from nocs.state import Json, StateStore
from nocs.storage import SavedFrame, Session, SessionEvent

M42 = Target(name="M 42", ra=5.588, dec=-5.39)


class Camera:
    can_cool = True
    sensor = SensorInfo(6248, 4176, 3.76, 3.76, 16)
    gain: float | None = 100
    offset: float | None = 10
    binning = (1, 1)
    exposure_range: Range | None = Range(0.000032, 2000)

    def __init__(self) -> None:
        self.temperature: float | None = 20.0


class Rig:
    """Every service a sequence drives, recording what it is asked."""

    def __init__(self, jobs: JobManager, store: StateStore) -> None:
        self.jobs = jobs
        self.store = store
        self.calls: list[str] = []
        self.sensor = Camera()
        self.gate: anyio.Event | None = None
        self.guiding = False
        self.under: list[str | None] = []
        self.fail_park = False
        self.taken = 0
        self.saves: set[bool] = set()
        self.hold_from: int | None = None
        """Frames from this one on never end (nocsd is about to crash)."""
        self.stacks: list[bool] = []
        """Whether each frame was offered to the live stack."""
        self.drifts: list[float] = []
        self.point: tuple[float, float] | None = None
        self.solved_at: list[tuple[float, float] | None] = []
        """Arcminutes each pointing check finds the frame off the target."""
        self.frame_guiding: list[dict[str, Json]] = []
        """How guiding went during each frame, first to last (none: not guided)."""

    # capture
    def camera(self, role: Role) -> Camera:
        return self.sensor

    def frame_region(self, role: Role) -> Region:
        sensor = self.sensor.sensor
        return Region(0, 0, sensor.width, sensor.height)

    async def configure(
        self, role: Role, settings: CameraSettings, *, job: str | None = None
    ) -> None:
        self.calls.append(f"configure gain={settings.gain}")

    async def set_cooling(
        self, role: Role, on: bool, target: float | None = None, ramp: float | None = None
    ) -> None:
        self.calls.append(f"cooling {on} {target}")
        if on and target is not None:
            self.sensor.temperature = target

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
    ) -> Captured:
        assert self.jobs.holder(role.value) == context.id
        self.taken += 1
        self.saves.add(save)
        self.stacks.append(stack)
        if self.hold_from is not None and self.taken >= self.hold_from:
            await anyio.sleep_forever()
        if self.gate is not None:
            await self.gate.wait()
        await anyio.lowlevel.checkpoint()
        self.calls.append(f"frame {target} {seconds:g}")
        guiding = self.frame_guiding.pop(0) if self.frame_guiding else None
        return Captured({"guiding": guiding, "id": self.taken}, 40, 2.1)

    # filters
    async def select_in(self, context: JobContext, filter: int | str) -> Json:
        self.calls.append(f"filter {filter}")
        return None

    # focus
    def options(self) -> AutofocusOptions:
        return AutofocusOptions(step=100)

    async def run(self, context: JobContext, options: AutofocusOptions) -> dict[str, Json]:
        self.calls.append("autofocus")
        return {}

    # mount
    async def unpark(self, *, job: str | None = None) -> None:
        self.calls.append("unpark")

    async def park_in(self, context: JobContext) -> None:
        if self.fail_park:
            raise DeviceError("cannot park")
        self.calls.append("park")

    async def set_tracking(
        self, on: bool | None, mode: str | None = None, *, job: str | None = None
    ) -> None:
        self.calls.append(f"tracking {on}")

    async def slew(
        self, context: JobContext, ra: float, dec: float, *, force: bool = False
    ) -> Coordinates:
        self.calls.append(f"slew {ra:g} {dec:g}")
        return Coordinates(ra, dec)

    # guiding
    async def start(self, context: JobContext, *, recalibrate: bool = False) -> Json:
        self.calls.append("guide, calibrating" if recalibrate else "guide")
        self.guiding = True
        self.store.set(("guiding", "app_state"), "Guiding")
        return None

    async def stop(self) -> None:
        self.calls.append("stop guiding")
        self.guiding = False
        self.store.set(("guiding", "app_state"), "Stopped")

    def guide_under(self, job_id: str | None) -> None:
        self.under.append(job_id)

    def guide_pixels(self, main_pixels: float) -> float:
        return main_pixels / 2

    async def dither(
        self,
        context: JobContext,
        pixels: float,
        *,
        settle: Settle | None = None,
        ra_only: bool = False,
    ) -> Json:
        self.calls.append(f"dither {pixels:g}")
        return None

    # power
    async def set_output(
        self, output_id: str, *, on: bool | None = None, job: str | None = None
    ) -> None:
        self.calls.append(f"output {output_id} {on}")

    # recovery
    async def restart_driver(self, role: Role) -> None:
        self.calls.append(f"restart {role.value}")

    async def power_cycle(self, role: Role, *, job: str | None = None) -> None:
        self.calls.append(f"power cycle {role.value} for {job}")

    # centring and solving
    async def center(
        self,
        context: JobContext,
        ra: float,
        dec: float,
        options: CenterOptions,
        role: Role = Role.MAIN_CAMERA,
    ) -> dict[str, Json]:
        self.calls.append(f"center {ra:g} {dec:g} within {options.tolerance:g}'")
        return {"attempts": [{"error": {"angle": 3.0}}, {"error": {"angle": 0.4}}]}

    async def solve_frame(
        self, context: JobContext, options: SolveOptions, role: Role = Role.MAIN_CAMERA
    ) -> FrameSolve:
        drift = self.drifts.pop(0)
        self.solved_at.append(options.point)
        self.calls.append(f"solve (sync {options.sync})")
        # Only what the sequence reads of a solve: where the frame's centre is.
        solution = SimpleNamespace(
            ra=M42.ra, dec=(M42.dec or 0) + drift / 60, width=6248, height=4176, scale=0.6
        )
        return cast(
            FrameSolve, SimpleNamespace(result=SimpleNamespace(solution=solution), pointed=solution)
        )

    def parts(self) -> Parts:
        return Parts(
            capture=self,
            filters=self,
            focus=self,
            mount=self,
            guiding=self,
            power=self,
            recovery=self,
            centering=self,
            pointing=self,
            flats=self.extras,
            stacking=self.extras,
            masters=self.extras,
            framing=self.extras,
        )

    @property
    def extras(self) -> Extras:
        if not hasattr(self, "_extras"):
            self._extras = Extras(self.calls)
        return self._extras


class Extras:
    """The flats wizard, the live stack, the groups' masters and what names the framing."""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.goto: str | None = "M 42"
        self.stacking: list[str] = []
        """The live stack's calls (in ``calls`` too when ``loud``)."""
        self.loud = False
        self.on_keep: Callable[[], None] = lambda: None
        self.keep_fails = False

    async def run(
        self,
        context: JobContext,
        plan: FlatPlan,
        *,
        kept: Callable[[KeptFlat], None] | None = None,
    ) -> dict[str, Json]:
        [wanted] = plan.filters
        self.calls.append(f"flats {wanted.filter} x{wanted.count}")
        frames: list[Json] = [101, 102]
        for done, frame in enumerate([101, 102], 1):
            if kept is not None:
                flat = KeptFlat(
                    filter=wanted.filter,
                    done=done,
                    count=wanted.count,
                    exposure=0.8,
                    level=32768,
                    frame=frame,
                )
                kept(flat)
        return {"filters": [{"exposure": 0.8}], "frames": frames}

    async def hold(self, on: bool) -> None:
        self._stacking(f"stacking held {on}")

    async def finish(self) -> list[SavedFrame]:
        self._stacking("stacks kept")
        return []

    def _stacking(self, call: str) -> None:
        self.stacking.append(call)
        if self.loud:
            self.calls.append(call)

    def forget(self) -> None:
        pass

    async def keep(self, kind: MasterKind, frame_ids: list[int]) -> dict[str, Json] | None:
        self.calls.append(f"{kind} master of {frame_ids}")
        self.on_keep()
        if self.keep_fails:
            raise OSError("no room for the master")
        return {"master": kind}

    def last_goto(self) -> str | None:
        return self.goto

    def nearest(self, ra: float, dec: float, radius: float) -> str | None:
        return "NGC 1976"

    def position(self) -> Coordinates | None:
        return Coordinates(M42.ra or 0, M42.dec or 0)

    def within(self, name: str, ra: float, dec: float, radius: float) -> bool:
        return name == "M 42" and abs(dec - (M42.dec or 0)) < radius


def lrgb(**end: object) -> Sequence:
    plan = ExposurePlan(rows=[PlanRow(filter="L", exposure=1, count=2)])
    return Sequence(
        name="tonight",
        start=Container(children=[Cool(temperature=-10), Unpark(), Guide(on=True)]),
        targets=Container(children=[Container(target=M42, children=[Slew(), Autofocus(), plan])]),
        end=Container(
            children=[Guide(on=False), Park(), Warm(), Outputs(outputs=["dc:1"], on=False)]
        ),
        **end,  # pyright: ignore[reportArgumentType]
    )


async def until(condition: Callable[[], bool]) -> None:
    for _ in range(5000):
        if condition():
            return
        await anyio.sleep(0.001)
    raise AssertionError("never happened")


@pytest.fixture
def setup(tmp_path: Path) -> tuple[SequenceService, Rig, StateStore, JobManager, CheckpointFile]:
    store = StateStore()
    jobs = JobManager(store)
    rig = Rig(jobs, store)
    checkpoint = CheckpointFile(tmp_path / "data" / "sequence" / "run.json")
    service = SequenceService(
        store,
        jobs,
        SequenceStore(tmp_path),
        checkpoint,
        Clock(store),
        rig.parts,
    )
    return service, rig, store, jobs, checkpoint


async def test_a_sequence_runs_as_one_job_holding_the_rig(setup: Any) -> None:
    service, rig, store, jobs, checkpoint = setup
    service.put("m42", lrgb())
    job = service.start("m42")
    assert {jobs.holder(r) for r in ("main_camera", "filter_wheel", "focuser", "mount")} == {job}
    with pytest.raises(SequenceBusyError):
        service.start("m42")
    with pytest.raises(SequenceBusyError):
        service.put("m42", lrgb())
    with pytest.raises(ResourceBusyError, match=r"mount is busy \(sequence"):
        jobs.check_free(["mount"])
    await jobs.wait(job)

    assert rig.calls == [
        "cooling True -10.0",
        "unpark",
        "guide",
        "stop guiding",  # before the slew
        "slew 5.588 -5.39",
        "autofocus",
        "filter L",
        "guide",  # again, after the slew stopped it
        "frame M 42 1",
        "frame M 42 1",
        "stop guiding",
        "park",
        "cooling True 15.0",
        "cooling False None",
        "output dc:1 False",
    ]
    state = store.get(("jobs", job))
    assert state["state"] == "succeeded"
    sequence = store.get(("sequence",))
    assert sequence["run"]["outcome"] == "completed"
    assert sequence["run"]["plans"]["targets.0.2"]["rows"][0]["done"] == 2
    assert [e["kind"] for e in sequence["events"]][:2] == ["started", "action"]
    assert sequence["events"][-1]["kind"] == "ended"
    assert checkpoint.load() is None
    assert jobs.holder("mount") is None
    assert rig.under[-1] is None


async def test_a_guided_sequence_dithers_every_n_frames(setup: Any) -> None:
    service, rig, _, jobs, _ = setup
    plan = ExposurePlan(rows=[PlanRow(filter="L", exposure=1, count=5)])
    every = DitherTrigger(every=2, dither=Dither(pixels=8))
    imaging = Container(target=M42, triggers=[every], children=[Slew(), Guide(on=True), plan])
    service.put("dither", Sequence(name="dither", targets=Container(children=[imaging])))
    await jobs.wait(service.start("dither"))
    taken = [c for c in rig.calls if c.startswith(("frame", "dither"))]
    # Before the 3rd and the 5th frame; in guide camera pixels.
    assert taken == ["frame M 42 1"] * 2 + ["dither 4"] + ["frame M 42 1"] * 2 + ["dither 4"] + [
        "frame M 42 1"
    ]

    # Without guiding there is nothing to dither: the step says so and the frames go on.
    unguided = imaging.model_copy(update={"children": [Slew(), plan]})
    service.put("dither", Sequence(name="dither", targets=Container(children=[unguided])))
    rig.calls.clear()
    await jobs.wait(service.start("dither"))
    assert not any(c.startswith("dither") for c in rig.calls)
    events = service_events(setup)
    assert {"skipped": "not guiding"} in [e["data"] for e in events if e["message"] == "dither"]


async def test_a_frame_counts_unless_its_guide_star_was_lost_for_long(setup: Any) -> None:
    service, rig, _, jobs, _ = setup
    rig.frame_guiding = [
        {"steps": 140, "lost": 2},  # two guide frames lost in a long sub: it counts
        {"steps": 90, "lost": 60},  # lost for 40 % of the frame: trailed, taken again
        {"steps": 150, "lost": 0},
    ]
    plan = ExposurePlan(rows=[PlanRow(filter="L", exposure=300, count=2)])
    imaging = Container(target=M42, children=[Slew(), Guide(on=True), plan])
    service.put("lost", Sequence(name="lost", targets=Container(children=[imaging])))
    await jobs.wait(service.start("lost"))
    assert [c for c in rig.calls if c.startswith("frame")] == ["frame M 42 300"] * 3
    failed = [e for e in service_events(setup) if e["kind"] == "failed"]
    assert [e["message"] for e in failed] == ["the guide star was lost in 60 of 150 guide frames"]
    assert failed[0]["data"]["kind"] == "guiding"


async def test_guiding_calibrates_again_after_a_flip(setup: Any) -> None:
    # Whether Dec must be reversed after a flip depends on the mount: on the simulators
    # PHD2's own turn of its calibration ran away in Dec (soak test, 2026-11-01).
    service, rig, store, jobs, _ = setup
    store.set(("mount",), {"pier_side": "west"})
    slew = rig.slew

    async def across(*args: Any, **kwargs: Any) -> Coordinates:
        at: Coordinates = await slew(*args, **kwargs)
        if rig.calls.count("slew 5.588 -5.39") == 2:
            store.set(("mount", "pier_side"), "east")
        return at

    rig.slew = across
    plan = ExposurePlan(rows=[PlanRow(filter="L", exposure=60, count=1)])
    later = ExposurePlan(rows=[PlanRow(filter="L", exposure=60, count=2)])
    imaging = Container(target=M42, children=[Slew(), Guide(on=True), plan, Flip(), later])
    service.put("flip", Sequence(name="flip", targets=Container(children=[imaging])))
    await jobs.wait(service.start("flip"))
    steps = [c for c in rig.calls if c.startswith(("guide", "stop guiding", "slew", "frame"))]
    assert steps == [
        "slew 5.588 -5.39",
        "guide",
        "frame M 42 60",
        "stop guiding",
        "slew 5.588 -5.39",
        "guide, calibrating",
        "frame M 42 60",
        "frame M 42 60",
    ]
    [flip] = [e for e in service_events(setup) if e["kind"] == "action" and e["message"] == "flip"]
    assert flip["data"]["calibration"] == "again"


async def test_a_target_is_centred_and_checked_every_n_frames(setup: Any) -> None:
    service, rig, _, jobs, _ = setup
    rig.drifts = [0.5, 3.0]
    plan = ExposurePlan(rows=[PlanRow(filter="L", exposure=1, count=5)])
    every = RecenterTrigger(every=2, recenter=Recenter(drift=2))
    imaging = Container(target=M42, triggers=[every], children=[Center(tolerance=0.5), plan])
    service.put("centre", Sequence(name="centre", targets=Container(children=[imaging])))
    await jobs.wait(service.start("centre"))
    steps = [c for c in rig.calls if c.startswith(("frame", "center", "solve"))]
    assert steps == [
        "center 5.588 -5.39 within 0.5'",
        "frame M 42 1",
        "frame M 42 1",
        "solve (sync False)",  # 0.5' off: good enough
        "frame M 42 1",
        "frame M 42 1",
        "solve (sync False)",  # 3' off: centred again
        "center 5.588 -5.39 within 1'",
        "frame M 42 1",
    ]
    data = [e["data"] for e in service_events(setup) if e["message"] in ("center", "recenter")]
    assert data[0] == {"centered": True, "attempts": 2, "error": 0.4}
    assert data[1] == {"drift": 0.5}
    assert data[2]["drift"] == pytest.approx(3.0, abs=0.01)
    assert data[2]["centered"] is True
    # An eyepiece's place is where the drift is measured, as it is where targets go.
    assert rig.solved_at == [None, None]
    rig.drifts, rig.point = [0.5, 0.5], (0.4, 0.6)
    await jobs.wait(service.start("centre"))
    assert rig.solved_at[2:] == [(0.4, 0.6), (0.4, 0.6)]


def service_events(setup: Any) -> list[dict[str, Any]]:
    return setup[2].get(("sequence", "events"))


async def test_a_sequence_takes_over_guiding_started_by_hand(setup: Any) -> None:
    service, rig, _, jobs, _ = setup
    rig.guiding = True
    hold = jobs.reserve("guiding", ["mount"])
    original = rig.stop

    async def stop() -> None:
        await original()
        jobs.release(hold)  # PHD2 stopped: GuidingService lets the mount go

    rig.stop = stop
    service.put("m42", lrgb())
    with pytest.raises(ResourceBusyError, match="guiding"):
        service.start("m42")
    assert await service.take_over_guiding() is True
    job = service.start("m42")
    await jobs.wait(job)
    assert rig.calls.count("guide") >= 1  # guiding again, under the sequence
    assert await service.take_over_guiding() is False  # PHD2 is no longer guiding


async def test_a_paused_sequence_lends_the_rig_back(setup: Any) -> None:
    service, rig, store, jobs, checkpoint = setup
    service.put("m42", lrgb())
    rig.gate = anyio.Event()
    job = service.start("m42")
    await until(lambda: "filter L" in rig.calls)
    service.pause()
    assert store.get(("sequence", "run", "state")) == "pausing"
    rig.gate.set()
    await until(lambda: store.get(("sequence", "run", "state")) == "paused")
    assert jobs.holder("mount") is None
    assert rig.under[-1] is None  # guiding's own hold while paused
    saved = checkpoint.load()
    assert saved is not None
    # Paused at the safe point after the filter, or after the frame that was starting.
    assert saved.plans["targets.0.2"].done[0] <= 1

    token = jobs.reserve("move", ["mount"])  # someone uses the pad meanwhile
    with pytest.raises(ResourceBusyError):
        service.resume()
    jobs.release(token)
    service.resume()
    assert jobs.holder("mount") == job
    assert rig.under[-1] == job
    await jobs.wait(job)
    assert rig.calls.count("filter L") == 2  # selected again after the pause
    assert rig.calls.count("frame M 42 1") == 2
    assert store.get(("sequence", "run", "outcome")) == "completed"


async def test_stopping_a_paused_sequence_takes_the_rig_back_for_the_end(setup: Any) -> None:
    service, rig, store, jobs, _ = setup
    service.put("m42", lrgb())
    rig.gate = anyio.Event()
    job = service.start("m42")
    await until(lambda: "filter L" in rig.calls)
    service.pause(now=True)
    await until(lambda: store.get(("sequence", "run", "state")) == "paused")
    service.stop()
    await jobs.wait(job)
    assert not any(c.startswith("frame") for c in rig.calls)
    assert rig.calls[-4:] == [
        "park",
        "cooling True 15.0",
        "cooling False None",
        "output dc:1 False",
    ]
    assert store.get(("sequence", "run", "outcome")) == "stopped"


async def test_a_failed_sequence_ends_and_fails_its_job(setup: Any) -> None:
    service, rig, store, jobs, _ = setup
    service.put("m42", lrgb())
    rig.fail_park = True

    async def broken(context: JobContext, ra: float, dec: float, *, force: bool = False) -> Any:
        raise ValueError("the target is below the horizon")

    rig.slew = broken  # pyright: ignore[reportAttributeAccessIssue]
    job = service.start("m42")
    await jobs.wait(job)
    assert store.get(("jobs", job, "state")) == "failed"
    assert store.get(("jobs", job, "error")) == "the target is below the horizon"
    assert "tracking False" in rig.calls  # it could not park: at least it stopped
    with pytest.raises(SequenceBusyError):
        service.pause()


async def test_cooling_waits_for_the_sensor(setup: Any) -> None:
    _, rig, _, jobs, _ = setup
    temperatures = iter([5.0, -5.0, -9.5])

    async def slow_cooling(
        role: Role, on: bool, target: float | None = None, ramp: float | None = None
    ) -> None:
        rig.calls.append(f"cooling {on} {target}")

    rig.set_cooling = slow_cooling  # pyright: ignore[reportAttributeAccessIssue]
    rig.sensor.temperature = 20.0
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        rig.sensor.temperature = next(temperatures)

    from nocs.sequence import rig as rig_module

    executor = rig_module.RigExecutor(
        JobContext(jobs, "job"), jobs, StateStore(), rig.parts(), sleep=sleep
    )
    await executor.action(Cool(temperature=-10), None)
    assert sleeps == [5.0, 5.0, 5.0]


def test_the_api_keeps_and_starts_sequences(tmp_path: Path) -> None:
    settings = Settings(
        indi_host="127.0.0.1",
        indi_port=1,
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
    )
    with TestClient(create_app(settings)) as client:
        pair_owner(client)
        body = lrgb().model_dump(mode="json")
        assert client.put("/api/sequences/m42", json=body).status_code == 204
        assert client.put("/api/sequences/Bad Id", json=body).status_code == 422
        assert client.put("/api/sequences/x", json={"name": ""}).status_code == 422
        assert client.get("/api/sequences").json() == {"m42": body}
        assert client.get("/api/sequences/m42").json() == body
        assert client.get("/api/sequences/nope").status_code == 404
        # No camera: refused at once, not in a job.
        assert client.post("/api/sequences/m42/start").status_code == 503
        assert client.post("/api/sequences/nope/start").status_code == 404
        assert client.post("/api/sequence/pause", json={}).status_code == 409
        state = client.get("/api/state").json()["state"]
        assert state["sequence"] == {"run": None, "events": [], "master": None, "resuming": None}
        assert client.delete("/api/sequences/m42").status_code == 204
        assert client.delete("/api/sequences/m42").status_code == 404


# -- the catalog and restarts (ADR 0032) ---------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.sessions: list[Session] = []
        self.events: list[SessionEvent] = []
        self.ended: list[tuple[int, str, str | None]] = []

    def start_session(self, session: Session) -> int | None:
        self.sessions.append(session)
        return 1

    def end_session(self, session_id: int, ended: str, outcome: str, error: str | None) -> None:
        self.ended.append((session_id, outcome, error))

    def add_session_events(self, session_id: int, events: list[SessionEvent]) -> None:
        self.events.extend(events)


def service_on(
    tmp_path: Path, store: StateStore, jobs: JobManager, rig: Rig, recorder: Recorder
) -> SequenceService:
    return SequenceService(
        store,
        jobs,
        SequenceStore(tmp_path),
        CheckpointFile(tmp_path / "data" / "sequence" / "run.json"),
        Clock(store),
        rig.parts,
        recorder=recorder,
        profile=lambda: "lab",
    )


async def test_a_run_and_its_events_go_to_the_catalog(tmp_path: Path) -> None:
    store = StateStore()
    jobs = JobManager(store)
    rig, recorder = Rig(jobs, store), Recorder()
    service = service_on(tmp_path, store, jobs, rig, recorder)
    service.put("m42", lrgb())
    await jobs.wait(service.start("m42"))
    [session] = recorder.sessions
    assert (session.sequence, session.name, session.profile, session.restarts) == (
        "m42",
        "tonight",
        "lab",
        0,
    )
    assert Sequence.model_validate_json(session.definition) == lrgb()
    kinds = [e.kind for e in recorder.events]
    assert kinds[0] == "started"
    assert kinds[-1] == "ended"
    assert kinds.count("frame") == 2
    assert recorder.ended == [(1, "completed", None)]


async def interrupted(tmp_path: Path, frames: int) -> CheckpointFile:
    """A run of ``lrgb`` cut after ``frames`` frames, as a crash of nocsd would leave it."""
    store = StateStore()
    jobs = JobManager(store)
    rig = Rig(jobs, store)
    service = service_on(tmp_path, store, jobs, rig, Recorder())
    service.put("m42", lrgb())
    rig.hold_from = frames + 1
    service.start("m42")
    await until(lambda: rig.taken > frames)
    await anyio.sleep(0.05)  # the last frame's checkpoint is written
    await jobs.close()
    assert jobs.running(["sequence"]) == []
    return CheckpointFile(tmp_path / "data" / "sequence" / "run.json")


async def test_a_restarted_nocsd_resumes_the_run(tmp_path: Path) -> None:
    checkpoint = await interrupted(tmp_path, frames=1)
    saved = checkpoint.load()
    assert saved is not None
    assert (saved.sequence, saved.plans["targets.0.2"].done) == ("m42", [1])

    store = StateStore()
    jobs = JobManager(store)
    rig, recorder = Rig(jobs, store), Recorder()
    service = service_on(tmp_path, store, jobs, rig, recorder)
    connected: list[bool] = []
    ready = iter([False, False, True])
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    job = await service.recover(
        lambda: connected.append(True), lambda: next(ready, True), sleep=sleep
    )
    assert job is not None
    assert connected == [True]
    assert len(sleeps) == 2
    await jobs.wait(job)
    assert rig.calls.count("frame M 42 1") == 1  # the one left
    assert rig.calls[:3] == ["cooling True -10.0", "unpark", "guide"]  # *start* again
    assert recorder.sessions[0].restarts == 1
    assert recorder.sessions[0].run == saved.run
    assert recorder.events[0].kind == "resumed_after_restart"
    assert checkpoint.load() is None
    assert await service.recover(lambda: None, lambda: True) is None  # nothing left


async def test_without_the_rig_or_after_three_restarts_only_the_end_runs(
    tmp_path: Path,
) -> None:
    checkpoint = await interrupted(tmp_path, frames=1)
    store = StateStore()
    jobs = JobManager(store)
    rig = Rig(jobs, store)
    service = service_on(tmp_path, store, jobs, rig, Recorder())

    async def sleep(seconds: float) -> None:
        await anyio.lowlevel.checkpoint()

    job = await service.recover(lambda: None, lambda: False, wait=10, poll=2, sleep=sleep)
    assert job is not None
    await jobs.wait(job)
    # A fresh camera is warm already: no ramp, the cooler goes off. PHD2 does not guide,
    # so guiding is left alone.
    assert rig.calls == ["park", "cooling False None", "output dc:1 False"]
    assert checkpoint.load() is None

    checkpoint = await interrupted(tmp_path, frames=1)
    saved = checkpoint.load()
    assert saved is not None
    await checkpoint.save(saved.model_copy(update={"restarts": 3}))
    rig = Rig(jobs, store)
    service = service_on(tmp_path, store, jobs, rig, Recorder())
    job = await service.recover(lambda: None, lambda: True)
    assert job is not None
    await jobs.wait(job)
    assert "frame M 42 1" not in rig.calls
    assert rig.calls[-1] == "output dc:1 False"


@pytest.mark.parametrize(
    ("ago", "known", "resumes"),
    [
        (timedelta(minutes=1), True, True),
        (timedelta(days=1), True, False),
        (timedelta(days=1), False, False),
        (timedelta(minutes=2), False, True),
    ],
)
async def test_a_nights_list_goes_on_only_if_just_interrupted(
    tmp_path: Path, ago: timedelta, known: bool, resumes: bool
) -> None:
    """The box switched off with people gone does not move the telescope when it is next
    switched on, whether it knew the time at once or only once a phone told it."""
    now = [datetime.now(UTC)]
    definitions = SequenceStore(tmp_path)
    definitions.put(TOUR_ID, lrgb())
    file = CheckpointFile(tmp_path / "data" / "sequence" / "run.json")
    left = now[0] - ago
    await file.save(
        Checkpoint(run="r", sequence=TOUR_ID, digest=lrgb().digest(), started=left, saved=left)
    )
    store = StateStore()
    jobs = JobManager(store)
    rig = Rig(jobs, store)
    over: list[tuple[bool, str | None]] = []

    async def tour_over(restored: bool, why: str | None) -> None:
        over.append((restored, why))

    clock = SimpleNamespace(now=lambda: now[0], known=known)
    if not known:
        # No clock of its own: it starts from any time, even one months ago.
        now[0] = left if ago > timedelta(hours=1) else left - timedelta(days=60)
    connected: list[bool] = []

    def ready() -> bool:
        now[0] = left + ago  # a phone connected
        return True

    service = SequenceService(
        store, jobs, definitions, file, cast(Clock, clock), rig.parts, tour_over=tour_over
    )
    job = await service.recover(lambda: connected.append(True), ready)
    if resumes:
        assert job is not None
        await jobs.wait(job)
        assert "unpark" in rig.calls
    else:
        assert job is None
        assert rig.calls == []
        assert connected == ([] if known else [True])
    assert over == [(not resumes, None)]  # the box of the night before says nothing of it
    assert file.load() is None


@pytest.mark.parametrize("busy", [False, True])
async def test_a_nights_list_that_cannot_go_on_says_why(tmp_path: Path, busy: bool) -> None:
    now = datetime.now(UTC)
    definitions = SequenceStore(tmp_path)
    definitions.put(TOUR_ID, lrgb())
    file = CheckpointFile(tmp_path / "data" / "sequence" / "run.json")
    await file.save(
        Checkpoint(run="r", sequence=TOUR_ID, digest=lrgb().digest(), started=now, saved=now)
    )
    store = StateStore()
    jobs = JobManager(store)
    rig = Rig(jobs, store)
    over: list[tuple[bool, str | None]] = []

    async def tour_over(restored: bool, why: str | None) -> None:
        over.append((restored, why))

    service = SequenceService(
        store, jobs, definitions, file, Clock(store), rig.parts, tour_over=tour_over
    )
    resuming: list[Json] = []

    async def sleep(seconds: float) -> None:
        resuming.append(store.get(("sequence", "resuming")))

    if busy:
        jobs.reserve("pad", ["mount"])  # the owner is moving it when the rig is ready
    looks = iter([False])
    ready = (lambda: next(looks, True)) if busy else (lambda: False)
    assert await service.recover(lambda: None, ready, wait=4, poll=2, sleep=sleep) is None
    assert set(resuming) == {TOUR_ID}
    assert store.get(("sequence", "resuming")) is None
    assert rig.calls == []
    [(restored, why)] = over
    assert restored
    assert ("mount is busy" if busy else "not ready after 4 s") in str(why)
    assert file.load() is None
    assert not service.active


async def test_a_run_that_breaks_is_over_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = StateStore()
    jobs = JobManager(store)
    rig, recorder = Rig(jobs, store), Recorder()
    service = service_on(tmp_path, store, jobs, rig, recorder)
    service.put("m42", lrgb())

    async def broken(self: Runner) -> None:
        async with anyio.create_task_group():
            raise RuntimeError("a bug")

    with monkeypatch.context() as patched:
        patched.setattr(Runner, "run", broken)
        job = service.start("m42")
        await jobs.wait(job)
    run = cast(dict[str, Json], store.get(("sequence", "run")))
    assert (run["state"], run["outcome"], run["error"]) == ("finished", "failed", "a bug")
    assert store.get(("jobs", job, "error")) == "a bug"
    assert recorder.ended == [(1, "failed", "a bug")]  # nor does its report go on
    assert recorder.events[-1].kind == "ended"
    assert not service.active
    await jobs.wait(service.start("m42"))  # and another one may start
    assert store.get(("sequence", "run", "outcome")) == "completed"


async def test_a_cancelled_run_is_over_in_its_report_but_not_when_nocsd_stops(
    tmp_path: Path,
) -> None:
    for closing in (False, True):
        store = StateStore()
        jobs = JobManager(store)
        rig, recorder = Rig(jobs, store), Recorder()
        service = service_on(tmp_path, store, jobs, rig, recorder)
        service.put("m42", lrgb())
        rig.hold_from = 2
        job = service.start("m42")
        await until(lambda rig=rig: rig.taken == 2)
        if closing:
            await jobs.close()
        else:
            jobs.cancel(job)
            await jobs.wait(job)
        assert recorder.ended == ([] if closing else [(1, "stopped", None)])
        assert "frame" in [e.kind for e in recorder.events]


async def test_a_run_started_while_the_rig_came_back_is_left_alone(tmp_path: Path) -> None:
    await interrupted(tmp_path, frames=1)
    store = StateStore()
    jobs = JobManager(store)
    rig = Rig(jobs, store)
    service = service_on(tmp_path, store, jobs, rig, Recorder())
    rig.hold_from = 1

    async def sleep(seconds: float) -> None:
        if not service.active:
            service.start("m42")  # the owner did not wait for the last device
        await until(lambda: rig.taken > 0)

    assert await service.recover(lambda: None, lambda: False, wait=4, poll=2, sleep=sleep) is None
    assert service.active
    assert CheckpointFile(tmp_path / "data" / "sequence" / "run.json").load() is not None
    await jobs.close()


async def test_a_run_the_user_cancels_is_over(tmp_path: Path) -> None:
    """The mount's Stop cancels the job that holds it: nothing resumes it afterwards."""
    store = StateStore()
    jobs = JobManager(store)
    rig = Rig(jobs, store)
    service = service_on(tmp_path, store, jobs, rig, Recorder())
    service.put("m42", lrgb())
    rig.hold_from = 2
    job = service.start("m42")
    await until(lambda: rig.taken > 1)
    jobs.cancel(job)
    await jobs.wait(job)
    run = cast(dict[str, Json], store.get(("sequence", "run")))
    assert (run["state"], run["outcome"]) == ("finished", "stopped")
    assert CheckpointFile(tmp_path / "data" / "sequence" / "run.json").load() is None
    assert "park" not in rig.calls


@pytest.mark.parametrize("stuck", [False, True])
async def test_stop_keeps_an_interrupted_list_from_coming_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stuck: bool
) -> None:
    now = datetime.now(UTC)
    definitions = SequenceStore(tmp_path)
    definitions.put(TOUR_ID, lrgb())
    file = CheckpointFile(tmp_path / "data" / "sequence" / "run.json")
    await file.save(
        Checkpoint(run="r", sequence=TOUR_ID, digest=lrgb().digest(), started=now, saved=now)
    )
    store = StateStore()
    jobs = JobManager(store)
    rig = Rig(jobs, store)
    service = service_on(tmp_path, store, jobs, rig, Recorder())
    ready = iter([False, True])

    def readonly() -> None:
        raise OSError("read-only file system")

    if stuck:
        monkeypatch.setattr(file, "clear", readonly)
        monkeypatch.setattr(service, "_checkpoint", file)

    async def sleep(seconds: float) -> None:
        service.forget_interrupted_tour()  # Stop, while the rig comes back

    assert await service.recover(lambda: None, lambda: next(ready, True), sleep=sleep) is None
    assert rig.calls == []


async def test_a_cleared_checkpoint_does_not_come_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled run leaves its last write to the thread, which may end after it."""
    file = CheckpointFile(tmp_path / "run.json")
    held = anyio.Event()

    async def late(write: Callable[[], None]) -> None:
        await held.wait()
        write()

    now = datetime.now(UTC)
    async with anyio.create_task_group() as group:
        with monkeypatch.context() as patched:
            patched.setattr("nocs.sequence.runner.anyio.to_thread.run_sync", late)
            group.start_soon(file.save, Checkpoint(run="r", digest="d", started=now))
            await anyio.sleep(0.01)
        file.clear()
        held.set()
    assert file.load() is None


async def test_stopped_twice_a_run_still_lets_others_start(setup: Any) -> None:
    service, rig, _, jobs, _ = setup
    saving = anyio.Event()

    async def hold(on: bool) -> None:
        if not on:
            saving.set()
            await anyio.sleep_forever()

    rig.extras.hold = hold
    service.put("m42", lrgb())
    rig.hold_from = 1
    job = service.start("m42")
    await until(lambda: rig.taken > 0)
    jobs.cancel(job)
    await saving.wait()
    jobs.cancel(job)
    await jobs.wait(job)
    assert not service.active


async def test_a_run_of_a_deleted_sequence_is_forgotten(tmp_path: Path) -> None:
    checkpoint = await interrupted(tmp_path, frames=1)
    SequenceStore(tmp_path).delete("m42")
    store = StateStore()
    jobs = JobManager(store)
    service = service_on(tmp_path, store, jobs, Rig(jobs, store), Recorder())
    assert await service.recover(lambda: None, lambda: True) is None
    assert checkpoint.load() is None


async def test_a_sequence_that_asks_about_the_sky_needs_the_site(setup: Any) -> None:
    service, *_ = setup
    dark = lrgb()
    dark.targets.conditions.append(UntilDawn())
    service.put("dark", dark)
    with pytest.raises(ValueError, match="choose the site"):
        service.start("dark")


async def test_a_failed_device_is_restarted_then_power_cycled(setup: Any) -> None:
    _, rig, _, jobs, _ = setup
    from nocs.sequence import rig as rig_module
    from nocs.sequence.runner import StepError

    executor = rig_module.RigExecutor(JobContext(jobs, "job"), jobs, StateStore(), rig.parts())
    await executor.action(Cool(temperature=-10), None)

    async def stuck(*args: object, **kwargs: object) -> Captured:
        raise TimeoutError("no frame")

    rig.capture = stuck  # pyright: ignore[reportAttributeAccessIssue]
    plan = ExposurePlan(rows=[PlanRow(filter="L", exposure=1, count=1)])
    with pytest.raises(StepError) as failed:
        await executor.frame(plan, plan.rows[0], None)
    assert (failed.value.kind, failed.value.role) == ("device", "main_camera")
    rig.calls.clear()
    assert await executor.recover(failed.value, 1) == "restarted the main_camera's driver"
    assert await executor.recover(failed.value, 2) == "power cycled the main_camera"
    assert await executor.recover(failed.value, 3) is None
    # The restarted camera is asked to cool again.
    assert rig.calls == [
        "restart main_camera",
        "cooling True -10.0",
        "power cycle main_camera for job",
        "cooling True -10.0",
    ]
    mount = StepError("device", "no answer", role="mount")
    assert await executor.recover(mount, 1) == "restarted the mount's driver"
    assert await executor.recover(mount, 2) is None  # never power cycled


async def test_a_step_that_fails_while_a_device_is_unresponsive_blames_it(setup: Any) -> None:
    """A centring that fails because the camera hung is the camera's failure, not the
    solver's: the runner restarts the camera's driver (ADR 0030)."""
    _, rig, _, jobs, _ = setup
    from nocs.pointing import CenteringError
    from nocs.sequence import rig as rig_module
    from nocs.sequence.runner import StepError

    store = StateStore()
    store.set(("equipment", "devices"), {"main_camera": {"status": "ready"}})
    executor = rig_module.RigExecutor(JobContext(jobs, "job"), jobs, store, rig.parts())

    async def fails(*args: object, **kwargs: object) -> dict[str, Json]:
        raise CenteringError("no solution")

    rig.center = fails  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(StepError) as failed:
        await executor.action(Center(), M42)
    assert (failed.value.kind, failed.value.role) == ("solve", None)

    store.set(("equipment", "devices", "main_camera", "status"), "unresponsive")
    with pytest.raises(StepError) as failed:
        await executor.action(Center(), M42)
    assert (failed.value.kind, failed.value.role) == ("device", "main_camera")
    assert str(failed.value) == "no solution (the main_camera is not answering)"
    assert await executor.recover(failed.value, 1) == "restarted the main_camera's driver"


async def test_groups_run_on_the_rig_with_their_stacks_and_masters(setup: Any) -> None:
    service, rig, store, jobs, _ = setup
    rig.drifts = [0.0]
    rig.extras.loud = True
    template = Template(
        name="M 42 and calibration",
        groups=[
            Group(filter="L", exposure=1, count=2),
            Group(frame_type="flat", filter="L", count=2),
            Group(frame_type="bias", count=2),
        ],
        start_at_dusk=False,
        until_dawn=False,
        min_altitude=None,
        focus=None,
        flip=False,
        end=EndPlan(park=False, warm=False),
    )
    service.put("cal", expand(template))
    job = service.start("cal")

    def prompted(times: int) -> bool:
        return sum(e["kind"] == "prompt" for e in store.get(("sequence", "events"))) == times

    async def answer() -> None:
        for asked, kind in ((1, "flat"), (2, "dark")):
            await until(functools.partial(prompted, asked))
            await until(lambda: store.get(("sequence", "run", "state")) == "paused")
            assert store.get(("sequence", "run", "prompt")) == kind
            service.resume()

    async with anyio.create_task_group() as group:
        group.start_soon(answer)
        await jobs.wait(job)
    assert rig.calls == [
        "stacking held True",
        "unpark",
        "solve (sync False)",  # the aim: where the frame is
        "filter L",
        "frame M 42 1",
        "frame M 42 1",
        "stacks kept",  # the lights' group ended
        "flats L x2",  # after the prompt for a panel
        "flat master of [101, 102]",
        "frame None 3.2e-05",  # bias: the camera's shortest, after the prompt to cover it
        "frame None 3.2e-05",
        "bias master of [3, 4]",
        "stacking held False",
    ]
    run = store.get(("sequence", "run"))
    assert run["outcome"] == "completed"
    assert [p["frame_type"] for p in run["plans"].values()] == ["light", "flat", "bias"]
    assert [p["target"] for p in run["plans"].values()] == ["M 42"] * 3
    asked = [e for e in store.get(("sequence", "events")) if e["kind"] == "prompt"]
    assert [e["message"] for e in asked] == ["flat", "dark"]
    # Each flat counts as it is kept, like the other groups' frames (and in the report).
    flats = [
        (e["message"], e["data"]["done"], e["data"]["id"])
        for e in store.get(("sequence", "events"))
        if e["kind"] == "frame" and e["data"]["frame_type"] == "flat"
    ]
    assert flats == [("L flat 1/2", 1, 101), ("L flat 2/2", 2, 102)]


@pytest.mark.parametrize("fails", [False, True])
async def test_the_job_says_when_it_makes_the_master_flat(setup: Any, fails: bool) -> None:
    service, rig, store, jobs, _ = setup
    sequence = Sequence(
        name="flats", targets=Container(children=[Flats(filter="L", count=2), Unpark()])
    )
    service.put("flats", sequence)
    job = service.start("flats")
    said: list[object] = []
    rig.extras.on_keep = lambda: said.append(store.get(("jobs", job, "message")))
    rig.extras.keep_fails = fails
    await jobs.wait(job)
    assert said == ["L: the master flat"]
    events = store.get(("sequence", "events"))
    [done] = [e for e in events if e["kind"] == "action" and e["message"] == "flats"]
    assert done["data"]["frames"] == 2
    assert ("master_error" in done["data"]) is fails
    assert store.get(("jobs", job, "message")) != "L: the master flat"


async def test_explore_and_a_sequence_exclude_each_other(setup: Any) -> None:
    service, rig, _, jobs, _ = setup
    service.put("m42", lrgb())
    looping = anyio.Event()

    async def loop(context: JobContext) -> Json:
        await looping.wait()
        return None

    explore = jobs.start("loop", ["guide_camera"], loop)
    with pytest.raises(SequenceBusyError, match="Explore is taking frames"):
        service.start("m42")
    looping.set()
    await jobs.wait(explore)
    assert not service.active
    rig.gate = anyio.Event()
    job = service.start("m42")
    assert service.active
    rig.gate.set()
    await jobs.wait(job)
    assert not service.active


async def test_an_aim_names_what_is_framed_not_a_stale_go_to(setup: Any) -> None:
    service, rig, store, jobs, _ = setup
    rig.drifts = [0.0]
    rig.extras.goto = "M 1"  # gone to earlier, framed M 42 by hand since
    template = Template(
        name="x",
        groups=[Group(filter="L", exposure=1, count=1)],
        start_at_dusk=False,
        until_dawn=False,
        min_altitude=None,
        focus=None,
        flip=False,
        end=EndPlan(park=False, warm=False),
    )
    service.put("x", expand(template))
    await jobs.wait(service.start("x"))
    assert "frame NGC 1976 1" in rig.calls
    [plan] = store.get(("sequence", "run", "plans")).values()
    assert plan["target"] == "NGC 1976"
