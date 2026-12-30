"""From a FITS frame to a phone-sized preview and quality metrics (ADR 0012).

Runs in the imaging worker process, never on the event loop: everything here is
CPU-bound and blocking. Choices come from the Pi 5 spike: OpenCV for debayer,
downscale and JPEG; statistics on subsamples; ``sep`` on a 2x2-binned frame for
stars when it is large.
"""

from __future__ import annotations

import math
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import sep  # pyright: ignore[reportMissingTypeStubs]
from astropy.io import fits  # pyright: ignore[reportMissingTypeStubs]
from numpy.typing import NDArray

# astropy.io.fits and sep carry no usable type information. They are used only
# through these explicitly untyped handles, and every value taken from them is
# converted to a typed one at once.
_fits: Any = fits
_sep: Any = sep

PREVIEW_WIDTH = 1920
JPEG_QUALITY = 85
BIN_STARS_ABOVE = 4_000_000
"""Frames with more pixels than this are 2x2 binned for star detection."""
STAR_SIGMA = 5.0
"""Detection threshold, in the background's noise."""
FAINT_SIGMA = 3.5
FEW_STARS = 30
"""With fewer stars than this the frame is searched again down to ``FAINT_SIGMA``: a
C11's f/10 frames give twice as many around focus, and none inverted (no noise). Not
always: in a dense field the faintest blend with the others and raise the HFR."""
EDGE = 4
"""Pixels of the detection image at each edge where objects are cut short, or are the
sensor's own glow."""
WINDOW = 18
"""Pixels (even: whole Bayer cells) around an object that give its level."""
SINGLE_PIXEL = 0.2
"""The light in the 5x5 pixels around an object's brightest one, as a fraction of that
one's, under which it is a single pixel's. An ASI482MC's hot pixels have 0.15 at most;
a star of 0.4 px of HFR 0.4 or more, and one of 1 px through an Ha filter on a colour
sensor, whose neighbours see a tenth of it, 0.4."""
SIMULATORS = ("CCD Simulator", "Guide Simulator")
"""Cameras whose stars are single pixels: INDI's simulators draw them by the value at
each pixel's centre, under a pixel wide at short focal lengths."""
HISTOGRAM_BINS = 256
HISTOGRAM_TAIL = 0.005
"""Fraction of the data at each end (hot pixels, say) left out when choosing the range."""
HISTOGRAM_MARGIN = 0.3
"""Room at each side of the histogram's range, as a fraction of it."""
FULL_SCALE = 65536
"""Values on the 16-bit scale every frame is brought to (8-bit frames are scaled up)."""

# FITS BAYERPAT -> OpenCV code producing BGR. OpenCV names patterns by a different
# corner: an RGGB sensor is OpenCV's "BG".
_DEBAYER: dict[str, int] = {
    "RGGB": cv2.COLOR_BayerBG2BGR,
    "BGGR": cv2.COLOR_BayerRG2BGR,
    "GRBG": cv2.COLOR_BayerGB2BGR,
    "GBRG": cv2.COLOR_BayerGR2BGR,
}

type Mono16 = NDArray[np.uint16]
type Image = NDArray[np.float32]


@dataclass(frozen=True, slots=True)
class Histogram:
    """Counts of the linear data (sampled) in equal bins over where the data is."""

    counts: list[int]
    start: int
    """Value (ADU) at the lower edge of the first bin."""
    step: int
    """Values per bin: a whole multiple of the data's quantization (16 for a 12-bit camera)."""
    minimum: int
    maximum: int
    """Darkest and brightest sampled values, which may lie outside the bins."""
    full: list[int] = field(default_factory=list[int])
    """Counts in ``HISTOGRAM_BINS`` equal bins over the whole 16-bit scale (0..65535)."""


@dataclass(frozen=True, slots=True)
class Stretch:
    """How the automatic stretch mapped one channel of the preview: data at or below
    ``shadows`` turns black, and ``midtones`` (both on the 0..1 scale of the 16-bit
    data) turns mid grey; the brightest value stays white."""

    shadows: float
    midtones: float


