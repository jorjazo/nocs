"""Wire schemas shared with the web client (exported as JSON Schema)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    WithJsonSchema,
    model_validator,
)

from nocs.devices.crop import Crop
from nocs.equipment import Role
from nocs.forecast import ForecastHour, ForecastProvider
from nocs.plan.model import NightPlan
from nocs.pointing.eyepiece import EyepiecePlace
from nocs.sites import Site
from nocs.stacking.settings import StackLook
from nocs.state import Patch
from nocs.system.network import COUNTRIES
from nocs.targets import TargetType
from nocs.tour.model import NightList, TourBody, TourMode

# -- State -------------------------------------------------------------------
# These models document the shape of the state tree for clients (and generate the
# TypeScript types). The server builds the tree as plain JSON for speed; tests
# check that what it builds validates against these models.


class StateModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BlobInfo(StateModel):
    format: str
    size: int


class IndiNumberElement(StateModel):
    label: str
    value: float
    format: str
    min: float
    max: float
    step: float


class IndiValueElement(StateModel):
    """Text (string), switch (bool), light (state name) or BLOB (metadata only)."""

    label: str
    value: str | bool | BlobInfo


type PropertyStateName = Literal["Idle", "Ok", "Busy", "Alert"]


class IndiProperty(StateModel):
    type: Literal["text", "number", "switch", "light", "blob"]
    label: str
    group: str
    state: PropertyStateName
    perm: Literal["ro", "wo", "rw"]
    rule: Literal["OneOfMany", "AtMostOne", "AnyOfMany"] | None
    timestamp: str | None
    message: str | None
    elements: dict[str, IndiNumberElement | IndiValueElement]


class IndiDevice(StateModel):
    interfaces: list[str] = Field(
        default_factory=list[str], description="Present once DRIVER_INFO is defined."
    )
    properties: dict[str, IndiProperty] = Field(default_factory=dict[str, IndiProperty])


class IndiServer(StateModel):
    host: str
    port: int
    connected: bool
    responsive: bool = Field(
        description="It answers pings; False while connected to an indiserver that does not"
        " (ADR 0030)."
    )
    error: str | None


class IndiMessage(StateModel):
    device: str | None
    timestamp: str | None
    text: str


class IndiState(StateModel):
    server: IndiServer | None = None
    devices: dict[str, IndiDevice] = Field(
        default_factory=dict[str, IndiDevice],
        description="Every property, for people (#/dev): a property's updates reach it at most"
        " once a second, and at once when its state changes (ADR 0037).",
    )
    messages: list[IndiMessage] = Field(default_factory=list[IndiMessage])


type CameraRoleName = Literal["main_camera", "guide_camera"]
type ConnectionName = Literal["disconnected", "connecting", "connected", "disconnecting"]
type DeviceStatusName = Literal[
    "waiting", "connecting", "ready", "error", "disconnected", "unresponsive"
]


class ProfileSummary(StateModel):
    name: str
    solve_exposure: float = Field(
        description="Seconds of the frames NOCS solves to point, as saved (`solving.exposure`)."
    )
    forecast: ForecastProvider | None = Field(
        description="Where tonight's forecast comes from, as saved (`forecast.provider`)."
    )


class RoleState(StateModel):
    driver: str
    device: str | None = Field(description="INDI device name, once known.")
    status: DeviceStatusName = Field(
        description="unresponsive: connected, but it stopped answering a command (ADR 0030)."
    )
    error: str | None
    unresponsive_since: str | None = Field(description="When it was noticed unresponsive, UTC.")


class PortDetection(StateModel):
    """A serial port search in progress (ADR 0048)."""

    device: str = Field(description="INDI device being looked for.")
    port: str = Field(description="The port being tried.")
    attempt: int = Field(ge=1, description="Which try this is, from 1.")
    attempts: int = Field(ge=1, description="How many ports there are to try.")


class EquipmentState(StateModel):
    profiles: dict[str, ProfileSummary]
    active: str | None = Field(description="Id of the selected profile.")
    connection: ConnectionName
    error: str | None = Field(description="Why the profile cannot be connected right now.")
    devices: dict[Role, RoleState] = Field(description="Roles of the active profile.")
    detecting: PortDetection | None = Field(
        description="The serial port search in progress, connecting or from the editor."
    )


type FrameTypeName = Literal["light", "dark", "bias", "flat"]
type SavedFrameTypeName = Literal[
    "light",
    "dark",
    "bias",
    "flat",
    "stack",
    "timelapse",
    "master_dark",
    "master_bias",
    "master_flat",
]
"""What a saved frame can be: a camera's frame types, live stacks, timelapse videos and
masters."""
type JobStateName = Literal["running", "succeeded", "failed", "cancelled"]


class ValueRange(StateModel):
    min: float
    max: float


class Region(StateModel):
    """Part of the sensor, in unbinned pixels."""

    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(ge=1)
    height: int = Field(ge=1)


class CropRegion(Region):
    """A crop the main camera offers, centred on its sensor."""

    name: Crop


class SensorInfo(StateModel):
    width: int
    height: int
    pixel_size: float = Field(description="Micrometres.")
    bits: int


class FrameGuiding(StateModel):
    """How guiding went during a frame (ADR 0024)."""

    rms_ra: float | None = Field(description="Arcseconds; None without the pixel scale.")
    rms_dec: float | None
    rms_total: float | None
    steps: int
    lost: int = Field(description="Guide frames without the star.")


class FrameInfo(StateModel):
    exposure: float
    frame_type: FrameTypeName
    format: str = Field(description="File extension sent by the driver, e.g. .fits.")
    size: int = Field(description="Bytes.")
    time: str = Field(description="UTC, ISO 8601, when the image arrived.")
    id: int | None = Field(description="Catalog id of the saved frame; None if it was not saved.")
    path: str | None = Field(description="Where it was saved, below <destination>/NOCS/.")
    destination: str | None = Field(description="Id of the destination it was saved to.")
    guiding: FrameGuiding | None = Field(description="None: PHD2 did not guide meanwhile.")


class PreviewStretch(StateModel):
    shadows: float = Field(
        description="Data at or below this turns black; 0..1 of the 16-bit scale."
    )
    midtones: float = Field(description="Data that turns mid grey; 0..1 of the 16-bit scale.")


class Preview(StateModel):
    url: str = Field(description="JPEG, at most 1920 px wide; immutable.")
    width: int
    height: int
    color: bool
    stars: int
    hfr: float | None = Field(description="Median half-flux radius, unbinned pixels.")
    histogram: list[int] = Field(
        description="256 equal bins of the linear data (sampled), over where most of it is."
    )
    histogram_start: int = Field(description="ADU at the lower edge of the first bin.")
    histogram_step: int = Field(description="ADU per bin.")
    minimum: int = Field(description="Darkest sampled value, ADU; may be below the bins.")
    maximum: int = Field(description="Brightest sampled value, ADU; may be above the bins.")
    histogram_full: list[int] = Field(
        description="256 equal bins of the linear data (sampled) over the whole 16-bit scale,"
        " 0..65535 ADU."
    )
    stretch: list[PreviewStretch] = Field(
        description="How the automatic stretch drew each channel: one for mono; red, green"
        " and blue for colour."
    )
    frame_width: int = Field(description="The frame's own width in pixels, as binned.")
    frame_height: int
    binning: int | None = Field(description="The camera's binning for the frame.")
    exposure: float
    frame_type: FrameTypeName
    time: str = Field(description="UTC, ISO 8601, when the frame arrived.")
    seconds: float = Field(description="Time the worker took.")


class CameraField(StateModel):
    focal_length: float = Field(description="Effective focal length (with reducer), mm.")
    scale: float = Field(description="Arcseconds per binned pixel.")
    width: float = Field(description="Degrees across a frame (its x axis).")
    height: float = Field(description="Degrees along a frame's y axis.")


class CameraVideo(StateModel):
    """What the camera's video stream allows (the Video view)."""

    exposure_range: ValueRange | None = Field(description="Seconds per video frame.")
    depths: list[int] = Field(description="Bits per pixel the stream can have: 8, 16.")


class CameraState(StateModel):
    device: str
    exposing: bool
    remaining: float | None = Field(description="Seconds left in the current exposure.")
    temperature: float | None = Field(description="Sensor temperature, °C; None if unknown.")
    can_cool: bool = Field(description="The sensor temperature can be set (a cooled camera).")
    cooler: bool | None = Field(description="Cooler on; None if the camera has none.")
    cooler_power: float | None = Field(description="As reported by the driver; units vary.")
    target: float | None = Field(description="Cooling target set through NOCS, °C.")
    ramp: float | None = Field(description="Cooling rate limit, °C/min; 0 = unlimited.")
    exposure: float = Field(
        description="Seconds; the last one set or used through NOCS (INDI keeps none)."
    )
    gain: float | None
    gain_range: ValueRange | None
    offset: float | None
    offset_range: ValueRange | None
    binning: list[int] = Field(min_length=2, max_length=2)
    max_binning: int
    region: Region = Field(description="What the driver reads out now.")
    crop: Crop | None = Field(
        description="Main camera: the crop its exposures read out (the profile's, when the "
        "camera offers it; full: the whole sensor). None: a camera without crops."
    )
    crops: list[CropRegion] = Field(
        description="The crops the camera offers, the whole sensor first; empty for the guide"
        " camera and for a camera that cannot read out a region."
    )
    frame_type: FrameTypeName
    sensor: SensorInfo
    bayer: str | None = Field(description="Color filter pattern (e.g. RGGB); None for mono.")
    field: CameraField | None = Field(
        description="What a frame covers with the current binning and crop; None without"
        " the role's optics in the profile or while the sensor is unknown."
    )
    last_frame: FrameInfo | None
    preview: Preview | None = Field(description="Latest preview, from any exposure or loop.")
    solvable: bool = Field(
        default=False, description="The preview's frame is kept to solve it (main camera)."
    )
    saved: bool = Field(
        default=False,
        description="The frame behind the preview is saved: Explore's Save has nothing to do.",
    )
    used_by: Literal["phd2"] | None = Field(
        description="Another client drives the camera (PHD2, ADR 0023): NOCS shows its frames"
        " and takes none of its own."
    )
    video: CameraVideo | None = Field(
        default=None, description="None: the driver streams no video (no SER recording)."
    )


class JobInfo(StateModel):
    kind: str
    resources: list[str] = Field(description="Equipment roles the job locks.")
    state: JobStateName
    progress: float | None = Field(description="0 to 1; None while unknown.")
    message: str | None
    error: str | None
    result: Any = Field(description="Kind-specific; for exposures, a FrameInfo.")
    started: str
    finished: str | None
    suspended: bool = Field(
        default=False,
        description="Its locks are lent to others until it resumes (a paused sequence).",
    )


class StorageDestination(StateModel):
    id: str = Field(description='"internal", or the volume\'s filesystem UUID (or mount:<path>).')
    label: str
    path: str = Field(description="Directory frames are saved below, as NOCS/….")
    fs: str = Field(description="Filesystem type, e.g. ext4 or exfat.")
    total: int = Field(description="Bytes.")
    free: int = Field(description="Bytes available to nocsd.")
    writable: bool
    system: bool = Field(description="On the same disk as the operating system.")
    sd: bool = Field(description="On an SD card (slower, wears out sooner; still supported).")
    removable: bool = Field(description="On a USB drive.")
    ejectable: bool = Field(description="NOCS can eject it here (ADR 0027).")
    formattable: bool = Field(description="NOCS can erase and format its disk here.")
    disk: str | None = Field(description="The USB disk it is on, e.g. sda; None if not USB.")
    internal: bool


class UnmountedDrive(StateModel):
    device: str = Field(description="e.g. /dev/sda1.")
    label: str = Field(description="Its filesystem label, else its UUID, else the disk's model.")
    fs: str = Field(description="Filesystem type; empty if unknown or blank.")
    error: str | None = Field(
        description="Why NOCS could not mount it; None while it does not try (not here, or"
        " ejected and still plugged in)."
    )
    disk: str = Field(description="The disk it is on, e.g. sda.")
    formattable: bool = Field(description="NOCS can erase and format its disk here.")


class UsbDisk(StateModel):
    name: str = Field(description="e.g. sda.")
    model: str = Field(description="As the disk reports it; may be empty.")
    size: int = Field(description="Bytes.")
    identity: str = Field(description="Sent back to format it: not another disk under its name.")
    drives: list[str] = Field(description="Labels of the filesystems on it, all erased.")


class StorageState(StateModel):
    destinations: list[StorageDestination] = Field(description="Internal, then mounted drives.")
    unmounted: list[UnmountedDrive] = Field(
        description="USB drives plugged in but not mounted: unplug an ejected one."
    )
    disks: list[UsbDisk] = Field(description="USB disks plugged in, with the drives on each.")
    choice: str = Field(description='"auto" (an external drive if any, else internal) or an id.')
    destination: str | None = Field(description="Where the next frame would go; None if nowhere.")
    error: str | None = Field(description="Why frames cannot be saved right now.")
    target: str | None = Field(description="Target name for lights.")
    template: str = Field(description="File name template.")


type NorthSouth = Literal["north", "south"]
type WestEast = Literal["west", "east"]


class MountMotion(StateModel):
    ns: NorthSouth | None
    we: WestEast | None


