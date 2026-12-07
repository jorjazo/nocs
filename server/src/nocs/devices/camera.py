from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from weakref import WeakKeyDictionary

from nocs.devices.base import (
    Device,
    DeviceError,
    DeviceInterface,
    DeviceUnresponsive,
    event_device,
)
from nocs.indi import (
    BlobElement,
    BlobMode,
    ConnectionLost,
    IndiClient,
    IndiEvent,
    NumberElement,
    Permission,
    Property,
    PropertyDefined,
    PropertyDeleted,
    PropertyState,
    PropertyUpdated,
    TextElement,
)

log = logging.getLogger(__name__)

DOWNLOAD_MARGIN = 60.0
"""Extra time allowed beyond the exposure for readout and transfer."""

FORMAT_TIMEOUT = 10.0
"""Seconds the driver has to change the camera's format, which it does at once."""
STALE_OK = 1.0
"""Seconds for the format to change after an Ok that shows another."""


class FrameType(StrEnum):
    LIGHT = "FRAME_LIGHT"
    BIAS = "FRAME_BIAS"
    DARK = "FRAME_DARK"
    FLAT = "FRAME_FLAT"


@dataclass(frozen=True, slots=True)
class SensorInfo:
    width: int
    height: int
    pixel_size_x: float
    pixel_size_y: float
    bits_per_pixel: int


@dataclass(frozen=True, slots=True)
class Frame:
    data: bytes
    format: str
    exposure: float


@dataclass(frozen=True, slots=True)
class Region:
    """Part of the sensor to read out, in unbinned pixels."""

    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class Range:
    min: float
    max: float


@dataclass(frozen=True, slots=True)
class Recording:
    """A recording of the video stream in progress or asked for (``RECORD_STREAM``)."""

    directory: str
    """As indiserver's host sees it."""
    name: str
    """The file's name without ``.ser``, which the driver adds."""
    seconds: float | None = None
    frames: int | None = None


# Gain and offset live in vendor-specific places: (property, element) in order of preference.
_GAIN = (("CCD_CONTROLS", "Gain"), ("CCD_GAIN", "GAIN"))
_OFFSET = (("CCD_CONTROLS", "Offset"), ("CCD_OFFSET", "OFFSET"))
_STREAM_PROPERTIES = (
    "CCD_VIDEO_STREAM",
    "STREAMING_EXPOSURE",
    "RECORD_STREAM",
    "RECORD_FILE",
    "RECORD_OPTIONS",
)
_RECORDING = ("RECORD_ON", "RECORD_DURATION_ON", "RECORD_FRAME_ON")
# The sensor's values at their full depth: RAW16, or Y16 for SVBony's mono cameras.
_RAW_FORMATS = ("RAW16", "Y16")
_EIGHT_BIT_CAMERAS = ("ASI120", "ASI130")
"""Cameras whose 16 bits ZWO's driver does not support: their format is left alone."""

_refused: WeakKeyDictionary[IndiClient, set[str]] = WeakKeyDictionary()
"""Cameras whose driver did not take the raw format, until their properties go away (a
new connection to indiserver is a new client)."""

_changes: set[asyncio.Task[bool]] = set()
"""Changes of format under way; asyncio itself keeps no task alive."""


def _remember_refusal(client: IndiClient, name: str) -> None:
    refused = _refused.setdefault(client, set())
    refused.add(name)

    def on_event(event: IndiEvent) -> None:
        match event:
            case PropertyDeleted(device=device, name=deleted) if device == name and (
                deleted in (None, "CCD_VIDEO_FORMAT")
            ):
                refused.discard(name)
                remove()
            case _:
                pass

    remove = client.add_listener(on_event)


