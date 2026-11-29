"""The Visitors view's images: the downloads (what the viewer shows, as a full-size
JPEG) and the Video view's stream, at a visitor's pace (a video frame to keep is the
one on the visitor's screen: the page saves it).

Observers may fetch them (``api/auth.py``): a visitor keeps the picture of the night,
not the FITS, and the JPEG says nothing of where the box is.
"""

from __future__ import annotations

import errno
import logging
from collections.abc import Awaitable, Callable
from concurrent.futures.process import BrokenProcessPool

import anyio
from fastapi import APIRouter, HTTPException, Query, Response, status
from fastapi.responses import FileResponse

from nocs.imaging.pictures import NothingToShowError, Picture, Pictures
from nocs.imaging.worker import WorkerClosedError
from nocs.video import VideoService

log = logging.getLogger(__name__)

VIDEO_FPS = 3.0
"""Previews a second a visitor gets of the video at most: ten visitors at the Video
view's ten would take more than the box's own Wi-Fi gives, and the owner's controls
share it."""
VIDEO_WAIT = 10.0
"""Seconds a request for the next preview waits for it."""


def visit_router(pictures: Callable[[], Pictures], video: Callable[[], VideoService]) -> APIRouter:
    router = APIRouter(prefix="/api/visit")

    @router.get("/frame.jpg")
    async def frame() -> FileResponse:  # pyright: ignore[reportUnusedFunction]
        """The main camera's latest frame, at its full size."""
        return _send(await _picture(pictures().frame))

    @router.get("/stack.jpg")
    async def stack() -> FileResponse:  # pyright: ignore[reportUnusedFunction]
        """The live stack as it stands, with its look, at its full size."""
        return _send(await _picture(pictures().stack))

    @router.get(
        "/video",
        responses={200: {"content": {"image/jpeg": {}}}, 204: {"description": "None came."}},
    )
    async def video_frame(after: int = Query(default=0, ge=0)) -> Response:  # pyright: ignore[reportUnusedFunction]
        """The Video view's newest preview once there is one newer than ``after``, at
        most ``VIDEO_FPS`` a second, or 204 after some seconds without one. Its number
        is in ``X-Frame``: ask for the next with it."""
        found: tuple[int, bytes] | None = None
        with anyio.move_on_after(VIDEO_WAIT):
            found = await video().next_frame(after, pace=1 / VIDEO_FPS)
        if found is None:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        seq, jpeg = found
        headers = {"X-Frame": str(seq), "Cache-Control": "no-store"}
        return Response(jpeg, media_type="image/jpeg", headers=headers)

    return router


async def _picture(get: Callable[[], Awaitable[Picture]]) -> Picture:
    """The picture, or why not in words for a visitor (no paths: they say where)."""
    try:
        return await get()
    except NothingToShowError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except (BrokenProcessPool, WorkerClosedError) as e:
        log.warning("a visitor's picture: the imaging worker is not available: %s", e)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the imaging worker is not available"
        ) from e
    except OSError as e:
        log.warning("a visitor's picture could not be made: %s", e)
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            raise HTTPException(status.HTTP_507_INSUFFICIENT_STORAGE, "the box is full") from e
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "the picture could not be made"
        ) from e
    except Exception as e:
        log.exception("a visitor's picture could not be made")
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "the picture could not be made"
        ) from e


def _send(picture: Picture) -> FileResponse:
    # Each picture has a file of its own: the next one is another file.
    return FileResponse(
        picture.path,
        media_type="image/jpeg",
        filename=picture.name,
        headers={"Cache-Control": "no-store"},
    )
