"""The video stream's frames as previews: what the eye needs to aim, expose and focus.

Frames arrive raw (INDI's ``.stream`` BLOBs: the pixels, row by row, with no header),
8 or 16 bits, mono, Bayer or RGB. A preview shows them linear, as recorded, never
stretched: a planet's disc must look as bright as it is, and a saturated one must
show it. Each comes with a histogram, the share of saturated pixels and a sharpness
number for focusing by hand (see ``_sharpness``).

Everything here blocks (numpy, OpenCV): call it from a thread. OpenCV releases the GIL
in its heavy calls.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
from numpy.typing import NDArray

PREVIEW_WIDTH = 1600
"""Wider frames are scaled down for the preview (not for the numbers)."""
JPEG_QUALITY = 85
SHARPNESS_PIXELS = 2_000_000
"""Sharpness is measured on at most this many 2x2 cells (larger frames are scaled down)."""
SHARPNESS_SMOOTH = 2.0
"""Sigma, in 2x2 cells, of the blur that takes out each pixel's noise before the edges
are measured: on real planetary frames (0.5 ms at high gain) the noise is then a few
percent of the number, and a defocus still moves it."""
SHARPNESS_EDGE = 0.1
"""Of the object's brightness above the sky: where its edge is taken to begin."""
SHARPNESS_SIGNAL = 10.0
"""The object must stand this many times the pixel noise above the sky to be measured."""
SHARPNESS_TOP = 50
"""The object's brightness is where this many cells are brighter: a count, not a share
of the frame, so a small planet in a large region is still found."""
SHARPNESS_SCALE = 1000.0
"""Makes the number readable: from a few on the Sun's granulation to thousands on a
small, sharp planet."""
SATURATED = 0.98
"""Of the full scale: pixels at or above it count as saturated."""

# INDI's CFA type -> OpenCV code producing BGR. OpenCV names patterns by a different
# corner: an RGGB sensor is OpenCV's "BG".
_DEBAYER: dict[str, int] = {
    "RGGB": cv2.COLOR_BayerBG2BGR,
    "BGGR": cv2.COLOR_BayerRG2BGR,
    "GRBG": cv2.COLOR_BayerGB2BGR,
    "GBRG": cv2.COLOR_BayerGR2BGR,
}


class FrameError(ValueError):
    """The data does not fit the frame's size."""


@dataclass(frozen=True, slots=True)
class Rendered:
    jpeg: bytes
    width: int
    """Of the JPEG."""
    height: int
    frame_width: int
    """Of the frame as streamed."""
    frame_height: int
    depth: int
    """Bits per pixel of the frame: 8 or 16."""
    color: bool
    histogram: list[int]
    """256 bins of the brightest channel, 8-bit scale."""
    saturated: float
    """Share of the pixels (any channel) at the top of the scale, 0 to 1."""
    sharpness: float
    """Of this frame alone (see ``_sharpness``); 0 when nothing stands above the noise."""


