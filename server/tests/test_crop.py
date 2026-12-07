"""Crops of the main camera's sensor: sizes, which a sensor offers, and when it reads one."""

from nocs.devices.camera import Region, SensorInfo
from nocs.devices.crop import Crop, crop_region, crops, reads

ASI6200 = SensorInfo(9576, 6388, 3.76, 3.76, 16)
ASI2600 = SensorInfo(6248, 4176, 3.76, 3.76, 16)
ASI533 = SensorInfo(3008, 3008, 3.76, 3.76, 14)
ASI120 = SensorInfo(1280, 960, 3.75, 3.75, 12)


def test_an_aps_c_crop_of_a_full_frame_sensor_is_centred() -> None:
    region = crop_region(Crop.APS_C, ASI6200)
    # An ASI2600's sensor, in the middle of the ASI6200's.
    assert region == Region(1664, 1106, 6248, 4176)


def test_crops_fit_zwo_rules() -> None:
    for _, region in crops(ASI6200):
        assert (region.width % 8, region.height % 2, region.x % 2, region.y % 2) == (0, 0, 0, 0)
        assert region.x + region.width <= ASI6200.width
        assert region.y + region.height <= ASI6200.height


def test_a_sensor_offers_the_formats_smaller_than_itself() -> None:
    assert [c for c, _ in crops(ASI6200)] == [
        Crop.FULL,
        Crop.APS_C,
        Crop.FOUR_THIRDS,
        Crop.ONE_INCH,
        Crop.TWO_THIRDS_INCH,
        Crop.HALF_INCH,
    ]
    # Its own format is the whole sensor: an ASI6200 has no full frame crop, an ASI2600
    # no APS-C one.
    assert Crop.APS_C not in dict(crops(ASI2600))
    # Square: 1" is wider than it.
    assert [c for c, _ in crops(ASI533)] == [Crop.FULL, Crop.TWO_THIRDS_INCH, Crop.HALF_INCH]
    assert [c for c, _ in crops(ASI120)] == [Crop.FULL]


def test_no_crops_without_a_pixel_size() -> None:
    assert crops(SensorInfo(6248, 4176, 0, 0, 16)) == [(Crop.FULL, Region(0, 0, 6248, 4176))]


def test_the_whole_sensor_is_read_as_the_driver_trims_it_binned() -> None:
    whole = Region(0, 0, 6248, 4176)
    assert reads(whole, whole, 1)
    # ZWO's driver at bin 2: a binned width a multiple of 8.
    assert reads(Region(0, 0, 6240, 4176), whole, 2)
    assert not reads(Region(0, 0, 6240, 4176), whole, 1)
    assert not reads(Region(100, 200, 640, 480), whole, 1)
    crop = Region(1664, 1106, 6248, 4176)  # read as 554, 368, 2080 x 1392 at bin 3
    assert reads(Region(1662, 1104, 6240, 4176), crop, 3)


def test_the_simulators_sensor_offers_a_half_inch_crop() -> None:
    # The integration tests crop the CCD simulator's 1280x1024 sensor of 5.2 µm.
    simulator = SensorInfo(1280, 1024, 5.2, 5.2, 16)
    assert crops(simulator) == [
        (Crop.FULL, Region(0, 0, 1280, 1024)),
        (Crop.HALF_INCH, Region(28, 50, 1224, 922)),
    ]
