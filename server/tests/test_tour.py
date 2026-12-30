# Starlette's TestClient is typed against `httpx2`; see test_api.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""A night's list: kept, gone to by a tap, stacked without an end or left in the eyepiece."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import anyio.lowlevel
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from owner import pair_owner
from pydantic import ValidationError
from test_sequence import Rig

from nocs.api import create_app
from nocs.api.observers import observer_state
from nocs.api.schemas import AppState
from nocs.api.tour import tour_router
from nocs.config import Settings
from nocs.devices import Coordinates, DeviceError, Location
from nocs.finder import FinderOptions, FinderService
from nocs.jobs import JobContext, JobManager
from nocs.mount.coords import jnow_to_j2000
from nocs.mount.service import MountNotReadyError
from nocs.pointing import CenteringService
from nocs.pointing.eyepiece import EyepieceService
from nocs.sequence import Event, EventKind, Outcome, Runner, StepError
from nocs.sequence.model import (
    Center,
    ExposurePlan,
    FailureKind,
    Guide,
    PlanRow,
    Policy,
    Schedule,
    Target,
)
from nocs.sequence.runner import Checkpoint, FrameResult
from nocs.sequence.service import SequenceBusyError
from nocs.sequence.sky import Place
from nocs.sky.bodies import Body, position, separation
from nocs.state import StateStore
from nocs.tour import NightList, TourService, expand

DIAGUITAS = Place(Location(-30.0277, -70.6733, 700))
NIGHT = datetime(2026, 11, 1, 2, 0, tzinfo=UTC)
SMC: dict[str, Any] = {"id": "smc", "name": "NGC 292", "ra": 0.8762, "dec": -72.8}
TUC: dict[str, Any] = {"id": "tuc", "name": "47 Tuc", "ra": 0.4015, "dec": -72.08}
SATURN: dict[str, Any] = {"id": "sat", "name": "Saturn", "body": "saturn"}


def night(*targets: dict[str, Any], **fields: Any) -> NightList:
    data = {"id": "a", "night": "2026-10-31", "targets": list(targets), **fields}
    return NightList.model_validate(data)


def service(directory: Path, store: StateStore | None = None) -> TourService:
    return TourService(store or StateStore(), directory, now=lambda: NIGHT, place=lambda: DIAGUITAS)


def test_a_list_is_checked() -> None:
    with pytest.raises(ValidationError, match="share an id"):
        night(SMC, SMC)
    with pytest.raises(ValidationError, match="do not stack"):
        night(SATURN)
    with pytest.raises(ValidationError, match="needs coordinates"):
        night({"id": "x", "name": "Nowhere"})
    with pytest.raises(ValidationError, match="letters or digits"):
        night({**SMC, "name": "★"})  # its stack could not be saved
    with pytest.raises(ValidationError, match="no coordinates of their own"):
        night({**SATURN, "ra": 1, "dec": 2}, mode="eyepiece")
    with pytest.raises(ValidationError, match="at most 50"):
        night(*({**SMC, "id": f"t{n}"} for n in range(51)))
    assert night(SATURN, mode="eyepiece").targets[0].body == "saturn"


async def test_lists_are_kept_by_night_and_published(tmp_path: Path) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC, TUC, name="Group of ten"))
    await tours.put(night(SMC, id="b", night="2026-10-30"))
    assert [n.id for n in tours.lists] == ["b", "a"]
    await tours.select("a", "smc")
    # A client's copy does not say when a target was visited.
    await tours.put(night({**SMC, "visited": None}, TUC, name="Group of ten"))
    assert tours.find("a", "smc")[1].visited == NIGHT

    state = store.snapshot()
    AppState.model_validate(state)
    seen = observer_state(state)["tour"]
    assert isinstance(seen, dict)
    assert seen["lists"] == []
    assert "Group of ten" not in str(seen)
    assert (seen["ended"], seen["problem"]) == (None, None)
    current = seen["current"]
    assert isinstance(current, dict)
    assert current["target"] == "smc"
    assert [t["visited"] for t in current["targets"]] == [True, False]  # type: ignore[index]

    again = service(tmp_path)
    assert again.lists == tours.lists
    assert again.current == tours.current
    await again.delete("a")
    assert again.current is None


