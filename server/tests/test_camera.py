"""Camera facade: vendor-specific controls, regions, images on a separate connection."""

import asyncio
from collections.abc import Mapping

import pytest
from fakes import FakeClient, number_property, switch_property

from nocs.devices import Camera, DeviceError, DeviceUnresponsive
from nocs.devices import base as devices_base
from nocs.devices.camera import Region
from nocs.indi import Permission, Property, PropertyState, PropertyType
from nocs.indi.properties import BlobElement, NumberElement, TextElement
from nocs.video.service import _Restore  # pyright: ignore[reportPrivateUsage]


def camera_client(name: str = "Cam") -> FakeClient:
    client = FakeClient()
    client.define(
        number_property(
            name,
            "CCD_INFO",
            CCD_MAX_X=6248,
            CCD_MAX_Y=4176,
            CCD_PIXEL_SIZE_X=3.76,
            CCD_PIXEL_SIZE_Y=3.76,
            CCD_BITSPERPIXEL=16,
        )
    )
    client.define(number_property(name, "CCD_EXPOSURE", CCD_EXPOSURE_VALUE=0))
    client.define(number_property(name, "CCD_FRAME", X=0, Y=0, WIDTH=6248, HEIGHT=4176))
    client.define(
        switch_property(
            name,
            "CCD_FRAME_TYPE",
            FRAME_LIGHT=True,
            FRAME_BIAS=False,
            FRAME_DARK=False,
            FRAME_FLAT=False,
        )
    )
    blob = Property(name, "CCD1", PropertyType.BLOB)
    blob.elements["CCD1"] = BlobElement("CCD1", "Image")
    client.define(blob)
    return client


def asi_controls(name: str = "Cam") -> Property:
    prop = Property(name, "CCD_CONTROLS", PropertyType.NUMBER, state=PropertyState.IDLE)
    prop.elements["Gain"] = NumberElement("Gain", "Gain", 200, min=-25, max=700)
    prop.elements["Offset"] = NumberElement("Offset", "Offset", 1, min=0, max=240)
    prop.elements["WB_R"] = NumberElement("WB_R", "WB_R", 52, min=1, max=99)
    return prop


def acknowledge(client: FakeClient) -> None:
    """Drivers answer every command with Ok and the new values."""

    def respond(device: str, name: str, values: Mapping[str, str | float | bool]) -> None:
        text = {k: str(v) for k, v in values.items()}
        asyncio.get_running_loop().call_soon(client.update, device, name, PropertyState.OK, text)

    client.responder = respond


async def test_zwo_gain_and_offset_live_in_ccd_controls() -> None:
    client = camera_client()
    client.define(asi_controls())
    acknowledge(client)
    camera = Camera(client, "Cam")
    assert (camera.gain, camera.offset) == (200, 1)
    range_ = camera.gain_range
    assert range_ is not None
    assert (range_.min, range_.max) == (-25, 700)
    await camera.set_gain(300)
    await camera.set_offset(50)
    assert client.sent == [
        ("Cam", "CCD_CONTROLS", {"Gain": 300}),
        ("Cam", "CCD_CONTROLS", {"Offset": 50}),
    ]
    assert (camera.gain, camera.offset) == (300, 50)
    with pytest.raises(ValueError, match=r"outside -25\.\.700"):
        await camera.set_gain(701)


async def test_simulator_gain_and_offset_have_their_own_properties() -> None:
    client = camera_client()
    client.define(number_property("Cam", "CCD_GAIN", GAIN=90))
    client.define(number_property("Cam", "CCD_OFFSET", OFFSET=0))
    acknowledge(client)
    camera = Camera(client, "Cam")
    await camera.set_gain(120)
    assert client.sent == [("Cam", "CCD_GAIN", {"GAIN": 120})]
    assert camera.gain == 120


async def test_camera_without_gain() -> None:
    camera = Camera(camera_client(), "Cam")
    assert camera.gain is None
    assert camera.gain_range is None
    with pytest.raises(DeviceError, match="no gain control"):
        await camera.set_gain(100)


async def test_region() -> None:
    client = camera_client()
    acknowledge(client)
    camera = Camera(client, "Cam")
    assert camera.region == Region(0, 0, 6248, 4176)
    await camera.set_region(Region(100, 200, 640, 480))
    assert camera.region == Region(100, 200, 640, 480)
    await camera.set_region(None)
    assert camera.region == Region(0, 0, 6248, 4176)
    with pytest.raises(ValueError, match="outside the 6248x4176 sensor"):
        await camera.set_region(Region(6000, 0, 640, 480))


