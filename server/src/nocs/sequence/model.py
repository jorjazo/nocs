"""What a sequence is: containers, instructions, conditions and triggers.

A sequence has three containers: *start*, *targets* and *end*. A container runs
its children in order, ``repeat`` times, while its conditions hold; triggers
attached to it apply to everything inside it. Instructions are the leaves: an
action is one step, an exposure plan takes frames one at a time.

These models are what is stored (``<config dir>/sequences/<id>.json``) and what
the API takes. Every node has a ``kind``; new kinds can be added without breaking
stored sequences.
"""

from __future__ import annotations

import hashlib
import re
import statistics
from collections.abc import Iterator
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from nocs.equipment.profiles import OutputId
from nocs.storage import layout

VERSION = 1

SEQUENCE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
"""Sequence ids are file names, like profile ids."""

MAX_EXPOSURE = 7200.0
"""Seconds; the capture service's own limit."""

MAX_DELAY = 86400.0
"""Seconds between two frames."""

HFR_MEMORY = 10
"""HFRs kept per filter at each end of the frames since the last autofocus."""

type Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class SequenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Target(SequenceModel):
    name: Name = Field(description="Object name: frames carry it, and their folder.")
    ra: float | None = Field(default=None, ge=0, lt=24, description="J2000 right ascension, hours.")
    dec: float | None = Field(
        default=None, ge=-90, le=90, description="J2000 declination, degrees."
    )

    @model_validator(mode="after")
    def _both_or_neither(self) -> Self:
        if not layout.clean(self.name):
            raise ValueError("the target name needs letters or digits")
        if (self.ra is None) != (self.dec is None):
            raise ValueError("a target needs both RA and Dec, or neither")
        return self


# -- actions ------------------------------------------------------------------------


class Cool(SequenceModel):
    kind: Literal["cool"] = "cool"
    temperature: float = Field(ge=-60, le=40, description="Target sensor temperature, °C.")
    ramp: float | None = Field(
        default=None, ge=0, description="At most this many °C per minute; 0: as fast as it can."
    )
    wait: bool = Field(default=True, description="Wait until the sensor gets there.")


class Warm(SequenceModel):
    kind: Literal["warm"] = "warm"
    ramp: float | None = Field(
        default=None, ge=0, description="At most this many °C per minute; 0: as fast as it can."
    )


class Unpark(SequenceModel):
    kind: Literal["unpark"] = "unpark"


class Park(SequenceModel):
    kind: Literal["park"] = "park"


class Slew(SequenceModel):
    """Go to the target of the enclosing container."""

    kind: Literal["slew"] = "slew"
    above: float | None = Field(
        default=None,
        description="Only while the target is this high (and above the horizon): lower, the "
        "mount stays where it is.",
    )


class Center(SequenceModel):
    """Go to the target of the enclosing container and centre it by plate solving."""

    kind: Literal["center"] = "center"
    tolerance: float = Field(default=1.0, gt=0, le=60, description="Arcminutes.")
    attempts: int = Field(default=5, ge=1, le=10)
    exposure: float | None = Field(
        default=None, gt=0, le=120, description="Seconds; the profile's solving exposure when None."
    )
    binning: int | None = Field(default=None, ge=1, le=8)


class Recenter(SequenceModel):
    """Solve a frame where the mount is; centre again when it drifted past ``drift``."""

    kind: Literal["recenter"] = "recenter"
    drift: float = Field(default=2.0, gt=0, le=60, description="Arcminutes.")
    center: Center = Field(default_factory=Center)


class Flip(SequenceModel):
    """Go to the container's target again once it is past the meridian, so the mount
    changes sides (ADR 0033); centre it when ``center`` is set."""

    kind: Literal["flip"] = "flip"
    center: Center | None = None


class SelectFilter(SequenceModel):
    kind: Literal["filter"] = "filter"
    filter: Name


class Autofocus(SequenceModel):
    """Focus with the settings of the profile's imaging train (ADR 0021)."""

    kind: Literal["autofocus"] = "autofocus"
    optional: bool = Field(
        default=False,
        description="The sequence goes on without it (a timelapse's), at once when the sky or "
        "the focus fails it; a device that fails is recovered and tried again first.",
    )


class Guide(SequenceModel):
    kind: Literal["guide"] = "guide"
    on: bool
    optional: bool = Field(
        default=False,
        description="For a timelapse, only while the mount tracks: its frames go on without it, "
        "at once when guiding fails; a device that fails is recovered and tried again first.",
    )