@dataclass(frozen=True, slots=True)
class FrameAnalysis:
    preview: str
    """Path of the JPEG written."""
    width: int
    height: int
    color: bool
    stars: int
    hfr: float | None
    """Median half-flux radius in unbinned pixels; None without stars."""
    histogram: Histogram
    seconds: float
    """Processing time."""
    frame_width: int = 0
    frame_height: int = 0
    """The frame's own size in pixels (as binned), before the preview's downscale."""
    stretch: tuple[Stretch, ...] = ()
    """Per channel of the preview, red, green and blue for a colour frame."""


@dataclass(frozen=True, slots=True)
class StarMetrics:
    stars: int
    hfr: float | None
    """Median half-flux radius in unbinned pixels; None without stars."""
    seconds: float
    """Processing time."""


def warm_up() -> None:
    """Nothing to do: importing this module in the worker loads OpenCV, sep and astropy."""


def analyze(
    fits_path: str, preview_path: str, bayer: str | None = None, width: int = PREVIEW_WIDTH
) -> FrameAnalysis:
    """Write a stretched JPEG preview of a FITS frame, at most ``width`` pixels
    across, and measure its stars.

    ``bayer`` is used when the file does not say (``BAYERPAT``); no pattern at
    all means mono.
    """
    start = time.perf_counter()
    data, header_bayer, bottom_up = load(fits_path)
    pattern = (header_bayer or bayer or "").upper() or None
    if pattern is not None and pattern not in _DEBAYER:
        raise ValueError(f"unsupported Bayer pattern {pattern}")

    points = simulated(fits_path)
    histogram = measure_histogram(data)
    stars, hfr = measure_stars(
        data, binned=pattern is not None or data.size > BIN_STARS_ABOVE, points=points
    )

    image: NDArray[np.uint16] = (
        np.asarray(cv2.cvtColor(data, _DEBAYER[pattern]), dtype=np.uint16)
        if pattern is not None
        else data
    )
    stretches: list[Stretch] = []
    stretched = stretch(downscale(image, width), step=quantization(data), applied=stretches)
    if bottom_up:
        stretched = np.ascontiguousarray(stretched[::-1])
    write_jpeg(Path(preview_path), stretched)
    return FrameAnalysis(
        preview=preview_path,
        width=int(stretched.shape[1]),
        height=int(stretched.shape[0]),
        color=pattern is not None,
        stars=stars,
        hfr=hfr,
        histogram=histogram,
        seconds=round(time.perf_counter() - start, 3),
        frame_width=int(data.shape[1]),
        frame_height=int(data.shape[0]),
        # OpenCV's channels are blue, green, red.
        stretch=tuple(reversed(stretches)) if pattern is not None else tuple(stretches),
    )


def measure_frame(fits_path: str, bayer: str | None = None) -> StarMetrics:
    """Only the stars of a FITS frame, for workflows that need no preview (autofocus)."""
    start = time.perf_counter()
    data, header_bayer, _ = load(fits_path)
    color = bool(header_bayer or bayer)
    stars, hfr = measure_stars(
        data, binned=color or data.size > BIN_STARS_ABOVE, points=simulated(fits_path)
    )
    return StarMetrics(stars=stars, hfr=hfr, seconds=round(time.perf_counter() - start, 3))


def level(fits_path: str, bayer: str | None = None) -> float:
    """A flat's level: the median of the frame, or of its strongest Bayer channel, in
    ADU of the 16-bit scale (ADR 0036). Every fourth pixel of a channel is enough."""
    data, header_bayer, _ = load(fits_path)
    if header_bayer or bayer:
        channels = [data[y::2, x::2][::2, ::2] for y in (0, 1) for x in (0, 1)]
    else:
        channels = [data[::2, ::2]]
    return max(float(np.median(channel)) for channel in channels)


def picture(fits_path: str, jpeg_path: str, bayer: str | None = None) -> tuple[int, int]:
    """Write a frame as a stretched JPEG at its full size, as the preview stretches it
    (a visitor's download); its width and height. No stars are measured."""
    data, header_bayer, bottom_up = load(fits_path)
    image = debayer(data, header_bayer or bayer)
    stretched = stretch(image.astype(np.float32), step=quantization(data))
    if bottom_up:
        stretched = np.ascontiguousarray(stretched[::-1])
    write_jpeg(Path(jpeg_path), stretched)
    return int(stretched.shape[1]), int(stretched.shape[0])


