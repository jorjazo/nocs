"""Makes an MP4 of a timelapse's frames, once a sequence has taken them.

A sequence asks for a video (``make``) and goes on: videos are made one at a time, in
the background. The imaging worker measures every frame, then turns each into a picture
(``nocs.imaging.movie``), which goes straight to ffmpeg's input: no picture is written, and
the video is, in nocsd's own data, then copied beside its frames. The worker takes one
frame at a time, so the previews of the groups that follow wait for one at most. ffmpeg
runs apart, at a low priority.

What is asked is kept in ``<data dir>/timelapse/queue.json`` until it is done: a box
switched off after its session makes the video when it is on again. One whose frames are
on a drive that is not there waits for it, up to ``KEPT`` since it was asked for, and lets
the others pass. A video cut short ``MAX_STARTS`` times (nocsd or the imaging worker died)
fails. One that failed is kept, with why, until the user tries it again or discards it.

State under ``("timelapse",)``::

    building: the video being made: {target, frames, progress (0..1)}, or None
    waiting:  how many are to be made besides it
    away:     why one of those cannot be made now (its drive is not there), or None
    last:     the latest one made: {target, frames, asked, fps, frame_id, path, url, size,
              time}, or None
    failed:   those that could not be made: [{id, target, frames, message, time}]
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import subprocess
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import anyio
from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter, ValidationError

from nocs.equipment.profiles import write_atomic
from nocs.imaging.movie import Measured, smooth
from nocs.imaging.pipeline import Stretch
from nocs.imaging.worker import WorkerClosedError
from nocs.state import Json, StateStore
from nocs.storage import FrameRow, FrameUnavailableError, SavedFrame, StorageError

log = logging.getLogger(__name__)

ROOT = ("timelapse",)
MEASURING = 0.4
"""The part of the work that measuring the frames is, for the progress."""
RETRY = 30.0
"""Seconds between looks for the drive the frames are on."""
KEPT = timedelta(days=7)
"""How long after it was asked for a video still waits for that drive, which may go for a
trip to a computer."""
FAILED = 10
"""Failed videos kept for another try."""
MAX_STARTS = 3
MAX_RATE = 25_000_000
"""Bits per second at most: what phones play well, which a noisy sky would exceed."""
SPARE = 200 * 2**20
"""Bytes left free, beside the video being written, on the drive of nocsd's own data."""
STDERR_TAIL = 300


class VideoError(Exception):
    """The video cannot be made."""


class _AwayError(Exception):
    """The frames' drive is not there now."""


