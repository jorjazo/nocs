"""Preview and star metrics on synthetic frames with known answers."""

import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from astropy.io import fits  # pyright: ignore[reportMissingTypeStubs]
from numpy.typing import NDArray

from nocs.imaging.pipeline import (
    PREVIEW_WIDTH,
    analyze,
    apply_mtf,
    measure_frame,
    measure_histogram,
    measure_stars,
    midtone_point,
    mtf_parameters,
    picture,
    quantization,
)

_fits: Any = fits  # untyped library; see nocs.imaging.pipeline

SIGMA = 2.0
GAUSSIAN_HFR = SIGMA * math.sqrt(2 * math.log(2))  # half the flux inside this radius


def star_field(
    width: int, height: int, stars: int, *, sigma: float = SIGMA, seed: int = 1
) -> NDArray[np.uint16]:
    rng = np.random.default_rng(seed)
    image = rng.normal(1000, 10, (height, width))
    yy, xx = np.mgrid[0:height, 0:width]
    margin = 20
    for _ in range(stars):
        x = rng.uniform(margin, width - margin)
        y = rng.uniform(margin, height - margin)
        flux = rng.uniform(2e4, 6e4)
        box = (slice(int(y) - 12, int(y) + 13), slice(int(x) - 12, int(x) + 13))
        r2 = (xx[box] - x) ** 2 + (yy[box] - y) ** 2
        image[box] += flux / (2 * math.pi * sigma**2) * np.exp(-r2 / (2 * sigma**2))
    return np.clip(image, 0, 65535).astype(np.uint16)


def write_fits(path: Path, data: NDArray[np.uint16] | NDArray[np.uint8], **header: str) -> str:
    hdu = _fits.PrimaryHDU(data)
    for key, value in header.items():
        hdu.header[key] = value
    hdu.writeto(path)
    return str(path)


def read_jpeg(path: str) -> NDArray[np.uint8]:
    image = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    assert image is not None
    return np.asarray(image, dtype=np.uint8)


def test_stars_count_and_hfr() -> None:
    count, hfr = measure_stars(star_field(800, 600, 25), binned=False)
    assert 22 <= count <= 25
    assert hfr == pytest.approx(GAUSSIAN_HFR, rel=0.15)


def test_binned_hfr_is_in_unbinned_pixels() -> None:
    count, hfr = measure_stars(star_field(800, 600, 25, sigma=3.0), binned=True)
    assert 20 <= count <= 25
    assert hfr == pytest.approx(3.0 * math.sqrt(2 * math.log(2)), rel=0.2)


def test_no_stars() -> None:
    rng = np.random.default_rng(2)
    flat = rng.normal(1000, 10, (300, 400)).astype(np.uint16)
    assert measure_stars(flat, binned=False) == (0, None)


def test_stars_alone_from_a_file(tmp_path: Path) -> None:
    """What autofocus measures: the stars, without a preview; Bayer frames are binned."""
    data = star_field(800, 600, 25)
    metrics = measure_frame(write_fits(tmp_path / "mono.fits", data))
    assert (metrics.stars, metrics.hfr) == measure_stars(data, binned=False)
    assert metrics.seconds >= 0
    assert list(tmp_path.iterdir()) == [tmp_path / "mono.fits"]
    color = measure_frame(write_fits(tmp_path / "color.fits", data, BAYERPAT="RGGB"))
    assert (color.stars, color.hfr) == measure_stars(data, binned=True)
    assert measure_frame(str(tmp_path / "mono.fits"), bayer="RGGB").hfr == color.hfr


def test_histogram_follows_the_data() -> None:
    rng = np.random.default_rng(3)
    sky = rng.normal(2000, 40, (400, 400))
    sky[::50, ::50] = 65535  # hot pixels: 0.16 % of the every-4th-pixel sample
    histogram = measure_histogram(np.clip(sky, 0, 65535).astype(np.uint16))
    assert histogram.maximum == 65535
    assert histogram.minimum < 2000
    # Hot pixels do not stretch the range: the sky keeps most of the bins.
    span = 256 * histogram.step
    assert histogram.start <= 2000 - 120
    assert 2000 + 120 <= histogram.start + span < 4000
    assert sum(count > 0 for count in histogram.counts) > 100