class MountSite(StateModel):
    latitude: float = Field(description="Degrees, north positive.")
    longitude: float = Field(description="Degrees, east positive (-180..180).")
    elevation: float = Field(description="Metres.")


class AltitudeLimits(StateModel):
    enabled: bool
    lower: float = Field(description="Degrees.")
    upper: float = Field(description="Degrees.")


class MeridianLimits(StateModel):
    flip: bool = Field(description="The mount flips by itself at the limit.")
    limit: float = Field(description="Degrees past the meridian.")


class MountLimits(StateModel):
    """Limits the mount enforces itself, when its driver exposes them (read only)."""

    altitude: AltitudeLimits | None
    meridian: MeridianLimits | None


class MountState(StateModel):
    device: str
    ra: float = Field(description="Apparent (JNow) right ascension, hours.")
    dec: float = Field(description="Apparent (JNow) declination, degrees.")
    ra_j2000: float = Field(description="Hours.")
    dec_j2000: float = Field(description="Degrees.")
    alt: float | None = Field(
        description="Degrees; from the driver, or computed when the site and time are known."
    )
    az: float | None = Field(description="Degrees from north through east.")
    slewing: bool
    tracking: bool
    track_mode: str | None = Field(description="e.g. sidereal, lunar, solar, custom.")
    track_modes: list[str]
    parked: bool
    parking: bool = Field(description="Parking or unparking right now.")
    can_park: bool
    can_home: bool
    homing: bool
    pier_side: Literal["east", "west", "unknown"]
    moving: MountMotion = Field(description="Manual motion (slew pad), axis by axis.")
    moved_by: str | None = Field(description="Paired device whose slew pad holds the mount.")
    slew_rate: str | None = Field(description="Speed of manual motion, a name in slew_rates.")
    slew_rates: list[str] = Field(description="Slowest first, as the driver names them.")
    slew_rate_labels: list[str] = Field(
        description="What the driver calls each of slew_rates (the AM5's 10x: 1440x)."
    )
    time: str | None = Field(description="The mount's clock as it last reported it, UTC.")
    site: MountSite | None = Field(description="Where the mount believes it is.")
    site_check: Literal["same", "different", "unknown", "no_site"] = Field(
        description="The mount's site against the box's active site."
    )
    site_sent: bool = Field(description="NOCS sent the site since the mount became ready.")
    time_sent: bool = Field(
        description="NOCS sent the time since the mount became ready; go to waits for both."
    )
    limits: MountLimits
    sun_acknowledged: bool = Field(
        description="The owner acknowledged the Sun's warning today (the site's date): go to"
        " near the Sun is allowed (ADR 0049)."
    )


class ClockState(StateModel):
    offset: float | None = Field(
        description="Seconds the clients' clock is ahead of the system clock; None until a"
        " client reports it."
    )
    measured: str | None = Field(description="When it was last reported, UTC.")
    corrected: bool = Field(
        description="The system clock is more than 5 s off: NOCS uses the clients' time for"
        " frame times, nights and the mount."
    )
    source: Literal["gps", "ntp", "client", "none"] | None = Field(
        description="What keeps the system clock: a GPS or NTP servers (through chrony or"
        " systemd-timesyncd), a client's time that NOCS set it to (ADR 0029), or nothing;"
        " None until NOCS has looked."
    )


type OutputKindName = Literal["dc", "dew", "usb", "variable"]


class PowerOutput(StateModel):
    id: str = Field(description="<kind>:<n>, numbered from 1 in the driver's order (ADR 0017).")
    kind: OutputKindName
    label: str = Field(description="The profile's label, else the driver's.")
    on: bool
    current: float | None = Field(description="Amperes, when the box measures this output.")
    duty: float | None = Field(
        description="Dew heaters: power in percent; while off, what it gets when switched on."
    )
    voltage: float | None = Field(description="Variable outputs: volts while on.")
    voltages: list[float] = Field(description="Variable outputs: the voltages it can be set to.")
    feeds: list[Role] = Field(description="Roles the profile says this output powers.")


class PowerInputState(StateModel):
    voltage: float | None
    current: float | None = Field(description="Total current drawn, A.")
    power: float | None = Field(description="W")


class PowerState(StateModel):
    device: str
    outputs: list[PowerOutput]
    auto_dew: bool | None = Field(
        description="The box drives its dew heaters itself; None: it cannot."
    )
    auto_dew_aggression: float | None = Field(description="Percent (Pegasus boxes).")
    input: PowerInputState | None


class WeatherState(StateModel):
    device: str
    temperature: float | None = Field(description="°C")
    humidity: float | None = Field(description="Relative humidity, %.")
    dew_point: float | None = Field(
        description="°C: the sensor's, or computed from temperature and humidity."
    )


class FocuserBacklash(StateModel):
    """How autofocus takes up this physical focuser's backlash (ADR 0021)."""

    direction: Literal["outward", "inward"] = Field(
        description="Which way every position is reached."
    )
    overshoot: int | None = Field(
        description="Steps past a target when moving the other way; None: one sweep step."
    )


class FocuserCalibrationRecord(StateModel):
    """The last calibration that succeeded (ADR 0044)."""

    measured: str = Field(description="When it finished, UTC ISO 8601.")
    profile: str | None = Field(description="The equipment profile it was measured with.")
    inward: list[int] = Field(description="Motion lost reversing to move inward, steps.")
    outward: list[int] = Field(description="Motion lost reversing to move outward, steps.")
    overshoot: int = Field(description="The overshoot that passed the round trips.")
    noise: float = Field(
        description="Noise of a frame's position on the arm, steps (standard deviation)."
    )
    min_step: int = Field(description="The smallest significant move, steps.")
    microns_per_step: float | None = Field(description="None without the optics.")
    focus_zone: int | None = Field(
        description="The critical focus zone, steps; None without the optics."
    )
    slip: bool = Field(description="The optics followed the motor only in part.")


class FocuserState(StateModel):
    device: str
    key: str = Field(description="The physical focuser: serial:<number> or device:<name>.")
    position: int = Field(description="Steps.")
    max_position: int | None = Field(description="Highest position the driver accepts.")
    moving: bool
    target: int | None = Field(description="Where the move NOCS is running goes.")
    temperature: float | None = Field(description="Its probe, °C; None if it has none.")
    can_abort: bool
    backlash: FocuserBacklash
    driver_backlash: int | None = Field(
        description="Steps the driver compensates itself on a reversal; None: off (ADR 0044)."
    )
    calibration: FocuserCalibrationRecord | None


class FilterWheelState(StateModel):
    device: str
    key: str | None = Field(
        description="The physical wheel: serial:<number> or device:<name>; None while"
        " it is being identified (ADR 0016)."
    )
    label: str = Field(description="The user's name for this wheel; may be empty.")
    slot: int | None = Field(description="1-based; None while unknown.")
    filter: str | None = Field(description="Name of the current slot; None if it has none.")
    names: list[str] = Field(description="One per slot, as the driver has them; empty = none.")
    slots: int
    moving: bool
    confirmed: bool = Field(
        description="The user said what sits in each slot; false for a wheel NOCS has not"
        " seen before, which keeps its driver's names."
    )


class StarDatabase(StateModel):
    name: str = Field(description="As ASTAP calls it, e.g. D50.")
    min_fov: float = Field(description="Smallest frame height it solves, degrees.")
    max_fov: float = Field(description="Largest frame height it solves, degrees.")


class SolutionState(StateModel):
    ra: float = Field(description="Centre of the frame, J2000, hours.")
    dec: float = Field(description="Centre of the frame, J2000, degrees.")
    rotation: float = Field(
        description="Position angle of the top of the image as shown, degrees east of north."
    )
    scale: float = Field(description="Arcseconds per pixel of the solved image.")
    mirrored: bool = Field(description="The image as shown is a mirror view of the sky.")
    fov: list[float] = Field(min_length=2, max_length=2, description="Degrees across x and y.")
    hinted: bool = Field(description="Solved near the hint; false: by searching the whole sky.")
    seconds: float = Field(description="Time ASTAP took.")
    time: str = Field(description="UTC, ISO 8601, when it was solved.")
    taken: str | None = Field(
        description="UTC, ISO 8601, mid-exposure of the frame; None when the caller did not say."
    )
    mount: SkyPosition | None = Field(
        description="Where the mount said it pointed as the frame started, J2000."
    )
    offset: PointingOffset | None = Field(
        description="From the mount's position to where the frame points: its centre, or the"
        " eyepiece's place when there is one."
    )
    synced: bool = Field(description="The mount was synced to this solution.")


class SkyPosition(StateModel):
    ra: float = Field(description="J2000, hours.")
    dec: float = Field(description="J2000, degrees.")


class PointingOffset(StateModel):
    angle: float = Field(description="Arcminutes on the sky.")
    ra: float = Field(description="Arcminutes on the sky along RA (scaled by cos Dec), east +.")
    dec: float = Field(description="Arcminutes, north +.")


type SolveFailureReason = Literal[
    "unavailable", "no_database", "no_stars", "no_solution", "unreadable", "error"
]


class SolveFailure(StateModel):
    reason: SolveFailureReason = Field(
        description="unavailable: ASTAP is not installed; no_database: none for the field;"
        " unreadable: ASTAP could not read the image."
    )
    message: str
    time: str = Field(description="UTC, ISO 8601.")


class SolverState(StateModel):
    available: bool = Field(description="ASTAP is installed.")
    version: str | None
    databases: list[StarDatabase]
    solving: bool
    last: SolutionState | None = Field(description="The most recent solution.")
    failure: SolveFailure | None = Field(
        description="Why the latest attempt failed; None after a solution."
    )


class CenteringFailure(StateModel):
    reason: SolveFailureReason
    message: str


class CenteringAttempt(StateModel):
    aim: SkyPosition = Field(description="Where the mount was sent.")
    solution: SkyPosition | None = Field(
        description="Where the frame points: its centre, or the eyepiece's place; None: not solved."
    )
    error: PointingOffset | None = Field(description="From the target to where the frame points.")
    synced: bool = Field(description="The mount was synced to the solution.")
    failure: CenteringFailure | None = Field(description="Why the frame was not solved.")


class JnowPosition(StateModel):
    ra: float = Field(description="JNow, hours.")
    dec: float = Field(description="JNow, degrees.")


class PolarAxisError(StateModel):
    """Arcminutes from the mount's RA axis to the celestial pole of the date (ADR 0034)."""

    altitude: float = Field(description="Positive: the axis points above the pole.")
    azimuth: float = Field(description="On the sky; positive: the axis points east of the pole.")
    total: float


class PolarPoint(StateModel):
    aim: JnowPosition = Field(description="Where the mount was sent (the first: where it was).")
    solution: SkyPosition | None = Field(description="Centre of the frame; None: not solved yet.")
    hour_angle: float | None = Field(description="Of the solution, hours, west positive.")
    dec: float | None = Field(description="Of the solution, of the date, degrees.")
    taken: str | None = Field(description="Mid-exposure.")
    failures: list[CenteringFailure] = Field(description="Frames taken again in place.")


class PolarKnobs(StateModel):
    """How far the knobs moved the axis between two frames, arcminutes."""

    altitude: float = Field(description="Up positive.")
    azimuth: float = Field(description="East positive, on the sky.")


class PolarUpdate(StateModel):
    taken: str
    axis: PolarAxisError | None
    knobs: PolarKnobs | None = Field(description="None: the frame was not solved.")
    failure: CenteringFailure | None


class PolarOptionsState(StateModel):
    exposure: float | None = Field(description="Seconds; None: the profile's solving exposure.")
    binning: int | None
    step: float = Field(description="Degrees of each turn of the RA axis.")
    side: Literal["east", "west"] = Field(description="Where the RA axis turns to.")
    tolerance: float = Field(description="Arcminutes.")
    back: bool = Field(description="Go back to the start when finishing.")


class PolarAlignmentState(StateModel):
    """The running polar alignment, or the most recent one (ADR 0034)."""

    job: str
    state: Literal["running", "succeeded", "failed", "cancelled"]
    phase: Literal["solving", "turning", "settling", "adjusting", "returning"] | None = Field(
        description="While running; adjusting: the user turns the knobs."
    )
    options: PolarOptionsState
    start: JnowPosition = Field(description="Where the mount pointed at the start.")
    points: list[PolarPoint]
    rotation: list[float] = Field(description="Degrees the RA axis turned between the points.")
    axis: PolarAxisError | None = Field(description="None until the three points are solved.")
    aligned: bool = Field(description="The error is within the tolerance.")
    updates: list[PolarUpdate] = Field(description="Frames while adjusting, the latest 60.")
    warning: str | None
    error: str | None = Field(description="Why it failed.")
    started: str
    finished: str | None


type PreparationReason = Literal[
    "not_connected", "no_site", "no_solver", "no_database", "parked", "no_phd2"
]


class PreparationBlocker(StateModel):
    reason: PreparationReason = Field(
        description="not_connected: the profile (role None) or that role's device is not"
        " ready; no_site: the box has no active site; no_solver: ASTAP is not installed;"
        " no_database: no star database solves the main camera's field; parked: the mount"
        " is parked; no_phd2: NOCS cannot reach PHD2."
    )
    role: Role | None = Field(description="With not_connected: the device that is not ready.")
    message: str