async def test_only_the_target_tapped_is_chosen(tmp_path: Path) -> None:
    tours = service(tmp_path)
    orion = {"id": "m42", "name": "M 42", "ra": 5.588, "dec": -5.39}
    low = {"id": "low", "name": "Low", "ra": 13.4, "dec": -47.5}
    await tours.put(night(SMC, orion, low))
    assert tours.choose(NIGHT, ()) is None
    await tours.select("a", "m42")
    choice = tours.choose(NIGHT, ())
    assert choice is not None
    assert choice.key == "m42"
    assert tours.unchanged(choice)
    await tours.select("a", "m42")
    assert not tours.unchanged(choice)  # tapped again: afresh
    assert tours.choose(NIGHT, {"m42"}) is None  # given up: it waits for another tap
    await tours.select("a", "low")
    assert tours.choose(NIGHT, ()) is None  # below the horizon


def test_it_runs_as_a_sequence_without_an_end() -> None:
    sequence = expand(night(SMC, guide=True, dither_every=5))
    [schedule] = sequence.targets.children
    assert isinstance(schedule, Schedule)
    assert schedule.save is False
    assert [type(step) for step in schedule.each.children] == [Center, Guide]
    assert {t.kind for t in schedule.each.triggers} == {"flip", "recenter", "dither"}
    assert sequence.end.children == []


async def test_a_tap_leaves_a_target_at_once_and_its_stack_ends(tmp_path: Path) -> None:
    tours = service(tmp_path)
    await tours.put(night(SMC, TUC))
    await tours.select("a", "smc")
    rig = Rig()
    rig.time = NIGHT
    events: list[Event] = []
    run = Runner(
        expand(night(SMC, TUC)),
        rig,
        now=rig.now,
        sleep=rig.sleep,
        scheduler=tours,
        on_event=events.append,
        place=lambda: DIAGUITAS,
    )

    async def tap(target: str) -> None:
        await tours.select("a", target)
        run.look_again()

    outcome: list[Outcome] = []

    async def play() -> None:
        outcome.append(await run.run())

    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(play)
            while rig.frames < 3:
                await anyio.lowlevel.checkpoint()
            # A long exposure is under way: the tap drops it.
            rig.gate = anyio.Event()
            await anyio.sleep(0.01)
            before = rig.frames
            await tap("tuc")
            await anyio.sleep(0.01)
            assert len(rig.ended) == 1  # the first target's stack is kept
            assert rig.frames <= before + 1
            rig.gate.set()
            rig.gate = None
            wanted = rig.frames + 2
            while rig.frames < wanted:
                await anyio.lowlevel.checkpoint()
            run.stop(run_end=False, now=True)
    assert outcome == [Outcome.STOPPED]
    names = [e.data["name"] for e in events if e.kind is EventKind.TARGET and "name" in e.data]
    assert names == ["NGC 292", "47 Tuc"]
    assert rig.calls.count("center") == 2
    assert len(rig.ended) == 2


class Paced(Rig):
    """Gives the thread that writes the lists its turn, as a real rig does."""

    async def sleep(self, seconds: float) -> None:
        await super().sleep(seconds)
        await anyio.sleep(0.001)

    async def frame(self, plan: ExposurePlan, row: PlanRow, target: Target | None) -> FrameResult:
        await anyio.sleep(0.001)
        return await super().frame(plan, row, target)


@pytest.mark.parametrize("kind", ["clouds", "guiding", "device", "other"])
async def test_whatever_fails_does_not_end_the_night(tmp_path: Path, kind: FailureKind) -> None:
    tours = service(tmp_path)
    await tours.put(night(SMC))
    await tours.select("a", "smc")
    rig = Paced()
    rig.time = NIGHT
    rig.errors["frame"] = [StepError(kind, "it failed")] * 5
    run = Runner(
        expand(night(SMC)),
        rig,
        now=rig.now,
        sleep=rig.sleep,
        scheduler=tours,
        place=lambda: DIAGUITAS,
    )
    rig.on_frame = lambda n: run.stop(run_end=False) if n == 2 else None
    with anyio.fail_after(10):
        assert await run.run() is Outcome.STOPPED
    assert rig.slept >= 5 * 30