class Dither(SequenceModel):
    """Move the guiding lock position a little and wait until PHD2 settles (ADR 0024).

    Only while the sequence guides; otherwise there is nothing to dither.
    """

    kind: Literal["dither"] = "dither"
    pixels: float = Field(
        default=5, gt=0, le=50, description="Main camera pixels, at most this far."
    )
    settle_pixels: float = Field(default=1.5, gt=0, le=20, description="Settled within this…")
    settle_time: float = Field(default=10, ge=0, le=300, description="…for this long, seconds…")
    settle_timeout: float = Field(default=60, gt=0, le=600, description="…or give up after this.")
    ra_only: bool = False


class Outputs(SequenceModel):
    kind: Literal["outputs"] = "outputs"
    outputs: list[OutputId] = Field(min_length=1)
    on: bool


class Aim(SequenceModel):
    """Take what the camera has framed as the target of the containers that name none:
    where the frame was solved (or the mount points), named after the last go to or the
    catalog object nearest it. Once per run: a run resumed after a restart keeps it.

    One that does not ``solve`` (a timelapse's) takes where the mount points, or no place
    at all when the mount does not track; the next one that solves looks again."""

    kind: Literal["aim"] = "aim"
    solve: bool = True


class Flats(SequenceModel):
    """Flats of one filter on a panel, each exposure found from the last frame's level."""

    kind: Literal["flats"] = "flats"
    filter: Name | None = Field(default=None, description="None: whatever the wheel holds.")
    count: int = Field(ge=1, le=200)
    gain: float | None = None
    offset: float | None = None
    binning: int | None = Field(default=None, ge=1, le=8)


type Action = Annotated[
    Cool
    | Warm
    | Unpark
    | Park
    | Slew
    | Center
    | Recenter
    | Flip
    | SelectFilter
    | Autofocus
    | Guide
    | Dither
    | Outputs
    | Aim
    | Flats,
    Field(discriminator="kind"),
]

# -- exposure plans -----------------------------------------------------------------

type FrameKind = Literal["light", "dark", "flat", "bias"]
type Darkness = Literal["civil", "nautical", "astronomical"]
"""Which twilight ends the night (as in ``nocs.sky``)."""


class PlanRow(SequenceModel):
    filter: Name | None = Field(default=None, description="None: whatever the wheel holds.")
    exposure: float | None = Field(
        default=None,
        gt=0,
        le=MAX_EXPOSURE,
        description="Seconds; None only for bias: the camera's shortest.",
    )
    count: int = Field(ge=1, le=1_000_000)
    gain: float | None = None
    offset: float | None = None
    binning: int | None = Field(default=None, ge=1, le=8)
    delay: float = Field(
        default=0,
        ge=0,
        le=MAX_DELAY,
        description="Seconds from the end of a frame's exposure to the next one's start; "
        "reading and saving the frame take part of them. 0: as soon as it can.",
    )


class Timelapse(SequenceModel):
    """Lights taken for how they change: neither stacked, solved nor centred, taken
    whatever the sky, and made into a video."""

    video: bool = Field(default=True, description="Make an MP4 of the frames once taken.")
    fps: int = Field(default=30, ge=1, le=60, description="The video's frames per second.")


class ExposurePlan(SequenceModel):
    kind: Literal["expose"] = "expose"
    rows: list[PlanRow] = Field(min_length=1)
    order: Literal["batches", "in_turn"] = Field(
        default="batches",
        description="batches: up to `batch` frames of a row, then the next row with frames "
        "left (back to the first after the last); in_turn: each row to its end before the "
        "next, no interleaving (what templates build).",
    )
    batch: int = Field(default=5, ge=1, le=1000)
    frame_type: FrameKind = "light"
    save: bool = Field(
        default=True, description="False: the frames only go to the live stack, which is kept."
    )
    timelapse: Timelapse | None = Field(
        default=None,
        description="Lights that are not stacked, nor taken again when they show few stars.",
    )

    @model_validator(mode="after")
    def _exposures(self) -> Self:
        if self.frame_type != "bias" and any(row.exposure is None for row in self.rows):
            raise ValueError(f"{self.frame_type} frames need an exposure")
        if self.timelapse is not None and (
            self.frame_type != "light" or not self.save or len(self.rows) != 1
        ):
            raise ValueError("a timelapse is a single row of lights, saved")
        return self