class PreparationStep(StateModel):
    applies: bool = Field(description="The active profile has the devices the step uses.")
    blockers: list[PreparationBlocker] = Field(
        description="What stops the step now, the most basic first; empty: it can run."
    )


class PreparationState(StateModel):
    """Whether each step of Tonight's checklist can run (ADR 0041). What a step settles
    on its own screen (where the mount points, a target to frame) is not a blocker."""

    polar_align: PreparationStep
    focus: PreparationStep
    frame: PreparationStep
    guide: PreparationStep


class CenteringState(StateModel):
    """The running centring, or the most recent one."""

    job: str
    state: Literal["running", "succeeded", "failed", "cancelled"]
    phase: Literal["slewing", "settling", "solving"] | None = Field(description="While running.")
    method: Literal["sync", "offset"] = Field(
        description="sync: the mount is synced to each frame; offset: the next go to aims"
        " off by what the frame missed."
    )
    target: SkyPosition
    tolerance: float = Field(description="Arcminutes.")
    max_attempts: int
    attempts: list[CenteringAttempt]
    error: str | None = Field(description="Why it failed.")
    started: str
    finished: str | None


type FinderBody = Literal["sun", "moon"]


class FinderOptionsState(StateModel):
    radius: float = Field(description="Degrees searched around the body (or the mount).")
    exposure: float = Field(description="Seconds the search starts with.")
    binning: int | None = Field(description="None: the camera's largest up to 4.")
    tolerance: float = Field(description="Arcminutes.")
    here: bool = Field(description="The search was centred where the mount pointed.")
    sync: bool
    track: bool


class FinderDisc(StateModel):
    """The latest frame's disc, pixels of that frame."""

    found: bool
    x: float | None = Field(description="The disc's centre; it may lie outside the frame.")
    y: float | None
    radius: float | None
    width: int
    height: int
    background: float = Field(description="The frame's median level, of the full scale.")


class FinderOffset(StateModel):
    """Arcminutes on the sky from the body's position."""

    east: float
    north: float


class FinderState(StateModel):
    """The running Sun or Moon finder, or the most recent one (ADR 0049)."""

    job: str
    body: FinderBody
    state: Literal["running", "succeeded", "failed", "cancelled"]
    phase: Literal["tracking", "searching", "calibrating", "centring", "syncing"] = Field(
        description="The step it is at, or the one it ended at."
    )
    options: FinderOptionsState
    exposure: float = Field(description="Seconds of the frames now.")
    binning: int | None = Field(description="Of the frames; None until the run starts them.")
    searched: int = Field(description="Points of the search looked at.")
    positions: int = Field(description="Points of the search in all.")
    skipped: int = Field(
        description="Points near the Sun not looked at, before its warning is acknowledged."
    )
    frames: int
    disc: FinderDisc | None
    offset: FinderOffset | None = Field(
        description="Where the mount aims from the body; once centred: how far off the mount"
        " pointed, before the sync."
    )
    error: float | None = Field(
        description="Arcminutes from the disc's centre to where it goes: the frame's centre, or"
        " the eyepiece's place."
    )
    attempts: int = Field(description="Moves made to centre it.")
    track_mode: str | None = Field(description="The rate set; None: the mount's own.")
    synced: bool
    warning: str | None
    failure: str | None = Field(description="Why it failed.")
    started: str
    finished: str | None


class AutofocusPoint(StateModel):
    position: int
    hfr: float | None = Field(description="Median HFR, unbinned px; None without enough stars.")
    stars: int


class AutofocusFit(StateModel):
    """The V-curve ``hfr = a·√(1 + ((x - c)/b)²)`` (ADR 0021)."""

    a: float = Field(description="HFR at best focus, px.")
    b: float = Field(description="Steps from best focus at which the HFR is √2·a.")
    c: float = Field(description="Best focus position, steps.")
    r_squared: float


class AutofocusState(StateModel):
    """The running autofocus, or the most recent one."""

    job: str
    state: Literal["running", "succeeded", "failed", "cancelled"]
    phase: Literal["starting", "sweeping", "moving", "checking", "restoring"] | None = Field(
        description="While running."
    )
    started: str
    finished: str | None
    step: int
    start_position: int
    start_hfr: float | None
    start_stars: int | None
    temperature: float | None = Field(description="The focuser's probe at the start, °C.")
    ambient: float | None = Field(description="The weather role's temperature at the start, °C.")
    filter: str | None = Field(description="The filter in place.")
    points: list[AutofocusPoint] = Field(description="Measured so far, by position.")
    fit: AutofocusFit | None
    position: int | None = Field(description="Best focus, once the run checked it.")
    hfr: float | None = Field(description="Of the last frame, at ``position``.")
    stars: int | None
    problem: (
        Literal[
            "no_stars",
            "too_few_stars",
            "not_turning",
            "flat",
            "bad_fit",
            "worse",
            "backlash",
            "missed",
        ]
        | None
    )
    detail: str | None = Field(description="Why it failed.")
    suggested_step: int | None = Field(
        description="A step that would put the sweep's ends at 2.5 times the best HFR."
    )
    suggested_overshoot: int | None = Field(
        default=None,
        description=(
            "For backlash: an overshoot that would take it up. In a run that succeeded:"
            " the overshoot that reached the best focus after the saved one missed it."
        ),
    )


class FocusCalibrationBest(StateModel):
    position: int = Field(description="Autofocus's best focus.")
    hfr: float = Field(description="The fitted curve's best HFR (a), px.")
    width: float = Field(description="The curve's width (b), steps.")


class FocusCalibrationReversal(StateModel):
    towards: Literal["outward", "inward"] = Field(description="Which way the focuser reversed to.")
    lost: int = Field(description="Steps the optics did not follow.")
    slip: bool = Field(description="Then they followed the motor only in part.")


class FocusCalibrationTrip(StateModel):
    target: int
    measured: int | None = Field(description="Where the frame put the optics; None: no stars.")
    ok: bool
    overshoot: int


class FocusCalibrationState(StateModel):
    """The running focuser calibration, or the most recent one (ADR 0044)."""

    job: str
    state: Literal["running", "succeeded", "failed", "cancelled"]
    phase: (
        Literal["focusing", "ruler", "reversing", "round_trips", "returning", "restoring"] | None
    ) = Field(description="While running.")
    started: str
    finished: str | None
    start_position: int
    direction: Literal["outward", "inward"] = Field(description="The approach direction.")
    best: FocusCalibrationBest | None
    ruler: list[AutofocusPoint] = Field(description="Frames on the arm past the best focus.")
    reversals: list[FocusCalibrationReversal]
    overshoot: int | None = Field(description="Being tried in the round trips, or the result.")
    trips: list[FocusCalibrationTrip]
    noise: float | None = Field(
        description="Noise of a frame's position on the arm, steps (standard deviation)."
    )
    min_step: int | None = Field(description="The smallest significant move, steps.")
    microns_per_step: float | None
    focus_zone: int | None = Field(description="The critical focus zone, steps.")
    suggested_step: int | None = Field(description="Autofocus's suggestion for the sweep.")
    slip: bool
    hfr: float | None = Field(description="At the best focus, at the end.")
    driver_backlash: int | None = Field(
        description="Steps the driver compensated itself until the calibration turned that off."
    )
    problem: (
        Literal[
            "driver_backlash",
            "autofocus",
            "too_few_stars",
            "not_an_arm",
            "no_movement",
            "travel",
            "not_repeatable",
            "missed",
        ]
        | None
    )
    detail: str | None


class Phd2Server(StateModel):
    host: str
    port: int
    connected: bool
    version: str | None
    error: str | None = Field(description="Why NOCS cannot reach PHD2.")


type Phd2AppState = Literal[
    "Stopped", "Selected", "Calibrating", "Guiding", "LostLock", "Paused", "Looping"
]


class GuidingCalibration(StateModel):
    ra_angle: float = Field(description="Of the RA axis on the guide camera, degrees.")
    ra_rate: float = Field(description="Pixels per second of an RA pulse.")
    dec_angle: float
    dec_rate: float
    declination: float | None = Field(description="Where it was calibrated, degrees.")


class GuidingCalibrationStep(StateModel):
    """PHD2's calibration as it goes."""

    direction: Literal["west", "east", "backlash", "north", "south", "nudge", "other"] = Field(
        description="west, then east back: the RA axis; backlash: clearing Dec's; north,"
        " then south back: the Dec axis; nudge: bringing the star back to the start."
    )
    step: int = Field(description="Of this direction, as PHD2 counts it.")
    distance: float = Field(description="Pixels the star moved since the direction began.")


class GuidingAlert(StateModel):
    message: str = Field(description="PHD2's own words.")
    kind: str = Field(description="PHD2's type: info, question, warning or error.")
    time: str = Field(description="UTC, ISO 8601.")
    code: Literal["camera_streaming"] | None = Field(
        default=None,
        description="An alert NOCS recognises and explains in its own words. camera_streaming:"
        " PHD2's first exposure after connecting got no frame in time, and it takes the guide"
        " camera's video stream instead until PHD2 restarts.",
    )


class GuideEntryModel(StateModel):
    """One entry of the guiding graph (``nocs.guiding.stats``)."""

    seq: int = Field(description="Increasing; ask for entries after the last one seen.")
    kind: Literal["step", "lost", "dither"]
    time: float = Field(description="PHD2's timestamp, Unix seconds.")
    ra: float | None = Field(description="Step: raw RA distance, px; dither: the RA move.")
    dec: float | None
    ra_pulse: int = Field(description="Milliseconds, positive towards west.")
    dec_pulse: int = Field(description="Milliseconds, positive towards north.")
    snr: float | None
    hfd: float | None = Field(description="Pixels.")
    mass: float | None
    settling: bool


class GuidingStats(StateModel):
    """Over the last 100 steps that were not settling; RMS as PHD2's graph (std. dev.)."""

    seq: int = Field(description="Of the newest entry.")
    steps: int
    rms_ra: float | None = Field(description="Arcseconds; None without the pixel scale.")
    rms_dec: float | None
    rms_total: float | None
    rms_ra_px: float | None
    rms_dec_px: float | None
    rms_total_px: float | None
    peak_ra_px: float | None
    peak_dec_px: float | None
    lost: int = Field(description="Frames without the star among the last 100 entries.")
    last: GuideEntryModel | None


class GuidingState(StateModel):
    phd2: Phd2Server
    managed: bool = Field(description="NOCS writes PHD2's settings from the profile (ADR 0022).")
    settings: Literal["none", "pending", "applying", "applied", "failed", "user"] = Field(
        description="none: nothing to apply yet (no profile, or its guide camera or mount not"
        " ready); pending: waiting for PHD2 to stop; applying: PHD2 restarting with them;"
        " user: PHD2 runs the settings its user chose."
    )
    profile: str | None = Field(description="The PHD2 profile in use.")
    app_state: Phd2AppState | None = Field(description="PHD2's state; None while unknown.")
    equipment: bool = Field(
        description="PHD2 is connected to the guide camera and the mount, which is then"
        " PHD2's (ADR 0023)."
    )
    exposure: float | None = Field(description="PHD2's exposure, seconds; None while unknown.")
    calibration: GuidingCalibration | None = Field(description="None: PHD2 is not calibrated.")
    calibrating: GuidingCalibrationStep | None = Field(
        default=None, description="While PHD2 calibrates: its latest step."
    )
    settling: bool = Field(description="PHD2 waits for the star to settle.")
    alert: GuidingAlert | None = Field(description="The last thing PHD2 warned about.")
    streaming: bool = Field(
        description="PHD2 takes the guide camera's video stream instead of exposures (its"
        " fallback when the first frame after connecting does not arrive), which guides worse:"
        " it lasts until PHD2 restarts, not only until its equipment reconnects."
    )
    restarting: bool = Field(description="NOCS restarts PHD2 (``POST /api/guiding/restart``).")
    pixel_scale: float | None = Field(description="Of the guide camera, arcseconds per pixel.")
    stats: GuidingStats | None = Field(description="None until PHD2 guides.")
    error: str | None = Field(description="Why PHD2 does not run the profile's settings.")


type HealthWarningName = Literal["under_voltage", "throttled", "hot", "memory", "disk"]


class LastJoin(StateModel):
    ssid: str
    ok: bool
    error: str | None
    at: str | None = Field(description="UTC.")


class WifiInterface(StateModel):
    """A Wi-Fi interface of the box: the Pi's own or a USB adapter."""

    present: bool = Field(description="Plugged in; an unplugged one keeps its role.")
    usb: bool = Field(description="A USB adapter, not the computer's own Wi-Fi.")
    ap_capable: bool = Field(description="Its radio can be an access point (False unplugged).")
    role: Literal["station", "ap", "off"] = Field(
        description="The role the owner gave it: at most one station and one access point."
    )
    mode: Literal["ap", "station", "none"] = Field(description="What it is doing now.")
    ssid: str | None = Field(description="The network it joined, as a station.")


