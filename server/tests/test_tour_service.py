"""A night's list on the real sequence service: taps while it runs, waits, ends or starts."""

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from fakes import FakeClient
from test_mount import MotionDriver, define_mount, slewing
from test_sequence_service import Rig, until
from test_tour import DIAGUITAS, SMC, TUC, night

from nocs.clock import Clock
from nocs.jobs import JobManager
from nocs.sequence import CheckpointFile, SequenceStore
from nocs.sequence.service import SequenceBusyError, SequenceService
from nocs.state import Json, StateStore
from nocs.storage import StorageError
from nocs.tour import TourService, expand


class Evening:
    def __init__(self, directory: Path) -> None:
        self.store = StateStore()
        self.jobs = JobManager(self.store)
        self.rig = Rig(self.jobs, self.store)
        self.store.set(("mount",), {"pier_side": "west"})
        clock = Clock(self.store)
        self.tours = TourService(self.store, directory, now=clock.now, place=lambda: DIAGUITAS)
        self.service = SequenceService(
            self.store,
            self.jobs,
            SequenceStore(directory),
            CheckpointFile(directory / "run.json"),
            clock,
            self.rig.parts,
            place=lambda: DIAGUITAS,
            tour=self.tours,
            tour_over=self.tours.clear,
        )

    async def start(self, target: str = "smc") -> str:
        await self.tours.put(night(SMC, TUC))
        await self.tours.select("a", target)
        return self.service.start_tour(expand(night(SMC, TUC)))

    async def tap(self, target: str) -> str:
        await self.tours.select("a", target)
        return self.service.look_again()

    def taken(self, name: str) -> int:
        return sum(call.startswith(f"frame {name}") for call in self.rig.calls)

    def run(self) -> dict[str, Json]:
        return cast(dict[str, Json], self.store.get(("sequence", "run")))

    def more(self, name: str, frames: int = 2) -> Callable[[], bool]:
        wanted = self.taken(name) + frames
        return lambda: self.taken(name) >= wanted


@pytest.fixture
async def evening(tmp_path: Path) -> AsyncIterator[Evening]:
    evening = Evening(tmp_path)
    yield evening
    await evening.jobs.close()


async def test_it_stacks_without_an_end_and_a_tap_goes_on(evening: Evening) -> None:
    job = await evening.start()
    await until(evening.more("NGC 292", 12))
    assert await evening.tap("tuc") == job
    await until(evening.more("47 Tuc"))
    assert evening.tours.current is not None
    # The stack is what is kept: the list saves no frames unless it says so.
    assert evening.rig.saves == {False}


async def test_a_tap_takes_a_paused_list_on(evening: Evening) -> None:
    await evening.start()
    await until(evening.more("NGC 292"))
    evening.service.pause()
    await until(lambda: evening.run()["state"] == "paused")
    # An edit of its target does not: whoever paused it did so for something.
    evening.service.look_again(resume=False)
    await anyio.sleep(0.02)
    assert evening.run()["state"] == "paused"
    await evening.tap("tuc")
    await until(evening.more("47 Tuc"))


async def test_a_second_tap_while_it_starts_is_taken(evening: Evening) -> None:
    job = await evening.start()
    assert await evening.tap("tuc") == job  # its runner is not even there yet
    await until(evening.more("47 Tuc"))
    assert evening.taken("NGC 292") == 0


async def test_a_list_that_ends_takes_no_taps(evening: Evening) -> None:
    job = await evening.start()
    await until(evening.more("NGC 292"))
    assert evening.service.takes_taps
    saving = anyio.Event()
    finish = evening.rig.extras.finish

    async def slowly() -> list[object]:
        await saving.wait()
        return cast(list[object], await finish())

    evening.rig.extras.finish = slowly  # type: ignore[assignment]
    evening.service.stop(run_end=False, now=True)
    await anyio.sleep(0.02)
    assert evening.service.running_tour
    assert not evening.service.takes_taps
    with pytest.raises(SequenceBusyError):
        evening.service.start_tour(expand(night(SMC)))
    saving.set()
    await evening.jobs.wait(job)
    assert not evening.service.active
    assert evening.tours.current is None


async def test_the_mounts_stop_ends_the_list(evening: Evening) -> None:
    job = await evening.start()
    await until(evening.more("NGC 292"))
    evening.jobs.cancel(job)
    await evening.jobs.wait(job)
    assert evening.tours.current is None
    assert evening.store.get(("tour", "ended")) is None  # someone asked for it
    await evening.tours.delete("a")


async def test_stop_waits_for_the_mount_a_run_was_moving(evening: Evening) -> None:
    client = FakeClient()
    define_mount(client)
    driver = client.responder = MotionDriver(client)
    mount = await slewing(client, evening.jobs)
    driver.slow_abort, driver.fail_abort = 0.05, True

    async def center(context: Any, ra: float, dec: float, *_: object, **__: object) -> Any:
        return await mount.slew(context, ra, dec, force=True)

    evening.rig.center = center  # type: ignore[method-assign]
    job = await evening.start()
    await until(lambda: any(name == "EQUATORIAL_EOD_COORD" for _, name, _ in client.sent))
    evening.service.stop(run_end=False, now=True)
    await evening.jobs.wait(job)
    assert driver.aborted == 1
    assert mount.not_stopped is not None  # what /tour/stop looks at


async def test_a_list_that_stops_by_itself_says_why(evening: Evening) -> None:
    async def full(*args: object, **kwargs: object) -> object:
        raise StorageError("the drive is full")

    evening.rig.capture = full  # type: ignore[assignment]
    await evening.jobs.wait(await evening.start())
    assert evening.tours.current is None
    ended = {"list": "a", "why": "the drive is full"}
    assert evening.store.get(("tour", "ended")) == ended
    # A tap that is refused leaves it said.
    undo = await evening.tours.select("a", "tuc")
    assert evening.store.get(("tour", "ended")) is None
    await undo()
    assert evening.store.get(("tour", "ended")) == ended