class Prompt(SequenceModel):
    """Stop until the user says the rig is ready for these frames (the telescope
    covered for darks, the panel on for flats, uncovered for lights); the rig is lent
    back meanwhile, as in a pause."""

    kind: Literal["prompt"] = "prompt"
    frame_type: FrameKind


class Wait(SequenceModel):
    """Wait for a time, for the night to get dark, or for the target to rise.

    The runner itself waits, letting stops, pauses and conditions take effect.
    """

    kind: Literal["wait"] = "wait"
    time: AwareDatetime | None = None
    dusk: Darkness | None = Field(
        default=None, description="Until the Sun is below this twilight's end."
    )
    altitude: float | None = Field(
        default=None,
        ge=0,
        le=90,
        description="Until the target is this high (degrees) and above the horizon profile.",
    )

    @model_validator(mode="after")
    def _one_reason(self) -> Self:
        if sum(x is not None for x in (self.time, self.dusk, self.altitude)) != 1:
            raise ValueError("a wait needs one of time, dusk or altitude")
        return self


type Instruction = Annotated[
    Cool
    | Warm
    | Unpark
    | Park
    | Slew
    | Center
    | Recenter
    | Flip
    | SelectFilter
    | Autofocus
    | Guide
    | Dither
    | Outputs
    | Aim
    | Flats
    | Prompt
    | Wait
    | ExposurePlan,
    Field(discriminator="kind"),
]

# -- conditions ---------------------------------------------------------------------


class UntilTime(SequenceModel):
    kind: Literal["until_time"] = "until_time"
    time: AwareDatetime

    def holds(self, now: datetime) -> bool:
        return now < self.time


class UntilDawn(SequenceModel):
    """Until the night ends: the end of this twilight (needs the site)."""

    kind: Literal["until_dawn"] = "until_dawn"
    darkness: Darkness = "astronomical"


class WhileAbove(SequenceModel):
    """While the container's target is this high and above the horizon profile."""

    kind: Literal["while_above"] = "while_above"
    altitude: float = Field(default=30, ge=0, le=90, description="Degrees, apparent.")


type Condition = Annotated[UntilTime | UntilDawn | WhileAbove, Field(discriminator="kind")]

# -- triggers -----------------------------------------------------------------------


class FocusMemory(SequenceModel):
    """What the autofocus triggers remember about the last run, kept in the checkpoint."""

    time: AwareDatetime | None = None
    filter: str | None = None
    temperature: float | None = None
    frames: int = 0
    hfr: dict[str, list[float]] = Field(default_factory=dict[str, list[float]])
    """Per filter (``""`` without one): HFRs since the run, the first and last ``HFR_MEMORY``."""

    def add_hfr(self, filter: str | None, hfr: float) -> None:
        values = self.hfr.setdefault(filter or "", [])
        if len(values) >= 2 * HFR_MEMORY:
            del values[HFR_MEMORY]
        values.append(hfr)


class AutofocusTrigger(SequenceModel):
    """Focus before a frame when one of the set reasons applies."""

    kind: Literal["autofocus"] = "autofocus"
    filter_change: bool = Field(default=False, description="The filter is not the last run's.")
    temperature_change: float | None = Field(
        default=None, gt=0, description="°C the focuser's temperature moved since the last run."
    )
    hfr_increase: float | None = Field(
        default=None,
        gt=0,
        description="Fraction the median HFR of a filter's last frames grew over its first "
        "frames after the last run.",
    )
    hfr_frames: int = Field(default=3, ge=1, le=HFR_MEMORY)
    minutes: float | None = Field(default=None, gt=0, description="Time since the last run.")
    frames: int | None = Field(default=None, ge=1, description="Frames since the last run.")

    @model_validator(mode="after")
    def _some_reason(self) -> Self:
        if not (
            self.filter_change
            or self.temperature_change
            or self.hfr_increase
            or self.minutes
            or self.frames
        ):
            raise ValueError("an autofocus trigger needs at least one reason")
        return self

    def due(
        self,
        memory: FocusMemory,
        *,
        filter: str | None,
        temperature: float | None,
        now: datetime,
        started: datetime,
    ) -> str | None:
        """Why focusing is due now, or ``None``."""
        if self.filter_change and filter is not None and filter != memory.filter:
            return f"filter {filter}"
        if (
            self.temperature_change is not None
            and temperature is not None
            and memory.temperature is not None
            and abs(temperature - memory.temperature) >= self.temperature_change
        ):
            return f"temperature {temperature - memory.temperature:+.1f} °C"
        if self.minutes is not None:
            since = (now - (memory.time or started)).total_seconds() / 60
            if since >= self.minutes:
                return f"{since:.0f} min"
        if self.frames is not None and memory.frames >= self.frames:
            return f"{memory.frames} frames"
        if self.hfr_increase is not None:
            values = memory.hfr.get(filter or "", [])
            n = self.hfr_frames
            if len(values) >= 2 * n:
                first, last = statistics.median(values[:n]), statistics.median(values[-n:])
                if first > 0 and last > first * (1 + self.hfr_increase):
                    return f"HFR {last / first - 1:+.0%}"
        return None


