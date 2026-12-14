"""Notices: the moments the Android app tells its owner about with the phone locked.

The service follows the state and turns some of its changes into notices:

- ``exposure_done``: an exposure (or a series) Explore started on the main camera
  ended; with ``error`` when it failed (one cancelled says nothing).
- ``group_done``: a group of a sequence's or the plan's frames (a row of an exposure
  plan) took its last frame.
- ``sequence_ended``, ``plan_ended``: a run completed or failed; ``dawn`` when the
  night's end ended its lights. A run stopped by its user says nothing.
- ``guiding_lost``: PHD2 lost its star and did not find it again for
  ``GUIDING_LOST_AFTER`` seconds.
- ``device_lost``: a device of the connected profile that was ready is not any more
  (an error, disconnected, unresponsive), or indiserver went away (no role).
- ``storage_low``: the next frame's destination has less than ``STORAGE_LOW`` bytes
  free; ``storage_error``: frames cannot be saved any more.
- ``dawn``: astronomical dawn at the active site (the night's end), while the time
  is known.

Changes already there when the service starts are not notices. It keeps the last
``KEEP`` notices, numbered from 1 for the life of nocsd (``boot`` tells one life
from another). Subscribers get every new notice, and the activity (what runs now
that is worth watching: a sequence, the plan, guiding, an exposure) whenever it
changes: the app watches in the background only while something does.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

import anyio

from nocs.equipment import Role
from nocs.plan import PLAN_ID
from nocs.sequence import sky
from nocs.state import Json, Patch, Path, StateStore

log = logging.getLogger(__name__)

KEEP = 50
GUIDING_LOST_AFTER = 30.0
"""Seconds PHD2 may look for a lost star before the owner hears of it: a passing cloud
or a gust costs a few frames, not a notice."""
STORAGE_LOW = 2_000_000_000
"""Bytes: about 40 frames of a 26 MP camera."""
STORAGE_AGAIN = 3_000_000_000
"""Bytes free from which a destination can be low again (a notice each time it fills)."""
DAWN_LATE = 600.0
"""Seconds after dawn past which it is not told (the box slept, or the clock jumped)."""
TICK = 5.0
"""Seconds between looks at the time when the state does not change."""
WATCHED: tuple[Path, ...] = (
    ("jobs",),
    ("sequence",),
    ("guiding", "app_state"),
    ("equipment",),
    ("indi", "server"),
    ("storage",),
)
"""The state the notices follow: a change under (or above) one of these paths. The
INDI mirror's updates, many a second, are not among them."""
DEVICE_STATUS_LOST = frozenset({"error", "disconnected", "unresponsive"})
GUIDING_STATES = frozenset({"Guiding", "LostLock", "Calibrating"})


class Kind(StrEnum):
    EXPOSURE_DONE = "exposure_done"
    GROUP_DONE = "group_done"
    SEQUENCE_ENDED = "sequence_ended"
    PLAN_ENDED = "plan_ended"
    GUIDING_LOST = "guiding_lost"
    DEVICE_LOST = "device_lost"
    STORAGE_LOW = "storage_low"
    STORAGE_ERROR = "storage_error"
    DAWN = "dawn"


class Activity(StrEnum):
    SEQUENCE = "sequence"
    PLAN = "plan"
    GUIDING = "guiding"
    EXPOSURE = "exposure"


@dataclass(frozen=True, slots=True)
class Notice:
    id: int
    time: datetime
    kind: Kind
    name: str | None = None
    """The run's name, the device's, the destination's label."""
    role: str | None = None
    target: str | None = None
    frame_type: str | None = None
    filter: str | None = None
    exposure: float | None = None
    count: int | None = None
    outcome: str | None = None
    dawn: bool = False
    error: str | None = None
    free: int | None = None

    def wire(self) -> dict[str, Json]:
        return {
            "id": self.id,
            "time": self.time.isoformat(timespec="seconds"),
            "kind": self.kind.value,
            "name": self.name,
            "role": self.role,
            "target": self.target,
            "frame_type": self.frame_type,
            "filter": self.filter,
            "exposure": self.exposure,
            "count": self.count,
            "outcome": self.outcome,
            "dawn": self.dawn,
            "error": self.error,
            "free": self.free,
        }