class NetworkState(StateModel):
    """The appliance's network, managed by nocs-system (ADR 0028)."""

    wifi: bool = Field(description="The box has a Wi-Fi device.")
    interfaces: dict[str, WifiInterface] = Field(
        description="The Wi-Fi interfaces by name: those plugged in and those with a role."
    )
    station: str | None = Field(
        description="The interface that joins the known networks (all interfaces share "
        "them). Without an access point interface, it opens an access point of its own when "
        "it has no network."
    )
    ap: str | None = Field(description="The interface that is the access point.")
    ethernet: bool = Field(description="A cable is connected.")
    country: str = Field(description='Regulatory country for the radio; "00" until set.')
    ap_ssid: str = Field(description="The access point's name, NOCS-xxxx by default.")
    set_up: bool = Field(
        description="The owner has set the access point's country and password (the first "
        "run, which comes before anything else until then); the default password may stay."
    )
    ap_default_password: bool = Field(
        description="The access point still has the default password (allowed, but anyone "
        "who read the quick start can join it)."
    )
    ap_clients: int = Field(description="Devices on the access point now.")
    known: list[str] = Field(description="Networks the box joins by itself.")
    joining: str | None = Field(description="The network being joined right now.")
    last_join: LastJoin | None


class UpgradablePackage(StateModel):
    name: str
    from_: str = Field(alias="from", description="The version installed.")
    to: str = Field(description="The version an update installs.")
    kind: Literal["nocs", "indi", "phd2", "system"] = Field(
        description="NOCS itself (nocs, nocs-appliance), INDI's packages, PHD2, or the rest "
        "of the system (Ubuntu's packages)."
    )
    security: bool = Field(description="It comes from a -security suite.")
    reboot: bool = Field(
        description="A new kernel or firmware: the box runs it only after a restart."
    )


class UpdatesState(StateModel):
    """Updates of the appliance from apt, installed only when the owner asks (ADR 0025)."""

    state: Literal["idle", "checking", "installing", "succeeded", "failed"]
    task: Literal["install", "rollback"] | None = Field(description="What ran last.")
    packages: list[UpgradablePackage] = Field(description="What an update would upgrade.")
    upgraded: list[UpgradablePackage] = Field(
        description="What the last install was to upgrade; empty after a new check."
    )
    reboot_required: bool = Field(
        description="Ubuntu asks for a restart of the box (/run/reboot-required), as after "
        "installing a new kernel."
    )
    checked: str | None = Field(description="When NOCS last looked, UTC.")
    installed: str | None = Field(description="The version of NOCS installed.")
    previous: str | None = Field(description="The version to go back to, if any.")
    error: str | None
    log: list[str] = Field(description="The last lines apt or dpkg wrote, while installing.")


class Share(StateModel):
    name: str = Field(description="The share's name, as a desktop shows it.")
    volume: str = Field(description='"internal", or the drive\'s filesystem UUID.')
    label: str | None = Field(description="The drive's label.")


class ShareState(StateModel):
    """The SMB share of the frames for desktop computers, read-only for guests and the
    published login nocs / nocs (ADR 0039)."""

    on: bool = Field(description="The owner switched it on.")
    running: bool = Field(description="smbd is running.")
    shares: list[Share] = Field(
        description="One per volume: its NOCS folder (Internal, then each USB drive)."
    )
    clients: int = Field(description="Computers connected now.")


class TailscaleHttps(StateModel):
    """HTTPS on the tailnet (``tailscale serve``), with a certificate for the box's name."""

    on: bool
    available: bool = Field(
        description="The tailnet gives certificates: an admin switches that on in Tailscale's "
        "admin console."
    )
    target: str = Field(
        description="What tailscale serve passes requests to; on a PC, the owner runs it."
    )


class TailscaleState(StateModel):
    """The box on a tailnet, as Tailscale says; the owner's devices on it may pair
    without the passphrase."""

    state: Literal["running", "needs_login", "needs_approval", "stopped", "starting"] = Field(
        description="running: on the tailnet; needs_login: not signed in; needs_approval: an "
        "admin of the tailnet must approve the box."
    )
    signing_in: bool = Field(
        description="A sign-in is pending: POST /api/system/tailscale/login gives its link."
    )
    name: str | None = Field(description="The box's MagicDNS name, e.g. nocs.tail1234.ts.net.")
    tailnet: str | None
    user: str | None = Field(
        description="The login of the user who owns the box's node: their devices may pair "
        "without the passphrase. None for a tagged node."
    )
    ips: list[str] = Field(description="The box's addresses on the tailnet.")
    https: TailscaleHttps | None = Field(
        description="None off the tailnet, without MagicDNS or where nocsd does not listen for it."
    )


class GpsState(StateModel):
    """A USB GPS through gpsd (ADR 0029); positions to 4 decimals, at most every 10 s."""

    connected: bool = Field(description="gpsd answers (a GPS may still be missing).")
    fix: Literal["none", "2d", "3d"]
    latitude: float | None = Field(description="Degrees, north positive.")
    longitude: float | None = Field(description="Degrees, east positive.")
    elevation: int | None = Field(description="Metres above sea level; 3D fixes only.")
    time: str | None = Field(description="The GPS's time of the fix, UTC.")
    site: str | None = Field(
        description="The saved site nearest to a 3D fix within 500 m (ADR 0038): the app "
        "offers it when it is not the active one, and to save a new site when there is none."
    )


class SavedSite(Site):
    zone: str = Field(
        description="The time zone the app shows the site's times in: its own, else the one "
        "at its position (ADR 0052)."
    )


class SitesState(StateModel):
    """The saved sites and the box's active one (ADR 0038)."""

    active: str | None = Field(description="The active site's id; None: no site is active.")
    saved: dict[str, SavedSite] = Field(description="Every saved site, by id.")


class ConnectedDevice(StateModel):
    id: str = Field(description="The paired device's id.")
    name: str = Field(description="The name it was paired with.")
    connections: int = Field(description="Pages it has open now (tabs, windows).")


class ClientsState(StateModel):
    """Who is connected now: paired devices, and how many observers (Tonight's Host)."""

    devices: list[ConnectedDevice] = Field(
        description="Connected paired devices by name; empty for observers (ADR 0047)."
    )
    observers: int = Field(description="Pages open without pairing (observer access).")


class ForecastState(StateModel):
    """Tonight's forecast for the active site, from the profile's provider (ADR 0051)."""

    provider: ForecastProvider
    fetched: str | None = Field(
        description="When the forecast was fetched, UTC; None: none yet for this site."
    )
    attempted: str | None = Field(description="The last attempt since nocsd started, UTC.")
    error: Literal["offline", "refused", "invalid"] | None = Field(
        description="Why the last attempt failed: no network or no answer, an HTTP error, or"
        " an answer that was not a forecast."
    )
    hours: list[ForecastHour] = Field(
        description="From the current hour on, while the forecast is less than 48 h old."
    )


class SystemHealth(StateModel):
    """Read every few seconds; None where the computer does not report it."""

    cpu_temperature: int | None = Field(description="°C.")
    fan: int | None = Field(description="Revolutions per minute, to the nearest 100.")
    under_voltage: bool | None = Field(
        description="The supply is too weak right now (Raspberry Pi only)."
    )
    under_voltage_seen: str | None = Field(
        description="When it was last too weak since nocsd started, UTC."
    )
    throttled: bool | None = Field(
        description="The CPU runs below its top speed: too hot or under-powered."
    )
    memory_used: int | None = Field(description="Percent.")
    disk_free: int | None = Field(description="Bytes free on the system disk, to 100 MB.")
    cpu_used: int | None = Field(
        description="Percent of the CPUs' time in use since the last reading (a few seconds"
        " ago), to 5 %; None at the first."
    )
    warnings: list[HealthWarningName] = Field(
        description="Most serious first: hot from 80 °C, memory from 90 %, disk under 2 GB."
    )


class SystemState(StateModel):
    """The box NOCS runs on (ADR 0027)."""

    hostname: str = Field(description="Also its mDNS name, <hostname>.local.")
    helper: bool = Field(description="nocs-system answers.")
    operations: list[str] = Field(
        description="What nocs-system performs here: power.reboot, power.poweroff,"
        " hostname.set. Empty on a PC unless its owner enables them."
    )
    error: str | None = Field(description="Why nocs-system does not answer.")
    health: SystemHealth | None = Field(description="None until the first reading.")


class SequencePlanRow(StateModel):
    filter: str | None
    exposure: float | None = Field(
        description="Seconds; None: a bias (the camera's shortest) or flats whose exposure "
        "is found."
    )
    count: int
    done: int = Field(
        description="Frames taken; flats whose exposure is found count only once done "
        "(`flats` has them as they come)."
    )
    delay: float = Field(
        default=0, description="Seconds from a frame's exposure to the next one's, at least."
    )


class SequencePlan(StateModel):
    target: str | None = Field(description="What the frames are named after, once known.")
    frame_type: Literal["light", "dark", "flat", "bias"]
    timelapse: bool = Field(default=False, description="Lights that are not stacked.")
    rows: list[SequencePlanRow]


class SequenceRun(StateModel):
    """A sequence's run in progress, or the last one (ADR 0031)."""

    run: str
    sequence: str = Field(description="Id of the saved sequence it runs.")
    name: str
    state: Literal["running", "pausing", "paused", "stopping", "ending", "finished"]
    started: str = Field(description="UTC, ISO 8601.")
    restarts: int = Field(description="Times it was resumed after nocsd restarted.")
    current: str | None = Field(description="Where in the tree: start, targets.0.1, end.0…")
    step: dict[str, Any] | None = Field(
        default=None,
        description="The instruction at `current` as stored (an exposure plan only as its kind "
        "and frame_type); None at a container or between steps.",
    )
    plans: dict[str, SequencePlan] = Field(
        description="Exposure plans (and flats whose exposure is found) by place in the tree, "
        "in its order."
    )
    outcome: Literal["completed", "stopped", "failed"] | None
    error: str | None
    next_frame: str | None = Field(
        default=None,
        description="When the next frame starts, while it waits for its group's delay; UTC, "
        "ISO 8601.",
    )
    prompt: Literal["light", "dark", "flat"] | None = Field(
        description="The run waits (paused) until the user readies the rig for these frames: "
        "uncovered, covered (darks and bias), on a panel."
    )
    target: str | None = Field(
        default=None, description="The plan's target being taken (its id), in a plan's run."
    )


class SequenceEvent(StateModel):
    time: str = Field(description="UTC, ISO 8601.")
    kind: Literal[
        "started",
        "resumed_after_restart",
        "action",
        "frame",
        "prompt",
        "trigger",
        "condition",
        "paused",
        "resumed",
        "failed",
        "recovery",
        "recovered",
        "skipped",
        "target",
        "ending",
        "ended",
    ]
    message: str
    path: str | None
    data: dict[str, Any] = Field(
        description="A frame's row, filter (None: none), exposure, done and count of its "
        "row, stars and HFR; an autofocus run's position and HFR…"
    )


class GroupMasterPreview(StateModel):
    url: str = Field(description="JPEG of the master, at most 1920 px wide; immutable.")
    width: int
    height: int


class GroupMasterState(StateModel):
    kind: Literal["dark", "bias", "flat"]
    frames: int
    filter: str | None
    path: str = Field(description="Below NOCS/ on its destination.")
    frame_id: int
    preview: GroupMasterPreview
    time: str = Field(description="UTC, ISO 8601, when it was saved.")


class SequenceState(StateModel):
    run: SequenceRun | None
    events: list[SequenceEvent] = Field(description="The run's most recent events, oldest first.")
    master: GroupMasterState | None = Field(
        default=None,
        description="The run's latest master of a group of darks, bias or flats.",
    )
    resuming: str | None = Field(
        default=None,
        description="Id of the sequence a restart interrupted, while NOCS waits for the rig to go"
        " on with it; None: none.",
    )


class TimelapseBuild(StateModel):
    target: str | None
    frames: int
    progress: float = Field(description="0..1.")


class TimelapseVideo(StateModel):
    target: str | None
    frames: int
    asked: int = Field(description="Frames taken: more than ``frames`` when some were left out.")
    fps: int
    frame_id: int = Field(description="Its id in the catalog, as a frame's.")
    path: str = Field(description="Below <destination>/NOCS/.")
    url: str = Field(description="Download URL.")
    size: int
    time: str = Field(description="When it was done; UTC, ISO 8601.")


class TimelapseFailure(StateModel):
    id: str = Field(description="To try it again or discard it (``/api/timelapse/{id}``).")
    target: str | None
    frames: int
    message: str = Field(description="Why it could not be made.")
    time: str | None = Field(description="UTC, ISO 8601.")


class TimelapseState(StateModel):
    """The videos of the sequences' timelapses, made in the background."""

    building: TimelapseBuild | None
    waiting: int = Field(description="Videos to make besides that one.")
    away: str | None = Field(description="Why one of those cannot be made now: its drive is away.")
    last: TimelapseVideo | None = Field(description="The latest made since nocsd started.")
    failed: list[TimelapseFailure] = Field(description="Kept until tried again or discarded.")


class FlatFilterState(StateModel):
    filter: str | None
    count: int
    done: int = Field(description="Flats kept.")
    exposure: float | None = Field(description="Seconds, the latest try.")
    level: float | None = Field(description="ADU of the latest frame (its strongest channel).")
    state: Literal["pending", "running", "done", "ended", "failed", "cancelled"] = Field(
        description="ended: the twilight left the limits after some flats."
    )
    message: str | None