class DitherTrigger(SequenceModel):
    """Dither before a frame once ``every`` frames were taken since the last dither."""

    kind: Literal["dither"] = "dither"
    every: int = Field(default=1, ge=1, le=1000)
    dither: Dither = Field(default_factory=Dither)

    def due(self, frames: int) -> str | None:
        return f"{frames} frames" if frames >= self.every else None


class RecenterTrigger(SequenceModel):
    """Check the pointing once ``every`` frames were taken since the last check."""

    kind: Literal["recenter"] = "recenter"
    every: int = Field(default=10, ge=1, le=1000)
    recenter: Recenter = Field(default_factory=Recenter)

    def due(self, frames: int) -> str | None:
        return f"{frames} frames" if frames >= self.every else None


class FlipTrigger(SequenceModel):
    """Flip the mount when its target crosses the meridian (ADR 0033).

    Before each frame: a frame that would end past the flip point waits for it, or
    flips first once the target is past the meridian.
    """

    kind: Literal["flip"] = "flip"
    after: float = Field(
        default=5, ge=0, le=60, description="Minutes past the meridian at which to flip."
    )
    flip: Flip = Field(default_factory=Flip)


class TrackingLimitTrigger(SequenceModel):
    """Stop tracking once the target is well past the meridian, for frames that never flip
    the mount (a timelapse's): the tube must not reach the pier. The frames go on. One already
    past it when the run aimed is on the other side of the pier, and goes on tracking."""

    kind: Literal["tracking_limit"] = "tracking_limit"
    after: float = Field(default=5, ge=0, le=60, description="Minutes past the meridian.")


type Trigger = Annotated[
    AutofocusTrigger | DitherTrigger | RecenterTrigger | FlipTrigger | TrackingLimitTrigger,
    Field(discriminator="kind"),
]

# -- containers and sequences -------------------------------------------------------


class Container(SequenceModel):
    kind: Literal["container"] = "container"
    name: str = Field(default="", max_length=80)
    target: Target | None = Field(
        default=None,
        description="What instructions inside aim at, unless a nested one names another.",
    )
    repeat: int | None = Field(
        default=1, ge=1, description="Times to run the children; None: until a condition ends it."
    )
    conditions: list[Condition] = Field(default_factory=list[Condition])
    triggers: list[Trigger] = Field(default_factory=list[Trigger])
    children: list[Node] = Field(default_factory=list["Node"])

    @model_validator(mode="after")
    def _repeat_ends(self) -> Self:
        if self.repeat is None and not self.conditions:
            raise ValueError("a container repeated without a limit needs a condition")
        if self.repeat != 1 and not self.children:
            raise ValueError("an empty container cannot repeat")
        return self


type Node = Annotated[
    Cool
    | Warm
    | Unpark
    | Park
    | Slew
    | Center
    | Recenter
    | Flip
    | SelectFilter
    | Autofocus
    | Guide
    | Dither
    | Outputs
    | Aim
    | Flats
    | Prompt
    | Wait
    | ExposurePlan
    | Schedule
    | Container,
    Field(discriminator="kind"),
]


class Schedule(SequenceModel):
    """Take a plan's targets: the first in priority that is up and has frames left, in
    ``each`` (its frames after ``each``'s steps). Every ``every`` minutes, and whenever
    one of its lines ends, it looks again, and between frames goes to a target that
    now comes first. It ends when no target has frames left; until then, with none up,
    it waits. The runner's ``Scheduler`` knows the targets."""

    kind: Literal["schedule"] = "schedule"
    every: float = Field(
        default=10,
        gt=0,
        le=120,
        description="Minutes between looks for a target first in priority.",
    )
    each: Container = Field(
        default_factory=lambda: Container(),
        description="What runs for the chosen target, its conditions and triggers included.",
    )
    focus_first: bool = Field(
        default=False, description="Focus on the first target, unless the run focused already."
    )
    save: bool = Field(
        default=True, description="False: the frames only go to the live stack, which is kept."
    )