async def test_a_list_that_fails_or_waits_for_long_is_still_a_recent_one(tmp_path: Path) -> None:
    """What a restart reads in the checkpoint: whether people may still be there."""
    tours = service(tmp_path)
    low = {"id": "low", "name": "Low", "ra": 13.4, "dec": -47.5}
    await tours.put(night(SMC, low))
    for target in ("smc", "low"):  # a cloud that stays; below the horizon
        await tours.select("a", target)
        rig = Paced()
        rig.time = NIGHT
        rig.errors["center"] = [StepError("solve", "a cloud")] * 1000
        kept: list[Checkpoint] = []

        async def save(checkpoint: Checkpoint, kept: list[Checkpoint] = kept) -> None:
            kept.append(checkpoint.model_copy(deep=True))

        run = Runner(
            expand(night(SMC, low)),
            rig,
            now=rig.now,
            sleep=rig.sleep,
            scheduler=tours,
            place=lambda: DIAGUITAS,
            save=save,
        )
        with anyio.fail_after(10):
            async with anyio.create_task_group() as group:
                group.start_soon(run.run)
                while rig.slept < 20 * 60:  # noqa: ASYNC110 (a fake rig, no event)
                    await anyio.sleep(0.001)
                left = kept[-1].saved
                assert left is not None
                assert rig.time - left <= timedelta(minutes=6), target
                run.stop(run_end=False, now=True)


async def test_a_target_given_up_is_taken_again_at_a_tap(tmp_path: Path) -> None:
    tours = service(tmp_path)
    await tours.put(night(SMC))
    await tours.select("a", "smc")
    rig = Paced()
    rig.time = NIGHT
    sequence = expand(night(SMC))
    sequence.recovery["solve"] = Policy(retries=0, then="skip_target")
    rig.errors["center"] = [StepError("solve", "a cloud")]
    events: list[Event] = []
    run = Runner(
        sequence,
        rig,
        now=rig.now,
        sleep=rig.sleep,
        scheduler=tours,
        place=lambda: DIAGUITAS,
        on_event=events.append,
    )
    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(run.run)
            while not any(e.data.get("why") == "left_out" for e in events):
                await anyio.lowlevel.checkpoint()
            await tours.select("a", "smc")
            left = rig.slept  # the night goes on while a thread writes the choice
            run.look_again()
            while rig.frames < 1:
                await anyio.lowlevel.checkpoint()
            assert rig.slept - left < 60  # not the quarter of an hour it was left for
            run.stop(run_end=False, now=True)


async def test_a_target_that_fails_is_tried_until_it_works(tmp_path: Path) -> None:
    tours = service(tmp_path)
    await tours.put(night(SMC, TUC))
    await tours.select("a", "smc")
    rig = Paced()
    rig.time = NIGHT
    rig.errors["center"] = [StepError("solve", "a cloud")] * 5
    run = Runner(
        expand(night(SMC, TUC)),
        rig,
        now=rig.now,
        sleep=rig.sleep,
        scheduler=tours,
        place=lambda: DIAGUITAS,
    )
    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(run.run)
            while rig.frames < 1:
                await anyio.lowlevel.checkpoint()
            assert rig.calls.count("center") == 6
            assert rig.slept == 5 * 30
            # Failing again, another tap does not wait for the next try.
            rig.errors["center"] = [StepError("solve", "a cloud")] * 1000
            await tours.select("a", "tuc")
            run.look_again()
            while rig.calls.count("center") < 8:
                await anyio.lowlevel.checkpoint()
            rig.errors["center"] = []
            await tours.select("a", "smc")
            run.look_again()
            frames = rig.frames
            while rig.frames <= frames:
                await anyio.lowlevel.checkpoint()
            run.stop(run_end=False, now=True)


