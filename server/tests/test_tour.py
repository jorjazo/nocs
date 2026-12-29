# Starlette's TestClient is typed against `httpx2`; see test_api.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""A night's list: kept, gone to by a tap, stacked without an end or left in the eyepiece."""

from datetime import UTC, datetime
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
from nocs.devices import Location
from nocs.jobs import JobContext, JobManager
from nocs.sequence import Event, EventKind, Outcome, Runner, StepError
from nocs.sequence.model import Center, ExposurePlan, Guide, PlanRow, Schedule, Target
from nocs.sequence.runner import FrameResult
from nocs.sequence.service import SequenceBusyError
from nocs.sequence.sky import Place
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
        self.refuse: Exception | None = None
        self.went: list[float] = []
        self.forgotten = 0
        self.release = anyio.Event()

    def client(self) -> httpx.AsyncClient:
        def me() -> Any:
            return self

        app = FastAPI()
        app.include_router(
            tour_router(lambda: self.tours, me, me, me, me, me, lambda: self.jobs, lambda: None)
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

    # Centring
    def start(self, ra: float, dec: float, options: object) -> str:
        async def run(context: JobContext) -> None:
            self.went.append(ra)
            try:
                await self.release.wait()
            finally:
                with anyio.CancelScope(shield=True):
                    await anyio.sleep(0.02)  # the mount takes a while to stop

        return self.jobs.start("center", ["mount"], run)

    # The sequences
    async def take_over_guiding(self) -> bool:
        return False

    def start_tour(self, sequence: object) -> str:
        if self.refuse is not None:
            raise self.refuse
        self.active = self.running_tour = self.takes_taps = True
        return "run"

    def forget_interrupted_tour(self) -> None:
        self.forgotten += 1

    def look_again(self) -> str:
        if self.refuse is not None:
            raise self.refuse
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