class Request(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    frames: list[int]
    """Catalog ids, in order."""
    fps: int
    asked: AwareDatetime
    starts: int = 0
    """Times it was begun without an end: nocsd or its worker died, or the power went."""
    target: str | None = None
    """Known once its frames were found."""
    failed: str | None = None
    """Why it could not be made."""
    ended: AwareDatetime | None = None
    """When it failed."""


_QUEUE = TypeAdapter(list[Request])


class Worker(Protocol):
    async def movie_measure(self, fits_path: str) -> Measured: ...
    async def movie_picture(self, fits_path: str, stretch: tuple[Stretch, ...]) -> bytes: ...


class Library(Protocol):
    """The storage service; every method blocks."""

    def frame_file(self, frame_id: int) -> tuple[FrameRow, Path]: ...
    def check_timelapse(self, first: FrameRow, size: int) -> None: ...
    def save_timelapse(
        self, source: Path, first: FrameRow, *, exposure: float, width: int, height: int
    ) -> SavedFrame: ...


def _shape(measured: Measured) -> tuple[int, int, int]:
    return measured.width, measured.height, len(measured.stretch)


class TimelapseService:
    def __init__(
        self,
        store: StateStore,
        worker: Worker,
        library: Callable[[], Library],
        data_dir: Path,
        *,
        ffmpeg: Callable[[], str | None] = lambda: shutil.which("ffmpeg"),
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._worker = worker
        self._library = library
        self._dir = data_dir / "timelapse"
        self._file = self._dir / "queue.json"
        self._ffmpeg = ffmpeg
        self._sleep = sleep
        self._now = now
        self._requests: list[Request] = []
        """Those to make and those that failed, in order."""
        self._loaded = False
        self._changed = anyio.Event()
        self._writing = anyio.Lock()
        self._scope: anyio.CancelScope | None = None
        self._over = anyio.Event()
        store.set(ROOT, {"building": None, "waiting": 0, "away": None, "last": None, "failed": []})

    async def make(self, frames: list[int], *, fps: int) -> None:
        """Ask for a video of these saved frames; returns at once."""
        self._requests.append(Request(frames=list(frames), fps=fps, asked=self._now()))
        await self._kept()

    async def retry(self, request_id: str) -> None:
        """Try a failed video again; ``KeyError`` when there is none."""
        request = self._failure(request_id)
        request.failed = request.ended = None
        request.starts, request.asked = 0, self._now()
        await self._kept()

    async def discard(self, request_id: str) -> None:
        """Forget a failed video; ``KeyError`` when there is none."""
        self._requests.remove(self._failure(request_id))
        await self._kept()

    def _failure(self, request_id: str) -> Request:
        for request in self._requests:
            if request.id == request_id and request.failed is not None:
                return request
        raise KeyError(request_id)

    def _queue(self) -> list[Request]:
        return [r for r in self._requests if r.failed is None]

    async def run(self) -> None:
        """Make the videos asked for, one at a time, until closed or cancelled."""
        self._over = anyio.Event()
        try:
            with anyio.CancelScope() as self._scope:
                await self._run()
        finally:
            self._over.set()

    async def close(self) -> None:
        """nocsd is stopping: drop the video being made, which starts over next time, but
        let one being saved finish, or it would be saved twice."""
        if self._scope is not None:
            self._scope.cancel()
            await self._over.wait()

    async def _run(self) -> None:
        await anyio.to_thread.run_sync(self._clean)
        if not self._loaded:
            self._requests[:0] = await anyio.to_thread.run_sync(self._load)
            self._loaded = True
        self._publish()
        while True:
            while not self._queue():
                self._changed = anyio.Event()
                await self._changed.wait()
            away: str | None = None
            for request in self._queue():
                if (why := await self._serve(request)) is not None:
                    away = why
                    self._store.set((*ROOT, "away"), away)
            self._store.set((*ROOT, "away"), away)
            if self._queue():
                await self._sleep(RETRY)

    async def _serve(self, request: Request) -> str | None:
        """Make one video, or note why it failed; when its frames are not there now, it
        stays in the queue: why."""
        try:
            frames = await anyio.to_thread.run_sync(self._find, request.frames)
        except _AwayError as e:
            return await self._away(request, e)
        except Exception as e:
            log.exception("timelapse video")
            await self._failed(request, str(e) or type(e).__name__)
            return None
        if frames:
            request.target = frames[0][0].target
        if request.starts >= MAX_STARTS:
            why = "NOCS or its imaging worker stopped every time it was being made"
            await self._failed(request, why)
            return None
        request.starts += 1
        await self._keep()
        try:
            await self._build(request, frames)
        except _AwayError as e:
            request.starts -= 1
            await self._keep()
            return await self._away(request, e)
        except anyio.get_cancelled_exc_class():
            # nocsd stops as it should: that is not a try.
            request.starts -= 1
            with anyio.CancelScope(shield=True):
                await self._keep()
            raise
        except WorkerClosedError:
            request.starts -= 1
            with anyio.CancelScope(shield=True):
                await self._keep()
            await anyio.sleep_forever()  # nocsd is stopping: cancelled soon
        except (VideoError, StorageError) as e:
            await self._failed(request, str(e))
        except BrokenProcessPool:
            log.warning("timelapse video: the imaging worker died: trying again")
        except Exception as e:
            log.exception("timelapse video")
            await self._failed(request, str(e) or type(e).__name__)
        finally:
            self._store.set((*ROOT, "building"), None)
            self._publish()
        return None

    async def _away(self, request: Request, why: _AwayError) -> str | None:
        """Its frames are not there now: why, unless they have been away for too long."""
        if self._now() - request.asked > KEPT:
            await self._failed(request, str(why))
            return None
        log.debug("timelapse video: waiting for its frames: %s", why)
        return str(why)

    async def _build(self, request: Request, frames: list[tuple[FrameRow, Path]]) -> None:
        ffmpeg = self._ffmpeg()
        if ffmpeg is None:
            raise VideoError("ffmpeg is not installed")
        if len(frames) < 2:
            raise VideoError("its frames are gone")
        # Said before the work, not after it.
        size_at_most = int(len(frames) / request.fps * MAX_RATE / 8)
        await anyio.to_thread.run_sync(self._check_room, frames[0][0], size_at_most)
        target = frames[0][0].target
        self._progress(target, len(frames), 0.0)

        # Frames that cannot be read, or of another size (the crop changed), are left out.
        found: list[tuple[FrameRow, Path, Measured]] = []
        for i, (row, path) in enumerate(frames):
            measured = await self._try(path, self._worker.movie_measure(str(path)))
            if measured is not None:
                found.append((row, path, measured))
            self._progress(target, len(frames), MEASURING * (i + 1) / len(frames))
        if len(found) < 2:
            raise VideoError("its frames cannot be read")
        sizes = Counter(_shape(measured) for _, _, measured in found)
        size = sizes.most_common(1)[0][0]
        good = [(row, path, m) for row, path, m in found if _shape(m) == size]
        if len(good) < len(found):
            log.warning("timelapse video: %d frames of another size", len(found) - len(good))
        if len(good) < 2:
            raise VideoError("its frames are all of different sizes")
        slow = await anyio.to_thread.run_sync(smooth, [m.stretch for _, _, m in good])

        video = self._dir / f"{uuid.uuid4().hex}.mp4"
        taken: list[FrameRow] = []
        try:
            async with _Encoder(ffmpeg, video, request.fps) as encoder:
                for i, ((row, path, _), stretch) in enumerate(zip(good, slow, strict=True)):
                    picture = await self._try(path, self._worker.movie_picture(str(path), stretch))
                    if picture is not None:
                        await encoder.add(picture)
                        taken.append(row)
                    done = MEASURING + (1 - MEASURING) * (i + 1) / len(good)
                    self._progress(target, len(frames), done)
                if len(taken) < 2:
                    raise VideoError("its frames cannot be read")
            exposure = sum(row.exposure for row in taken)
            saved = await anyio.to_thread.run_sync(
                lambda: self._library().save_timelapse(
                    video, taken[0], exposure=exposure, width=size[0], height=size[1]
                )
            )
            # At once: cancelled from here on, it is made all the same.
            self._requests.remove(request)
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(lambda: video.unlink(missing_ok=True))
        log.info("timelapse video saved: %s (%d frames)", saved.relative, len(taken))
        last: dict[str, Json] = {
            "target": taken[0].target,
            "frames": len(taken),
            "asked": len(request.frames),
            "fps": request.fps,
            "frame_id": saved.id,
            "path": str(saved.relative),
            "url": f"/api/frames/{saved.id}/file",
            "size": saved.size,
            "time": self._now().isoformat(timespec="seconds"),
        }
        self._store.set((*ROOT, "last"), last)
        await self._keep()

    async def _try[T](self, path: Path, work: Awaitable[T]) -> T | None:
        """What the worker makes of a frame; ``None`` for one to be left out."""
        try:
            return await work
        except (BrokenProcessPool, WorkerClosedError):
            raise
        except Exception as e:  # a damaged frame fails in many ways
            if not await anyio.Path(path).exists():  # its drive was unplugged meanwhile
                raise _AwayError(f"{path.name} is not there any more") from e
            why = str(e) or type(e).__name__
            log.warning("timelapse video: leaving %s out: %s", path.name, why)
            return None

    def _check_room(self, first: FrameRow, size: int) -> None:
        """``VideoError`` or ``StorageError`` when a video of ``size`` bytes does not fit
        where it is written, or where it is kept (blocks)."""
        free = shutil.disk_usage(self._dir).free
        if free < size + SPARE:
            raise VideoError(f"no room to make it: {free / 2**20:.0f} MiB free for NOCS's data")
        self._library().check_timelapse(first, size)

    def _find(self, frame_ids: list[int]) -> list[tuple[FrameRow, Path]]:
        """The frames' files, without those deleted since (blocks)."""
        library = self._library()
        found: list[tuple[FrameRow, Path]] = []
        for frame_id in frame_ids:
            try:
                found.append(library.frame_file(frame_id))
            except FrameUnavailableError as e:
                raise _AwayError(str(e)) from e
            except (KeyError, OSError) as e:
                log.info("timelapse video: frame %d is gone: %s", frame_id, e)
        return found

    async def _failed(self, request: Request, why: str) -> None:
        log.warning("timelapse video of %s: %s", request.target, why)
        request.failed, request.ended = why, self._now()
        for old in [r for r in self._requests if r.failed is not None][:-FAILED]:
            self._requests.remove(old)
        await self._keep()
        self._publish()

    def _progress(self, target: str | None, frames: int, done: float) -> None:
        building: dict[str, Json] = {
            "target": target,
            "frames": frames,
            "progress": round(done, 2),
        }
        self._store.set((*ROOT, "building"), building)
        self._publish()

    def _publish(self) -> None:
        building = self._store.get((*ROOT, "building")) is not None
        self._store.set((*ROOT, "waiting"), max(len(self._queue()) - int(building), 0))
        failed: list[Json] = [
            {
                "id": r.id,
                "target": r.target,
                "frames": len(r.frames),
                "message": r.failed,
                "time": r.ended.isoformat(timespec="seconds") if r.ended is not None else None,
            }
            for r in self._requests
            if r.failed is not None
        ]
        if self._store.get((*ROOT, "failed")) != failed:
            self._store.set((*ROOT, "failed"), failed)

    # -- the queue's file -----------------------------------------------------------

    async def _kept(self) -> None:
        """The requests changed: keep them, show them, and see to them."""
        await self._keep()
        self._publish()
        self._changed.set()

    async def _keep(self) -> None:
        """Write the queue; one that cannot be written is lost only if nocsd stops."""
        if not self._loaded:
            return  # what the file holds is not here yet: ``run`` writes both
        async with self._writing:
            data = _QUEUE.dump_json(self._requests).decode()
            try:
                await anyio.to_thread.run_sync(write_atomic, self._file, data)
            except OSError as e:
                log.warning("cannot keep the videos to make: %s", e)

    def _load(self) -> list[Request]:
        try:
            return _QUEUE.validate_json(self._file.read_bytes())
        except FileNotFoundError:
            return []
        except (OSError, ValidationError) as e:
            log.warning("cannot read the videos to make: %s", e)
            with contextlib.suppress(OSError):  # not written over
                self._file.rename(self._file.with_suffix(".bad"))
            return []

    def _clean(self) -> None:
        """Delete what a nocsd that died left half made."""
        with contextlib.suppress(OSError):
            self._dir.mkdir(parents=True, exist_ok=True)
            for path in [*self._dir.glob("*.mp4"), *self._dir.glob("*.log")]:
                path.unlink(missing_ok=True)


class _Encoder:
    """ffmpeg, reading JPEGs from its input and writing H.264 that any phone plays."""

    def __init__(self, ffmpeg: str, video: Path, fps: int) -> None:
        self._command = [
            *(["nice", "-n", "10"] if shutil.which("nice") else []),
            ffmpeg,
            *("-hide_banner", "-loglevel", "error", "-nostats", "-y"),
            *("-f", "image2pipe", "-c:v", "mjpeg", "-framerate", str(fps), "-i", "pipe:0"),
            # JPEGs are full range BT.601; HD video is limited range BT.709.
            *("-vf", "scale=in_range=pc:in_color_matrix=bt601:out_range=tv:out_color_matrix=bt709"),
            *("-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p"),
            *("-maxrate", str(MAX_RATE), "-bufsize", str(2 * MAX_RATE)),
            *("-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"),
            # Playable while it downloads.
            *("-color_range", "tv", "-movflags", "+faststart", "-f", "mp4", str(video)),
        ]
        self._errors = video.with_suffix(".log")
        self._process: anyio.abc.Process | None = None

    async def __aenter__(self) -> _Encoder:
        errors = await anyio.to_thread.run_sync(lambda: open(self._errors, "wb"))  # noqa: SIM115
        try:
            self._process = await anyio.open_process(
                self._command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errors
            )
        except OSError as e:
            await anyio.to_thread.run_sync(lambda: self._errors.unlink(missing_ok=True))
            raise VideoError(f"ffmpeg does not start: {e}") from e
        finally:
            errors.close()
        return self

    async def add(self, picture: bytes) -> None:
        assert self._process is not None
        assert self._process.stdin is not None
        try:
            await self._process.stdin.send(picture)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError) as e:
            raise VideoError(await self._why()) from e

    async def __aexit__(self, kind: type[BaseException] | None, *_: object) -> None:
        assert self._process is not None
        assert self._process.stdin is not None
        try:
            if kind is None:
                with contextlib.suppress(anyio.BrokenResourceError, OSError):
                    await self._process.stdin.aclose()
                if await self._process.wait() != 0:
                    raise VideoError(await self._why())
        finally:
            with anyio.CancelScope(shield=True):
                if self._process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        self._process.kill()
                await self._process.aclose()
                await anyio.to_thread.run_sync(lambda: self._errors.unlink(missing_ok=True))

    async def _why(self) -> str:
        """What ffmpeg said, once it ended."""
        assert self._process is not None
        with anyio.move_on_after(10):
            await self._process.wait()
        said = await anyio.to_thread.run_sync(
            lambda: self._errors.read_text(errors="replace").strip()
        )
        return f"ffmpeg failed: {said[-STDERR_TAIL:] or self._process.returncode}"
