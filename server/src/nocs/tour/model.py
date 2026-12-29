"""A night's list: the targets to show people one night, gone to by hand.

Unlike the plan, nothing is chosen by NOCS and nothing is counted: the owner taps a
target and the telescope goes there, until they tap another. What happens once there is
the list's ``mode``:

- ``stack``: the camera's frames build a live stack without an end, for the visitors'
  phones. It runs as a sequence (``expand``), so it guides, dithers, flips at the
  meridian and recovers as any other;
- ``eyepiece``: nothing more. The target is centred where the eyepiece looks
  (``nocs.pointing.eyepiece``) and the mount is left free, tracking, for whoever wants to
  adjust it by hand.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from nocs.sequence.model import (
    MAX_EXPOSURE,
    Actions,
    Center,
    Condition,
    Container,
    Guide,
    Name,
    Node,
    Policy,
    Schedule,
    Sequence,
    SequenceModel,
    Unpark,
    WhileAbove,
)
from nocs.sequence.template import triggers
from nocs.storage import layout

MAX_TARGETS = 50
"""Of a list: what the sky's endpoint tells of at once."""
ITEM_ID = re.compile(r"^[a-z0-9]{1,16}$")
RETRY_WAIT = 30.0
"""Seconds before trying again what failed: people are waiting."""

type TourMode = Literal["stack", "eyepiece"]
type TourBody = Literal[
    "moon", "mercury", "venus", "mars", "jupiter", "saturn", "uranus", "neptune"
]


class TourTarget(SequenceModel):
    id: str = Field(pattern=ITEM_ID.pattern, description="Chosen by the client; kept.")
    name: Name = Field(description="The stack carries it, and visitors read it.")
    object: str | None = Field(
        default=None, max_length=50, description="Catalog id (NGC 292), when it is one."
    )
    body: TourBody | None = Field(
        default=None, description="The Moon or a planet, found where it is at that moment."
    )
    ra: float | None = Field(default=None, ge=0, lt=24, description="J2000 hours; None: a body.")
    dec: float | None = Field(
        default=None, ge=-90, le=90, description="J2000 degrees; None: a body."
    )
    exposure: float = Field(
        default=10, gt=0, le=MAX_EXPOSURE, description="Seconds of each frame of the stack."
    )
    gain: float | None = Field(default=None, description="None: as the camera is.")
    offset: float | None = None
    filter: Name | None = Field(default=None, description="None: whatever the wheel holds.")
    visited: datetime | None = Field(
        default=None,
        description="When the telescope last went there; the server's (a client's is ignored).",
    )

    @model_validator(mode="after")
    def _somewhere(self) -> Self:
        if not layout.clean(self.name):  # its stack's file and folder carry it
            raise ValueError("the target name needs letters or digits")
        if self.body is not None and (self.ra is not None or self.dec is not None):
            raise ValueError("the Moon and the planets have no coordinates of their own")
        if self.body is None and (self.ra is None or self.dec is None):
            raise ValueError("a target needs coordinates, or to be the Moon or a planet")
        return self


class NightList(SequenceModel):
    id: str = Field(pattern=ITEM_ID.pattern, description="Chosen by the client; kept.")
    night: date = Field(description="The evening's date.")
    name: str = Field(
        default="", max_length=80, description="The group's, say; visitors do not see it."
    )
    mode: TourMode = "stack"
    targets: list[TourTarget] = Field(default_factory=list[TourTarget], max_length=MAX_TARGETS)
    guide: bool = Field(default=False, description="stack: guide each target with PHD2.")
    dither_every: int | None = Field(
        default=None, ge=1, le=1000, description="stack: dither every so many frames, guiding."
    )
    keep_frames: bool = Field(
        default=False, description="stack: save each frame too, not only the stacks."
    )

    @model_validator(mode="after")
    def _fits(self) -> Self:
        ids = [target.id for target in self.targets]
        if len(set(ids)) != len(ids):
            raise ValueError("two targets share an id")
        if self.mode == "stack" and any(target.body is not None for target in self.targets):
            raise ValueError("the Moon and the planets do not stack: they have no stars to align")
        return self

    def target(self, target_id: str) -> TourTarget | None:
        return next((t for t in self.targets if t.id == target_id), None)


def expand(tour: NightList) -> Sequence:
    """The sequence a list that stacks runs as: a schedule that waits for a tap, goes to
    that target and takes frames until the next one. Its end does nothing: the night ends
    when the owner says so."""
    actions = Actions(
        center=True,
        recenter_every=30,
        focus=None,  # by hand, beforehand: a sweep would leave people without an image
        guide=tour.guide,
        dither_every=tour.dither_every,
    )
    steps: list[Node] = [Center()]
    if tour.guide:
        steps.append(Guide(on=True))
    up: list[Condition] = [WhileAbove(altitude=0)]
    each = Container(conditions=up, triggers=triggers(actions), children=steps)
    # These are tried again until they work or another target is tapped: giving the only
    # target up would leave everyone in front of a still telescope. Storage is not (frames
    # that cannot be saved): it ends the list, saying why.
    again = Policy(retries=None, wait=RETRY_WAIT)
    return Sequence(
        name="Night list",  # not the group's: visitors' devices get the run's
        start=Container(children=[Unpark()]),
        targets=Container(children=[Schedule(each=each, save=tour.keep_frames)]),
        recovery={
            "clouds": again,
            "solve": again,
            "guiding": again,
            "device": again,
            "other": again,  # a gain the camera refuses, say, until it is edited
            # Past the meridian the mount tracks towards its pier: a few tries, then the
            # target is left for a while.
            "flip": Policy(retries=3, wait=RETRY_WAIT, then="skip_target"),
        },
    )
