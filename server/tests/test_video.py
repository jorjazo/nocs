"""The Video view's pieces that need no camera: previews, SER files, regions, names."""

import itertools
import struct
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import anyio
import cv2
import numpy as np
import pytest

from nocs.devices.camera import Region
from nocs.video.frames import FrameError, render
from nocs.video.ser import HEADER, frames_written, read_header
from nocs.video.service import VideoService, fit_region, recorded_seconds, recording_name


def disc(width: int, height: int, blur: int = 0, peak: int = 200) -> np.ndarray:
    """A bright disc with stripes on a dark sky, as a planet looks."""
    image = np.full((height, width), 10, np.uint8)
    cv2.circle(image, (width // 2, height // 2), min(width, height) // 4, peak, -1)
    image[::6, :] = np.minimum(image[::6, :], 120)
    if blur:
        image = cv2.GaussianBlur(image, (0, 0), blur)
    return image


def test_a_mono_frame_is_shown_as_it_is() -> None:
    frame = disc(320, 240)
    shown = render(frame.tobytes(), 320, 240, None)
    assert (shown.width, shown.height, shown.frame_width, shown.frame_height) == (
        320,
        240,
        320,
        240,
    )
    assert shown.depth == 8
    assert not shown.color
    assert len(shown.histogram) == 256
    assert sum(shown.histogram) == 320 * 240
    assert shown.histogram[10] > 0
    assert shown.saturated == 0
    decoded = np.asarray(
        cv2.imdecode(np.frombuffer(shown.jpeg, np.uint8), cv2.IMREAD_GRAYSCALE), np.uint8
    )
    # Linear, never stretched: the sky stays dark and the disc as bright as it is.
    assert decoded[0, 0] < 20
    assert abs(int(decoded[121, 160]) - 200) < 10


def test_sixteen_bits_and_saturation() -> None:
    frame = disc(64, 48).astype("<u2") * 256
    frame[:4, :8] = 65535
    shown = render(frame.tobytes(), 64, 48, None)
    assert shown.depth == 16
    assert shown.saturated == pytest.approx(32 / (64 * 48), abs=1e-6)


def test_a_bayer_frame_is_debayered() -> None:
    frame = disc(64, 48)
    shown = render(frame.tobytes(), 64, 48, "RGGB")
    assert shown.color
    assert (shown.width, shown.height) == (64, 48)


def test_wide_frames_are_scaled_down_for_the_preview() -> None:
    shown = render(disc(3200, 200).tobytes(), 3200, 200, None)
    assert (shown.width, shown.height) == (1600, 100)
    assert (shown.frame_width, shown.frame_height) == (3200, 200)


def planet(blur: float, *, peak: float = 120, noise: float = 6, seed: int = 0) -> np.ndarray:
    """A disc with rings on the sky, as a short exposure at high gain shows it: each
    pixel's noise as large as on real frames of Saturn (0.5 ms, gain 600)."""
    image = np.zeros((240, 320), np.float32)
    cv2.ellipse(image, (160, 120), (90, 14), 30, 0, 360, 0.5, -1)
    cv2.circle(image, (160, 120), 36, 1.0, -1)
    if blur:
        image = cv2.GaussianBlur(image, (0, 0), blur)
    rng = np.random.default_rng(seed)
    image = 12 + peak * image + rng.normal(0, noise, image.shape)
    return np.clip(np.round(image), 0, 255).astype(np.uint8)


def sharpness(frame: np.ndarray, bayer: str | None = None) -> float:
    height, width = frame.shape
    return render(frame.tobytes(), width, height, bayer).sharpness


def test_sharpness_follows_focus_through_the_noise() -> None:
    # The variance of the whole frame's Laplacian, used before, stayed the same from a
    # blur of 2 px to one of 8: it measured the noise.
    values = [sharpness(planet(blur, seed=blur)) for blur in (0, 2, 4, 6, 8)]
    assert all(a > 1.05 * b for a, b in itertools.pairwise(values)), values


def test_sharpness_hardly_changes_with_exposure_and_gain() -> None:
    bright = sharpness(planet(2, peak=200, noise=3))
    faint = sharpness(planet(2, peak=60, noise=6))
    assert faint == pytest.approx(bright, rel=0.1)
    sixteen = (planet(2).astype("<u2") * 256 + 77).astype("<u2")
    assert sharpness(sixteen) == pytest.approx(sharpness(planet(2)), rel=0.05)


def test_sharpness_of_a_bayer_frame() -> None:
    # Its 2x2 cells hold one pixel of each colour: the same as a mono frame, even when
    # the colours differ.
    frame = planet(2)
    tinted = frame.astype(np.float32)
    tinted[0::2, 0::2] *= 0.6
    tinted[1::2, 1::2] *= 0.4
    tinted = tinted.astype(np.uint8)
    assert sharpness(tinted, "RGGB") == pytest.approx(sharpness(frame), rel=0.1)


def test_no_sharpness_without_an_object() -> None:
    rng = np.random.default_rng(0)
    sky = np.clip(12 + rng.normal(0, 6, (240, 320)), 0, 255).astype(np.uint8)
    assert sharpness(sky) == 0
    assert sharpness(np.zeros((240, 320), np.uint8)) == 0
    assert sharpness(np.zeros((6, 6), np.uint8)) == 0
    # A dark frame with less than an ADU of noise: most neighbours equal.
    for spread in (0.2, 0.3, 0.5):
        quiet = np.clip(np.round(3 + rng.normal(0, spread, (240, 320))), 0, 255)
        assert sharpness(quiet.astype(np.uint8)) == 0, spread


def test_sharpness_of_a_small_planet_in_a_large_region() -> None:
    # Saturn in a 1600x1100 region: a few hundred of its 1.76 million pixels.
    rng = np.random.default_rng(0)
    large = np.clip(12 + rng.normal(0, 6, (1100, 1600)), 0, 255).astype(np.uint8)
    values: list[float] = []
    for blur in (0, 2, 4):
        frame = large.copy()
        small = np.zeros((60, 60), np.float32)
        cv2.circle(small, (30, 30), 10, 1.0, -1)
        if blur:
            small = cv2.GaussianBlur(small, (0, 0), blur)
        frame[500:560, 700:760] = np.clip(frame[500:560, 700:760] + 120 * small, 0, 255)
        values.append(sharpness(frame))
    assert all(a > 1.05 * b > 0 for a, b in itertools.pairwise(values)), values


def test_the_sharpness_shown_is_the_last_seconds_mean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    none = cast(Any, None)
    video = VideoService(none, none, none, none, none, none, tmp_path)
    preview = render(planet(2).tobytes(), 320, 240, None)
    clock = [100.0]
    monkeypatch.setattr("nocs.video.service.time.monotonic", lambda: clock[0])
    for value in (10.0, 20.0, 30.0, 60.0):
        video._show(replace(preview, sharpness=value))  # pyright: ignore[reportPrivateUsage]
        clock[0] += 0.4
    latest = replace(preview, sharpness=60.0)
    # The first is more than a second older than the last: 30 and 20 are kept.
    assert video._sharpness_now(latest) == pytest.approx((20 + 30 + 60) / 3, abs=0.1)  # pyright: ignore[reportPrivateUsage]


def test_data_that_does_not_fit_the_frame() -> None:
    with pytest.raises(FrameError):
        render(bytes(100), 320, 240, None)
    with pytest.raises(FrameError):
        render(bytes(320 * 240 * 4), 320, 240, None)


def write_ser(path: Path, width: int, height: int, frames: int, *, times: bool) -> None:
    header = struct.pack("<14s7i", b"INDI-RECORDER", 0, 8, 0, width, height, 8, frames)
    header += bytes(HEADER - len(header))
    data = bytes(width * height * frames)
    trailer = b""
    if times:
        start = 638_000_000_000_000_000
        trailer = b"".join(struct.pack("<q", start + i * 100_000) for i in range(frames))
    path.write_bytes(header + data + trailer)


def test_ser_header_and_duration(tmp_path: Path) -> None:
    path = tmp_path / "a.ser"
    write_ser(path, 64, 48, 50, times=True)
    header = read_header(path)
    assert (header.width, header.height, header.depth, header.color, header.frames) == (
        64,
        48,
        8,
        "RGGB",
        50,
    )
    assert frames_written(path, header) == 50
    # 10 ms apart: 50 frames span 0.49 s, i.e. 0.5 s of recording.
    assert recorded_seconds(path, header) == pytest.approx(0.5)
    write_ser(path, 64, 48, 50, times=False)
    assert recorded_seconds(path, read_header(path)) is None


def test_regions_follow_the_cameras_rules() -> None:
    assert fit_region(Region(101, 51, 641, 481), 6248, 4176) == Region(100, 50, 640, 480)
    # Inside the sensor, whatever was asked.
    assert fit_region(Region(6000, 4000, 640, 480), 6248, 4176) == Region(5608, 3696, 640, 480)
    assert fit_region(Region(0, 0, 9000, 9000), 1280, 1024) == Region(0, 0, 1280, 1024)


def test_recording_names_keep_clear_of_indi_placeholders() -> None:
    when = datetime(2026, 11, 21, 21, 30, tzinfo=UTC)
    name = recording_name(when, "M_T_ 42", 0.005, 300)
    assert name == "20261121-213000-M-T-42-5ms-g300"
    assert recording_name(when, None, 0.0125, None) == "20261121-213000-12.5ms"


async def test_visitors_get_previews_a_pace_apart(tmp_path: Path) -> None:
    # A source at 5 previews a second: a pace of a third of a second must not let
    # through one made before it was due (which would give the visitor all five).
    none = cast(Any, None)
    video = VideoService(none, none, none, none, none, none, tmp_path)
    preview = render(bytes(64 * 48), 64, 48, None)
    sent: list[float] = []

    async def source() -> None:
        for _ in range(13):
            video._show(preview)  # pyright: ignore[reportPrivateUsage]
            await anyio.sleep(0.2)

    async def visitor() -> None:
        seq = 0
        with anyio.move_on_after(2.4):
            while True:
                found = await video.next_frame(seq, pace=1 / 3)
                assert found is not None
                seq = found[0]
                sent.append(time.monotonic())

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(source)
        tasks.start_soon(visitor)
    gaps = [b - a for a, b in itertools.pairwise(sent)]
    assert len(sent) >= 4
    assert min(gaps) > 1 / 3 - 0.02