def test_bayer_pattern() -> None:
    client = camera_client()
    camera = Camera(client, "Cam")
    assert camera.bayer_pattern is None
    cfa = Property("Cam", "CCD_CFA", PropertyType.TEXT)
    cfa.elements["CFA_TYPE"] = TextElement("CFA_TYPE", "Type", "RGGB")
    client.define(cfa)
    assert camera.bayer_pattern == "RGGB"


def test_only_a_settable_temperature_means_a_cooler() -> None:
    client = camera_client()
    camera = Camera(client, "Cam")
    assert not camera.can_cool
    # An uncooled ZWO camera (the ASI220MM guide sensor) reports its temperature read-only.
    temperature = number_property("Cam", "CCD_TEMPERATURE", CCD_TEMPERATURE_VALUE=24.5)
    client.define(temperature)
    assert camera.temperature == 24.5
    assert not camera.can_cool
    temperature.perm = Permission.READ_WRITE
    assert camera.can_cool


async def test_images_arrive_on_their_own_connection() -> None:
    control, images = camera_client(), camera_client()
    camera = Camera(control, "Cam", images)

    def respond(device: str, name: str, values: Mapping[str, str | float | bool]) -> None:
        if name == "CCD_EXPOSURE":
            asyncio.get_running_loop().call_later(
                0.01, images.deliver_blob, "Cam", "CCD1", b"SIMPLE  =   T"
            )

    control.responder = respond
    frame = await camera.expose(0.5)
    assert (frame.data, frame.format, frame.exposure) == (b"SIMPLE  =   T", ".fits", 0.5)
    # Nothing enabled BLOBs on the control connection, and the image is not kept around.
    assert [name for _, name, _ in control.sent] == ["CCD_EXPOSURE"]
    blob = images.get_property("Cam", "CCD1")
    assert blob is not None
    element = blob.elements["CCD1"]
    assert isinstance(element, BlobElement)
    assert element.data is None


async def test_cancelled_exposure_is_aborted() -> None:
    client = camera_client()

    def respond(device: str, name: str, values: Mapping[str, str | float | bool]) -> None:
        if name == "CCD_EXPOSURE":
            client.update("Cam", "CCD_EXPOSURE", PropertyState.BUSY, {"CCD_EXPOSURE_VALUE": "60"})

    client.responder = respond
    client.define(switch_property("Cam", "CCD_ABORT_EXPOSURE", ABORT=False))
    camera = Camera(client, "Cam", images=camera_client())
    task = asyncio.create_task(camera.expose(60))
    await asyncio.sleep(0.01)
    assert camera.exposing
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.sent[-1] == ("Cam", "CCD_ABORT_EXPOSURE", {"ABORT": True})


async def test_a_camera_that_hangs_mid_exposure_is_noticed_before_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(devices_base, "SILENCE", 0.05)
    monkeypatch.setattr(devices_base, "PROBE_TIMEOUT", 0.05)
    client = camera_client()

    def respond(device: str, name: str, values: Mapping[str, str | float | bool]) -> None:
        if name == "CCD_EXPOSURE":
            client.update("Cam", "CCD_EXPOSURE", PropertyState.BUSY, {"CCD_EXPOSURE_VALUE": "60"})
            client.answering = False  # and then nothing more

    client.responder = respond
    camera = Camera(client, "Cam", images=camera_client())
    with pytest.raises(DeviceUnresponsive, match="Cam is not answering"):
        await asyncio.wait_for(camera.expose(60), 1)


async def test_driver_saves_the_image_itself() -> None:
    client = camera_client()
    settings = Property("Cam", "UPLOAD_SETTINGS", PropertyType.TEXT, state=PropertyState.IDLE)
    for name, value in (("UPLOAD_DIR", "/home"), ("UPLOAD_PREFIX", "IMAGE_XXX")):
        settings.elements[name] = TextElement(name, name, value)
    client.define(settings)
    modes = {"UPLOAD_CLIENT": True, "UPLOAD_LOCAL": False, "UPLOAD_BOTH": False}
    client.define(switch_property("Cam", "UPLOAD_MODE", **modes))

    def respond(device: str, name: str, values: Mapping[str, str | float | bool]) -> None:
        loop = asyncio.get_running_loop()
        if name == "CCD_EXPOSURE":
            saved = Property("Cam", "CCD_FILE_PATH", PropertyType.TEXT, state=PropertyState.OK)
            saved.elements["FILE_PATH"] = TextElement("FILE_PATH", "", "/run/up/NOCS_001.fits")
            loop.call_later(0.01, client.define, saved)
        else:
            update = {
                k: ("On" if v else "Off") if isinstance(v, bool) else str(v)
                for k, v in values.items()
            }
            loop.call_soon(client.update, device, name, PropertyState.OK, update)

    client.responder = respond
    camera = Camera(client, "Cam")
    path = await camera.expose_to_file(1, directory="/run/up", prefix="NOCS_XXX")
    assert path == "/run/up/NOCS_001.fits"
    assert [name for _, name, _ in client.sent] == [
        "UPLOAD_SETTINGS",
        "UPLOAD_MODE",
        "CCD_EXPOSURE",
    ]
    mode = client.get_property("Cam", "UPLOAD_MODE")
    assert mode is not None
    assert mode.switch("UPLOAD_LOCAL")