Container.model_rebuild()
Schedule.model_rebuild()


# -- recovery (ADR 0032) ------------------------------------------------------------

type FailureKind = Literal[
    "device", "clouds", "guiding", "focus", "solve", "flip", "storage", "other"
]


class Policy(SequenceModel):
    """What to do when a step fails with one kind of failure."""

    retries: int | None = Field(
        default=0, ge=0, description="Tries after the first; None: while the conditions hold."
    )
    wait: float = Field(default=0, ge=0, le=3600, description="Seconds before each retry.")
    then: Literal["skip", "skip_target", "pause", "end"] = Field(
        default="end",
        description="When the retries run out: skip the step, skip the target, pause for "
        "the user, or end the session (run *end*).",
    )


DEFAULT_POLICIES: dict[FailureKind, Policy] = {
    "clouds": Policy(retries=None, wait=300),
    "guiding": Policy(retries=3, wait=10),
    "device": Policy(retries=2, wait=60),
    "focus": Policy(then="skip"),
    "solve": Policy(retries=1, then="skip_target"),
    "flip": Policy(retries=1, wait=10),
    "storage": Policy(),
    "other": Policy(),
}


def needs_site(sequence: Sequence) -> bool:
    """Whether the sequence asks about the sky: the site must be known to run it."""

    def asks(container: Container) -> bool:
        if any(not isinstance(c, UntilTime) for c in container.conditions):
            return True
        if any(isinstance(t, FlipTrigger | TrackingLimitTrigger) for t in container.triggers):
            return True
        for child in container.children:
            if isinstance(child, Container) and asks(child):
                return True
            if isinstance(child, Wait) and child.time is None:
                return True
            if isinstance(child, Schedule):
                return True  # which target is up
        return False

    return any(asks(part) for part in (sequence.start, sequence.targets, sequence.end))


# -- templates ----------------------------------------------------------------------


class FocusPlan(SequenceModel):
    """When a template's sequence focuses: at the start of its lights, and on these reasons."""

    at_start: bool = True
    filter_change: bool = False
    temperature_change: float | None = Field(default=1.0, gt=0)
    hfr_increase: float | None = Field(default=None, gt=0)
    minutes: float | None = Field(default=None, gt=0)


class EndPlan(SequenceModel):
    park: bool = True
    warm: bool = True
    outputs: list[OutputId] = Field(
        default_factory=list[OutputId], description="Power outputs to switch off."
    )


class Group(SequenceModel):
    """Frames of one kind taken alike: what the Sequences view lists."""

    frame_type: FrameKind = "light"
    filter: Name | None = Field(
        default=None, description="None: whatever the wheel holds; darks and bias take none."
    )
    exposure: float | None = Field(
        default=None,
        gt=0,
        le=MAX_EXPOSURE,
        description="Seconds. Bias: always the camera's shortest; flats: None finds it.",
    )
    count: int = Field(ge=1, le=10000)
    gain: float | None = None
    offset: float | None = None
    binning: int | None = Field(default=None, ge=1, le=8)
    temperature: float | None = Field(
        default=None,
        ge=-60,
        le=40,
        description="Sensor °C while this group is taken, when cooling is per group.",
    )
    delay: float = Field(
        default=0,
        ge=0,
        le=MAX_DELAY,
        description="Lights: seconds from the end of an exposure to the start of the next. "
        "0: as soon as it can.",
    )
    timelapse: Timelapse | None = Field(
        default=None,
        description="Lights: not stacked, solved, centred, dithered nor focused between "
        "frames, and made into a video.",
    )

    @model_validator(mode="after")
    def _fits_its_kind(self) -> Self:
        if self.frame_type in ("light", "dark") and self.exposure is None:
            raise ValueError(f"{self.frame_type} frames need an exposure")
        if self.frame_type in ("dark", "bias"):
            self.filter = None
        if self.frame_type == "bias":
            self.exposure = None
        if self.frame_type != "light":
            self.delay = 0
            self.timelapse = None
        if self.frame_type == "flat" and self.exposure is None and self.count > 200:
            raise ValueError("at most 200 flats whose exposure is found")
        return self


type FrameClass = Literal["light", "dark", "flat"]
"""What the rig must be ready for: open, covered (darks and bias), on a panel."""


def frame_class(frame_type: FrameKind) -> FrameClass:
    return "dark" if frame_type == "bias" else frame_type