class FlatsState(StateModel):
    """The flats wizard's run in progress or the last one (ADR 0036)."""

    source: Literal["panel", "sky"]
    state: Literal["running", "succeeded", "failed", "cancelled"]
    target: float = Field(description="ADU wanted.")
    tolerance: float = Field(description="Fraction of full scale around it.")
    filters: list[FlatFilterState]
    message: str | None = Field(description="What it waits for (the twilight), or None.")
    error: str | None


class StackSetup(StateModel):
    exposure: float
    gain: float | None
    offset: float | None
    binning: int | None
    width: int | None = Field(description="Pixels of the frames (before the stack's reduction).")
    height: int | None
    colour: bool = Field(description="A Bayer sensor: stacked one RGB pixel per cell.")


class StackCalibration(StateModel):
    dark: bool = Field(description="A dark (or bias) master is subtracted.")
    flat: bool = Field(description="A flat master is divided.")
    cosmetic: bool = Field(description="Without a dark, hot pixels are removed.")
    notes: list[str] = Field(description="What was found and used, or why not (English, logs).")
    dark_kind: Literal["dark", "bias"] | None = Field(
        description="What the subtracted master is made of; None: nothing subtracted."
    )
    dark_frames: int = Field(description="Frames in that master.")
    dark_failed: bool = Field(description="Darks or bias were found, but no master came of them.")
    flat_frames: int = Field(description="Frames in the flat master; 0: no flat.")
    flats_unused: bool = Field(
        description="Flats were found, but without their bias or dark flats, or the lights'."
    )
    flat_failed: bool = Field(description="Flats were found, but no master came of them.")


class StackOutcome(StateModel):
    """What happened to the latest frame offered to the stack."""

    accepted: bool
    reason: str | None = Field(description="Why it was left out; None when accepted.")
    cause: Literal["gate", "registration", "stars"] | None
    shift: list[float] | None = Field(description="Pixels (of the stack) it moved, x and y.")
    rotation: float | None = Field(description="Degrees it turned.")
    stars: int | None = Field(description="Stars paired with the reference.")
    rms: float | None = Field(description="Residual of those stars, pixels.")
    clipped: float | None = Field(description="Fraction of its values sigma-clipped.")
    hot_pixels: int | None = Field(description="Hot pixels removed (no dark).")
    seconds: float = Field(description="Time the worker took.")
    time: str = Field(description="UTC, ISO 8601, when the frame arrived.")
    frame_id: int | None = Field(description="The saved frame's id; None: not saved.")


class StackPreview(StateModel):
    url: str = Field(description="JPEG of the stack, at most 1920 px wide; immutable.")
    width: int
    height: int


class CurrentStack(StateModel):
    id: str
    started: str = Field(description="UTC, ISO 8601: its first frame.")
    frames: int = Field(description="Frames in the stack.")
    rejected: int = Field(description="Frames left out of it.")
    skipped: int = Field(description="Frames that arrived while it was busy.")
    exposure: float = Field(description="Seconds of exposure in the stack.")
    camera: str
    target: str | None
    filter: str | None
    setup: StackSetup
    calibration: StackCalibration
    last: StackOutcome | None
    preview: StackPreview | None


class StackSavedState(StateModel):
    frame_id: int = Field(description="In the catalog, as frame type stack.")
    path: str = Field(description="Below <destination>/NOCS/.")
    frames: int
    exposure: float = Field(description="Seconds of exposure in it.")
    target: str | None
    time: str = Field(description="UTC, ISO 8601, when it was saved.")


class StackBuilding(StateModel):
    kind: Literal["dark", "bias", "flat"]
    frames: int


class StackState(StateModel):
    """Live stacking (ADR 0040)."""

    on: bool = Field(description="Lights of the main camera are stacked as they arrive.")
    status: Literal["off", "idle", "preparing", "stacking", "failed"]
    message: str | None = Field(description="What it is doing, in English (for logs).")
    building: StackBuilding | None = Field(description="The master being built, if one is.")
    error: str | None
    look: StackLook
    current: CurrentStack | None = Field(description="The stack shown; None before a frame.")
    stacks: int = Field(description="Stacks held (a mono camera keeps one per filter).")
    saving: bool = Field(description="Saving a stack now.")
    saved: StackSavedState | None = Field(description="The latest stack saved; None: none yet.")
    save_error: str | None = Field(
        description="Why the latest stack to end could not be saved; None after a save."
    )


class VideoFrame(StateModel):
    """The latest preview of the video stream: linear, as recorded, never stretched."""

    seq: int = Field(description="Its number: GET /api/video/frame?after=<seq> waits for the next.")
    width: int = Field(description="Of the JPEG.")
    height: int
    frame_width: int = Field(description="Of the frame as streamed and recorded.")
    frame_height: int
    depth: int = Field(description="Bits per pixel: 8 or 16.")
    color: bool
    histogram: list[int] = Field(description="256 bins of the brightest channel, 8-bit scale.")
    saturated: float = Field(description="Share of the pixels at the top of the scale, 0..1.")
    sharpness: float = Field(
        description="The object's edges relative to its brightness, the mean of the last"
        " second's previews (0 when nothing stands above the noise): grows as focus"
        " improves, hardly changes with exposure and gain while nothing saturates. Compare on"
        " the same target and"
        " region."
    )
    time: str = Field(description="UTC, ISO 8601.")


class VideoRecordingProgress(StateModel):
    id: str
    name: str = Field(description="The SER file's name.")
    path: str = Field(description="Below <destination>/NOCS/.")
    destination_label: str
    started: str = Field(description="UTC, ISO 8601.")
    seconds: float | None = Field(description="Asked for: seconds; None when by frames.")
    frames: int | None = Field(description="Asked for: frames; None when by seconds.")
    written: int = Field(description="Frames in the file so far.")
    size: int = Field(description="Bytes in the file so far.")
    max_file: int | None = Field(
        description="The largest file the drive holds (FAT: 4 GiB); None without a limit."
    )
    stopping: Literal["file_limit", "drive_full"] | None = Field(
        description="NOCS is stopping it before its end, and why."
    )


class VideoRecording(StateModel):
    """A SER file the Video view recorded."""

    id: str
    name: str
    file: str = Field(description="Absolute path on the box.")
    path: str = Field(description="Below <destination>/NOCS/.")
    destination: str = Field(description="Id of the destination.")
    destination_label: str
    size: int = Field(description="Bytes.")
    frames: int
    width: int | None
    height: int | None
    depth: int | None = Field(description="Bits per pixel.")
    color: str | None = Field(description="mono, a Bayer pattern (RGGB…), RGB or BGR.")
    seconds: float = Field(description="From the first frame to the last.")
    fps: float | None = Field(description="Frames recorded per second.")
    camera_fps: float | None = Field(description="Frames per second the driver measured.")
    dropped: int | None = Field(
        description="Frames the camera sent that the file lacks (estimated from camera_fps)."
    )
    exposure: float = Field(description="Seconds per frame.")
    gain: float | None
    target: str | None
    filter: str | None
    started: str = Field(description="UTC, ISO 8601.")
    stopped: Literal["file_limit", "drive_full"] | None = Field(
        description="NOCS stopped it before its end, and why."
    )


class VideoState(StateModel):
    """The Video view (lucky imaging): the main camera's stream and its recordings."""

    job: str | None = Field(description="The running video job, which holds the main camera.")
    streaming: bool
    exposure: float = Field(description="Seconds per frame.")
    gain: float | None = Field(description="None: the camera's own, until set here.")
    depth: int = Field(description="Bits per pixel: 8 or 16.")
    region: Region | None = Field(description="Read out by the camera; None: the whole sensor.")
    fps: float | None = Field(description="Frames per second the driver measures.")
    frame: VideoFrame | None
    recording: VideoRecordingProgress | None
    recordings: list[VideoRecording] = Field(description="Newest first.")
    error: str | None = Field(description="Why the stream stopped, if it failed.")


class TourStop(StateModel):
    """A target of the list the telescope follows, as visitors see it."""

    id: str
    name: str
    object: str | None = Field(description="Catalog id, when it is one.")
    body: TourBody | None
    ra: float | None = Field(description="J2000 hours; None: a body.")
    dec: float | None = Field(description="J2000 degrees; None: a body.")
    visited: bool


class TourCurrent(StateModel):
    list: str
    mode: TourMode
    target: str = Field(description="Where the telescope was last sent.")
    since: str
    job: str | None = Field(
        description="The eyepiece's job that takes, or took, it there; None for a list that"
        " stacks: its run is the sequence's."
    )
    targets: list[TourStop] = Field(description="The list's, in its order.")


class TourEnded(StateModel):
    list: str
    why: str


class TourState(StateModel):
    lists: list[NightList] = Field(description="By night; empty for observers.")
    current: TourCurrent | None = Field(description="None: the telescope follows no list.")
    ended: TourEnded | None = Field(
        description="The list that stopped by itself, and why, until the next tap; None for"
        " observers."
    )
    problem: str | None = Field(
        description="Why the lists kept before could not be read; None for observers."
    )


class AppState(StateModel):
    """The whole state tree sent in snapshots and modified by patches."""

    indi: IndiState | None = None
    equipment: EquipmentState | None = None
    cameras: dict[CameraRoleName, CameraState] | None = Field(
        default=None, description="Connected camera roles."
    )
    jobs: dict[str, JobInfo] | None = Field(
        default=None, description="Running jobs and the most recent finished ones."
    )
    storage: StorageState | None = None
    mount: MountState | None = Field(default=None, description="None: no mount is ready.")
    power: PowerState | None = Field(default=None, description="None: no power box is ready.")
    weather: WeatherState | None = Field(
        default=None, description="None: no weather sensor is ready."
    )
    clock: ClockState | None = None
    focuser: FocuserState | None = Field(default=None, description="None: no focuser is ready.")
    filter_wheel: FilterWheelState | None = Field(
        default=None, description="None: no filter wheel is ready."
    )
    solver: SolverState | None = None
    autofocus: AutofocusState | None = Field(default=None, description="None: never run.")
    focus_calibration: FocusCalibrationState | None = Field(
        default=None, description="None: never run (ADR 0044)."
    )
    flats: FlatsState | None = Field(default=None, description="None: never run (ADR 0036).")
    centering: CenteringState | None = Field(default=None, description="None: never run.")
    polar_alignment: PolarAlignmentState | None = Field(
        default=None, description="None: never run."
    )
    finder: FinderState | None = Field(default=None, description="None: never run.")
    preparation: PreparationState | None = None
    plan: NightPlan | None = Field(default=None, description="The plan's targets, in priority.")
    tour: TourState | None = Field(default=None, description="The nights' lists.")
    eyepiece: dict[str, EyepiecePlace] | None = Field(
        default=None,
        description="Where the eyepiece looks in the camera's frame, by profile: targets are "
        "centred there.",
    )
    stack: StackState | None = None
    video: VideoState | None = None
    guiding: GuidingState | None = None
    system: SystemState | None = None
    sequence: SequenceState | None = None
    timelapse: TimelapseState | None = None
    gps: GpsState | None = None
    sites: SitesState | None = None
    updates: UpdatesState | None = Field(
        default=None, description="None where NOCS does not install updates (a PC)."
    )
    network: NetworkState | None = Field(
        default=None, description="None where NOCS does not manage the network (a PC)."
    )
    share: ShareState | None = Field(
        default=None, description="None where NOCS does not share the frames (a PC)."
    )
    tailscale: TailscaleState | None = Field(
        default=None, description="None where Tailscale is not installed or not running."
    )
    clients: ClientsState | None = Field(default=None, description="None until nocsd serves.")
    forecast: ForecastState | None = Field(
        default=None, description="None while the active profile asks for no forecast."
    )


# -- HTTP --------------------------------------------------------------------


