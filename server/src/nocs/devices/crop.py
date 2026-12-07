"""Crops of the main camera's sensor: the region it reads out for every exposure.

A large sensor (an ASI6200's 9576x6388) can be read as a smaller one of a common
format, centred: smaller files, faster downloads and analysis, and the field of the
camera it stands for. Sizes come from the format's millimetres over the sensor's
pixel size, fitted to what ZWO's driver reads (a width a multiple of 8, an even
height, even coordinates, so a colour sensor keeps its Bayer pattern).
"""

from __future__ import annotations

from enum import StrEnum

from nocs.devices.camera import Region, SensorInfo


class Crop(StrEnum):
    FULL = "full"
    """The whole sensor."""
    FULL_FRAME = "full_frame"
    APS_C = "aps_c"
    FOUR_THIRDS = "four_thirds"
    ONE_INCH = "one_inch"
    TWO_THIRDS_INCH = "two_thirds_inch"
    HALF_INCH = "half_inch"


FORMATS: dict[Crop, tuple[float, float]] = {
    Crop.FULL_FRAME: (36.0, 24.0),
    Crop.APS_C: (23.5, 15.7),
    Crop.FOUR_THIRDS: (17.3, 13.0),
    Crop.ONE_INCH: (13.2, 8.8),
    Crop.TWO_THIRDS_INCH: (8.8, 6.6),
    Crop.HALF_INCH: (6.4, 4.8),
}
"""Each format's width and height in millimetres, largest first."""

MAX_SHARE = 0.9
"""A crop covers at most this share of the sensor's area: one about as large is the
sensor itself (the whole of an ASI2600 is an APS-C)."""


def whole(sensor: SensorInfo) -> Region:
    return Region(0, 0, sensor.width, sensor.height)


def crop_region(crop: Crop, sensor: SensorInfo) -> Region | None:
    """The centred region of ``crop`` on ``sensor``; ``None`` when the format does not
    fit in the sensor, is about as large as it (an ASI6200 is a full frame already), or
    the pixel size is unknown. The whole sensor for ``Crop.FULL``."""
    if crop is Crop.FULL:
        return whole(sensor)
    if sensor.pixel_size_x <= 0 or sensor.pixel_size_y <= 0:
        return None
    millimetres = FORMATS[crop]
    width = round(millimetres[0] * 1000 / sensor.pixel_size_x) // 8 * 8
    height = round(millimetres[1] * 1000 / sensor.pixel_size_y) // 2 * 2
    if width > sensor.width or height > sensor.height or width < 8 or height < 2:
        return None
    if width * height > MAX_SHARE * sensor.width * sensor.height:
        return None
    x = (sensor.width - width) // 4 * 2
    y = (sensor.height - height) // 4 * 2
    return Region(x, y, width, height)


def crops(sensor: SensorInfo) -> list[tuple[Crop, Region]]:
    """The crops ``sensor`` offers, the whole of it first."""
    found = [(crop, crop_region(crop, sensor)) for crop in Crop]
    return [(crop, region) for crop, region in found if region is not None]


def reads(current: Region, wanted: Region, binning: int) -> bool:
    """Whether the camera reading ``current`` reads ``wanted``, as the driver fits it
    to a binning: ZWO's makes the binned width a multiple of 8 and the binned height
    even, and reports the region back in unbinned pixels (a 6248 px sensor is 6240 at
    bin 2). Sending ``wanted`` again would only be trimmed the same way."""
    step = max(1, binning)
    return (
        0 <= wanted.x - current.x < step
        and 0 <= wanted.y - current.y < step
        and 0 <= wanted.width - current.width < 8 * step
        and 0 <= wanted.height - current.height < 2 * step
    )