def test_the_api_keeps_lists_and_refuses_what_it_cannot_do(tmp_path: Path) -> None:
    settings = Settings(
        config_dir=tmp_path / "config", data_dir=tmp_path / "data", storage_dir=tmp_path / "frames"
    )
    with TestClient(create_app(settings)) as client:
        body = night(SMC, TUC).model_dump(mode="json")
        assert client.put("/api/tours/a", json=body).status_code == 401
        pair_owner(client)
        assert client.put("/api/tours/a", json=body).status_code == 204
        assert client.put("/api/tours/b", json=body).status_code == 422
        state = client.get("/api/state").json()["state"]
        assert [n["id"] for n in state["tour"]["lists"]] == ["a"]
        assert client.post("/api/tours/a/go", json={"target": "none"}).status_code == 404
        assert client.post("/api/tours/a/go", json={"target": "smc"}).status_code == 503  # no mount
        assert client.get("/api/state").json()["state"]["tour"]["current"] is None
        assert client.post("/api/eyepiece", json={"name": "x"}).status_code == 422
        assert client.delete("/api/eyepiece").status_code == 204
        assert client.post("/api/tour/stop").status_code == 204
        assert client.delete("/api/tours/a").status_code == 204
        assert client.delete("/api/tours/a").status_code == 404


class Telescope:
    """What the tour's API drives, with the real jobs: ways there that last until let go,
    and a run that may be refused."""

    def __init__(self, tours: TourService, store: StateStore) -> None:
        self.jobs = JobManager(store)
        self.tours = tours
        self.active = self.running_tour = self.takes_taps = self.parked = False
        self.site: Location | None = None
        self.below: float | None = None
        """The RA of what is below the horizon."""
        self.calls: list[str] = []
        self.ends = anyio.Event()
        self.ends.set()
        self.slow_stop = 0.02
        self.refuse: Exception | None = None
        self.not_stopped: str | None = None
        self.went: list[float] = []
        self.at = Coordinates(0, 0)
        self.forgotten = 0
        self.release = anyio.Event()

    def client(self) -> httpx.AsyncClient:
        def me() -> Any:
            return self

        app = FastAPI()
        app.include_router(
            tour_router(
                lambda: self.tours, me, me, me, me, me, lambda: self.jobs, lambda: self.site
            )
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://nocs")

    # The mount
    def mount(self) -> "Telescope":
        return self

    async def unpark(self) -> None:
        self.parked = False

    def check_goto(self, ra: float, dec: float) -> None:
        if self.parked:
            raise ValueError("parked")
        if ra == self.below:
            raise ValueError("below the horizon")

    async def abort(self) -> None:
        self.calls.append("abort")
        if self.refuse is not None:
            raise self.refuse
        self.not_stopped = None

    # Centring, and the finder
    def start(self, *what: Any) -> str:
        found = isinstance(what[0], FinderOptions)

        async def run(context: JobContext) -> None:
            if not found:
                self.went.append(what[0])
                self.at = Coordinates(what[0], what[1])
            try:
                await self.release.wait()
            finally:
                with anyio.CancelScope(shield=True):
                    await anyio.sleep(self.slow_stop)  # the mount takes a while to stop

        return self.jobs.start("find" if found else "center", ["mount"], run)

    # The sequences
    async def take_over_guiding(self) -> bool:
        self.calls.append("guiding")
        return False

    def start_tour(self, sequence: object) -> str:
        if self.refuse is not None:
            raise self.refuse
        self.calls.append("start")
        self.active = self.running_tour = self.takes_taps = True

        async def run(context: JobContext) -> None:
            await self.ending.wait()
            await self.ends.wait()  # its stack is saved
            self.calls.append("ended")
            self.active = self.running_tour = False

        self.ending = anyio.Event()
        return self.jobs.start("sequence", ["main_camera"], run)

    def stop(self, *, run_end: bool, now: bool) -> None:
        self.calls.append("stop")
        self.takes_taps = False
        self.ending.set()

    def forget_interrupted_tour(self) -> None:
        self.forgotten += 1

    def look_again(self, *, resume: bool = True) -> str:
        if self.refuse is not None:
            raise self.refuse
        self.calls.append("look" if resume else "look, paused or not")
        return "run"


async def test_taps_are_taken_in_turn_and_stop_is_the_last_word(tmp_path: Path) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC, TUC, mode="eyepiece"))
    telescope = Telescope(tours, store)
    telescope.parked = True
    answers: list[int] = []
    async with telescope.client() as client:

        async def post(path: str, **body: str) -> None:
            answers.append((await client.post(path, json=body or None)).status_code)

        await post("/api/tours/a/go", target="smc")  # a tap takes it out of its park
        async with anyio.create_task_group() as group:
            for target in ("tuc", "smc", "tuc"):
                group.start_soon(lambda t=target: post("/api/tours/a/go", target=t))
                await anyio.sleep(0.01)
        assert answers == [202] * 4
        assert tours.current is not None
        assert tours.current[1].id == "tuc"
        await anyio.lowlevel.checkpoint()
        assert telescope.went[-1] == TUC["ra"]
        assert len(telescope.jobs.running(["center"])) == 1
        async with anyio.create_task_group() as group:
            group.start_soon(lambda: post("/api/tours/a/go", target="smc"))
            await anyio.sleep(0.01)
            group.start_soon(lambda: post("/api/tour/stop"))
        assert telescope.jobs.running(["center"]) == []
        assert tours.current is None
        assert telescope.forgotten == 6  # nor does a list from before a restart come back