class Actions(SequenceModel):
    """What a sequence or a plan does around its frames: the night's window, cooling,
    focusing, guiding, pointing, the meridian flip, the end, and the recovery."""

    start_at_dusk: bool = Field(
        default=True, description="Lights wait until dark; darks, bias and flats do not."
    )
    darkness: Darkness = Field(
        default="astronomical", description="The twilight that starts and ends the night."
    )
    until_dawn: bool = Field(default=True, description="Lights end at dawn; the rest goes on.")
    min_altitude: float | None = Field(
        default=30, ge=0, le=90, description="Lights only while the target is this high."
    )
    cooling: Literal["off", "global", "group"] = Field(
        default="off",
        description="global: `temperature` for the whole sequence; group: each group's own.",
    )
    temperature: float | None = Field(
        default=None, ge=-60, le=40, description="Sensor °C when cooling is global."
    )
    cooling_ramp: float | None = Field(default=None, ge=0)
    focus: FocusPlan | None = Field(default_factory=FocusPlan)
    guide: bool = False
    dither_every: int | None = Field(
        default=None, ge=1, le=1000, description="Dither every so many frames while guiding."
    )
    dither_pixels: float = Field(default=5, gt=0, le=50, description="Main camera pixels.")
    center: bool = Field(
        default=False, description="Centre the target by plate solving before its lights."
    )
    recenter_every: int | None = Field(
        default=None, ge=1, le=1000, description="Check the pointing every so many frames."
    )
    recenter_drift: float = Field(default=2.0, gt=0, le=60, description="Arcminutes.")
    flip: bool = Field(default=True, description="Flip the mount at the meridian.")
    flip_after: float = Field(default=5, ge=0, le=60, description="Minutes past the meridian.")
    end: EndPlan = Field(default_factory=EndPlan)
    recovery: dict[FailureKind, Policy] = Field(default_factory=dict[FailureKind, Policy])

    @model_validator(mode="after")
    def _cooling_known(self) -> Self:
        if self.cooling == "global" and self.temperature is None:
            raise ValueError("global cooling needs a temperature")
        return self


class Template(Actions):
    """What the Sequences view edits: groups of frames of what the camera has framed,
    and what happens around them."""

    name: Name
    groups: list[Group] = Field(
        min_length=1,
        description="Taken in order, each to its last frame; the night's end (dawn, the "
        "minimum altitude) can leave later light groups short or empty.",
    )

    @property
    def lights(self) -> bool:
        return any(group.frame_type == "light" for group in self.groups)

    @property
    def points(self) -> bool:
        """Some lights need the mount: a timelapse takes it as it is, parked too."""
        return any(g.frame_type == "light" and g.timelapse is None for g in self.groups)


class Sequence(SequenceModel):
    version: Literal[1] = VERSION
    name: Name
    start: Container = Field(default_factory=Container)
    targets: Container = Field(default_factory=Container)
    end: Container = Field(default_factory=Container, description="Always runs, once.")
    recovery: dict[FailureKind, Policy] = Field(
        default_factory=dict[FailureKind, Policy],
        description="Policies that replace the defaults, by kind of failure (ADR 0032).",
    )
    template: Template | None = Field(
        default=None, description="What the sequence was built from: the builder edits that."
    )

    def policy(self, kind: FailureKind) -> Policy:
        return self.recovery.get(kind) or DEFAULT_POLICIES[kind]

    @model_validator(mode="after")
    def _end_runs_once(self) -> Self:
        if self.end.repeat != 1 or self.end.conditions:
            raise ValueError("the end container runs once, without conditions")
        return self

    def digest(self) -> str:
        """Identifies this definition, so a checkpoint is never resumed on another one."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:16]


type PathKey = str
"""A node's place in the tree: ``start``, ``targets.0.2``…"""


def key(path: tuple[str, ...]) -> PathKey:
    return ".".join(path)


def plans(sequence: Sequence) -> Iterator[tuple[PathKey, ExposurePlan, Target | None]]:
    """Every exposure plan, with its place and target, in the order of the tree."""

    def walk(
        container: Container, path: tuple[str, ...], target: Target | None
    ) -> Iterator[tuple[PathKey, ExposurePlan, Target | None]]:
        target = container.target or target
        for i, child in enumerate(container.children):
            child_path = (*path, str(i))
            if isinstance(child, Container):
                yield from walk(child, child_path, target)
            elif isinstance(child, ExposurePlan):
                yield key(child_path), child, target

    for part in ("start", "targets", "end"):
        yield from walk(getattr(sequence, part), (part,), None)