def debayer(data: Mono16, pattern: str | None) -> NDArray[np.uint16]:
    """A colour sensor's frame as an image (blue, green, red); a mono one's as it is."""
    pattern = (pattern or "").upper()
    if not pattern:
        return data
    if pattern not in _DEBAYER:
        raise ValueError(f"unsupported Bayer pattern {pattern}")
    return np.asarray(cv2.cvtColor(data, _DEBAYER[pattern]), dtype=np.uint16)


def load(path: str) -> tuple[Mono16, str | None, bool]:
    """Pixels as 16-bit, the Bayer pattern if the header has one, and whether rows are bottom-up."""
    with _fits.open(path, memmap=False) as hdul:
        hdu = hdul[0]
        raw = np.asarray(hdu.data)
        bayer = str(hdu.header.get("BAYERPAT", "")).strip()
        row_order = str(hdu.header.get("ROWORDER", "TOP-DOWN")).strip().upper()
    if raw.ndim != 2:
        raise ValueError(f"expected a 2-D image, got shape {raw.shape}")
    # 8-bit frames are scaled to 16 bits so one code path handles every camera.
    if raw.dtype == np.uint8:
        data: Mono16 = raw.astype(np.uint16) * np.uint16(256)
    else:
        data = np.clip(raw, 0, 65535).astype(np.uint16)
    return data, bayer or None, row_order == "BOTTOM-UP"


def simulated(path: str) -> bool:
    """Whether one of INDI's simulators took a frame (``INSTRUME``)."""
    return str(_fits.getheader(path).get("INSTRUME", "")).strip() in SIMULATORS


def stretch(
    image: Image,
    target_background: float = 0.25,
    shadows_sigma: float = -2.8,
    *,
    step: int = 1,
    applied: list[Stretch] | None = None,
) -> NDArray[np.uint8]:
    """Automatic midtones-transfer stretch to 8 bits, each channel on its own.

    The usual "screen stretch": clip shadows a few MADs below the median and map
    the median to ``target_background``. Statistics come from a subsample. ``step``
    is the one of the frame's values (``quantization``), in 16-bit ADU. The
    parameters chosen for each channel, in the image's order, are appended to
    ``applied`` when given.
    """
    channels = image[..., np.newaxis] if image.ndim == 2 else image
    out = np.empty(channels.shape, dtype=np.uint8)
    for c in range(channels.shape[2]):
        data = channels[..., c] / np.float32(65535.0)
        shadows, midtones = mtf_parameters(
            data[::2, ::2], target_background, shadows_sigma, step / 65535
        )
        if applied is not None:
            applied.append(Stretch(shadows, midtone_point(shadows, midtones)))
        out[..., c] = (apply_mtf(data, shadows, midtones) * 255).astype(np.uint8)
    return out[..., 0] if image.ndim == 2 else out


def quantization(data: Mono16) -> int:
    """The step between the frame's values: 256 for 8 bits, 16 for 12, 1 for 16."""
    present = np.flatnonzero(np.bincount(data[::4, ::4].ravel()))
    # A frame of one value has no step of its own; 8 bits is the coarsest there is.
    return min(max(int(np.gcd.reduce(present)) if present.size else 1, 1), 256)


def mtf_parameters(
    sample: Image,
    target_background: float = 0.25,
    shadows_sigma: float = -2.8,
    step: float = 1 / 65535,
) -> tuple[float, float]:
    """Shadows clipping point and midtones balance (data normalised to 0..1) that put
    the median of ``sample`` (no NaNs) at ``target_background``."""
    median = float(np.median(sample))
    mad = float(np.median(np.abs(sample - median))) * 1.4826
    # Values ``step`` apart have at least the noise of the rounding, whatever the
    # deviation says: of a dark sky in 8 bits it is zero, or float error once scaled
    # down, and a channel stretched by it would lose its colour or turn into blotches.
    noise = max(mad, step / math.sqrt(12))
    shadows = min(max(median + shadows_sigma * noise, 0.0), 1.0)
    scale = max(1.0 - shadows, 1e-6)
    x = (median - shadows) / scale
    midtones = (
        x * (target_background - 1) / ((2 * target_background - 1) * x - target_background)
        if 0 < x < 1
        else 0.5
    )
    return shadows, midtones


