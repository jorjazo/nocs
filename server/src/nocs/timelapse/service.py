"""Makes an MP4 of a timelapse's frames, once a sequence has taken them.

A sequence asks for a video (``make``) and goes on: videos are made one at a time, in
the background. The imaging worker measures every frame, then turns each into a picture
(``nocs.imaging.movie``), which goes straight to ffmpeg's input: nothing but the video is
written. The worker takes one frame at a time, so the previews of the groups that follow
wait for one at most. ffmpeg runs apart, at a low priority.

What is asked is kept in ``<data dir>/timelapse/queue.json`` until it is done: a box
switched off after its session makes the video when it is on again. One whose frames are
on a drive that is not there waits for it, up to ``KEPT``, and lets the others pass. A
video cut short ``MAX_STARTS`` times (nocsd or the imaging worker died) is given up.

State under ``("timelapse",)``::

    building: the video being made: {target, frames, progress (0..1)}, or None
    waiting:  how many come after it
    away:     why those waiting cannot be made now (their drive is not there), or None
    last:     the latest one made: {target, frames, fps, frame_id, path, url, size, time},
              or None
    error:    the latest that could not be made: {target, message}, or None
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import subprocess
import uuid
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
"""How long a video waits for that drive, which may go for a trip to a computer."""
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
    frames: list[int]
    """Catalog ids, in order."""
    fps: int
    starts: int = 0
    """Times it was begun without an end: nocsd or its worker died, or the power went."""
    asked: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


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
    ) -> None:
        self._store = store
        self._worker = worker
        self._library = library
        self._dir = data_dir / "timelapse"
        self._file = self._dir / "queue.json"
        self._ffmpeg = ffmpeg
        self._sleep = sleep
        self._queue: list[Request] = []
        self._loaded = False
        self._changed = anyio.Event()
        self._writing = anyio.Lock()
        store.set(ROOT, {"building": None, "waiting": 0, "away": None, "last": None, "error": None})

    async def make(self, frames: list[int], *, fps: int) -> None:
        """Ask for a video of these saved frames; returns at once."""
        self._queue.append(Request(frames=list(frames), fps=fps))
        await self._keep()
        self._publish_waiting()
        self._changed.set()

    async def run(self) -> None:
        """Make the videos asked for, one at a time, until cancelled."""
        await anyio.to_thread.run_sync(self._clean)
        self._queue[:0] = await anyio.to_thread.run_sync(self._load)
        self._loaded = True
        while True:
            while not self._queue:
                self._changed = anyio.Event()
                await self._changed.wait()
            for request in list(self._queue):
                if await self._serve(request):
                    self._queue.remove(request)
                    await self._keep()
                self._publish_waiting()
            if self._queue:
                await self._sleep(RETRY)

    async def _serve(self, request: Request) -> bool:
        """Make one video; whether it is over, made or not. What goes wrong is told in the
        state."""
        try:
            frames = await anyio.to_thread.run_sync(self._find, request.frames)
        except _AwayError as e:
            return self._away(request, e)
        except Exception as e:
            log.exception("timelapse video")
            self._failed(None, str(e) or type(e).__name__)
            return True
        self._store.set((*ROOT, "away"), None)
        target = frames[0][0].target if frames else None
        if request.starts >= MAX_STARTS:
            self._failed(target, "it was cut short every time it was tried")
            return True
        request.starts += 1
        await self._keep()
        try:
            await self._build(request, frames)
        except _AwayError as e:
            request.starts -= 1
            await self._keep()
            return self._away(request, e)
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
            self._failed(target, str(e))
        except BrokenProcessPool:
            log.warning("timelapse video: the imaging worker died: trying again")
            return False
        except Exception as e:
            log.exception("timelapse video")
            self._failed(target, str(e) or type(e).__name__)
        finally:
            self._store.set((*ROOT, "building"), None)
        return True

    def _away(self, request: Request, why: _AwayError) -> bool:
        """Its frames are not there now; whether they have been away for too long."""
        if datetime.now(UTC) - request.asked > KEPT:
            self._store.set((*ROOT, "away"), None)
            self._failed(None, str(why))
            return True
        log.debug("timelapse video: waiting for its frames: %s", why)
        self._store.set((*ROOT, "away"), str(why))
        return False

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
        size: tuple[int, int, int] | None = None
        good: list[tuple[FrameRow, Path]] = []
        stretches: list[tuple[Stretch, ...]] = []
        for i, (row, path) in enumerate(frames):
            try:
                measured = await self._worker.movie_measure(str(path))
            except (OSError, ValueError, TypeError) as e:
                await self._still_there(path)
                log.warning("timelapse video: leaving %s out: %s", path.name, e)
                continue
            shape = (measured.width, measured.height, len(measured.stretch))
            size = size or shape
            if shape != size:
                log.warning("timelapse video: leaving %s out: another size", path.name)
                continue
            good.append((row, path))
            stretches.append(measured.stretch)
            self._progress(target, len(frames), MEASURING * (i + 1) / len(frames))
        if size is None or len(good) < 2:
            raise VideoError("its frames cannot be read")
        slow = await anyio.to_thread.run_sync(smooth, stretches)

        video = self._dir / f"{uuid.uuid4().hex}.mp4"
        try:
            async with _Encoder(ffmpeg, video, request.fps) as encoder:
                for i, ((_, path), stretch) in enumerate(zip(good, slow, strict=True)):
                    try:
                        picture = await self._worker.movie_picture(str(path), stretch)
                    except (OSError, ValueError, TypeError) as e:
                        await self._still_there(path)
                        log.warning("timelapse video: leaving %s out: %s", path.name, e)
                        continue
                    await encoder.add(picture)
                    done = MEASURING + (1 - MEASURING) * (i + 1) / len(good)
                    self._progress(target, len(frames), done)
            first = good[0][0]
            width, height, _ = size
            exposure = sum(row.exposure for row, _ in good)
            saved = await anyio.to_thread.run_sync(
                lambda: self._library().save_timelapse(
                    video, first, exposure=exposure, width=width, height=height
                )
            )
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(lambda: video.unlink(missing_ok=True))
        log.info("timelapse video saved: %s (%d frames)", saved.relative, len(good))
        last: dict[str, Json] = {
            "target": first.target,
            "frames": len(good),
            "fps": request.fps,
            "frame_id": saved.id,
            "path": str(saved.relative),
            "url": f"/api/frames/{saved.id}/file",
            "size": saved.size,
            "time": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        self._store.set((*ROOT, "last"), last)
        self._store.set((*ROOT, "error"), None)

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
                log.debug("timelapse video: frame %d is gone: %s", frame_id, e)
        return found

    async def _still_there(self, path: Path) -> None:
        """A frame could not be read: its drive may have been unplugged meanwhile."""
        if not await anyio.Path(path).exists():
            raise _AwayError(f"{path.name} is not there any more")

    def _failed(self, target: str | None, why: str) -> None:
        log.warning("timelapse video of %s: %s", target, why)
        self._store.set((*ROOT, "error"), {"target": target, "message": why})

    def _progress(self, target: str | None, frames: int, done: float) -> None:
        building: dict[str, Json] = {
            "target": target,
            "frames": frames,
            "progress": round(done, 2),
        }
        self._store.set((*ROOT, "building"), building)
        self._publish_waiting()

    def _publish_waiting(self) -> None:
        building = self._store.get((*ROOT, "building")) is not None
        self._store.set((*ROOT, "waiting"), max(len(self._queue) - int(building), 0))

    # -- the queue's file -----------------------------------------------------------

    async def _keep(self) -> None:
        """Write the queue; one that cannot be written is lost only if nocsd stops."""
        if not self._loaded:
            return  # what the file holds is not here yet: ``run`` writes both
        async with self._writing:
            data = _QUEUE.dump_json(self._queue).decode()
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