def render(data: bytes, width: int, height: int, bayer: str | None) -> Rendered:
    """A preview of one raw frame of ``width`` by ``height`` pixels."""
    pixels = width * height
    if pixels <= 0 or len(data) % pixels:
        raise FrameError(f"{len(data)} bytes are no {width}x{height} frame")
    per_pixel = len(data) // pixels
    if per_pixel not in (1, 2, 3, 6):
        raise FrameError(f"{per_pixel} bytes per pixel")
    depth = 16 if per_pixel in (2, 6) else 8
    channels = 3 if per_pixel in (3, 6) else 1
    dtype = np.dtype("<u2") if depth == 16 else np.dtype(np.uint8)
    raw = np.frombuffer(data, dtype=dtype)
    frame = raw.reshape(height, width, channels) if channels == 3 else raw.reshape(height, width)
    full = 65535 if depth == 16 else 255
    saturated = float(np.count_nonzero(frame >= SATURATED * full)) / frame.size

    eight: NDArray[np.uint8] = (
        (frame >> 8).astype(np.uint8) if depth == 16 else frame.astype(np.uint8, copy=False)
    )
    code = _DEBAYER.get(bayer.upper()) if bayer and channels == 1 else None
    if code is not None and width >= 2 and height >= 2:
        image: NDArray[np.uint8] = np.asarray(cv2.cvtColor(eight, code), dtype=np.uint8)
    else:
        image = eight
    color = image.ndim == 3
    brightest = image.max(axis=2) if color else image
    histogram = np.bincount(brightest.ravel(), minlength=256)
    sharpness = _sharpness(_luminance(frame))

    shown = image
    if width > PREVIEW_WIDTH:
        size = (PREVIEW_WIDTH, max(1, round(height * PREVIEW_WIDTH / width)))
        shown = np.asarray(cv2.resize(image, size, interpolation=cv2.INTER_AREA), dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", shown, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise FrameError("JPEG encoding failed")
    return Rendered(
        encoded.tobytes(),
        shown.shape[1],
        shown.shape[0],
        width,
        height,
        depth,
        color,
        [int(c) for c in histogram],
        round(saturated, 6),
        sharpness,
    )


def _luminance(frame: NDArray[np.unsignedinteger]) -> NDArray[np.float32]:
    """The frame's brightness at its full depth, in 2x2 cells: a Bayer cell holds one
    pixel of each colour (no debayering to make up colour edges), and summing four
    pixels halves their noise."""
    pixels = frame.astype(np.float32)
    if pixels.ndim == 3:
        pixels = np.asarray(pixels.sum(axis=2), dtype=np.float32)
    height, width = pixels.shape
    even = pixels[: height - height % 2, : width - width % 2]
    return np.asarray(
        even[0::2, 0::2] + even[0::2, 1::2] + even[1::2, 0::2] + even[1::2, 1::2],
        dtype=np.float32,
    )


def _sharpness(image: NDArray[np.float32]) -> float:
    """How sharp the object in the frame is: the strength of its edges, measured where
    it stands above the sky, relative to its brightness.

    The variance of the whole frame's Laplacian, used before, measured mostly the noise
    of each pixel: at the short exposures and high gains of planets it hardly moved with
    focus, and it moved with exposure and gain. Here the noise is blurred away
    first, the sky is left out and the edges are divided by the object's brightness, so
    the number follows focus and stays about the same at another exposure or gain (while
    nothing saturates). It
    still depends on the object and its size: compare on the same target and region.
    """
    height, width = image.shape
    if width < 8 or height < 8:
        return 0.0
    if width * height > SHARPNESS_PIXELS:
        scale = (SHARPNESS_PIXELS / (width * height)) ** 0.5
        size = (max(8, round(width * scale)), max(8, round(height * scale)))
        image = np.asarray(cv2.resize(image, size, interpolation=cv2.INTER_AREA), np.float32)
    # Each pixel's noise, from neighbours' differences (smooth light cancels out). On a
    # quiet frame most differences are 0: their mean then gives it.
    steps = np.abs(np.diff(image, axis=1))
    noise = float(np.median(steps)) * 1.4826 / 2**0.5 or float(steps.mean()) * np.pi**0.5 / 2
    smooth = np.asarray(cv2.GaussianBlur(image, (0, 0), SHARPNESS_SMOOTH), np.float32)
    sky = float(np.percentile(smooth, 1))
    flat = smooth.ravel()
    rank = max(0, flat.size - SHARPNESS_TOP)
    top = float(np.partition(flat, rank)[rank]) - sky
    if top <= 0 or top < SHARPNESS_SIGNAL * noise:
        return 0.0
    lit = smooth > sky + SHARPNESS_EDGE * top
    level = float(smooth[lit].mean()) - sky
    gx = np.asarray(cv2.Sobel(smooth, cv2.CV_32F, 1, 0), np.float32)
    gy = np.asarray(cv2.Sobel(smooth, cv2.CV_32F, 0, 1), np.float32)
    edges = float((gx[lit] ** 2 + gy[lit] ** 2).mean())
    return round(SHARPNESS_SCALE * edges / level**2, 2)
