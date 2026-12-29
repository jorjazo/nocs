"""The nights' lists on disk and in the state, and the one the telescope follows.

Kept in ``<config dir>/tours.json`` and published under ``("tour",)``::

    lists:   every list
    current: where the telescope was last sent from a list: {list, mode, target, since,
             job, targets}, or None. ``targets`` are that list's, as visitors may see them.

The service is also the ``Scheduler`` of a list that stacks (``expand``): it chooses the
current target, without a last frame, and none until one is tapped.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime
from pathlib import Path

import anyio
from pydantic import BaseModel, ValidationError

from nocs.equipment.profiles import write_atomic
from nocs.sequence import sky
from nocs.sequence.model import PlanRow, Target
from nocs.sequence.runner import Choice
from nocs.state import Json, StateStore
from nocs.tour.model import NightList, TourTarget

log = logging.getLogger(__name__)

FILE_NAME = "tours.json"
STATE: tuple[str, ...] = ("tour",)
ENDLESS = 1_000_000
"""Frames of a target: the most a row takes, days of the shortest."""


class _Current(BaseModel):
    list: str
    target: str
    since: datetime
    job: str | None = None
    """What takes the telescope there: gone after a restart, as its result is."""


class _File(BaseModel):
    lists: list[NightList] = []
    current: _Current | None = None


class TourService:
    def __init__(
        self,
        store: StateStore,
        config_dir: Path,
        *,
        now: Callable[[], datetime],
        place: Callable[[], sky.Place | None] = lambda: None,
    ) -> None:
        self._store = store
        self._path = config_dir / FILE_NAME
        self.now = now
        self._place = place
        self._lock = anyio.Lock()
        self._file = self._load()
        if (current := self.current) is not None and current[0].mode == "eyepiece":
            self._file.current = None  # nothing says where the telescope is after a restart
        self._restored = self._file.current
        """Where it was before nocsd started."""
        self._taps = 0
        """Changes with every tap: the same target tapped again starts afresh."""
        self._publish()

    # -- editing ----------------------------------------------------------------------

    @property
    def lists(self) -> list[NightList]:
        return self._file.lists

    def get(self, list_id: str) -> NightList | None:
        return next((n for n in self._file.lists if n.id == list_id), None)

    @property
    def current(self) -> tuple[NightList, TourTarget] | None:
        """The list the telescope follows and the target it was sent to."""
        current = self._file.current
        night = self.get(current.list) if current is not None else None
        target = night.target(current.target) if night and current else None
        return (night, target) if night is not None and target is not None else None

    async def put(self, night: NightList) -> None:
        """Keep a list, new or changed; when each target was visited stays the server's."""
        before = self.get(night.id)
        visited = {t.id: t.visited for t in before.targets} if before is not None else {}
        kept = night.model_copy(deep=True)
        for target in kept.targets:
            target.visited = visited.get(target.id)
        if before is None:
            self._file.lists.append(kept)
        else:
            self._file.lists[self._file.lists.index(before)] = kept
        self._file.lists.sort(key=lambda n: n.night)
        await self._save()

    async def delete(self, list_id: str) -> None:
        night = self.get(list_id)
        if night is None:
            raise KeyError(list_id)
        self._file.lists.remove(night)
        if self._file.current is not None and self._file.current.list == list_id:
            self._file.current = None
        await self._save()

    # -- following a list -------------------------------------------------------------

    def find(self, list_id: str, target_id: str) -> tuple[NightList, TourTarget]:
        night = self.get(list_id)
        target = night.target(target_id) if night is not None else None
        if night is None or target is None:
            raise KeyError(target_id)
        return night, target

    async def select(
        self, list_id: str, target_id: str, job: str | None = None
    ) -> Callable[[], Awaitable[None]]:
        """The telescope goes to this target now, in ``job``; what undoes it, for a way
        there that is refused."""
        _, target = self.find(list_id, target_id)
        before = (self._file.current, self._taps, target.visited)

        async def undo() -> None:
            self._file.current, self._taps, visited = before
            night = self.get(list_id)
            if (undone := night.target(target_id) if night is not None else None) is not None:
                undone.visited = visited
            await self._save()

        now = self.now()
        target.visited = now
        self._file.current = _Current(list=list_id, target=target_id, since=now, job=job)
        self._taps += 1
        try:
            await self._save()
        except OSError:
            self._file.current, self._taps, target.visited = before
            self._publish()
            raise
        return undo

    async def clear(self, restored: bool = False) -> None:
        """The telescope follows no list any more; with ``restored``, unless it was sent
        somewhere since nocsd started."""
        current = self._file.current
        if current is None or (restored and current is not self._restored):
            return
        self._file.current = None
        await self._save()

    # -- the scheduler ------------------------------------------------------------------

    def choose(self, now: datetime, skipped: Collection[str]) -> Choice | None:
        current = self.current
        if current is None:
            return None
        night, target = current
        if night.mode != "stack" or target.id in skipped:
            return None
        if target.ra is None or target.dec is None:
            return None
        place = self._place()
        if place is None:
            raise ValueError("the site is unknown: choose the site")
        altitude, horizon = sky.altitude(place, target.ra, target.dec, now)
        if altitude < max(0.0, horizon):
            return None
        row = PlanRow(
            filter=target.filter,
            exposure=target.exposure,
            count=ENDLESS,
            gain=target.gain,
            offset=target.offset,
        )
        return Choice(
            key=target.id,
            target=Target(name=target.name, ra=target.ra, dec=target.dec),
            rows=[row],
            lines=[target.id],
            done=[0],
            revision=self._revision(target),
        )

    def pending(self) -> bool:
        return True  # until the owner stops it

    def unchanged(self, choice: Choice) -> bool:
        current = self.current
        return (
            current is not None
            and current[1].id == choice.key
            and self._revision(current[1]) == choice.revision
        )

    async def taken(self, choice: Choice, row: int) -> None:
        return  # nothing counts them but the stack

    def _revision(self, target: TourTarget) -> str:
        return "|".join(
            str(part)
            for part in (
                self._taps,
                target.ra,
                target.dec,
                target.exposure,
                target.gain,
                target.offset,
                target.filter,
            )
        )

    # -- storage ------------------------------------------------------------------------

    def _load(self) -> _File:
        try:
            return _File.model_validate_json(self._path.read_bytes())
        except FileNotFoundError:
            return _File()
        except (OSError, ValidationError) as e:
            aside = self._path.with_name(FILE_NAME + ".unreadable")
            log.warning("cannot read %s (moved to %s): %s", self._path, aside.name, e)
            try:
                self._path.replace(aside)
            except OSError as moving:
                log.warning("cannot move %s aside: %s", self._path, moving)
            return _File()

    async def _save(self) -> None:
        self._publish()
        async with self._lock:
            data = self._file.model_dump_json(indent=2) + "\n"
            await anyio.to_thread.run_sync(write_atomic, self._path, data)

    def _publish(self) -> None:
        current = self.current
        shown: Json = None
        if current is not None and self._file.current is not None:
            night, target = current
            shown = {
                "list": night.id,
                "mode": night.mode,
                "target": target.id,
                "since": self._file.current.since.isoformat(timespec="seconds"),
                "job": self._file.current.job,
                "targets": [
                    {
                        "id": t.id,
                        "name": t.name,
                        "object": t.object,
                        "body": t.body,
                        "ra": t.ra,
                        "dec": t.dec,
                        "visited": t.visited is not None,
                    }
                    for t in night.targets
                ],
            }
        self._store.set(
            STATE,
            {
                "lists": [night.model_dump(mode="json") for night in self._file.lists],
                "current": shown,
            },
        )