async def test_a_path_resent_mid_exposure_is_not_the_new_frame() -> None:
    client = camera_client()
    settings = Property("Cam", "UPLOAD_SETTINGS", PropertyType.TEXT, state=PropertyState.OK)
    for name, value in (("UPLOAD_DIR", "/run/up"), ("UPLOAD_PREFIX", "NOCS_XXX")):
        settings.elements[name] = TextElement(name, name, value)
    client.define(settings)
    modes = {"UPLOAD_CLIENT": False, "UPLOAD_LOCAL": True, "UPLOAD_BOTH": False}
    client.define(switch_property("Cam", "UPLOAD_MODE", **modes))

    def path(value: str) -> Property:
        prop = Property("Cam", "CCD_FILE_PATH", PropertyType.TEXT, state=PropertyState.OK)
        prop.elements["FILE_PATH"] = TextElement("FILE_PATH", "", value)
        return prop

    client.define(path("/run/up/NOCS_001.fits"))  # the previous frame

    def respond(device: str, name: str, values: Mapping[str, str | float | bool]) -> None:
        loop = asyncio.get_running_loop()
        # Another client connects: indiserver re-sends the definition, mid-exposure.
        loop.call_later(0.01, client.define, path("/run/up/NOCS_001.fits"))
        # The driver saves the new frame (reusing the name) and updates the property.
        new = {"FILE_PATH": "/run/up/NOCS_001.fits"}
        loop.call_later(0.03, client.update, "Cam", "CCD_FILE_PATH", PropertyState.OK, new)

    client.responder = respond
    camera = Camera(client, "Cam")
    events: list[str] = []
    client.add_listener(lambda e: events.append(type(e).__name__))
    written = await camera.expose_to_file(1, directory="/run/up", prefix="NOCS_XXX")
    assert written == "/run/up/NOCS_001.fits"
    assert events[-1] == "PropertyUpdated"  # it waited for the update, not the re-send


def test_frames_another_client_takes_are_watched() -> None:
    control, images = camera_client(), camera_client()
    frames: list[tuple[bytes, float]] = []
    camera = Camera(control, "Cam", images)
    stop = camera.watch_frames(lambda f: frames.append((f.data, f.exposure)), lambda: 2.0)
    images.deliver_blob("Cam", "CCD1", b"first")
    images.deliver_blob("Cam", "CCD1", b"second")
    assert frames == [(b"first", 2.0), (b"second", 2.0)]
    element = images.get_property("Cam", "CCD1").elements["CCD1"]  # pyright: ignore[reportOptionalMemberAccess]
    assert isinstance(element, BlobElement)
    assert element.data is None  # not kept in the property mirror
    stop()
    images.deliver_blob("Cam", "CCD1", b"third")
    assert len(frames) == 2
    with pytest.raises(DeviceError, match="image connection"):
        Camera(control, "Cam").watch_frames(lambda _: None, lambda: 1.0)


# -- the format of exposures (CCD_VIDEO_FORMAT) -------------------------------------


def format_client(name: str = "Cam", *formats: str, on: str) -> FakeClient:
    """A camera that has a video format; its driver goes back to the whole sensor with a
    new one, as ZWO's does."""
    client = camera_client(name)
    client.define(switch_property(name, "CCD_VIDEO_FORMAT", **{f: f == on for f in formats}))

    def respond(device: str, prop: str, values: Mapping[str, str | float | bool]) -> None:
        loop = asyncio.get_running_loop()
        if prop == "CCD_EXPOSURE":
            loop.call_soon(client.deliver_blob, device, "CCD1", b"FITS")
            return
        if prop == "CCD_VIDEO_FORMAT":
            whole = {"X": "0", "Y": "0", "WIDTH": "6248", "HEIGHT": "4176"}
            loop.call_soon(client.update, device, "CCD_FRAME", PropertyState.OK, whole)
        text = {
            k: ("On" if v else "Off") if isinstance(v, bool) else str(v) for k, v in values.items()
        }
        loop.call_soon(client.update, device, prop, PropertyState.OK, text)

    client.responder = respond
    return client


