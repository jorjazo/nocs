"""Timelapse videos that could not be made: try one again, or discard it. ``timelapse``
shows them; a video that was made is a frame of its night (``/api/frames``)."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Response, status

from nocs.timelapse import TimelapseService


def timelapse_router(timelapse: Callable[[], TimelapseService]) -> APIRouter:
    router = APIRouter(prefix="/api/timelapse")

    @router.post("/{video_id}/retry", status_code=status.HTTP_202_ACCEPTED)
    async def retry(video_id: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Make a video that failed, once its turn comes."""
        try:
            await timelapse().retry(video_id)
        except KeyError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no failed video {video_id}") from e
        return Response(status_code=status.HTTP_202_ACCEPTED)

    @router.delete("/{video_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def discard(video_id: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Forget a video that failed; its frames stay."""
        try:
            await timelapse().discard(video_id)
        except KeyError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no failed video {video_id}") from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