def test_histogram_bins_follow_quantization() -> None:
    # 12-bit data scaled to 16 bits: only multiples of 16 occur.
    rng = np.random.default_rng(4)
    raw = np.clip(rng.normal(300, 4, (400, 400)), 0, 4095).astype(np.uint16) * np.uint16(16)
    histogram = measure_histogram(raw)
    assert histogram.step % 16 == 0
    assert histogram.start % 16 == 0
    # No empty bins between values that occur (the core of the distribution).
    for i, count in enumerate(histogram.counts):
        low = histogram.start + i * histogram.step
        if 296 * 16 <= low < 304 * 16:
            assert count > 0


def test_histogram_of_an_empty_frame() -> None:
    histogram = measure_histogram(np.zeros((64, 64), dtype=np.uint16))
    assert (histogram.minimum, histogram.maximum) == (0, 0)
    assert histogram.counts[0] == sum(histogram.counts) == 16 * 16


def test_mono_preview(tmp_path: Path) -> None:
    source = write_fits(tmp_path / "frame.fits", star_field(2400, 1600, 30))
    result = analyze(source, str(tmp_path / "preview.jpg"))
    image = read_jpeg(result.preview)
    assert image.ndim == 2
    assert (result.width, result.height) == (PREVIEW_WIDTH, 1280) == image.shape[::-1]
    # Narrower when asked: a saved frame's image for the framing chart.
    small = analyze(source, str(tmp_path / "sky.jpg"), width=1024)
    assert (small.width, small.height) == (1024, round(1280 * 1024 / PREVIEW_WIDTH))
    assert not result.color
    assert result.stars >= 25  # 3.8 MP: measured at full resolution
    assert result.hfr == pytest.approx(GAUSSIAN_HFR, rel=0.15)
    histogram = result.histogram
    assert len(histogram.counts) == 256
    # Every 4th pixel each way; only the faintest and brightest 0.5 % may fall outside.
    assert 0.99 * 600 * 400 <= sum(histogram.counts) <= 600 * 400
    # The sky (1000 ± 10) spreads over the bins instead of filling one.
    assert histogram.start < 1000 - 30 < 1000 + 30 < histogram.start + 256 * histogram.step
    assert sum(count > 0 for count in histogram.counts) > 50
    assert histogram.minimum < 1000 < histogram.maximum
    # The whole 16-bit scale too, in 256 bins of 256 values: the sky is in bin 3.
    assert len(histogram.full) == 256
    assert sum(histogram.full) == 600 * 400
    assert histogram.full[1000 // 256] > 0.9 * 600 * 400
    assert (result.frame_width, result.frame_height) == (2400, 1600)
    # The stretch puts the background near 25 % grey.
    assert 40 < float(np.median(image)) < 90
    # Its parameters: black a little below the sky, mid grey above it.
    (only,) = result.stretch
    assert 0.9 * 1000 / 65535 < only.shadows < 1000 / 65535 < only.midtones < 1


def test_a_picture_is_the_whole_frame_stretched_as_its_preview(tmp_path: Path) -> None:
    source = write_fits(tmp_path / "frame.fits", star_field(2400, 1600, 30))
    size = picture(source, str(tmp_path / "picture.jpg"))
    image = read_jpeg(str(tmp_path / "picture.jpg"))
    assert size == (2400, 1600) == image.shape[::-1]
    assert 40 < float(np.median(image)) < 90  # the background near 25 % grey
    colour = write_fits(tmp_path / "colour.fits", star_field(800, 600, 10), BAYERPAT="RGGB")
    assert picture(colour, str(tmp_path / "colour.jpg")) == (800, 600)
    assert read_jpeg(str(tmp_path / "colour.jpg")).shape == (600, 800, 3)


def test_midtone_point_turns_mid_grey() -> None:
    data = np.array([0.0, 0.01, 0.02, 0.5], dtype=np.float32)
    shadows, midtones = mtf_parameters(data, 0.25)
    point = np.array([midtone_point(shadows, midtones)], dtype=np.float32)
    assert float(apply_mtf(point, shadows, midtones)[0]) == pytest.approx(0.5, abs=1e-4)


@pytest.mark.parametrize("size", [(1080, 1920), (2180, 3864), (3008, 3008)])
@pytest.mark.parametrize("sigma", [1, 2, 4])
def test_a_dark_sky_in_8_bits_keeps_its_red_and_blue(
    tmp_path: Path, size: tuple[int, int], sigma: float
) -> None:
    # Most of a channel sits on one value: its deviation is zero, or float error once
    # scaled down. The preview was all green, or blotches.
    rng = np.random.default_rng(5)
    sky = np.full(size, 262.0)  # 12-bit values
    sky[0::2, 0::2], sky[1::2, 1::2] = 258, 304
    values = np.rint(sky + rng.normal(0, sigma, sky.shape)).astype(np.uint16) >> 4
    source = write_fits(tmp_path / "sky.fits", values.astype(np.uint8), BAYERPAT="RGGB")
    preview = str(tmp_path / "sky.jpg")
    result = analyze(source, preview)
    assert all(0 < s.shadows < s.midtones < 0.2 for s in result.stretch)
    image = read_jpeg(preview)
    for channel in range(3):
        assert 30 < float(np.median(image[..., channel])) < 90
        assert float(np.mean(image[..., channel] < 2)) < 0.15
        assert float(np.mean(image[..., channel] > 200)) < 0.01


@pytest.mark.parametrize(("scale", "step"), [(256, 256), (16, 16), (1, 1)])
def test_the_step_of_the_values(scale: int, step: int) -> None:
    rng = np.random.default_rng(6)
    data = (rng.integers(10, 200, (256, 256)) * scale).astype(np.uint16)
    assert quantization(data) == step
    assert quantization(np.zeros((16, 16), dtype=np.uint16)) == 1
    assert quantization(np.full((16, 16), 5000, dtype=np.uint16)) == 256


def test_a_channel_of_one_value_is_stretched_too() -> None:
    flat = np.full((64, 64), 0.0625, dtype=np.float32)
    shadows, midtones = mtf_parameters(flat, 0.25)
    assert float(apply_mtf(flat, shadows, midtones)[0, 0]) == pytest.approx(0.25, abs=0.01)
    # Black stays black, and white white.
    for value in (0.0, 1.0):
        flat = np.full((64, 64), value, dtype=np.float32)
        assert float(apply_mtf(flat, *mtf_parameters(flat, 0.25))[0, 0]) == value


def test_color_preview_keeps_red_red(tmp_path: Path) -> None:
    # A neutral, noisy background with a red object in the middle of an RGGB mosaic.
    rng = np.random.default_rng(3)
    mosaic = rng.normal(1000, 20, (400, 600))
    red = np.zeros_like(mosaic, dtype=bool)
    red[0::2, 0::2] = True
    middle = np.zeros_like(red)
    middle[150:250, 250:350] = True
    mosaic[red & middle] += 20000
    source = write_fits(tmp_path / "color.fits", mosaic.astype(np.uint16), BAYERPAT="RGGB")
    result = analyze(source, str(tmp_path / "preview.jpg"))
    assert result.color
    bgr = read_jpeg(result.preview).astype(np.int32)
    blue, green, red_ = (float(np.median(bgr[170:230, 270:330, c])) for c in range(3))
    assert red_ > green + 100
    assert red_ > blue + 100
    # A stretch per channel, red first: all three see the same neutral sky.
    assert len(result.stretch) == 3
    for channel in result.stretch:
        assert channel.shadows < 1000 / 65535 < channel.midtones


def test_the_stretch_comes_red_first(tmp_path: Path) -> None:
    # A red-tinted sky on an RGGB mosaic: the red channel's stretch sits higher.
    rng = np.random.default_rng(4)
    mosaic = rng.normal(1000, 10, (400, 600))
    mosaic[0::2, 0::2] += 3000
    source = write_fits(tmp_path / "red.fits", mosaic.astype(np.uint16), BAYERPAT="RGGB")
    red, green, blue = analyze(source, str(tmp_path / "preview.jpg")).stretch
    assert red.shadows > green.shadows + 1000 / 65535
    assert red.shadows > blue.shadows + 1000 / 65535


def test_bayer_hint_when_the_header_has_none(tmp_path: Path) -> None:
    source = write_fits(tmp_path / "color.fits", np.full((100, 100), 500, dtype=np.uint16))
    assert analyze(source, str(tmp_path / "p.jpg"), bayer="RGGB").color
    with pytest.raises(ValueError, match="unsupported Bayer"):
        analyze(source, str(tmp_path / "p.jpg"), bayer="XYZW")


def test_bottom_up_frames_are_flipped(tmp_path: Path) -> None:
    data = np.full((200, 300), 1000, dtype=np.uint16)
    data[:20] = 60000  # bright band in the first rows of the file
    preview = tmp_path / "p.jpg"
    top_down = read_jpeg(analyze(write_fits(tmp_path / "a.fits", data), str(preview)).preview)
    assert top_down[:10].mean() > top_down[-10:].mean()
    source = write_fits(tmp_path / "b.fits", data, ROWORDER="BOTTOM-UP")
    bottom_up = read_jpeg(analyze(source, str(preview)).preview)
    assert bottom_up[-10:].mean() > bottom_up[:10].mean()
