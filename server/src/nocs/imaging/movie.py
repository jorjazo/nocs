"""A timelapse's frames as the pictures of a video.

Each frame's own automatic stretch would make the video flicker: a satellite, or the
noise in the measure, moves it from one frame to the next. So the frames are gone
through twice: ``measure`` finds each one's stretch, ``smooth`` makes them change
slowly over the series, and ``picture`` stretches each frame with the smoothed one.

``measure`` and ``picture`` run in the imaging worker process, one frame at a time.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import cv2
import numpy as np
from numpy.typing import NDArray

from nocs.imaging import pipeline
from nocs.imaging.pipeline import Stretch

WIDTH = 1920
"""Pixels across, at most."""
QUALITY = 95
"""JPEG quality of the pictures handed to the encoder."""
SMOOTH = 10.0
"""Frames (sigma) over which the stretch changes: a third of a second at 30 fps."""
OUTLIERS = 5
"""Frames whose median stands for each, first: a flash or a plane does not count."""
FLOOR = 1 / 65535
"""The smallest level told apart, on the 0..1 scale."""

type Series = NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class Measured:
    width: int
    height: int
    stretch: tuple[Stretch, ...]
    """Per channel, in OpenCV's order (blue, green, red)."""


def measure(fits_path: str) -> Measured:
    """The size a frame has in the video, and the stretch it would get on its own."""
    image, step = _linear(fits_path)
    channels = image[..., np.newaxis] if image.ndim == 2 else image
    found: list[Stretch] = []
    for c in range(channels.shape[2]):
        sample = channels[::2, ::2, c] / np.float32(65535.0)
        shadows, midtones = pipeline.mtf_parameters(sample, step=step / 65535)
        found.append(Stretch(shadows, pipeline.midtone_point(shadows, midtones)))
    return Measured(int(image.shape[1]), int(image.shape[0]), tuple(found))


def picture(fits_path: str, stretch: tuple[Stretch, ...]) -> bytes:
    """A frame as a JPEG of the video's size, stretched as told."""
    image, _ = _linear(fits_path)
    channels = image[..., np.newaxis] if image.ndim == 2 else image
    if channels.shape[2] != len(stretch):
        raise ValueError(f"{channels.shape[2]} channels, not {len(stretch)}")
    out = np.empty(channels.shape, dtype=np.uint8)
    for c, s in enumerate(stretch):
        midtones = (s.midtones - s.shadows) / max(1.0 - s.shadows, 1e-6)
        data = channels[..., c] / np.float32(65535.0)
        out[..., c] = (pipeline.apply_mtf(data, s.shadows, midtones) * 255).astype(np.uint8)
    ok, encoded = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, QUALITY])
    if not ok:
        raise ValueError("JPEG encoding failed")
    return encoded.tobytes()


def smooth(series: Sequence[tuple[Stretch, ...]]) -> list[tuple[Stretch, ...]]:
    """The stretches of the frames, in order, changing slowly from each to the next.

    Levels are smoothed as logarithms: a twilight falls by the same factor every minute,
    a straight line there, which smoothing leaves alone. What is above the shadows is
    smoothed on its own: of a dark sky it is a few ADU on top of the camera's hundreds.
    """
    if not series:
        return []
    shadows = np.array([[s.shadows for s in frame] for frame in series], dtype=np.float64)
    points = np.array([[s.midtones for s in frame] for frame in series], dtype=np.float64)
    above = np.maximum(points - shadows, FLOOR / 100)
    low = np.maximum(np.exp(_slow(np.log(shadows + FLOOR))) - FLOOR, 0.0)
    mid = low + np.exp(_slow(np.log(above)))
    return [
        tuple(Stretch(float(s), float(m)) for s, m in zip(a, b, strict=True))
        for a, b in zip(low, mid, strict=True)
    ]


def _slow(values: Series) -> Series:
    """Each column of ``values`` without outliers, then under a Gaussian."""
    if len(values) < 3:
        return np.repeat(values.mean(axis=0, keepdims=True), len(values), axis=0)
    half = min(OUTLIERS // 2, (len(values) - 1) // 2)
    padded = np.pad(values, ((half, half), (0, 0)), mode="reflect", reflect_type="odd")
    windows = np.lib.stride_tricks.sliding_window_view(padded, 2 * half + 1, axis=0)
    typical = np.median(windows, axis=-1)
    reach = int(3 * SMOOTH)
    weights = np.exp(-0.5 * (np.arange(-reach, reach + 1) / SMOOTH) ** 2)
    weights /= weights.sum()
    # Past its ends the series goes on as it was going.
    padded = np.pad(typical, ((reach, reach), (0, 0)), mode="reflect", reflect_type="odd")
    slow = np.empty_like(values)
    for c in range(values.shape[1]):
        slow[:, c] = np.convolve(padded[:, c], weights, mode="valid")
    return slow


def _linear(fits_path: str) -> tuple[pipeline.Image, int]:
    """A frame's linear data at the video's size (even, as H.264 needs), colour if the
    camera's, and the step between its values."""
    data, bayer, bottom_up = pipeline.load(fits_path)
    image = pipeline.debayer(data, bayer)
    small = pipeline.downscale(image, WIDTH)
    if bottom_up:
        small = small[::-1]
    height, width = small.shape[0] // 2 * 2, small.shape[1] // 2 * 2
    if not height or not width:
        raise ValueError("the frame is too small for a video")
    return np.ascontiguousarray(small[:height, :width]), pipeline.quantization(data)