def midtone_point(shadows: float, midtones: float) -> float:
    """The value (0..1) that ``apply_mtf`` with these parameters maps to mid grey."""
    return shadows + midtones * max(1.0 - shadows, 1e-6)


def apply_mtf(data: Image, shadows: float, midtones: float) -> Image:
    """The midtones transfer function on data normalised to 0..1, clipped to 0..1."""
    scale = max(1.0 - shadows, 1e-6)
    normalized = np.clip((data - shadows) / scale, 0.0, 1.0)
    mapped = (midtones - 1) * normalized / ((2 * midtones - 1) * normalized - midtones)
    return np.clip(mapped, 0.0, 1.0).astype(np.float32)


def measure_stars(data: Mono16, *, binned: bool, points: bool = False) -> tuple[int, float | None]:
    """Star count and median HFR in unbinned pixels.

    A 2x2 bin is cheaper on large frames, and turns a Bayer mosaic into luminance.
    What has a single pixel of the sensor is not a star (but with ``points``, for the
    simulators), nor is what touches the frame's edge: an uncooled ASI482MC's hot pixels,
    20 to 30 of them as bright as its stars at 2800 mm, gave an HFR of 0.9 px at every
    position of the focuser.
    """
    image = data.astype(np.float32)
    factor = 1
    if binned:
        h, w = image.shape[0] // 2 * 2, image.shape[1] // 2 * 2
        image = image[:h, :w].reshape(h // 2, 2, w // 2, 2).sum(axis=(1, 3), dtype=np.float32)
        factor = 2
    image = np.ascontiguousarray(image)

    background = _sep.Background(image)
    subtracted: Image = image - np.asarray(background.back(), dtype=np.float32)
    noise = float(background.globalrms)
    _sep.set_extract_pixstack(2_000_000)

    def find(sigma: float) -> Any:
        objects = _sep.extract(subtracted, sigma, err=noise, minarea=5)
        x, y = np.asarray(objects["x"]), np.asarray(objects["y"])
        height, width = subtracted.shape
        inside = (x >= EDGE) & (x < width - EDGE) & (y >= EDGE) & (y < height - EDGE)
        objects = objects[inside]
        if points:
            return objects
        # The peak of the smoothed image, so next to a hot pixel at worst.
        rows = np.asarray(objects["ycpeak"], dtype=np.intp) * factor
        columns = np.asarray(objects["xcpeak"], dtype=np.intp) * factor
        return objects[~single_pixels(data, rows, columns, factor)]

    objects = find(STAR_SIGMA)
    if len(objects) < FEW_STARS:
        objects = find(FAINT_SIGMA)
    count = len(objects)
    if count == 0:
        return 0, None
    radii, _ = _sep.flux_radius(
        subtracted, objects["x"], objects["y"], 6.0 * objects["a"], 0.5, subpix=5
    )
    values = np.asarray(radii, dtype=np.float64)
    values = values[np.isfinite(values) & (values > 0)]
    if values.size == 0:
        return count, None
    return count, round(float(np.median(values)) * factor, 3)


def single_pixels(
    data: Mono16, rows: NDArray[np.intp], columns: NDArray[np.intp], factor: int
) -> NDArray[np.bool_]:
    """Which of the objects peaking at ``rows`` and ``columns`` (of ``data``, which was
    binned by ``factor`` to find them) are one pixel of the sensor: hot, or hit by a
    cosmic ray.

    The optics and the air spread a star's light, however sharp, over the pixels around;
    a hot pixel's have none of it. All 24 around count, not only the nearest: those are
    of other Bayer colours, which see little of a narrowband filter's light. Levels are
    taken over the surroundings, each Bayer colour's own.
    """
    height, width = data.shape
    found = np.zeros(rows.size, dtype=np.bool_)
    if height < WINDOW + 2 or width < WINDOW + 2:
        return found
    offsets = np.arange(WINDOW)
    reach = np.arange(-factor, 2 * factor)
    around = np.arange(-2, 3)
    for start in range(0, rows.size, 4096):
        row, column = rows[start : start + 4096], columns[start : start + 4096]
        # An even corner: every window has the colours in the same places.
        top = np.clip(row - WINDOW // 2, 0, height - WINDOW) // 2 * 2
        left = np.clip(column - WINDOW // 2, 0, width - WINDOW) // 2 * 2
        windows = data[
            (top[:, None] + offsets)[:, :, None], (left[:, None] + offsets)[:, None, :]
        ].astype(np.float32)
        for dy in (0, 1):
            for dx in (0, 1):
                part = windows[:, dy::2, dx::2]
                part -= np.median(part, axis=(1, 2), keepdims=True)
        # The brightest pixel around the peak: the bin's own and its neighbours'.
        at = np.arange(row.size)[:, None, None]
        near = np.full_like(windows, -np.inf)
        ys = np.clip((row - top)[:, None] + reach, 2, WINDOW - 3)[:, :, None]
        xs = np.clip((column - left)[:, None] + reach, 2, WINDOW - 3)[:, None, :]
        near[at, ys, xs] = windows[at, ys, xs]
        brightest = near.reshape(row.size, -1).argmax(axis=1)
        y, x = brightest // WINDOW, brightest % WINDOW
        five = windows[at, (y[:, None] + around)[:, :, None], (x[:, None] + around)[:, None, :]]
        peak = five[:, 2, 2]
        spread = five.sum(axis=(1, 2)) - peak
        found[start : start + 4096] = spread < SINGLE_PIXEL * peak
    return found


def measure_histogram(data: Mono16) -> Histogram:
    """Bins over the data's range rather than the whole 16-bit one.

    A sky fills a few hundred ADU of 65536: equal bins over the full range would
    put it all in one or two. The range runs from the 0.5 % to the 99.5 % point
    with a margin at each side, so hot pixels and saturated stars do not stretch
    it; bins are a whole number of quantization steps wide, so scaled 12- and
    14-bit data has no empty bins between its values.
    """
    per_value = np.bincount(data[::4, ::4].ravel(), minlength=65536)
    present = np.flatnonzero(per_value)
    if present.size == 0:  # an empty frame
        return Histogram([0] * HISTOGRAM_BINS, 0, 1, 0, 0, [0] * HISTOGRAM_BINS)
    minimum, maximum = int(present[0]), int(present[-1])
    step = int(np.gcd.reduce(present)) if maximum > 0 else 1
    cumulative = np.cumsum(per_value)
    total = int(cumulative[-1])
    low = int(np.searchsorted(cumulative, total * HISTOGRAM_TAIL, side="right"))
    high = int(np.searchsorted(cumulative, total * (1 - HISTOGRAM_TAIL)))
    margin = (high - low + 1) * HISTOGRAM_MARGIN
    start = max(0.0, low - margin)
    end = min(65536.0, high + 1 + margin)
    width = max(step, math.ceil((end - start) / HISTOGRAM_BINS / step) * step)
    first = int(start) // step * step
    first = max(0, min(first, 65536 - width * HISTOGRAM_BINS))
    window = np.zeros(width * HISTOGRAM_BINS, dtype=np.int64)
    available = per_value[first : first + window.size]
    window[: available.size] = available
    counts = window.reshape(HISTOGRAM_BINS, width).sum(axis=1)
    full = per_value[:FULL_SCALE].reshape(HISTOGRAM_BINS, -1).sum(axis=1)
    return Histogram(
        [int(c) for c in counts], first, width, minimum, maximum, [int(c) for c in full]
    )


def downscale(image: NDArray[np.uint16], most: int = PREVIEW_WIDTH) -> Image:
    """``image`` at most ``most`` pixels across."""
    height, width = image.shape[:2]
    pixels = image.astype(np.float32)
    if width <= most:
        return pixels
    size = (most, max(1, round(height * most / width)))
    return np.asarray(cv2.resize(pixels, size, interpolation=cv2.INTER_AREA), dtype=np.float32)


def write_jpeg(path: Path, image: NDArray[np.uint8]) -> None:
    """Write a JPEG atomically (a reader never sees half a file)."""
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise ValueError("JPEG encoding failed")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encoded.tobytes())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