async def test_what_cannot_be_gone_to_does_not_take_the_target_before(tmp_path: Path) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC, TUC, mode="eyepiece"))
    telescope = Telescope(tours, store)
    telescope.below = TUC["ra"]
    async with telescope.client() as client:
        went = await client.post("/api/tours/a/go", json={"target": "smc"})
        assert went.status_code == 202
        response = await client.post("/api/tours/a/go", json={"target": "tuc"})
        assert response.status_code == 422
        assert "below the horizon" in response.text
        assert tours.current is not None
        assert tours.current[1].id == "smc"
        assert telescope.jobs.running(["center"]) == [went.json()["job"]]
    await telescope.jobs.close()


async def test_the_moon_is_found_and_the_planets_are_where_the_stars_say(tmp_path: Path) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    moon = {"id": "moon", "name": "Moon", "body": "moon"}
    await tours.put(night(SATURN, moon, mode="eyepiece"))
    telescope = Telescope(tours, store)
    async with telescope.client() as client:
        response = await client.post("/api/tours/a/go", json={"target": "sat"})
        assert response.status_code == 422  # the site is unknown
        telescope.site = DIAGUITAS.site
        response = await client.post("/api/tours/a/go", json={"target": "sat"})
        assert response.status_code == 202, response.text
        await anyio.lowlevel.checkpoint()
        jnow = position(Body.SATURN, DIAGUITAS.site, NIGHT).jnow
        saturn = jnow_to_j2000(jnow.ra, jnow.dec, NIGHT)
        assert separation(telescope.at, saturn) * 60 < 0.1
        assert separation(jnow, saturn) * 60 > 10  # today's coordinates are not J2000's
        # No star shows by the Moon to solve with: the finder goes.
        response = await client.post("/api/tours/a/go", json={"target": "moon"})
        assert response.status_code == 202, response.text
        assert telescope.jobs.running(["find"]) == [response.json()["job"]]
        assert telescope.jobs.running(["center"]) == []
        current = store.get(("tour", "current"))
        assert isinstance(current, dict)
        assert current["job"] == response.json()["job"]
    await telescope.jobs.close()


