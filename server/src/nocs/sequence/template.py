"""Templates: groups of frames of what the camera has framed, made into a sequence.

Groups run in their order, cut into **segments**: light groups in a row (at the same
temperature, when cooling is per group) are one segment, whose rows run one after
another, each to its end; every other group, timelapses too, is a segment of its own. The tree::

    start:   cool (global cooling)
    targets: the framed target (found by the first ``aim``)
               for each segment, in order:
                 lights:   prompt (after darks or flats) · cool (per group)
                           until dawn: wait for dusk · aim · wait until high enough ·
                             while above it, with the autofocus, re-centring, flip and
                             dither triggers: centre · guide · autofocus · the plan
                           (later segments without centring go back to the target once it
                           is high enough; after a timelapse that only pointed, before
                           they aim, which solves)
                 timelapse: (each group its own segment) as lights, but it aims without
                           solving, never centres, only flips between frames (or, without
                           the flip, stops tracking past the meridian, in the darks and
                           bias that follow too), and goes on when
                           its guiding or its autofocus fails
                 darks, bias, flats:
                           stop guiding · prompt (a new kind) · cool (per group) ·
                           the plan (flats whose exposure is found: ``flats``)
    end:     stop guiding · park · warm · outputs off

A prompt stops the run until the user says the rig is ready: before the first group
when it is not lights, and whenever the kind of frames changes between lights,
darks and bias (covered), and flats (a panel). The night's conditions and the
guiding, focusing and pointing apply to lights only.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from nocs.sequence import sky
from nocs.sequence.model import (
    Actions,
    Aim,
    Autofocus,
    AutofocusTrigger,
    Center,
    Condition,
    Container,
    Cool,
    Dither,
    DitherTrigger,
    ExposurePlan,
    Flats,
    Flip,
    FlipTrigger,
    FrameClass,
    Group,
    Guide,
    Node,
    Outputs,
    Park,
    PlanRow,
    Prompt,
    Recenter,
    RecenterTrigger,
    SelectFilter,
    Sequence,
    Slew,
    Template,
    Timelapse,
    TrackingLimitTrigger,
    Trigger,
    Unpark,
    UntilDawn,
    Wait,
    Warm,
    WhileAbove,
    frame_class,
)
from nocs.sky import night, tonight

FRAME_OVERHEAD = 3.0
"""Seconds a frame costs beyond its exposure (download, save), for estimates; a longer
delay between frames holds them."""
HEADER_BYTES = 20_000
FLAT_EXPOSURE = 2.0
"""Seconds a flat whose exposure is found is reckoned at, for estimates."""
BIAS_EXPOSURE = 0.001


@dataclass(frozen=True, slots=True)
class Segment:
    groups: list[Group]

    @property
    def frame_class(self) -> FrameClass:
        return frame_class(self.groups[0].frame_type)

    @property
    def temperature(self) -> float | None:
        return self.groups[0].temperature

    @property
    def timelapse(self) -> Timelapse | None:
        return self.groups[0].timelapse


def segments(template: Template) -> Iterator[Segment]:
    """The groups, with light groups in a row (at one temperature) put together; each
    timelapse on its own."""
    current: list[Group] = []
    for group in template.groups:
        if (
            current
            and group.frame_type == "light"
            and current[-1].frame_type == "light"
            and group.timelapse is None
            and current[-1].timelapse is None
            and (template.cooling != "group" or group.temperature == current[-1].temperature)
        ):
            current.append(group)
            continue
        if current:
            yield Segment(current)
        current = [group]
    if current:
        yield Segment(current)


def row(group: Group) -> PlanRow:
    return PlanRow(
        filter=group.filter,
        exposure=group.exposure,
        count=group.count,
        gain=group.gain,
        offset=group.offset,
        binning=group.binning,
        delay=group.delay,
    )


def expand(template: Template) -> Sequence:
    start: list[Node] = []
    if template.cooling == "global" and template.temperature is not None:
        start.append(Cool(temperature=template.temperature, ramp=template.cooling_ramp))
    if template.points:
        start.append(Unpark())

    children: list[Node] = []
    previous: FrameClass = "light"
    aimed: Literal["no", "unsolved", "solved"] = "no"
    panel = False  # flats since the last lights: the mount may look at a panel
    limited: list[Trigger] = []  # what stops tracking the lights before
    for i, segment in enumerate(segments(template)):
        kind = segment.frame_class
        steps: list[Node] = []
        if kind != "light" and template.guide and i > 0 and previous == "light":
            steps.append(Guide(on=False))
        if kind != previous:
            steps.append(Prompt(frame_type=kind))
        if template.cooling == "group" and segment.temperature is not None:
            steps.append(Cool(temperature=segment.temperature, ramp=template.cooling_ramp))
        if kind == "light":
            limited = []
            if segment.timelapse is not None:
                if not template.flip:
                    limited.append(TrackingLimitTrigger(after=template.flip_after))
                steps.extend(_timelapse(template, segment, back=aimed != "no" and panel))
                aimed = "unsolved" if aimed == "no" else aimed
            else:
                # After darks or flats the mount may have moved (to the panel), and after a
                # timelapse its tracking may have stopped: back to what was framed, unless
                # centring does it. What only a timelapse aimed at
                # is solved now, once back there.
                back = i > 0 and not template.center and aimed != "unsolved"
                steps.extend(_lights(template, segment, back=back, first=aimed == "unsolved"))
                aimed = "solved"
            conditions: list[Condition] = []
            if template.until_dawn:
                conditions.append(UntilDawn(darkness=template.darkness))
            # The limit goes out here to hold while the timelapse waits for its target, too.
            children.append(
                Container(name="lights", conditions=conditions, triggers=limited, children=steps)
            )
            panel = False
        else:
            steps.extend(_calibration(segment))
            panel = panel or kind == "flat"
            # Covered, the mount goes on tracking what the timelapse left.
            limits = limited if not panel else []
            name = segment.groups[0].frame_type
            children.append(Container(name=name, triggers=limits, children=steps))
        previous = kind

    return Sequence(
        name=template.name,
        start=Container(children=start),
        targets=Container(name=template.name, children=children),
        end=Container(children=end_steps(template, lights=template.lights)),
        recovery=template.recovery,
        template=template,
    )


def _timelapse(template: Template, segment: Segment, *, back: bool) -> list[Node]:
    """A timelapse takes what is there: nothing moves the mount but its flip (and going
    ``back`` from a panel, while the target is up), and nothing that needs stars holds its
    frames."""
    [group] = segment.groups
    steps: list[Node] = []
    if template.start_at_dusk:
        steps.append(Wait(dusk=template.darkness))
    steps.append(Aim(solve=False))
    if template.min_altitude is not None:
        steps.append(Wait(altitude=template.min_altitude))
    if back:
        steps.append(Slew(above=template.min_altitude or 0))
    imaging: list[Node] = []
    if template.guide:
        imaging.append(Guide(on=True, optional=True))
    if template.focus is not None and template.focus.at_start:
        if group.filter is not None:
            imaging.append(SelectFilter(filter=group.filter))  # focused through its own
        imaging.append(Autofocus(optional=True))
    imaging.append(ExposurePlan(rows=[row(group)], order="in_turn", timelapse=group.timelapse))
    steps.append(
        Container(
            name="timelapse",
            conditions=above(template),
            triggers=[FlipTrigger(after=template.flip_after)] if template.flip else [],
            children=imaging,
        )
    )
    return steps


def _lights(template: Template, segment: Segment, *, back: bool, first: bool) -> list[Node]:
    """``back``: go to what was framed before this; ``first``: before aiming, too."""
    steps: list[Node] = []
    if template.start_at_dusk:
        steps.append(Wait(dusk=template.darkness))
    high = [Wait(altitude=template.min_altitude)] if template.min_altitude is not None else []
    if first:
        steps.extend([*high, Slew(), Aim()])
    else:
        steps.extend([Aim(), *high])
        if back:
            steps.append(Slew())

    imaging: list[Node] = []
    if template.center:
        imaging.append(Center())
    if template.guide:
        imaging.append(Guide(on=True))
    if focus_at_start(template):
        imaging.append(Autofocus())
    imaging.append(
        ExposurePlan(
            rows=[row(group) for group in segment.groups],
            order="in_turn",
        )
    )
    steps.append(
        Container(
            name="imaging",
            conditions=above(template),
            triggers=triggers(template),
            children=imaging,
        )
    )
    return steps


def focus_at_start(actions: Actions) -> bool:
    """Whether lights focus before their first frame: on a filter change the trigger
    focuses before it anyway."""
    focus = actions.focus
    return focus is not None and focus.at_start and not focus.filter_change


def above(actions: Actions) -> list[Condition]:
    """Lights only while the target is high enough."""
    if actions.min_altitude is None:
        return []
    return [WhileAbove(altitude=actions.min_altitude)]


def triggers(actions: Actions) -> list[Trigger]:
    """What lights do between frames: focus, flip, check the pointing, dither."""
    found: list[Trigger] = []
    focus = actions.focus
    if focus is not None and (
        focus.filter_change or focus.temperature_change or focus.hfr_increase or focus.minutes
    ):
        found.append(
            AutofocusTrigger(
                filter_change=focus.filter_change,
                temperature_change=focus.temperature_change,
                hfr_increase=focus.hfr_increase,
                minutes=focus.minutes,
            )
        )
    if actions.flip:
        center = Center() if actions.center else None
        found.append(FlipTrigger(after=actions.flip_after, flip=Flip(center=center)))
    if actions.center and actions.recenter_every is not None:
        recenter = Recenter(drift=actions.recenter_drift)
        found.append(RecenterTrigger(every=actions.recenter_every, recenter=recenter))
    if actions.guide and actions.dither_every is not None:
        dither = Dither(pixels=actions.dither_pixels)
        found.append(DitherTrigger(every=actions.dither_every, dither=dither))
    return found


def end_steps(actions: Actions, *, lights: bool) -> list[Node]:
    """The end of the session: guiding off (after lights), park, warm, outputs off."""
    end: list[Node] = []
    if actions.guide and lights:
        end.append(Guide(on=False))
    if actions.end.park:
        end.append(Park())
    if actions.end.warm:
        end.append(Warm(ramp=actions.cooling_ramp))
    if actions.end.outputs:
        end.append(Outputs(outputs=actions.end.outputs, on=False))
    return end


def _calibration(segment: Segment) -> list[Node]:
    [group] = segment.groups
    if group.frame_type == "flat" and group.exposure is None:
        return [
            Flats(
                filter=group.filter,
                count=group.count,
                gain=group.gain,
                offset=group.offset,
                binning=group.binning,
            )
        ]
    return [ExposurePlan(rows=[row(group)], order="in_turn", frame_type=group.frame_type)]


def group_exposure(group: Group) -> float:
    """Seconds one frame of the group is reckoned at."""
    if group.exposure is not None:
        return group.exposure
    return FLAT_EXPOSURE if group.frame_type == "flat" else BIAS_EXPOSURE


def overhead(group: Group) -> float:
    """Seconds between two exposures of the group."""
    return max(group.delay, FRAME_OVERHEAD)


@dataclass(frozen=True, slots=True)
class Estimate:
    frames: int
    integration: float
    """Seconds of exposure."""
    duration: float
    """Seconds the frames take, with ``FRAME_OVERHEAD`` or their delay each (no focusing,
    cooling or waiting for the user)."""
    bytes: int | None
    """On disk, when the camera's frame size is known."""
    starts: datetime | None = None
    """When it would start: now, or at dusk when its first group is lights that wait for
    it (when the site is known)."""
    ends: datetime | None = None
    """When its frames would be done."""


def estimate(
    template: Template,
    *,
    frame: tuple[int, int] | None = None,
    place: sky.Place | None = None,
    now: datetime | None = None,
) -> Estimate:
    """What the groups cost, with frames of the unbinned ``frame`` size (the crop)."""
    groups = template.groups
    frames = sum(group.count for group in groups)
    integration = sum(group.count * group_exposure(group) for group in groups)
    duration = sum(group.count * (group_exposure(group) + overhead(group)) for group in groups)
    size = None
    if frame is not None:
        width, height = frame
        size = sum(
            group.count * (width * height * 2 // (group.binning or 1) ** 2 + HEADER_BYTES)
            for group in groups
        )
    when = now or datetime.now(UTC)
    starts = when
    if (
        place is not None
        and template.start_at_dusk
        and groups[0].frame_type == "light"
        and not sky.dark(place, when, template.darkness)
    ):
        span = night(place.site, tonight(place.site, when)).twilights[template.darkness]
        if span is not None and span.start > when.timestamp():
            starts = datetime.fromtimestamp(span.start, UTC)
    ends = datetime.fromtimestamp(starts.timestamp() + duration, UTC)
    return Estimate(frames, integration, duration, size, starts, ends)