class WireModel(BaseModel):
    """Messages the server sends: every field is always present on the wire."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class Health(WireModel):
    status: Literal["ok"] = "ok"
    version: str
    indi_connected: bool


class StateSnapshot(WireModel):
    version: int
    state: dict[str, Any]


class FrameSaved(WireModel):
    """The frame on screen, saved (Explore's "Save", ADR 0054)."""

    id: int = Field(description="The saved frame's id in the catalog.")
    path: str = Field(description="Below <destination>/NOCS/.")
    destination: str = Field(description="Id of the destination it was saved to.")


class StackSaved(WireModel):
    id: int = Field(description="The saved stack's frame id.")
    path: str = Field(description="Below <destination>/NOCS/.")
    url: str = Field(description="Download URL of its FITS.")


class StackSwitchRequest(BaseModel):
    on: bool = Field(description="Stack the main camera's lights as they arrive.")


class GuidingLoopRequest(BaseModel):
    exposure: float | None = Field(
        default=None, ge=0.05, le=60, description="Seconds; PHD2's current one when omitted."
    )


class SettleRequest(BaseModel):
    pixels: float = Field(default=1.5, gt=0, le=20, description="Within this distance, px…")
    time: float = Field(default=10, ge=0, le=300, description="…for this long, seconds…")
    timeout: float = Field(default=60, gt=0, le=600, description="…or give up after this.")


class SequencePauseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    now: bool = Field(default=False, description="Drop the frame in progress instead of waiting.")


class SequenceStopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_end: bool = Field(default=True, description="Run the end of the session (park, warm…).")
    now: bool = Field(default=False, description="Drop the frame in progress instead of waiting.")


class GuideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recalibrate: bool = Field(
        default=False,
        description="Calibrate even if PHD2 has a calibration (after rotating the camera).",
    )
    settle: SettleRequest = Field(default_factory=SettleRequest)


class GuideSteps(WireModel):
    steps: list[GuideEntryModel]
    pixel_scale: float | None


class GuidingExposureRequest(BaseModel):
    exposure: float = Field(ge=0.05, le=60, description="Seconds.")


class SetPropertyRequest(BaseModel):
    values: dict[str, str | float | bool] = Field(min_length=1)


class ConnectRequest(BaseModel):
    profile: str


class DetectPortRequest(BaseModel):
    """Which device to look for on the serial ports (ADR 0048)."""

    model_config = ConfigDict(extra="forbid")

    driver: str = Field(description="INDI driver executable, from the catalog.")
    role: Role
    device: str | None = Field(
        default=None, min_length=1, description="INDI device name, when the driver has several."
    )
    exclude: list[str] = Field(
        default_factory=list[str],
        max_length=32,
        description="Ports the profile's other devices use: never tried.",
    )


class CameraSettingsRequest(BaseModel):
    """Only the fields present are changed."""

    model_config = ConfigDict(extra="forbid")

    exposure: float | None = Field(default=None, ge=0, le=7200, description="Seconds.")
    gain: float | None = None
    offset: float | None = None
    binning: int | None = Field(default=None, ge=1)
    crop: Crop | None = Field(
        default=None,
        description="Main camera only: the crop every exposure reads out, kept in the active"
        " profile; one of those the state's crops offers.",
    )
    frame_type: FrameTypeName | None = None


class VideoSettingsRequest(BaseModel):
    """Only the fields present are changed."""

    model_config = ConfigDict(extra="forbid")

    exposure: float | None = Field(default=None, gt=0, le=60, description="Seconds per frame.")
    gain: float | None = None
    depth: Literal[8, 16] | None = None
    region: Region | Literal["full"] | None = Field(
        default=None,
        description='Read out by the camera (fitted to its rules), or "full" for the sensor.',
    )


class VideoRecordRequest(BaseModel):
    """Seconds or frames, one of them."""

    model_config = ConfigDict(extra="forbid")

    seconds: float | None = Field(default=None, gt=0, le=3600)
    frames: int | None = Field(default=None, gt=0, le=1_000_000)


class VideoRecordStarted(WireModel):
    id: str


class CoolingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on: bool
    target: float | None = Field(default=None, ge=-60, le=40, description="°C; needed to cool.")
    ramp: float | None = Field(default=None, ge=0, description="°C/min; 0 = unlimited.")


class DitherRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    every: int = Field(default=1, ge=1, le=100, description="Dither before every n-th frame.")
    pixels: float = Field(
        default=5, gt=0, le=100, description="Up to this far, in main camera pixels."
    )
    ra_only: bool = False
    settle: SettleRequest = Field(default_factory=SettleRequest)


class DitherNowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pixels: float = Field(gt=0, le=100, description="Up to this far, in main camera pixels.")
    ra_only: bool = False
    settle: SettleRequest = Field(default_factory=SettleRequest)


class ExposeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exposure: float = Field(ge=0, le=7200, description="Seconds.")
    frame_type: FrameTypeName | None = Field(
        default=None, description="Defaults to the camera's current frame type."
    )
    save: bool | None = Field(
        default=None,
        description="Defaults to true for the main camera; the guide camera never saves.",
    )
    count: int = Field(default=1, ge=1, le=1000, description="Frames in the series.")
    dither: DitherRequest | None = Field(
        default=None, description="Main camera series only: dither between frames (ADR 0024)."
    )


class LoopRequest(BaseModel):
    """Expose repeatedly for previews (nothing is saved) until the job is cancelled."""

    model_config = ConfigDict(extra="forbid")

    exposure: float = Field(ge=0, le=600, description="Seconds.")
    frame_type: FrameTypeName | None = None


class DestinationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    destination: str = Field(
        min_length=1, description='"auto", "internal" or the id of a mounted destination.'
    )


class TargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str | None = Field(max_length=80, description="None to clear it.")


class TemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: str = Field(
        min_length=1,
        max_length=200,
        description="Fields: {target} {night} {type} {filter} {exposure} {gain} {offset} "
        "{temperature} {binning} {camera} {datetime} {seq}.",
    )


class EquatorialGoto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frame: Literal["j2000", "jnow"]
    ra: float = Field(ge=0, lt=24, description="Hours.")
    dec: float = Field(ge=-90, le=90, description="Degrees.")
    force: bool = Field(default=False, description="Slew even if the target is below the horizon.")
    stop_guiding: bool = Field(
        default=False, description="Stop guiding first; refused while guiding otherwise (ADR 0023)."
    )
    resume_guiding: bool = Field(
        default=False,
        description="Stop guiding first and guide again once there, in the same job: PHD2 "
        "selects a new star, calibrating again only if the mount changed sides of the pier.",
    )


class HorizontalGoto(BaseModel):
    """Point at a place in the local sky (e.g. the zenith for flats); tracking stops."""

    model_config = ConfigDict(extra="forbid")

    frame: Literal["altaz"]
    alt: float = Field(ge=0, le=90, description="Degrees.")
    az: float = Field(ge=0, lt=360, description="Degrees from north through east.")
    stop_guiding: bool = Field(
        default=False, description="Stop guiding first; refused while guiding otherwise (ADR 0023)."
    )


class MountMoveRequest(BaseModel):
    """Park or home."""

    model_config = ConfigDict(extra="forbid")

    stop_guiding: bool = Field(
        default=False, description="Stop guiding first; refused while guiding otherwise (ADR 0023)."
    )


type GotoRequest = Annotated[EquatorialGoto | HorizontalGoto, Field(discriminator="frame")]


class TrackingRequest(BaseModel):
    """Only the fields present are changed."""

    model_config = ConfigDict(extra="forbid")

    on: bool | None = None
    mode: str | None = Field(default=None, description="One of the mount's track_modes.")


class ShutdownRequest(BaseModel):
    """Refused (409) while a job runs, unless ``force``."""

    model_config = ConfigDict(extra="forbid")

    force: bool = False


class NetworkJoinRequest(BaseModel):
    """Accepted at once (202): the box leaves its access point to join in a moment, and
    comes back as an access point within a minute if it cannot (ADR 0028)."""

    model_config = ConfigDict(extra="forbid")

    ssid: str
    password: str | None = Field(default=None, description="None for an open network.")


def _upper(value: object) -> object:
    return value.upper() if isinstance(value, str) else value


def _known_country(value: str) -> str:
    if value not in COUNTRIES:
        raise ValueError("a country is two letters (ISO 3166) the radio knows, e.g. CL")
    return value


type WifiCountry = Annotated[
    str,
    BeforeValidator(_upper),
    AfterValidator(_known_country),
    WithJsonSchema({"type": "string", "enum": sorted(COUNTRIES)}),
]
"""A country of the kernel's regulatory database, whose channels the radio uses (ADR 0028)."""


class WifiNetwork(BaseModel):
    """A Wi-Fi network in range (ADR 0028)."""

    model_config = ConfigDict(extra="forbid")

    ssid: str
    signal: int = Field(ge=0, le=100, description="Strongest signal heard, 0 to 100.")
    secured: bool = Field(description="False for an open network.")


class NetworkForgetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ssid: str


class AccessPointRequest(BaseModel):
    """Changes apply at once when the box is an access point: phones on it must join
    it again (with the new password)."""

    model_config = ConfigDict(extra="forbid")

    ssid: str | None = None
    password: str | None = Field(default=None, description="8 to 63 characters.")
    country: WifiCountry | None = None


class NetworkSetupRequest(BaseModel):
    """The first run on the appliance (ADR 0028): the access point's country and new
    password, optionally a network to join and a new name for the box. Everything is
    checked before anything changes; accepted at once (202): the box takes its new name,
    then the access point restarts with the new password, or the box leaves it to join
    the network."""

    model_config = ConfigDict(extra="forbid")

    country: WifiCountry
    password: str = Field(description="The access point's new password, 8 to 63 characters.")
    join: NetworkJoinRequest | None = None
    hostname: str | None = Field(
        default=None,
        description="The box's new name (one DNS label), also its mDNS name <hostname>.local;"
        " None keeps it.",
    )


class NetworkRolesRequest(BaseModel):
    """Which interface is the station and which the access point: never the same one,
    not both none. The other interfaces are off."""

    model_config = ConfigDict(extra="forbid")

    station: str | None
    ap: str | None


class ShareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on: bool


class FormatRequest(BaseModel):
    """Erase the whole disk into one exFAT filesystem (files of any size; Windows, macOS
    and Linux read and write it), mounted again. Its frames leave the catalog. Refused
    (409) like an eject."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(
        default="", max_length=64, description='Up to 11 characters; blank is "NOCS".'
    )
    identity: str = Field(max_length=512, description="The disk's, from the state's disks.")
    force: bool = False


class EjectRequest(BaseModel):
    """Refused (409) while a job runs, unless ``force``; always while a frame is being saved
    to the drive."""

    model_config = ConfigDict(extra="forbid")

    force: bool = False


class HostnameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="One DNS label: letters, digits and hyphens, at most 63.")


class OutputRequest(BaseModel):
    """dc and usb outputs take ``on``; dew heaters ``on`` and/or ``duty``; variable
    outputs a ``voltage`` (switching them on) or ``on: false``.

    Switching an output off, or changing its voltage, is refused (409) while a role
    it feeds is busy (any job, when the profile does not say), unless ``force``.
    """

    model_config = ConfigDict(extra="forbid")

    on: bool | None = None
    duty: float | None = Field(default=None, ge=0, le=100, description="Percent.")
    voltage: float | None = Field(default=None, gt=0, description="Volts.")
    force: bool = False


class AutoDewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on: bool


class MountSiteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    site: Site | None = Field(default=None, description="None: the active site.")


class SiteCreated(WireModel):
    id: str


class ActiveSiteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(description="A saved site's id; None: no site is active.")


class MapsLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(max_length=2048, description="A Google Maps short link.")


class MapsLink(WireModel):
    url: str = Field(description="The long link the short one leads to.")


class GpsSiteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        default="",
        max_length=80,
        description="The name of a new site, when the GPS is at none of the saved ones.",
    )


class FocuserMoveRequest(BaseModel):
    """Exactly one of ``position`` and ``steps``."""

    model_config = ConfigDict(extra="forbid")

    position: int | None = Field(default=None, ge=0, description="Absolute position, steps.")
    steps: int | None = Field(
        default=None, description="Relative move: positive outward, negative inward."
    )

    @model_validator(mode="after")
    def _one_of(self) -> FocuserMoveRequest:
        if (self.position is None) == (self.steps is None):
            raise ValueError("give either position or steps")
        return self


class AutofocusRequest(BaseModel):
    """What is left out comes from the imaging train's sweep and the focuser's backlash."""

    model_config = ConfigDict(extra="forbid")

    step: int | None = Field(default=None, ge=1, description="Focuser steps between points.")
    points: int | None = Field(default=None, ge=5, le=25)
    exposure: float | None = Field(default=None, gt=0, le=600, description="Seconds.")
    frames: int | None = Field(default=None, ge=1, le=10, description="Frames per point.")
    direction: Literal["outward", "inward"] | None = Field(
        default=None, description="Which way every position is reached (backlash)."
    )
    overshoot: int | None = Field(
        default=None, ge=0, description="Steps past a target moving the other way."
    )


class FocuserBacklashRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direction: Literal["outward", "inward"] = "outward"
    overshoot: int | None = Field(
        default=None, ge=0, le=100000, description="None: one sweep step."
    )


class FocusCalibrationRequest(BaseModel):
    """What is left out comes from the imaging train's sweep (ADR 0044)."""

    model_config = ConfigDict(extra="forbid")

    step: int | None = Field(default=None, ge=1, le=100000, description="Autofocus's step.")
    exposure: float | None = Field(default=None, gt=0, le=600, description="Seconds.")


class AutofocusRun(WireModel):
    """A finished autofocus run, from the catalog."""

    id: int
    started: str
    finished: str
    profile: str | None
    filter: str | None
    state: Literal["succeeded", "failed", "cancelled"]
    problem: str | None
    start_position: int
    position: int | None
    start_hfr: float | None
    hfr: float | None
    focuser_temperature: float | None
    ambient_temperature: float | None
    run: AutofocusState = Field(description="The run as the state showed it at its end.")


class TemperatureRecord(WireModel):
    time: str = Field(description="UTC, ISO 8601.")
    focuser: float | None = Field(description="The focuser's probe, °C.")
    ambient: float | None = Field(description="The weather role's, °C.")
    humidity: float | None = Field(description="%.")
    dew_point: float | None = Field(description="°C.")


class SolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exposure: float | None = Field(
        default=None, gt=0, le=600, description="Seconds; None: the profile's solving exposure."
    )
    binning: int | None = Field(default=None, ge=1, description="For this frame only.")
    sync: bool = Field(default=False, description="Sync the mount to the solution.")
    frame: Literal["new", "last"] = Field(
        default="new",
        description='"last": solve the frame behind the preview instead of taking one '
        "(without exposure, binning nor sync).",
    )


class CenterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ra: float = Field(ge=0, lt=24, description="J2000, hours.")
    dec: float = Field(ge=-90, le=90, description="J2000, degrees.")
    tolerance: float = Field(default=1.0, gt=0, le=60, description="Arcminutes.")
    attempts: int = Field(default=5, ge=1, le=20, description="Frames at most.")
    settle: float = Field(default=2.0, ge=0, le=60, description="Seconds after each slew.")
    method: Literal["sync", "offset"] = "sync"
    exposure: float | None = Field(
        default=None, gt=0, le=600, description="Seconds; None: the profile's solving exposure."
    )
    binning: int | None = Field(default=None, ge=1, description="For the frames only.")
    force: bool = Field(default=False, description="Go below the horizon.")
    stop_guiding: bool = Field(
        default=False, description="Stop guiding first; refused while guiding otherwise (ADR 0023)."
    )
    resume_guiding: bool = Field(
        default=False,
        description="Stop guiding first and guide again once centred, in the same job: PHD2 "
        "selects a new star, calibrating again only if the mount changed sides of the pier.",
    )


class TourGoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(description="Its id in the list.")


class EyepieceMarkRequest(BaseModel):
    """What is in the middle of the eyepiece: J2000 coordinates, or the Moon or a planet."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=80)
    ra: float | None = Field(default=None, ge=0, lt=24, description="J2000, hours.")
    dec: float | None = Field(default=None, ge=-90, le=90, description="J2000, degrees.")
    body: TourBody | None = None

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.body is None) == (self.ra is None or self.dec is None):
            raise ValueError("give the coordinates, or the Moon or a planet")
        return self


class FinderRequest(BaseModel):
    """Find the Sun or the Moon and centre it in the main camera (ADR 0049). The Sun, and
    anything within 20° of it while it is up, needs the Sun's warning acknowledged today;
    finding the Sun stops PHD2."""

    model_config = ConfigDict(extra="forbid")

    body: FinderBody
    radius: float = Field(default=5.0, ge=0, le=30, description="Degrees to search.")
    exposure: float = Field(default=0.1, ge=0.0001, le=10, description="Seconds.")
    binning: int | None = Field(
        default=None, ge=1, description="None: the camera's largest up to 4."
    )
    tolerance: float = Field(default=2.0, gt=0, le=60, description="Arcminutes.")
    here: bool = Field(
        default=False, description="Search around where the mount points, not the body."
    )
    sync: bool = Field(default=True, description="Sync the mount to the body once centred.")
    track: bool = Field(default=True, description="Track at the body's rate.")
    stop_guiding: bool = Field(
        default=False, description="Stop guiding first; refused while guiding otherwise (ADR 0023)."
    )


class PolarAlignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exposure: float | None = Field(
        default=None, gt=0, le=600, description="Seconds; None: the profile's solving exposure."
    )
    binning: int | None = Field(default=None, ge=1, description="For the frames only.")
    step: float = Field(default=30.0, ge=10, le=60, description="Degrees of each RA turn.")
    side: Literal["auto", "east", "west"] = Field(
        default="auto", description="auto: away from the meridian."
    )
    settle: float = Field(default=2.0, ge=0, le=60, description="Seconds after each turn.")
    tolerance: float = Field(default=1.0, gt=0, le=60, description="Arcminutes.")
    min_altitude: float = Field(default=20.0, ge=0, le=80, description="Degrees.")
    back: bool = Field(default=True, description="Go back to the start when finishing.")


class FilterSelectRequest(BaseModel):
    """Exactly one of ``slot`` and ``filter``."""

    model_config = ConfigDict(extra="forbid")

    slot: int | None = Field(default=None, ge=1, description="1-based.")
    filter: str | None = Field(default=None, min_length=1, description="A name in names.")

    @model_validator(mode="after")
    def _one_of(self) -> FilterSelectRequest:
        if (self.slot is None) == (self.filter is None):
            raise ValueError("give either slot or filter")
        return self


class FilterNamesRequest(BaseModel):
    """What sits in each slot of the wheel connected now (ADR 0016)."""

    model_config = ConfigDict(extra="forbid")

    filters: list[str] = Field(description="One name per slot, in order; empty = no filter.")
    label: str | None = Field(
        default=None, max_length=80, description="Name for this wheel; None keeps it."
    )


class ClockRequest(BaseModel):
    """The client's clock, sent when it connects."""

    model_config = ConfigDict(extra="forbid")

    utc: datetime = Field(description="ISO 8601 with a time zone, e.g. 2026-10-30T23:10:05.120Z.")
    utc_offset: float | None = Field(
        default=None, ge=-14, le=14, description="The client's time zone, hours east of UTC."
    )


class ClockReport(WireModel):
    offset: float = Field(description="Seconds the client is ahead of the system clock.")
    corrected: bool = Field(description="NOCS now uses the clients' time (offset over 5 s).")


class NightGroup(WireModel):
    frame_type: SavedFrameTypeName
    target: str | None
    filter: str | None
    frames: int
    size: int = Field(description="Bytes.")
    exposure: float = Field(description="Total exposure, seconds.")


class NightInfo(WireModel):
    id: int
    night: str = Field(description="YYYY-MM-DD, the date at the start of the night.")
    site: str | None
    first_frame: str = Field(description="UTC, ISO 8601, exposure start.")
    last_frame: str
    frames: int
    size: int = Field(description="Bytes.")
    groups: list[NightGroup] = Field(description="Frames by type, target and filter.")
    zip_url: str = Field(description="All its frames as one zip (add ?type=&target=&filter=).")


class FrameRecord(WireModel):
    id: int
    night: str
    target: str | None
    frame_type: SavedFrameTypeName
    filter: str | None
    exposure: float
    started: str = Field(description="UTC, ISO 8601, exposure start.")
    size: int
    path: str = Field(description="Below <destination>/NOCS/.")
    volume: str = Field(description="Label of the drive it is on.")
    available: bool = Field(description="Its drive is mounted now.")
    url: str = Field(description="Download URL.")
    image_url: str | None = Field(
        default=None, description="A live stack's stretched JPEG (ADR 0039); None for others."
    )
    video_url: str | None = Field(
        default=None, description="A timelapse's video, to play in the browser."
    )
    camera: str
    profile: str | None
    gain: float | None
    offset: float | None
    binning: int | None
    temperature: float | None
    width: int | None
    height: int | None
    stars: int | None
    hfr: float | None
    guiding: FrameGuiding | None = Field(description="None: not guided, or saved before 4.5.")


class SolvedFrame(WireModel):
    """A saved light with its plate solution: the framing chart's background (3.7c)."""

    id: int
    night: str
    target: str | None
    filter: str | None
    exposure: float
    started: str = Field(description="UTC, ISO 8601, exposure start.")
    ra: float = Field(description="J2000 centre, hours.")
    dec: float = Field(description="J2000 centre, degrees.")
    rotation: float = Field(
        description="Position angle of the top of the image as shown, degrees east of north."
    )
    scale: float = Field(description="Arcseconds per pixel.")
    mirrored: bool
    fov: list[float] = Field(description="Degrees across x and y.")
    image: str | None = Field(
        description="URL of its JPEG, north and rotation as the solution says; None if missing."
    )
    solved: str = Field(description="UTC, ISO 8601.")


class SolvedFrames(WireModel):
    frames: list[SolvedFrame] = Field(description="Newest first.")
    unsolved: int = Field(description="Lights of the target never solved.")
    candidate: int | None = Field(
        description="The one to solve next (most stars, on a drive that is plugged in)."
    )


class CalibrationSetup(WireModel):
    """What calibration frames share with their lights (flats need not share gain and offset)."""

    camera: str
    width: int | None = Field(description="Pixels, as saved (after binning).")
    height: int | None
    binning: int | None
    gain: float | None
    offset: float | None


class CalibrationMatch(WireModel):
    frames: int = Field(description="Matching frames in the catalog.")
    nights: list[str] = Field(description="Nights they were taken, newest first.")
    temperature: float | None = Field(description="Their median sensor temperature, °C.")


class CalibrationGroup(WireModel):
    """Lights that share their darks and flats, and what matches them (ADR 0036)."""

    setup: CalibrationSetup
    filter: str | None
    exposure: float = Field(description="Seconds.")
    temperature: float | None = Field(description="The lights' median sensor temperature, °C.")
    lights: int = Field(description="Saved, or planned for a sequence.")
    focus: int | None = Field(description="Focuser position of the newest light: its flats'.")
    darks: CalibrationMatch
    flats: CalibrationMatch
    bias: CalibrationMatch = Field(description="Bias at the lights' setup.")
    flat_calibration: CalibrationMatch = Field(
        description="Bias, or darks of their exposure, for the matched flats."
    )


class CalibrationNeed(WireModel):
    kind: Literal["dark", "bias", "flat"]
    setup: CalibrationSetup
    count: int = Field(description="Frames missing.")
    exposure: float | None = Field(description="Seconds, for darks.")
    temperature: float | None = Field(description="°C, for darks and bias.")
    filter: str | None = Field(description="For flats.")


class CalibrationDarkGroup(WireModel):
    """Lights of any filter that share their darks: what *Take darks and bias* lets the
    user choose. Its bias are those its lights' flats need."""

    key: str = Field(description="Names it in a request's `groups`.")
    setup: CalibrationSetup
    exposure: float = Field(description="Seconds.")
    temperature: float | None = Field(description="°C, the darks'.")
    lights: int = Field(description="Saved, or planned for a sequence.")
    filters: list[str | None]
    targets: list[str]
    nights: list[str] = Field(description="The lights' nights, newest first.")
    darks: int = Field(description="Matching darks found.")
    missing_darks: int = Field(description="Darks it would take for the wanted count.")
    missing_bias: int = Field(
        description="Bias it would take; groups at a temperature share theirs."
    )
    reason: Literal["few_lights", "warm"] | None = Field(
        description="Why it is left out by default (test frames; lights taken more than "
        "5 °C above the camera's coldest group of 5 lights or more); None: chosen."
    )


class CalibrationReport(WireModel):
    night: str | None = Field(description="The night's date; None for a planned sequence.")
    groups: list[CalibrationGroup]
    needs: list[CalibrationNeed] = Field(description="What is missing, merged across groups.")
    frames: int = Field(description="Matched calibration frames, each counted once.")
    dark_groups: list[CalibrationDarkGroup] = Field(
        description="The groups *Take darks and bias* chooses from."
    )


class CalibrationSequenceRequest(BaseModel):
    """Darks and bias missing for a night's lights, or for a saved sequence's."""

    night: int | None = None
    sequence: str | None = None
    darks: int = Field(default=20, ge=0, le=500, description="Wanted per exposure.")
    bias: int = Field(default=50, ge=0, le=500)
    warm: bool = Field(default=True, description="Warm the camera at the end.")
    groups: list[str] | None = Field(
        default=None,
        max_length=500,
        description="Keys of the dark groups to take; None: those chosen by default.",
    )


class CalibrationSequence(WireModel):
    id: str = Field(description="The sequence kept; start it as any other.")
    frames: int
    seconds: float = Field(description="The frames' time, cooling not included.")
    left_out: list[CalibrationNeed] = Field(
        description="Darks and bias it cannot take: another camera, or another frame size"
        " than the camera's crop now."
    )


class CalibrationPlan(WireModel):
    """What ``/calibration/sequence`` would keep for the same request."""

    frames: int
    seconds: float = Field(description="The frames' time, cooling not included.")
    left_out: list[CalibrationNeed]
    dark_groups: list[CalibrationDarkGroup] = Field(
        description="The groups, with what each would take at the request's counts."
    )


class TwilightWindow(WireModel):
    phase: Literal["dusk", "dawn"]
    start: str = Field(description="UTC, ISO 8601: the Sun 1° below the horizon at dusk.")
    end: str = Field(description="The Sun 10° below at dusk; the reverse at dawn.")


class FlatWindows(WireModel):
    sun: float = Field(description="The Sun's altitude now, degrees.")
    windows: list[TwilightWindow] = Field(description="The next day's, an open one first.")


class SessionSummary(WireModel):
    """A sequence's run, as the catalog keeps it (phase 5.15)."""

    id: int
    run: str
    sequence: str = Field(description="The sequence's id.")
    name: str
    profile: str | None
    started: str = Field(description="UTC, ISO 8601.")
    ended: str | None = Field(description="None while it runs, or if nocsd stopped meanwhile.")
    outcome: Literal["completed", "stopped", "failed"] | None
    error: str | None
    restarts: int


class ReportFrame(WireModel):
    id: int
    started: str = Field(description="UTC, ISO 8601, exposure start.")
    frame_type: SavedFrameTypeName
    filter: str | None
    exposure: float
    stars: int | None
    hfr: float | None
    guide_rms: float | None = Field(description="Total guiding RMS during the frame, arcseconds.")
    temperature: float | None = Field(description="The sensor's, °C.")
    clouds: bool = Field(description="Too few stars: kept, and taken again (ADR 0032).")
    url: str = Field(description="Download URL.")


class ReportFilter(WireModel):
    filter: str | None
    frames: int = Field(description="Light frames, those under clouds left out.")
    integration: float = Field(description="Seconds of those frames.")
    clouds: int = Field(description="Frames taken under clouds.")
    hfr: float | None = Field(description="Median HFR of its frames, pixels.")
    guide_rms: float | None = Field(description="Median total guiding RMS, arcseconds.")


class ReportFocus(WireModel):
    time: str = Field(description="UTC, ISO 8601, when the run ended.")
    reason: str | None = Field(description="What triggered it; None: a step of the sequence.")
    filter: str | None
    position: float | None
    hfr: float | None
    temperature: float | None = Field(description="The focuser's, °C.")


class SessionReport(WireModel):
    session: SessionSummary
    duration: float = Field(description="Seconds from its start to its end, or to now.")
    integration: float = Field(description="Seconds of light frames, those under clouds left out.")
    filters: list[ReportFilter]
    frames: list[ReportFrame] = Field(description="Oldest first.")
    focus: list[ReportFocus]
    temperatures: list[TemperatureRecord]
    failures: int = Field(description="Steps that failed, retried or not.")
    recoveries: int = Field(
        description="Of the failures, those the run got past: the failed step went through "
        "at a later attempt (a `recovered` event)."
    )
    events: list[SequenceEvent] = Field(description="Every event, oldest first.")


class JobStarted(WireModel):
    job: str


class SequenceEstimate(WireModel):
    """What a template's groups cost."""

    frames: int
    integration: float = Field(description="Seconds of exposure.")
    duration: float = Field(
        description="Seconds the frames take, without focusing, cooling or waiting for the user."
    )
    bytes: int | None = Field(description="On disk; None while the camera is unknown.")
    starts: str | None = Field(
        description="UTC, ISO 8601: now, or tonight's dusk when the first group is lights "
        "that wait for it."
    )
    ends: str | None = Field(description="UTC, ISO 8601: when its frames would be done.")


class Driver(WireModel):
    driver: str = Field(description="Executable, e.g. indi_asi_ccd.")
    name: str
    label: str = Field(description="Device model the entry is for (one driver, many models).")
    manufacturer: str
    group: str


class SerialPortInfo(WireModel):
    path: str = Field(description="Stable /dev/serial/by-id/ name.")
    device: str = Field(description="Device node it points to now.")


class DetectedPort(WireModel):
    port: str = Field(
        description="The port the device answers on: its /dev/serial/by-id/ name when it has one."
    )


# -- Target catalog (ADR 0019) ---------------------------------------------------


class CatalogObject(WireModel):
    id: str = Field(description="Designation in its source catalog, e.g. NGC 1976.")
    label: str = Field(description="How people call it: its Messier number, else its id.")
    type: TargetType
    ra: float = Field(description="J2000, hours.")
    dec: float = Field(description="J2000, degrees.")
    constellation: str | None = Field(description="IAU abbreviation, e.g. Ori.")
    magnitude: float | None = Field(description="The brighter of the visual and blue ones.")
    major_axis: float | None = Field(description="Arcminutes.")
    minor_axis: float | None = Field(description="Arcminutes.")
    position_angle: float | None = Field(description="Of the major axis, degrees east of north.")
    aliases: list[str] = Field(description="Other designations, Messier and Caldwell first.")
    names: list[str] = Field(description="Common names in English.")
    names_es: list[str] = Field(description="Common names in Spanish, where they differ.")


class SkyMatch(WireModel):
    """A catalog object, or the Sun, the Moon or a planet, that matched a search and is
    above the horizon now (the go to of Explore and Video)."""

    object: CatalogObject | None = Field(description="None for the Sun, the Moon and planets.")
    body: (
        Literal["sun", "moon", "mercury", "venus", "mars", "jupiter", "saturn", "uranus", "neptune"]
        | None
    )
    matched: str = Field(description="The designation or name the query matched.")
    frame: Literal["j2000", "jnow"] = Field(
        description="Of ``ra`` and ``dec``: J2000 for catalog objects, of the date for the"
        " Sun, the Moon and the planets (where they are now)."
    )
    ra: float = Field(description="Hours.")
    dec: float = Field(description="Degrees.")
    altitude: float = Field(description="Degrees above the horizon now (geometric).")
    azimuth: float = Field(description="Degrees from north through east.")


class PointedBody(WireModel):
    """The Sun, the Moon or a planet in a frame, with what a visitor may ask about it."""

    name: Literal[
        "sun", "moon", "mercury", "venus", "mars", "jupiter", "saturn", "uranus", "neptune"
    ]
    diameter: float = Field(description="Apparent, arcseconds.")
    distance: float = Field(description="Km from the site.")
    illuminated: float | None = Field(
        description="The Moon's lit fraction, 0..1; None for the others."
    )


class SkyPointing(WireModel):
    """What lies around a point: what a mount pointing there has in its frame."""

    body: PointedBody | None = Field(
        description="The Sun, the Moon or a planet, when its disc reaches into the circle "
        "(in that order), or the body the mount follows (``follows``); None also without "
        "an active site."
    )
    objects: list[CatalogObject] = Field(
        description="Catalog objects that reach into the circle, nearest centre first (5 at most)."
    )


class CatalogMatch(WireModel):
    object: CatalogObject
    matched: str = Field(description="The designation or name the query matched.")


class SkyChart(WireModel):
    """What the framing chart draws around a point (ADR 0020)."""

    ra: float = Field(description="Centre, J2000, hours.")
    dec: float = Field(description="Centre, J2000, degrees.")
    radius: float = Field(description="Degrees.")
    magnitude: float = Field(
        description="Faintest magnitude of the stars here: the one asked for, or the bundled"
        " file's own limit if brighter."
    )
    stars: list[list[float]] = Field(
        description="[RA J2000 hours, Dec J2000 degrees, V magnitude], brightest first."
    )
    truncated: bool = Field(description="More stars matched: only the brightest ones are here.")
    star_catalog: bool = Field(
        description="The star file is installed; a commercial distribution may leave it out"
        " (its licence is non-commercial, ADR 0020)."
    )
    objects: list[CatalogObject] = Field(
        description="Deep-sky objects whose extent reaches into the circle, the brightest first."
    )


class CatalogSource(WireModel):
    """Where the bundled catalog comes from; its licence asks to show the attribution."""

    name: str
    version: str
    url: str
    license: str
    license_url: str
    attribution: str


# -- Authentication (ADR 0014) ---------------------------------------------------

type ClientRole = Literal["owner", "observer"]


class PairRequest(BaseModel):
    """Set up the owner passphrase (``/api/auth/setup``) or pair with it (``/api/auth/pair``)."""

    model_config = ConfigDict(extra="forbid")

    passphrase: str = Field(description="At least 8 characters.")
    name: str = Field(description='What the device is, e.g. "Pixel 8".')


class TailscalePairRequest(BaseModel):
    """Pair the owner's device on the box's tailnet (``/api/auth/pair/tailscale``)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description='What the device is, e.g. "Pixel 8".')


class TailscaleLogin(WireModel):
    """Joining a tailnet: the link is a secret (whoever opens it first gets the box), so
    only the owner who asks gets it, never the state."""

    auth_url: str | None = Field(
        description="Where to sign in; None when Tailscale needs none (an admin's approval)."
    )


class TailscaleHttpsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on: bool


class TailscaleOwner(WireModel):
    login: str = Field(description="The owner's Tailscale login, e.g. someone@github.")
    device: str = Field(description="This device's name on the tailnet.")


class PassphraseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current: str
    new: str = Field(description="At least 8 characters.")


class ObserverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class PairedDevice(WireModel):
    id: str
    name: str
    created: datetime
    last_used: datetime = Field(description="To the hour.")
    current: bool = Field(description="The device making the request.")


class AuthStatus(WireModel):
    setup_required: bool = Field(description="No owner passphrase yet: set one up first.")
    role: ClientRole | None = Field(description="None: pair to do anything.")
    device: PairedDevice | None = Field(description="This client's device, when paired.")
    observer: bool = Field(description="Whether unpaired clients may watch (read only).")
    tailscale: TailscaleOwner | None = Field(
        description="Tailscale says this unpaired client is a device of the box's owner, "
        "reaching the box by its tailnet name: it may pair without the passphrase."
    )


# -- WebSocket ---------------------------------------------------------------


class Hello(BaseModel):
    """First client message: the state epoch and version the client already holds, if any."""

    type: Literal["hello"] = "hello"
    epoch: str | None = None
    since: int | None = None


class PatchOp(WireModel):
    op: Literal["set", "delete"]
    path: list[str]
    value: Any = None


class SnapshotMessage(WireModel):
    type: Literal["snapshot"] = "snapshot"
    epoch: str
    version: int
    state: dict[str, Any]


class PatchMessage(WireModel):
    type: Literal["patch"] = "patch"
    version: int
    ops: list[PatchOp]

    @classmethod
    def from_patch(cls, patch: Patch) -> PatchMessage:
        return cls(
            version=patch.version,
            ops=[PatchOp(op=op.op, path=list(op.path), value=op.value) for op in patch.ops],
        )


class PingMessage(WireModel):
    """Sent when nothing changed for a while: a client that hears nothing for longer
    holds a dead connection (the box's address moved to another interface, the phone
    slept) and connects again."""

    type: Literal["ping"] = "ping"


type ServerMessage = SnapshotMessage | PatchMessage | PingMessage


# -- Slew pad WebSocket (/api/mount/pad, ADR 0015) -------------------------------


class PadRequest(BaseModel):
    """What the client holds, repeated every 0.25 s while held; all null to let go.

    The mount stops after 1 s without a message, when the socket closes, and on
    any error; after such a stop the client must let go before moving again.
    """

    model_config = ConfigDict(extra="forbid")

    ns: NorthSouth | None = None
    we: WestEast | None = None
    rate: str | None = Field(default=None, description="One of the mount's slew_rates.")


class PadStatusMessage(WireModel):
    type: Literal["pad"] = "pad"
    moving: MountMotion
    rate: str | None
    latched: bool = Field(description="Stopped by NOCS: let go before moving again.")
    message: str | None = Field(description="Why it stopped or refused.")


# -- Tonight's sky (phase 3.5) ---------------------------------------------------
# Times are UTC, ISO 8601. A night runs from local noon to local noon (local mean
# solar time) and is named after its first date, like the frame catalog's nights.
# Curves are sampled at ``times``, every 10 minutes from sunset to sunrise.

type DarknessName = Literal["civil", "nautical", "astronomical"]


class TimeInterval(WireModel):
    start: str
    end: str


class MoonNight(WireModel):
    rise: str | None = Field(description="The night's moonrise (upper limb), if any.")
    set: str | None
    up: list[TimeInterval] = Field(description="When the Moon is above the horizon.")
    fraction: float = Field(description="Illuminated, 0..1, at the middle of the dark window.")
    phase: float = Field(
        description="Degrees then: 0 new, 90 first quarter, 180 full, 270 last quarter."
    )
    altitude: list[float] = Field(description="Apparent, degrees, at each of times.")
    azimuth: list[float]


class Almanac(WireModel):
    """``GET /api/sky/tonight``: the night at the active site."""

    night: str = Field(description="YYYY-MM-DD, the date at the start of the night.")
    site: Site | None = Field(description="None for observers, who do not see where (ADR 0047).")
    start: str = Field(description="Local noon.")
    end: str = Field(description="The next local noon.")
    sunset: str | None = Field(description="None when the Sun does not set this night.")
    sunrise: str | None
    civil: TimeInterval | None = Field(
        description="The Sun below -6°: dusk to dawn, clipped to the night; None if never."
    )
    nautical: TimeInterval | None = Field(description="Below -12°.")
    astronomical: TimeInterval | None = Field(description="Below -18°.")
    darkness: DarknessName | None = Field(description="The darkest twilight the night reaches.")
    dark: TimeInterval | None = Field(description="The window of that darkness.")
    dark_moonless: list[TimeInterval] = Field(description="The dark window without the Moon.")
    sun_lowest: str
    sun_lowest_altitude: float = Field(description="Degrees, geometric.")
    times: list[str]
    sun_altitude: list[float] = Field(description="Geometric, degrees, at each of times.")
    moon: MoonNight


class TargetVisibility(WireModel):
    target: str = Field(description="As asked.")
    ra: float = Field(description="J2000 hours.")
    dec: float = Field(description="J2000 degrees.")
    altitude: list[float] = Field(description="Apparent, degrees, at each of times.")
    azimuth: list[float]
    horizon: list[float] = Field(description="The horizon profile's altitude at each azimuth.")
    transit: str = Field(description="The upper culmination closest to the middle of the night.")
    transit_altitude: float
    above_minimum: float = Field(description="Seconds of the dark window above min_altitude.")
    above_horizon: float = Field(description="Seconds of the dark window above the horizon.")
    windows: list[TimeInterval] = Field(description="Within the dark window, above both.")
    best: TimeInterval | None = Field(description="The longest of windows.")
    observable: float = Field(description="Seconds of windows.")
    moon_separation: float = Field(
        description="Degrees, at the middle of the best window (or else at transit)."
    )
    moon_separation_min: float | None = Field(description="Over the dark window.")


class SkyVisibility(WireModel):
    """``GET /api/sky/visibility``: targets during a night at the active site."""

    night: str
    min_altitude: float
    darkness: DarknessName | None
    dark: TimeInterval | None
    times: list[str]
    targets: list[TargetVisibility]