async def test_the_run_before_ends_first_and_what_holds_the_rig_gives_way(tmp_path: Path) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC))
    await tours.put(night(TUC, id="b"))
    await tours.put(night(TUC, id="c", mode="eyepiece"))
    telescope = Telescope(tours, store)

    async def loop(context: JobContext) -> None:
        await anyio.sleep_forever()

    exploring = telescope.jobs.start("loop", ["main_camera"], loop)
    async with telescope.client() as client:
        telescope.active = True  # the plan
        response = await client.post("/api/tours/a/go", json={"target": "smc"})
        assert response.status_code == 409
        assert telescope.jobs.running(["loop"]) == [exploring]
        telescope.active = False
        # The first tap of the night: Explore's loop ends, guiding by hand too.
        response = await client.post("/api/tours/a/go", json={"target": "smc"})
        assert response.status_code == 202, response.text
        assert telescope.jobs.running(["loop"]) == []
        assert telescope.calls == ["guiding", "start"]
        for other in ("b", "c"):
            telescope.calls.clear()
            response = await client.post(f"/api/tours/{other}/go", json={"target": "tuc"})
            assert response.status_code == 202, response.text
            assert telescope.calls[:2] == ["stop", "ended"]
            assert telescope.calls.count("start") == (1 if other == "b" else 0)
            assert tours.current is not None
            assert tours.current[0].id == other
    await telescope.jobs.close()


async def test_stop_is_not_done_until_the_mount_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC, mode="eyepiece"))
    telescope = Telescope(tours, store)
    async with telescope.client() as client:
        monkeypatch.setattr("nocs.api.tour.GIVE_WAY_TIME", 0.01)
        telescope.slow_stop = 0.1
        assert (await client.post("/api/tours/a/go", json={"target": "smc"})).status_code == 202
        await anyio.sleep(0.01)
        response = await client.post("/api/tour/stop")
        assert response.status_code == 504
        assert "does not confirm" in response.text
        assert tours.current is not None  # Stop stays at hand
        await anyio.sleep(0.15)
        # It ended, but the mount refused the order.
        telescope.not_stopped = "no answer"
        telescope.refuse = DeviceError("no answer")
        assert (await client.post("/api/tour/stop")).status_code == 502
        assert tours.current is not None
        telescope.refuse = None
        assert (await client.post("/api/tour/stop")).status_code == 204
        assert telescope.calls.count("abort") == 2
        assert tours.current is None
        # Its connection was lost on the way: nothing to ask, and the list is let go.
        await tours.select("a", "smc")
        telescope.not_stopped = "no answer"
        telescope.refuse = MountNotReadyError("the mount is not connected")
        assert (await client.post("/api/tour/stop")).status_code == 204
        assert tours.current is None


async def test_the_telescope_does_not_go_where_the_list_cannot_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC, mode="eyepiece"))
    telescope = Telescope(tours, store)

    def full(path: Path, data: str) -> None:
        raise OSError("no space left")

    monkeypatch.setattr("nocs.tour.service.write_atomic", full)
    async with telescope.client() as client:
        response = await client.post("/api/tours/a/go", json={"target": "smc"})
        assert response.status_code == 507
        assert telescope.jobs.running(["center"]) == []
        assert tours.current is None


async def test_a_change_to_the_target_being_stacked_counts_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC, TUC))
    telescope = Telescope(tours, store)
    async with telescope.client() as client:
        assert (await client.post("/api/tours/a/go", json={"target": "smc"})).status_code == 202
        telescope.calls.clear()

        async def keep(*targets: dict[str, Any]) -> None:
            body = night(*targets).model_dump(mode="json")
            assert (await client.put("/api/tours/a", json=body)).status_code == 204

        await keep(TUC, SMC)
        await keep(SMC, {**TUC, "exposure": 20})
        assert telescope.calls == []  # nothing of the one it is on
        # Even while it waits to try again what the gain made fail; a pause stays.
        await keep({**SMC, "gain": 100}, TUC)
        assert telescope.calls == ["look, paused or not"]

        # Tapped elsewhere while it is written: that target is not started again.
        put = tours.put

        async def and_a_tap(kept: NightList) -> None:
            await put(kept)
            await tours.select("a", "tuc")

        monkeypatch.setattr(tours, "put", and_a_tap)
        await keep({**SMC, "gain": 200}, TUC)
        assert telescope.calls == ["look, paused or not"]
    await telescope.jobs.close()


