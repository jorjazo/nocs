"""Makes an MP4 of a timelapse's frames, once a sequence has taken them.

A sequence asks for a video (``make``) and goes on: videos are made one at a time, in
the background. The imaging worker measures every frame, then turns each into a picture
(``nocs.imaging.movie``), which goes straight to ffmpeg's input: nothing but the video is
written. The worker takes one frame at a time, so the previews of the groups that follow
wait for one at most. ffmpeg runs apart, at a low priority.

What is asked is kept in ``<data dir>/timelapse/queue.json`` until it is done: a box
switched off after its session makes the video when it is on again. A video that stopped
nocsd ``MAX_STARTS`` times is given up.

State under ``("timelapse",)``::

    building: the video being made: {target, frames, progress (0..1)}, or None
    waiting:  how many come after it
    last:     the latest one made: {target, frames, fps, frame_id, path, url, size, time},
              or None
    error:    why the latest could not be made, or None
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import anyio
from pydantic import BaseModel, TypeAdapter, ValidationError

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
PATIENCE = 20
"""Looks for that drive before giving the video up: it may be mounted after nocsd starts."""
MAX_STARTS = 3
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
    """Times it was begun without an end: nocsd died, or the box lost its power."""


_QUEUE = TypeAdapter(list[Request])


class Worker(Protocol):
    async def movie_measure(self, fits_path: str) -> Measured: ...
    async def movie_picture(self, fits_path: str, stretch: tuple[Stretch, ...]) -> bytes: ...


class Library(Protocol):
    """The storage service; every method blocks."""

    def frame_file(self, frame_id: int) -> tuple[FrameRow, Path]: ...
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
        store.set(ROOT, {"building": None, "waiting": 0, "last": None, "error": None})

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
            await self._serve(self._queue[0])
            self._queue.pop(0)
            await self._keep()
            self._publish_waiting()

    async def _serve(self, request: Request) -> None:
        """Make one video; what goes wrong is told in the state."""
        if request.starts >= MAX_STARTS:
            self._failed("making it stopped NOCS several times")
            return
        request.starts += 1
        await self._keep()
        try:
            await self._make(request)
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
            self._failed(str(e))
        except BrokenProcessPool:
            self._failed("the imaging worker died")
        except Exception as e:
            log.exception("timelapse video")
            self._failed(str(e) or type(e).__name__)
        finally:
            self._store.set((*ROOT, "building"), None)

    async def _make(self, request: Request) -> None:
        ffmpeg = self._ffmpeg()
        if ffmpeg is None:
            raise VideoError("ffmpeg is not installed")
        away = ""
        for _ in range(PATIENCE):
            try:
                await self._build(ffmpeg, request)
                return
            except _AwayError as e:
                log.info("timelapse video: waiting for its frames: %s", e)
                away = str(e)
            await self._sleep(RETRY)
        raise VideoError(away)

    async def _build(self, ffmpeg: str, request: Request) -> None:
        frames = await anyio.to_thread.run_sync(self._find, request.frames)
        if len(frames) < 2:
            raise VideoError("its frames are gone")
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

    def _failed(self, why: str) -> None:
        log.warning("timelapse video: %s", why)
        self._store.set((*ROOT, "error"), why)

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
            for path in self._dir.glob("*.mp4"):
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