def chosen(client: FakeClient, name: str = "Cam") -> list[str]:
    prop = client.get_property(name, "CCD_VIDEO_FORMAT")
    assert prop is not None
    return [n for n in prop.elements if prop.switch(n)]


async def no_blobs(*_: object) -> None:
    pass


async def take(client: FakeClient, name: str = "Cam") -> list[str]:
    """One exposure; what it sent, in order."""
    client.enable_blob = no_blobs  # type: ignore[method-assign]
    client.sent.clear()
    frame = await Camera(client, name).expose(1)
    assert frame.data == b"FITS"
    return [prop for _, prop, _ in client.sent]


ASI = ("ASI_IMG_RAW8", "ASI_IMG_RGB24", "ASI_IMG_Y8", "ASI_IMG_RAW16")


async def test_an_exposure_takes_the_cameras_full_depth() -> None:
    # The driver loaded the 8 bits a video saved.
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")
    assert await take(client) == ["CCD_VIDEO_FORMAT", "CCD_EXPOSURE"]
    assert chosen(client) == ["ASI_IMG_RAW16"]
    assert await take(client) == ["CCD_EXPOSURE"]


async def test_the_region_survives_the_change_of_format() -> None:
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")
    region = Region(100, 200, 640, 480)
    await Camera(client, "Cam").set_region(region)
    assert await take(client) == ["CCD_VIDEO_FORMAT", "CCD_FRAME", "CCD_EXPOSURE"]
    assert Camera(client, "Cam").region == region


async def test_a_binned_whole_frame_is_not_sent_back_as_a_region() -> None:
    # At bin 2 ZWO's driver reports the 6248 px sensor as 6240 (a multiple of 8 binned).
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")
    binned = {"X": "0", "Y": "0", "WIDTH": "6240", "HEIGHT": "4176"}
    client.update("Cam", "CCD_FRAME", PropertyState.OK, binned)
    takes = client.responder

    def respond(device: str, prop: str, values: Mapping[str, str | float | bool]) -> None:
        if prop != "CCD_VIDEO_FORMAT":
            takes(device, prop, values)
            return
        loop = asyncio.get_running_loop()
        loop.call_soon(client.update, device, "CCD_FRAME", PropertyState.OK, binned)
        text = {k: "On" if v else "Off" for k, v in values.items()}
        loop.call_soon(client.update, device, prop, PropertyState.OK, text)

    client.responder = respond
    assert await take(client) == ["CCD_VIDEO_FORMAT", "CCD_EXPOSURE"]


async def test_a_cancelled_change_of_format_keeps_the_region() -> None:
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")
    camera = Camera(client, "Cam")
    region = Region(100, 200, 640, 480)
    await camera.set_region(region)
    takes = client.responder

    def slowly(device: str, prop: str, values: Mapping[str, str | float | bool]) -> None:
        asyncio.get_running_loop().call_later(0.05, takes, device, prop, values)

    client.responder = slowly
    change = asyncio.create_task(camera.set_raw_format())
    await asyncio.sleep(0.01)
    change.cancel()
    with pytest.raises(asyncio.CancelledError):
        await change
    assert chosen(client) == ["ASI_IMG_RAW16"]
    assert camera.region == region


async def test_the_ok_of_a_change_before_is_not_a_refusal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")
    region = Region(100, 200, 640, 480)
    await Camera(client, "Cam").set_region(region)
    takes = client.responder

    def late(device: str, prop: str, values: Mapping[str, str | float | bool]) -> None:
        loop = asyncio.get_running_loop()
        if prop == "CCD_VIDEO_FORMAT":
            loop.call_soon(client.update, device, prop, PropertyState.OK, {"ASI_IMG_RAW8": "On"})
            loop.call_later(0.05, takes, device, prop, values)
        else:
            takes(device, prop, values)

    client.responder = late
    assert await Camera(client, "Cam").set_raw_format()
    assert chosen(client) == ["ASI_IMG_RAW16"]
    assert Camera(client, "Cam").region == region
    assert "does not take" not in caplog.text


@pytest.mark.parametrize(
    ("formats", "wanted"),
    [
        (("SVB_IMG_RAW8", "SVB_IMG_RAW12", "SVB_IMG_RAW16"), "SVB_IMG_RAW16"),
        (("SVB_IMG_Y8", "SVB_IMG_Y16"), "SVB_IMG_Y16"),
        (("SVB_IMG_Y16", "SVB_IMG_RAW16"), "SVB_IMG_RAW16"),
        (("POA_RAW8", "POA_RGB24", "POA_RAW16", "POA_MONO8"), "POA_RAW16"),
        (("ASI_IMG_RAW8",), None),
    ],
)
def test_the_raw_format_of_each_vendor(formats: tuple[str, ...], wanted: str | None) -> None:
    client = format_client("Cam", *formats, on=formats[0])
    assert Camera(client, "Cam").raw_format == wanted