async def test_a_refused_tap_changes_nothing(tmp_path: Path) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC, TUC))
    telescope = Telescope(tours, store)
    async with telescope.client() as client:
        telescope.refuse = SequenceBusyError("Video holds the camera")
        response = await client.post("/api/tours/a/go", json={"target": "smc"})
        assert response.status_code == 409
        assert tours.current is None
        assert tours.find("a", "smc")[1].visited is None
        telescope.refuse = None
        assert (await client.post("/api/tours/a/go", json={"target": "smc"})).status_code == 202
        choice = tours.choose(NIGHT, ())
        assert choice is not None
        telescope.refuse = SequenceBusyError("the mount is in use")
        response = await client.post("/api/tours/a/go", json={"target": "tuc"})
        assert response.status_code == 409
        assert tours.unchanged(choice)  # the first one goes on as it was
        # The target it is on stays in the list; the others may go.
        body = night(TUC).model_dump(mode="json")
        assert (await client.put("/api/tours/a", json=body)).status_code == 409
        body = night(SMC).model_dump(mode="json")
        assert (await client.put("/api/tours/a", json=body)).status_code == 204
        assert (await client.delete("/api/tours/a")).status_code == 409


def test_visitors_never_get_the_groups_name() -> None:
    assert "Perez" not in expand(night(SMC, name="Familia Perez")).model_dump_json()


async def test_a_change_that_cannot_be_written_does_not_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = StateStore()
    tours = service(tmp_path, store)
    await tours.put(night(SMC))
    await tours.select("a", "smc")

    def full(path: Path, data: str) -> None:
        raise OSError("no space left")

    before = store.get(("tour",))
    monkeypatch.setattr("nocs.tour.service.write_atomic", full)
    for change in (tours.put(night(SMC, TUC)), tours.put(night(id="b")), tours.delete("a")):
        with pytest.raises(OSError, match="no space"):
            await change
        assert store.get(("tour",)) == before
    # But the telescope follows it no more, written or not.
    await tours.clear(why="the drive is full")
    assert tours.current is None
    assert not tours.pending()
    assert store.get(("tour", "ended")) == {"list": "a", "why": "the drive is full"}
    await tours.clear()  # Stop: seen
    assert store.get(("tour", "ended")) is None


def test_lists_that_cannot_be_read_are_kept_aside(tmp_path: Path) -> None:
    (tmp_path / "tours.json").write_text("{broken")
    store = StateStore()
    assert service(tmp_path, store).lists == []
    assert (tmp_path / "tours.json.unreadable").read_text() == "{broken"
    assert "tours.json.unreadable" in str(store.get(("tour", "problem")))


def test_what_centres_knows_the_eyepieces_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: dict[str, Any] = {}

    class Centering(CenteringService):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            given["centering"] = kwargs.get("point")
            super().__init__(*args, **kwargs)

    class Finder(FinderService):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            given["finder"] = kwargs.get("point")
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("nocs.api.app.CenteringService", Centering)
    monkeypatch.setattr("nocs.api.app.FinderService", Finder)
    settings = Settings(
        config_dir=tmp_path / "config", data_dir=tmp_path / "data", storage_dir=tmp_path / "frames"
    )
    with TestClient(create_app(settings)):
        assert [p.__func__ for p in given.values()] == [EyepieceService.point] * 2


async def test_a_target_that_cannot_be_kept_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tours = service(tmp_path)
    await tours.put(night(SMC, mode="eyepiece"))

    def full(path: Path, data: str) -> None:
        raise OSError("no space left")

    with monkeypatch.context() as patched:
        patched.setattr("nocs.tour.service.write_atomic", full)
        with pytest.raises(OSError, match="no space"):
            await tours.select("a", "smc")
    assert tours.current is None
    assert tours.find("a", "smc")[1].visited is None
    await tours.select("a", "smc")
    await tours.clear(restored=True)
    assert tours.current is not None  # sent there since
    assert service(tmp_path).current is None  # a restart: nothing says it is still there


async def test_only_the_target_from_before_a_restart_is_forgotten(tmp_path: Path) -> None:
    tours = service(tmp_path)
    await tours.put(night(SMC, TUC))
    await tours.select("a", "smc")
    again = service(tmp_path)
    assert again.current is not None
    undo = await again.select("a", "tuc")
    await again.clear(restored=True)
    assert again.current is not None
    await undo()
    await again.clear(restored=True)
    assert again.current is None
