# Starlette's TestClient is typed against `httpx2`; see test_api.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""A night's list: kept, gone to by a tap, stacked without an end or left in the eyepiece."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import anyio.lowlevel
import pytest
from fastapi.testclient import TestClient
from owner import pair_owner
from pydantic import ValidationError
from test_sequence import Rig

from nocs.api import create_app
from nocs.api.observers import observer_state
from nocs.api.schemas import AppState
from nocs.config import Settings
from nocs.devices import Location
from nocs.sequence import Event, EventKind, Outcome, Runner, StepError
from nocs.sequence.model import Center, Guide, Schedule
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


async def test_a_target_that_fails_waits_for_another_tap(tmp_path: Path) -> None:
    tours = service(tmp_path)
    await tours.put(night(SMC, TUC))
    await tours.select("a", "smc")
    rig = Rig()
    rig.time = NIGHT
    rig.errors["center"] = [StepError("solve", "no stars"), StepError("solve", "no stars")]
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
            while rig.calls.count("center") < 2:
                await anyio.lowlevel.checkpoint()
            for _ in range(20):
                await anyio.lowlevel.checkpoint()
            assert rig.frames == 0
            await tours.select("a", "smc")
            run.look_again()  # the same one again: it is tried afresh, without a wait
            while rig.frames < 1:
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
