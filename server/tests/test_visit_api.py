# Starlette's TestClient is typed against `httpx2`; see test_api.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""The Visitors view's downloads and video: what a visitor gets, and in which words."""

import errno
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nocs.api.visit import visit_router
from nocs.imaging.pictures import NothingToShowError, Picture


class Pictures:
    def __init__(self, answer: Callable[[], Picture]) -> None:
        self.answer = answer

    async def frame(self) -> Picture:
        return self.answer()

    async def stack(self) -> Picture:
        return self.answer()


class Video:
    """The video service's previews: ``frames`` by number."""

    def __init__(self, frames: dict[int, bytes]) -> None:
        self.frames = frames
        self.paces: list[float] = []

    async def next_frame(self, after: int, pace: float = 0.0) -> tuple[int, bytes] | None:
        self.paces.append(pace)
        newer = [seq for seq in self.frames if seq > after]
        return (max(newer), self.frames[max(newer)]) if newer else None


def client(
    answer: Callable[[], Picture] = lambda: Picture(Path("x"), "x"), video: Video | None = None
) -> TestClient:
    app = FastAPI()
    pictures = Pictures(answer)
    frames = video or Video({})
    app.include_router(
        visit_router(lambda: pictures, lambda: frames)  # pyright: ignore[reportArgumentType]
    )
    return TestClient(app, raise_server_exceptions=False)


def raises(error: Exception) -> Callable[[], Picture]:
    def answer() -> Picture:
        raise error

    return answer


def test_a_picture_is_a_download(tmp_path: Path) -> None:
    jpeg = tmp_path / "stack-x.jpg"
    jpeg.write_bytes(b"jpeg")
    response = client(lambda: Picture(jpeg, "NOCS_M_42_20261121_030405.jpg")).get(
        "/api/visit/stack.jpg"
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert 'filename="NOCS_M_42_20261121_030405.jpg"' in response.headers["content-disposition"]
    assert response.content == b"jpeg"


@pytest.mark.parametrize(
    ("error", "code", "detail"),
    [
        (NothingToShowError("no stack yet"), 404, "no stack yet"),
        (OSError(errno.ENOSPC, "No space left", "/media/x/NOCS/a.fits"), 507, "the box is full"),
        (
            OSError(errno.EXDEV, "Invalid cross-device link", "/media/x/a.fits"),
            500,
            "the picture could not be made",
        ),
        (ValueError("JPEG encoding failed"), 500, "the picture could not be made"),
    ],
)
def test_what_went_wrong_says_no_path(error: Exception, code: int, detail: str) -> None:
    response = client(raises(error)).get("/api/visit/frame.jpg")
    assert response.status_code == code
    assert response.json()["detail"] == detail


def test_visitors_get_the_video_at_their_pace() -> None:
    video = Video({7: b"seven", 8: b"eight"})
    response = client(video=video).get("/api/visit/video", params={"after": 7})
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["x-frame"] == "8"
    assert response.content == b"eight"
    assert video.paces == [pytest.approx(1 / 3)]