type Update = Notice | frozenset[Activity]
type _Row = tuple[dict[str, Json], dict[str, Json]]
"""A row of an exposure plan, and the plan."""


class Subscription:
    def __init__(self, service: NoticeService) -> None:
        self._service = service
        self._queue: asyncio.Queue[Update] = asyncio.Queue(maxsize=200)

    def _offer(self, update: Update) -> None:
        try:
            self._queue.put_nowait(update)
        except asyncio.QueueFull:
            log.warning("a notices client fell behind: dropped an update")

    async def get(self) -> Update:
        return await self._queue.get()

    def close(self) -> None:
        self._service._subscribers.discard(self)  # pyright: ignore[reportPrivateUsage]


class NoticeService:
    def __init__(
        self,
        store: StateStore,
        *,
        now: Callable[[], datetime],
        time_known: Callable[[], bool] = lambda: True,
        place: Callable[[], sky.Place | None] = lambda: None,
    ) -> None:
        self.boot = uuid.uuid4().hex[:12]
        self._store = store
        self._now = now
        self._time_known = time_known
        self._place = place
        self._notices: deque[Notice] = deque(maxlen=KEEP)
        self._next_id = 1
        self._subscribers: set[Subscription] = set()
        self._primed = False
        self._activity: frozenset[Activity] = frozenset()
        # What the last look saw.
        self._exposing: dict[str, float | None] = {}
        """Explore's exposure jobs seen running, with their exposure."""
        self._run: str | None = None
        self._run_told = False
        self._run_dawn = False
        self._rows: dict[tuple[str, int], int] = {}
        self._lost_since: datetime | None = None
        self._lost_told = False
        self._devices: dict[str, str] = {}
        self._indi_connected = False
        self._storage_armed = True
        self._storage_error: str | None = None
        self._dawn_place: sky.Place | None = None
        self._next_dawn: datetime | None = None

    @property
    def activity(self) -> frozenset[Activity]:
        return self._activity

    def recent(self, after: int | None = None) -> list[Notice]:
        """The notices kept, after the one numbered ``after``."""
        return [n for n in self._notices if after is None or n.id > after]

    def subscribe(self) -> Subscription:
        subscription = Subscription(self)
        self._subscribers.add(subscription)
        return subscription

    async def run(self) -> None:
        """Follow the state, and the time, until cancelled."""
        subscription = self._store.subscribe()
        try:
            self._check_logged()
            while True:
                patch = None
                with anyio.move_on_after(TICK):
                    patch = await subscription.get()
                if (
                    patch is None
                    or not isinstance(patch, Patch)
                    or any(_watched(op.path) for op in patch.ops)
                ):
                    self._check_logged()
        finally:
            subscription.close()

    def check(self, now: datetime | None = None) -> None:
        """Compare the state with the last look's, and tell what changed."""
        now = now if now is not None else self._now()
        self._check_jobs(now)
        self._check_sequence(now)
        self._check_guiding(now)
        self._check_devices(now)
        self._check_storage(now)
        self._check_dawn(now)
        self._check_activity()
        self._primed = True

    def _check_logged(self) -> None:
        try:
            self.check()
        except Exception:
            log.exception("could not work out the notices")

    def _tell(self, notice: Notice) -> None:
        if not self._primed:
            return
        notice = replace(notice, id=self._next_id)
        self._next_id += 1
        self._notices.append(notice)
        log.info("notice: %s", notice.kind.value)
        for subscriber in list(self._subscribers):
            subscriber._offer(notice)  # pyright: ignore[reportPrivateUsage]

    # -- each kind ------------------------------------------------------------------

    def _check_jobs(self, now: datetime) -> None:
        jobs = _dict(self._store.get(("jobs",)))
        for job_id, value in jobs.items():
            job = _dict(value)
            resources = job.get("resources")
            if job.get("kind") != "expose" or not isinstance(resources, list):
                continue
            if Role.MAIN_CAMERA.value not in resources:
                continue
            state = job.get("state")
            if state == "running":
                if job_id not in self._exposing:
                    exposure = self._store.get(("cameras", Role.MAIN_CAMERA.value, "exposure"))
                    self._exposing[job_id] = _float(exposure)
                continue
            if job_id not in self._exposing:
                continue
            exposure = self._exposing.pop(job_id)
            if state == "succeeded":
                # A series' result lists its frames; a single frame's is the frame.
                frames = _dict(job.get("result")).get("frames")
                count = len(frames) if isinstance(frames, list) else 1
                self._tell(Notice(0, now, Kind.EXPOSURE_DONE, exposure=exposure, count=count))
            elif state == "failed":
                error = _str(job.get("error"))
                self._tell(Notice(0, now, Kind.EXPOSURE_DONE, exposure=exposure, error=error))
        for gone in [j for j in self._exposing if j not in jobs]:
            del self._exposing[gone]

    def _check_sequence(self, now: datetime) -> None:
        run = _dict(self._store.get(("sequence", "run")))
        run_id = _str(run.get("run"))
        if run_id is None:
            return
        state = run.get("state")
        rows = self._plan_rows(run)
        if run_id != self._run:
            self._run = run_id
            self._run_told = state == "finished" and not self._primed
            self._run_dawn = False
            self._rows = {}
        events = self._store.get(("sequence", "events"))
        if isinstance(events, list) and any(_ended_at_dawn(e) for e in events):
            self._run_dawn = True
        name = _str(run.get("name"))
        for key, (row, plan) in rows.items():
            done, count = row.get("done"), row.get("count")
            if not isinstance(done, int) or not isinstance(count, int):
                continue
            before = self._rows.get(key)
            self._rows[key] = done
            if before is not None and before < count <= done:
                self._tell(
                    Notice(
                        0,
                        now,
                        Kind.GROUP_DONE,
                        name=name,
                        target=_str(plan.get("target")),
                        frame_type=_str(plan.get("frame_type")),
                        filter=_str(row.get("filter")),
                        exposure=_float(row.get("exposure")),
                        count=count,
                    )
                )
        if state != "finished" or self._run_told:
            return
        self._run_told = True
        outcome = run.get("outcome")
        if outcome not in ("completed", "failed"):
            return
        kind = Kind.PLAN_ENDED if run.get("sequence") == PLAN_ID else Kind.SEQUENCE_ENDED
        self._tell(
            Notice(
                0,
                now,
                kind,
                name=name,
                outcome=_str(outcome),
                dawn=self._run_dawn,
                error=_str(run.get("error")),
            )
        )

    @staticmethod
    def _plan_rows(run: dict[str, Json]) -> dict[tuple[str, int], _Row]:
        """Every exposure plan's rows, by its place in the tree and their index."""
        found: dict[tuple[str, int], _Row] = {}
        for path, value in _dict(run.get("plans")).items():
            plan = _dict(value)
            rows = plan.get("rows")
            if not isinstance(rows, list):
                continue
            for i, row in enumerate(rows):
                found[path, i] = (_dict(row), plan)
        return found

    def _check_guiding(self, now: datetime) -> None:
        if self._store.get(("guiding", "app_state")) != "LostLock":
            self._lost_since, self._lost_told = None, False
            return
        if self._lost_since is None:
            self._lost_since = now
        lost = (now - self._lost_since).total_seconds()
        if not self._lost_told and lost >= GUIDING_LOST_AFTER:
            self._lost_told = True
            self._tell(Notice(0, now, Kind.GUIDING_LOST))

    def _check_devices(self, now: datetime) -> None:
        equipment = _dict(self._store.get(("equipment",)))
        connected = equipment.get("connection") == "connected"
        devices = _dict(equipment.get("devices"))
        statuses: dict[str, str] = {}
        for role, value in devices.items():
            device = _dict(value)
            status = _str(device.get("status"))
            if status is None:
                continue
            statuses[role] = status
            if connected and self._devices.get(role) == "ready" and status in DEVICE_STATUS_LOST:
                self._tell(
                    Notice(
                        0,
                        now,
                        Kind.DEVICE_LOST,
                        name=_str(device.get("device")),
                        role=role,
                        error=_str(device.get("error")),
                    )
                )
        self._devices = statuses
        indi = self._store.get(("indi", "server", "connected")) is True
        if connected and self._indi_connected and not indi:
            self._tell(Notice(0, now, Kind.DEVICE_LOST))
        self._indi_connected = indi

    def _check_storage(self, now: datetime) -> None:
        storage = _dict(self._store.get(("storage",)))
        destination = storage.get("destination")
        for value in _list(storage.get("destinations")):
            place = _dict(value)
            free = place.get("free")
            if place.get("id") != destination or not isinstance(free, int):
                continue
            if free < STORAGE_LOW and self._storage_armed:
                self._storage_armed = False
                name = _str(place.get("label"))
                self._tell(Notice(0, now, Kind.STORAGE_LOW, name=name, free=free))
            elif free >= STORAGE_AGAIN or not self._primed:
                self._storage_armed = free >= STORAGE_LOW
        error = _str(storage.get("error"))
        if error is not None and self._storage_error is None:
            self._tell(Notice(0, now, Kind.STORAGE_ERROR, error=error))
        self._storage_error = error

    def _check_dawn(self, now: datetime) -> None:
        place = self._place() if self._time_known() else None
        if place is None:
            self._dawn_place = self._next_dawn = None
            return
        if place != self._dawn_place or self._next_dawn is None:
            self._dawn_place, self._next_dawn = place, _next_dawn(place, now)
            return
        if now < self._next_dawn:
            return
        if (now - self._next_dawn).total_seconds() <= DAWN_LATE:
            self._tell(Notice(0, now, Kind.DAWN))
        self._next_dawn = _next_dawn(place, now)

    def _check_activity(self) -> None:
        activity: set[Activity] = set()
        run = _dict(self._store.get(("sequence", "run")))
        if run.get("state") not in (None, "finished"):
            plan = run.get("sequence") == PLAN_ID
            activity.add(Activity.PLAN if plan else Activity.SEQUENCE)
        if self._store.get(("guiding", "app_state")) in GUIDING_STATES:
            activity.add(Activity.GUIDING)
        if self._exposing:
            activity.add(Activity.EXPOSURE)
        if frozenset(activity) == self._activity:
            return
        self._activity = frozenset(activity)
        for subscriber in list(self._subscribers):
            subscriber._offer(self._activity)  # pyright: ignore[reportPrivateUsage]


def _next_dawn(place: sky.Place, now: datetime) -> datetime:
    """The first astronomical dawn after ``now`` (nights change at local noon: after
    this morning's dawn, the next night's)."""
    dawn = sky.dawn(place, now, "astronomical")
    if dawn <= now:
        dawn = sky.dawn(place, now + timedelta(hours=13), "astronomical")
    return dawn


def _watched(path: Path) -> bool:
    return any(w[: len(path)] == path or path[: len(w)] == w for w in WATCHED)


def _ended_at_dawn(event: Json) -> bool:
    found = _dict(event)
    return found.get("kind") == "condition" and _dict(found.get("data")).get("condition") == (
        "until_dawn"
    )


def _dict(value: Json) -> dict[str, Json]:
    return value if isinstance(value, dict) else {}


def _list(value: Json) -> list[Json]:
    return value if isinstance(value, list) else []


def _str(value: Json) -> str | None:
    return value if isinstance(value, str) else None


def _float(value: Json) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None