class Camera(Device):
    """Main imaging sensor of a camera (``CCD_*`` properties, image in ``CCD1``).

    Images arrive on ``images``, a separate connection that receives only this
    camera's BLOBs, so frames tens of megabytes large do not hold up the
    connection that carries every other device's state. Without one, BLOBs are
    enabled on the main connection.
    """

    INTERFACE = DeviceInterface.CCD
    REQUIRED = ("CCD_INFO", "CCD_EXPOSURE", "CCD_FRAME_TYPE", "CCD1")

    def __init__(self, client: IndiClient, name: str, images: IndiClient | None = None) -> None:
        super().__init__(client, name)
        self.images = images

    def not_ready(self) -> list[str]:
        # Drivers define CCD_INFO first and fill in the sensor size a moment later.
        missing = super().not_ready()
        if not missing and self.prop("CCD_INFO").number("CCD_MAX_X") <= 0:
            missing.append("sensor size (CCD_INFO)")
        return missing

    @property
    def sensor(self) -> SensorInfo:
        info = self.prop("CCD_INFO")
        return SensorInfo(
            width=round(info.number("CCD_MAX_X")),
            height=round(info.number("CCD_MAX_Y")),
            pixel_size_x=info.number("CCD_PIXEL_SIZE_X"),
            pixel_size_y=info.number("CCD_PIXEL_SIZE_Y"),
            bits_per_pixel=round(info.number("CCD_BITSPERPIXEL")),
        )

    @property
    def temperature(self) -> float | None:
        if not self.has("CCD_TEMPERATURE"):
            return None
        return self.prop("CCD_TEMPERATURE").number("CCD_TEMPERATURE_VALUE")

    @property
    def can_cool(self) -> bool:
        """Whether the sensor temperature can be set: uncooled cameras report it read-only."""
        return (
            self.has("CCD_TEMPERATURE")
            and self.prop("CCD_TEMPERATURE").perm is not Permission.READ_ONLY
        )

    @property
    def cooler_on(self) -> bool | None:
        if not self.has("CCD_COOLER"):
            return None
        return self.prop("CCD_COOLER").switch("COOLER_ON")

    @property
    def cooler_power(self) -> float | None:
        """Cooler duty as the driver reports it (units vary by driver)."""
        if not self.has("CCD_COOLER_POWER"):
            return None
        return self.prop("CCD_COOLER_POWER").number("CCD_COOLER_VALUE")

    @property
    def temperature_ramp(self) -> float | None:
        """Maximum cooling or warming rate in °C per minute; 0 means unlimited."""
        if not self.has("CCD_TEMP_RAMP"):
            return None
        return self.prop("CCD_TEMP_RAMP").number("RAMP_SLOPE")

    @property
    def exposing(self) -> bool:
        return self.has("CCD_EXPOSURE") and self.prop("CCD_EXPOSURE").state is PropertyState.BUSY

    @property
    def streaming(self) -> bool:
        """The driver streams video (``CCD_VIDEO_STREAM``), as PHD2 does when an exposure
        of its own brought no frame in time."""
        if not self.has("CCD_VIDEO_STREAM"):
            return False
        prop = self.prop("CCD_VIDEO_STREAM")
        return "STREAM_ON" in prop.elements and prop.switch("STREAM_ON")

    @property
    def exposure_remaining(self) -> float | None:
        """Seconds left in the current exposure, as counted down by the driver."""
        prop = self.prop("CCD_EXPOSURE")
        return prop.number("CCD_EXPOSURE_VALUE") if prop.state is PropertyState.BUSY else None

    @property
    def exposure_range(self) -> Range | None:
        """Seconds the driver accepts (bias frames use the shortest)."""
        element = self._control((("CCD_EXPOSURE", "CCD_EXPOSURE_VALUE"),))
        return Range(element.min, element.max) if element is not None else None

    @property
    def gain(self) -> float | None:
        element = self._control(_GAIN)
        return element.value if element is not None else None

    @property
    def gain_range(self) -> Range | None:
        element = self._control(_GAIN)
        return Range(element.min, element.max) if element is not None else None

    @property
    def offset(self) -> float | None:
        element = self._control(_OFFSET)
        return element.value if element is not None else None

    @property
    def offset_range(self) -> Range | None:
        element = self._control(_OFFSET)
        return Range(element.min, element.max) if element is not None else None

    @property
    def binning(self) -> tuple[int, int]:
        if not self.has("CCD_BINNING"):
            return (1, 1)
        prop = self.prop("CCD_BINNING")
        return (round(prop.number("HOR_BIN")), round(prop.number("VER_BIN")))

    @property
    def max_binning(self) -> int:
        if not self.has("CCD_BINNING"):
            return 1
        element = self.prop("CCD_BINNING").elements["HOR_BIN"]
        return round(element.max) if isinstance(element, NumberElement) else 1

    @property
    def region(self) -> Region:
        """The readout region; the whole sensor when the driver has no ``CCD_FRAME``."""
        if not self.has("CCD_FRAME"):
            sensor = self.sensor
            return Region(0, 0, sensor.width, sensor.height)
        prop = self.prop("CCD_FRAME")
        return Region(
            round(prop.number("X")),
            round(prop.number("Y")),
            round(prop.number("WIDTH")),
            round(prop.number("HEIGHT")),
        )

    @property
    def can_crop(self) -> bool:
        """The driver reads out a region of the sensor (``CCD_FRAME``) that can be set."""
        return self.has("CCD_FRAME") and self.prop("CCD_FRAME").perm is not Permission.READ_ONLY

    @property
    def bayer_pattern(self) -> str | None:
        """Color filter array (e.g. ``RGGB``) of a color sensor; ``None`` for mono."""
        if not self.has("CCD_CFA"):
            return None
        element = self.prop("CCD_CFA").elements.get("CFA_TYPE")
        if not isinstance(element, TextElement):
            return None
        return element.value.strip() or None

    @property
    def frame_type(self) -> FrameType:
        prop = self.prop("CCD_FRAME_TYPE")
        return next(t for t in FrameType if t.value in prop.elements and prop.switch(t.value))

    async def set_gain(self, value: float) -> None:
        await self._set_control(_GAIN, "gain", value)

    async def set_offset(self, value: float) -> None:
        await self._set_control(_OFFSET, "offset", value)

    async def set_region(self, region: Region | None) -> None:
        """Read out part of the sensor (unbinned pixels), or all of it with ``None``."""
        sensor = self.sensor
        if region is None:
            region = Region(0, 0, sensor.width, sensor.height)
        if (
            region.x < 0
            or region.y < 0
            or region.width < 1
            or region.height < 1
            or region.x + region.width > sensor.width
            or region.y + region.height > sensor.height
        ):
            raise ValueError(
                f"region {region} is outside the {sensor.width}x{sensor.height} sensor"
            )
        await self.command(
            "CCD_FRAME",
            {"X": region.x, "Y": region.y, "WIDTH": region.width, "HEIGHT": region.height},
        )

    async def set_temperature_ramp(self, degrees_per_minute: float) -> None:
        """Limit how fast the cooler changes temperature (0: as fast as it can)."""
        if not self.has("CCD_TEMP_RAMP"):
            raise DeviceError(f"{self.name} cannot ramp its temperature")
        await self.command("CCD_TEMP_RAMP", {"RAMP_SLOPE": degrees_per_minute})

    async def set_snooped_devices(
        self, *, mount: str = "", focuser: str = "", filter_wheel: str = ""
    ) -> None:
        """Tell the driver which devices to read FITS header values from (RA/Dec, focus, filter).

        Drivers default to the simulators' names; an empty name stops snooping.
        """
        if not self.has("ACTIVE_DEVICES"):
            return
        names = {
            "ACTIVE_TELESCOPE": mount,
            "ACTIVE_FOCUSER": focuser,
            "ACTIVE_FILTER": filter_wheel,
        }
        prop = self.prop("ACTIVE_DEVICES")
        values = {k: v for k, v in names.items() if k in prop.elements}
        await self.command("ACTIVE_DEVICES", values)

    async def set_optics(self, focal_length: float, aperture: float | None) -> None:
        """Focal length and aperture (mm) for the FITS header (``SCOPE_INFO``)."""
        if not self.has("SCOPE_INFO"):
            return
        values = {"FOCAL_LENGTH": focal_length, "APERTURE": aperture or 0.0}
        await self.command("SCOPE_INFO", values)

    async def set_temperature(self, celsius: float) -> None:
        """Set the cooler target. Returns at once: reaching it can take many minutes."""
        await self.client.send(self.name, "CCD_TEMPERATURE", {"CCD_TEMPERATURE_VALUE": celsius})

    async def set_cooler(self, on: bool) -> None:
        await self.client.send(self.name, "CCD_COOLER", {"COOLER_ON": on, "COOLER_OFF": not on})

    async def set_binning(self, x: int, y: int | None = None) -> None:
        await self.command("CCD_BINNING", {"HOR_BIN": x, "VER_BIN": y if y is not None else x})

    async def set_frame_type(self, frame_type: FrameType) -> None:
        values = {t.value: t is frame_type for t in FrameType}
        await self.command("CCD_FRAME_TYPE", values, done=lambda p: p.switch(frame_type.value))

    async def expose(self, seconds: float, frame_type: FrameType | None = None) -> Frame:
        """Take one exposure and return the image as delivered by the driver (FITS)."""
        await self._prepare(seconds, frame_type)
        await self.set_upload_mode("UPLOAD_CLIENT")
        images = self.images if self.images is not None else self.client
        if self.images is None:
            await self.client.enable_blob(self.name, BlobMode.ALSO, "CCD1")

        def frame(prop: Property) -> Frame | None:
            blob = prop.elements.get("CCD1") if prop.name == "CCD1" else None
            if not isinstance(blob, BlobElement) or blob.data is None:
                return None
            data, blob.data = blob.data, None  # do not keep tens of MB in the property mirror
            return Frame(data, blob.format, seconds)

        return await self._exposure(seconds, frame, images)

    def watch_frames(
        self, on_frame: Callable[[Frame], None], exposure: Callable[[], float]
    ) -> Callable[[], None]:
        """Call ``on_frame`` with each image the camera sends, whoever asked for it.

        For frames another INDI client (PHD2) takes; it needs the camera's image
        connection, with BLOBs enabled. ``exposure`` says how long they were. Returns
        a function that stops watching.
        """
        if self.images is None:
            raise DeviceError(f"{self.name}: watching frames needs its image connection")

        def on_event(event: IndiEvent) -> None:
            match event:
                case PropertyUpdated(property=prop) if (
                    prop.device == self.name and prop.name == "CCD1"
                ):
                    blob = prop.elements.get("CCD1")
                    if isinstance(blob, BlobElement) and blob.data is not None:
                        data, blob.data = blob.data, None  # not kept in the property mirror
                        on_frame(Frame(data, blob.format, exposure()))
                case _:
                    pass

        return self.images.add_listener(on_event)

    async def expose_to_file(
        self,
        seconds: float,
        frame_type: FrameType | None = None,
        *,
        directory: str,
        prefix: str = "NOCS_XXX",
    ) -> str:
        """Take one exposure that the driver saves itself (``UPLOAD_LOCAL``).

        Returns the path the driver wrote, as indiserver's host sees it. Nothing
        crosses the connection but that path, which is much cheaper than a BLOB
        when nocsd and indiserver share a filesystem (ADR 0012).
        """
        await self._prepare(seconds, frame_type)
        if not self.has("UPLOAD_SETTINGS"):
            raise DeviceError(f"{self.name} cannot save images itself")
        settings = self.prop("UPLOAD_SETTINGS")
        wanted = {"UPLOAD_DIR": directory, "UPLOAD_PREFIX": prefix}
        if any(settings.text(k) != v for k, v in wanted.items()):
            await self.command("UPLOAD_SETTINGS", wanted)
        await self.set_upload_mode("UPLOAD_LOCAL")

        def saved(prop: Property) -> str | None:
            if prop.name != "CCD_FILE_PATH" or prop.state is not PropertyState.OK:
                return None
            element = prop.elements.get("FILE_PATH")
            return element.value if isinstance(element, TextElement) and element.value else None

        # indiserver re-sends definitions when a client connects, and drivers reuse file
        # names, so an old path can come back mid-exposure: only an update counts.
        return await self._exposure(seconds, saved, self.client, updates_of="CCD_FILE_PATH")

    async def _prepare(self, seconds: float, frame_type: FrameType | None) -> None:
        if seconds < 0:
            raise ValueError("exposure must not be negative")
        if frame_type is not None and frame_type is not self.frame_type:
            await self.set_frame_type(frame_type)
        await self.set_raw_format()

    @property
    def raw_format(self) -> str | None:
        """The element of ``CCD_VIDEO_FORMAT`` for frames at the sensor's full depth;
        ``None`` for cameras without one, whose format is left alone."""
        if not self.has("CCD_VIDEO_FORMAT") or any(n in self.name for n in _EIGHT_BIT_CAMERAS):
            return None
        names = self.prop("CCD_VIDEO_FORMAT").elements
        return next((n for end in _RAW_FORMATS for n in names if n.endswith(end)), None)

    async def set_raw_format(self) -> bool:
        """Have the camera send its full depth; whether it does.

        ``CCD_VIDEO_FORMAT`` (ZWO, Player One, SVBony) is the format of exposures too,
        and drivers save it and load it when they connect: a video in 8 bits that could
        not put it back (the camera unplugged) would leave every frame after it in 8
        bits. ``CCD_CAPTURE_FORMAT`` does not follow it, so it does not tell. A driver
        that does not take the format keeps its own, and is not asked again until it
        reconnects: an exposure does not fail for it.
        """
        wanted = self.raw_format
        if wanted is None:
            return False
        prop = self.prop("CCD_VIDEO_FORMAT")
        if prop.switch(wanted):
            return True
        # Drivers refuse a change while they stream.
        if self.streaming or self.name in _refused.get(self.client, ()):
            return False
        # Cancelled half way, the driver would change the format and lose the region.
        change = asyncio.create_task(self._change_format(wanted))
        _changes.add(change)
        change.add_done_callback(_changes.discard)
        try:
            return await asyncio.shield(change)
        except asyncio.CancelledError:
            await asyncio.wait({change}, timeout=FORMAT_TIMEOUT)
            if change.done() and not change.cancelled() and (error := change.exception()):
                log.warning("%s: changing the format: %s", self.name, error)
            raise

    async def _change_format(self, wanted: str) -> bool:
        region = self.region
        values = {n: n == wanted for n in self.prop("CCD_VIDEO_FORMAT").elements}
        try:
            # A driver that keeps its format may well answer Ok: the switch tells.
            await self.command("CCD_VIDEO_FORMAT", values, timeout=FORMAT_TIMEOUT)

            # That Ok may also be of a change before (ZWO's driver sends two for each).
            def set_or_gone(client: IndiClient) -> bool:
                prop = client.get_property(self.name, "CCD_VIDEO_FORMAT")
                return prop is None or prop.switch(wanted)

            with contextlib.suppress(TimeoutError):
                await self.client.wait_for(set_or_gone, STALE_OK)
            taken = self.prop("CCD_VIDEO_FORMAT").switch(wanted)
            why = "the driver kept its own"
        except DeviceUnresponsive:
            raise
        except DeviceError as e:
            if not self.has("CCD_VIDEO_FORMAT"):
                raise  # the camera went away
            taken, why = False, str(e)
        if not taken:
            log.warning("%s does not take the format %s: %s", self.name, wanted, why)
            _remember_refusal(self.client, self.name)
        # The driver goes back to the whole sensor with the format. Only a region it
        # changed is sent again: a binned whole frame is reported a few pixels smaller,
        # and sent back it would become the region.
        if self.region != region:
            await self.set_region(region)
        return taken

    # -- video stream (INDI's StreamManager) -------------------------------------------

    @property
    def can_stream(self) -> bool:
        """The driver streams video and records it to SER files itself."""
        return all(self.has(name) for name in _STREAM_PROPERTIES)

    @property
    def stream_exposure(self) -> float | None:
        """Seconds of each video frame (``STREAMING_EXPOSURE``)."""
        element = self._control((("STREAMING_EXPOSURE", "STREAMING_EXPOSURE_VALUE"),))
        return element.value if element is not None else None

    @property
    def stream_exposure_range(self) -> Range | None:
        element = self._control((("STREAMING_EXPOSURE", "STREAMING_EXPOSURE_VALUE"),))
        return Range(element.min, element.max) if element is not None else None

    @property
    def stream_frame(self) -> Region | None:
        """The part of the streamed image that is sent and recorded (``CCD_STREAM_FRAME``),
        in the stream's own pixels."""
        if not self.has("CCD_STREAM_FRAME"):
            return None
        prop = self.prop("CCD_STREAM_FRAME")
        return Region(
            round(prop.number("X")),
            round(prop.number("Y")),
            round(prop.number("WIDTH")),
            round(prop.number("HEIGHT")),
        )

    @property
    def stream_fps(self) -> float | None:
        """Frames per second the driver measures (``FPS.AVG_FPS``), while it streams."""
        element = self._control((("FPS", "AVG_FPS"),))
        return element.value if element is not None and element.value > 0 else None

    @property
    def video_depths(self) -> list[int]:
        """Bits per pixel the stream records: what the camera's video formats offer (ZWO's
        ``CCD_VIDEO_FORMAT``, RAW8 and RAW16), else the sensor's own: the stream manager
        records frames as the driver reads them (``STREAM_FULL_DEPTH`` is the preview's)."""
        if self.has("CCD_VIDEO_FORMAT"):
            names = self.prop("CCD_VIDEO_FORMAT").elements
            found = [bits for bits in (8, 16) if any(n.endswith(f"RAW{bits}") for n in names)]
            if found:
                return found
        return [16 if self.sensor.bits_per_pixel > 8 else 8]

    @property
    def recording(self) -> bool:
        if not self.has("RECORD_STREAM"):
            return False
        prop = self.prop("RECORD_STREAM")
        return any(prop.switch(name) for name in _RECORDING if name in prop.elements)

    def control(self, name: str) -> NumberElement | None:
        """One of a vendor's ``CCD_CONTROLS`` (ZWO: ``BandWidth``, ``HighSpeedMode``)."""
        return self._control((("CCD_CONTROLS", name),))

    async def set_control(self, name: str, value: float) -> None:
        await self._set_control((("CCD_CONTROLS", name),), name, value)

    async def set_stream_exposure(self, seconds: float) -> None:
        await self._set_control(
            (("STREAMING_EXPOSURE", "STREAMING_EXPOSURE_VALUE"),), "video exposure", seconds
        )

    async def set_video_depth(self, bits: int) -> None:
        """8 or 16 bits per pixel for the stream and its recordings.

        Cameras with a video format of their own (ZWO's ``CCD_VIDEO_FORMAT``) are set to
        their raw format of that depth too: the driver records what the camera sends.
        """
        if bits not in self.video_depths:
            raise ValueError(f"{self.name} cannot stream {bits}-bit video")
        if self.has("CCD_VIDEO_FORMAT"):
            prop = self.prop("CCD_VIDEO_FORMAT")
            wanted = next((n for n in prop.elements if n.endswith(f"RAW{bits}")), None)
            if wanted is not None and not prop.switch(wanted):
                values = {n: n == wanted for n in prop.elements}
                await self.command("CCD_VIDEO_FORMAT", values, done=lambda p: p.switch(wanted))
        # The preview at the same depth, so that it shows what is recorded.
        full = self.prop("STREAM_FULL_DEPTH") if self.has("STREAM_FULL_DEPTH") else None
        if full is not None and {"FULL_DEPTH_8BIT", "FULL_DEPTH_16BIT"} <= set(full.elements):
            element = "FULL_DEPTH_16BIT" if bits == 16 else "FULL_DEPTH_8BIT"
            if not full.switch(element):
                values = {n: n == element for n in self.prop("STREAM_FULL_DEPTH").elements}
                await self.command("STREAM_FULL_DEPTH", values, done=lambda p: p.switch(element))

    async def set_stream_frame(self, region: Region) -> None:
        """Send and record only this part of the streamed image (the stream's pixels)."""
        await self.command(
            "CCD_STREAM_FRAME",
            {"X": region.x, "Y": region.y, "WIDTH": region.width, "HEIGHT": region.height},
        )

    async def set_preview_rate(self, fps: float) -> None:
        """At most this many stream frames a second reach clients; recordings get all."""
        if not self.has("LIMITS") or "LIMITS_PREVIEW_FPS" not in self.prop("LIMITS").elements:
            return
        if round(self.prop("LIMITS").number("LIMITS_PREVIEW_FPS"), 3) != round(fps, 3):
            await self.command("LIMITS", {"LIMITS_PREVIEW_FPS": fps})

    async def set_stream_encoder(self, encoder: str) -> None:
        """``RAW`` (frames as the camera reads them) or ``MJPEG`` for the stream's BLOBs."""
        if not self.has("CCD_STREAM_ENCODER") or self.prop("CCD_STREAM_ENCODER").switch(encoder):
            return
        values = {n: n == encoder for n in self.prop("CCD_STREAM_ENCODER").elements}
        await self.command("CCD_STREAM_ENCODER", values, done=lambda p: p.switch(encoder))

    async def start_stream(self, timeout: float = 30.0) -> None:
        """Start streaming; the driver reports the stream ``Busy`` while it runs."""
        if self.streaming:
            return
        await self.command(
            "CCD_VIDEO_STREAM",
            {"STREAM_ON": True, "STREAM_OFF": False},
            timeout=timeout,
            accept=frozenset({PropertyState.BUSY, PropertyState.OK}),
            done=lambda p: p.switch("STREAM_ON"),
        )

    async def stop_stream(self, timeout: float = 30.0) -> None:
        if not self.has("CCD_VIDEO_STREAM") or not self.streaming:
            return
        await self.command(
            "CCD_VIDEO_STREAM",
            {"STREAM_ON": False, "STREAM_OFF": True},
            timeout=timeout,
            accept=frozenset({PropertyState.IDLE, PropertyState.OK}),
            done=lambda p: p.switch("STREAM_OFF"),
        )

    async def start_recording(self, recording: Recording) -> None:
        """Record the stream to ``<directory>/<name>.ser``, for ``seconds`` or ``frames``
        (until ``stop_recording`` with neither). The driver writes the file; it reports
        ``RECORD_STREAM`` ``Busy`` while it records and switches it off at the end."""
        if recording.seconds is not None and recording.frames is not None:
            raise ValueError("a recording lasts seconds or frames, not both")
        # The driver leaves RECORD_FILE Idle when it takes it: no Ok to wait for.
        await self.client.send(
            self.name,
            "RECORD_FILE",
            {"RECORD_FILE_DIR": recording.directory, "RECORD_FILE_NAME": recording.name},
        )
        if recording.seconds is not None:
            await self.command("RECORD_OPTIONS", {"RECORD_DURATION": recording.seconds})
            switch = "RECORD_DURATION_ON"
        elif recording.frames is not None:
            await self.command("RECORD_OPTIONS", {"RECORD_FRAME_TOTAL": recording.frames})
            switch = "RECORD_FRAME_ON"
        else:
            switch = "RECORD_ON"
        values = {n: n == switch for n in self.prop("RECORD_STREAM").elements}
        await self.command(
            "RECORD_STREAM",
            values,
            accept=frozenset({PropertyState.BUSY, PropertyState.OK, PropertyState.IDLE}),
            # A short recording can be over before its Busy arrives.
            done=lambda p: p.switch(switch) or p.switch("RECORD_OFF"),
        )

    async def stop_recording(self) -> None:
        if not self.recording:
            return
        values = {n: n == "RECORD_OFF" for n in self.prop("RECORD_STREAM").elements}
        await self.command(
            "RECORD_STREAM",
            values,
            accept=frozenset({PropertyState.IDLE, PropertyState.OK}),
            done=lambda p: p.switch("RECORD_OFF"),
        )

    async def set_upload_mode(self, mode: str) -> None:
        """How the driver hands over frames: ``UPLOAD_CLIENT`` (BLOBs), ``UPLOAD_LOCAL``
        (saved by the driver) or ``UPLOAD_BOTH``.

        The mode belongs to the device, so it applies to every INDI client: in
        ``UPLOAD_LOCAL`` nobody gets BLOBs, PHD2 included (ADR 0012).
        """
        if not self.has("UPLOAD_MODE") or self.prop("UPLOAD_MODE").switch(mode):
            return
        values = {m: m == mode for m in self.prop("UPLOAD_MODE").elements}
        await self.command("UPLOAD_MODE", values, done=lambda p: p.switch(mode))

    async def _exposure[T](
        self,
        seconds: float,
        result_of: Callable[[Property], T | None],
        images: IndiClient,
        *,
        updates_of: str | None = None,
    ) -> T:
        """Start an exposure and wait for the update of this camera that ``result_of`` accepts.

        For property ``updates_of``, a definition counts only if the property did
        not exist yet: a definition of a known property is a re-send, not news.
        Fails on an ``Alert`` exposure or a lost connection, and when the camera stops
        answering (``Device.supervise``); a cancelled wait aborts the exposure on the
        camera too.
        """
        loop = asyncio.get_running_loop()
        result: asyncio.Future[T] = loop.create_future()
        known = updates_of is not None and self.has(updates_of)
        heard = loop.time()

        def on_event(event: IndiEvent) -> None:
            nonlocal heard
            if event_device(event) == self.name:
                heard = loop.time()
            if result.done():
                return
            match event:
                case PropertyDefined(property=prop) if known and prop.name == updates_of:
                    pass  # re-sent for some client's getProperties
                case PropertyUpdated(property=prop) | PropertyDefined(property=prop) if (
                    prop.device == self.name
                ):
                    if prop.name == "CCD_EXPOSURE" and prop.state is PropertyState.ALERT:
                        detail = f": {prop.message}" if prop.message else ""
                        result.set_exception(DeviceError(f"{self.name} exposure failed{detail}"))
                    elif (value := result_of(prop)) is not None:
                        result.set_result(value)
                case ConnectionLost(reason=reason):
                    result.set_exception(DeviceError(f"lost connection to indiserver: {reason}"))
                case _:
                    pass

        removers = [self.client.add_listener(on_event)]
        if images is not self.client:
            removers.append(images.add_listener(on_event))
        try:
            await self.client.send(self.name, "CCD_EXPOSURE", {"CCD_EXPOSURE_VALUE": seconds})
            return await self.supervise(
                result,
                loop.time() + seconds + DOWNLOAD_MARGIN,
                lambda: heard,
                f"{self.name}: no image {seconds + DOWNLOAD_MARGIN:g} s after start",
            )
        except asyncio.CancelledError:
            # Stop the camera too, so the next exposure does not have to wait for it.
            if self.exposing:
                await asyncio.shield(self._abort_quietly())
            raise
        finally:
            for remove in removers:
                remove()

    async def abort_exposure(self) -> None:
        await self.client.send(self.name, "CCD_ABORT_EXPOSURE", {"ABORT": True})

    async def stop_exposing(self, timeout: float = 10.0) -> None:
        """Abort the exposure in progress, whoever started it, and wait until it has stopped.

        A cancelled exposure only sends the abort; the driver may still be busy with it
        (downloading, or stopping the sensor) for a moment.
        """
        if not self.exposing:
            return
        await self.abort_exposure()
        try:
            await self.client.wait_for(lambda _: not self.exposing, timeout)
        except TimeoutError:
            raise DeviceError(f"{self.name} still exposes {timeout:g} s after an abort") from None

    async def _abort_quietly(self) -> None:
        with contextlib.suppress(ConnectionError, KeyError):
            await self.abort_exposure()

    def _control(self, places: tuple[tuple[str, str], ...]) -> NumberElement | None:
        for name, element_name in places:
            if self.has(name):
                element = self.prop(name).elements.get(element_name)
                if isinstance(element, NumberElement):
                    return element
        return None

    async def _set_control(
        self, places: tuple[tuple[str, str], ...], what: str, value: float
    ) -> None:
        for name, element_name in places:
            if self.has(name) and element_name in self.prop(name).elements:
                element = self._control(((name, element_name),))
                assert element is not None
                if not element.min <= value <= element.max:
                    raise ValueError(
                        f"{what} {value:g} is outside {element.min:g}..{element.max:g}"
                    )
                await self.command(name, {element_name: value})
                return
        raise DeviceError(f"{self.name} has no {what} control")