async def test_cameras_without_16_bits_keep_their_format() -> None:
    name = "ZWO CCD ASI120MM Mini"
    client = format_client(name, "ASI_IMG_RAW8", "ASI_IMG_RAW16", on="ASI_IMG_RAW8")
    assert await take(client, name) == ["CCD_EXPOSURE"]
    assert chosen(client, name) == ["ASI_IMG_RAW8"]
    # And cameras without a video format (the simulator, QHY, ToupTek, DSLRs).
    plain = format_client("Cam", "ASI_IMG_RAW8", on="ASI_IMG_RAW8")
    plain.delete("Cam", "CCD_VIDEO_FORMAT")
    assert await take(plain) == ["CCD_EXPOSURE"]


@pytest.mark.parametrize("state", [PropertyState.OK, PropertyState.ALERT])
async def test_a_driver_that_keeps_its_format_is_asked_once(
    state: PropertyState, caplog: pytest.LogCaptureFixture
) -> None:
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")
    takes = client.responder

    def keeps(device: str, prop: str, values: Mapping[str, str | float | bool]) -> None:
        if prop != "CCD_VIDEO_FORMAT":
            takes(device, prop, values)
            return
        loop = asyncio.get_running_loop()
        loop.call_soon(client.update, device, prop, state, {"ASI_IMG_RAW8": "On"})

    client.responder = keeps
    assert await take(client) == ["CCD_VIDEO_FORMAT", "CCD_EXPOSURE"]
    assert "does not take the format ASI_IMG_RAW16" in caplog.text
    assert await take(client) == ["CCD_EXPOSURE"]
    # indiserver sends the definition again when a client connects: still refused.
    prop = client.get_property("Cam", "CCD_VIDEO_FORMAT")
    assert prop is not None
    client.define(prop)
    assert await take(client) == ["CCD_EXPOSURE"]
    # The camera reconnects: it is asked again.
    client.delete("Cam", "CCD_VIDEO_FORMAT")
    client.define(prop)
    client.responder = takes
    assert await take(client) == ["CCD_VIDEO_FORMAT", "CCD_EXPOSURE"]
    assert chosen(client) == ["ASI_IMG_RAW16"]


async def test_a_streaming_camera_keeps_its_format() -> None:
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")
    stream = switch_property("Cam", "CCD_VIDEO_STREAM", STREAM_ON=True, STREAM_OFF=False)
    client.define(stream)
    assert not await Camera(client, "Cam").set_raw_format()
    assert client.sent == []
    # Not a refusal: once it stops, the format is set.
    client.update(
        "Cam", "CCD_VIDEO_STREAM", PropertyState.OK, {"STREAM_ON": "Off", "STREAM_OFF": "On"}
    )
    assert await Camera(client, "Cam").set_raw_format()


async def test_a_camera_that_goes_away_meanwhile_fails() -> None:
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")

    def unplugged(device: str, _name: str, _values: object) -> None:
        asyncio.get_running_loop().call_soon(client.delete, device)

    client.responder = unplugged
    with pytest.raises(DeviceError, match="was removed"):
        await Camera(client, "Cam").set_raw_format()


async def test_a_video_ends_at_full_depth_whatever_it_found() -> None:
    # A video cut short left 8 bits, and the next one found them.
    client = format_client("Cam", *ASI, on="ASI_IMG_RAW8")
    region = Region(0, 0, 640, 480)
    camera = Camera(client, "Cam")
    await camera.set_region(region)
    await _Restore.of(camera).apply(camera)
    assert chosen(client) == ["ASI_IMG_RAW16"]
    assert camera.region == region


async def test_a_video_puts_back_the_format_of_a_camera_without_16_bits() -> None:
    name = "ZWO CCD ASI120MC-S"
    client = format_client(name, *ASI, on="ASI_IMG_RAW8")
    camera = Camera(client, name)
    restore = _Restore.of(camera)
    values = {"ASI_IMG_RAW8": "Off", "ASI_IMG_Y8": "On"}
    client.update(name, "CCD_VIDEO_FORMAT", PropertyState.OK, values)
    await restore.apply(camera)
    assert chosen(client, name) == ["ASI_IMG_RAW8"]
