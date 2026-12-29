"""Equipment profiles: which devices make up a rig, their roles and optics.

The site is not a profile's: it belongs to the box (``nocs.sites``, ADR 0038).

Profiles are stored as one JSON file per profile in ``<config dir>/profiles/``,
named after the profile id, so they can be backed up, exported and edited by hand.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from nocs.devices.crop import Crop
from nocs.forecast.model import ForecastProvider
from nocs.indi.drivers import DRIVER_NAME

log = logging.getLogger(__name__)

PROFILE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
"""Profile ids are file names: lower-case letters, digits and dashes."""

type DriverName = Annotated[str, StringConstraints(pattern=DRIVER_NAME.pattern)]
"""An INDI driver executable. Restricted because it is written to indiserver's FIFO."""


class Role(StrEnum):
    MAIN_CAMERA = "main_camera"
    GUIDE_CAMERA = "guide_camera"
    MOUNT = "mount"
    FOCUSER = "focuser"
    FILTER_WHEEL = "filter_wheel"
    POWER = "power"
    """Power outputs and dew heaters (INDI's power interface)."""
    WEATHER = "weather"
    """Environment readings: temperature, humidity, dew point."""


LEGACY_POWER_BOX = "power_box"
"""The role ADR 0011 gave power boxes; it loads as ``power`` plus ``weather`` (ADR 0017)."""

type OutputId = Annotated[str, StringConstraints(pattern=r"^(dc|dew|usb|variable):[1-9][0-9]?$")]
"""A power output: its kind and 1-based number in the driver's order (ADR 0017)."""


class ProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OutputConfig(ProfileModel):
    label: str | None = Field(
        default=None, min_length=1, max_length=40, description="Name shown instead of the driver's."
    )
    feeds: list[Role] = Field(
        default_factory=list[Role],
        description="Roles this output powers: switching it off is refused while one is busy.",
    )


class DeviceConfig(ProfileModel):
    driver: DriverName = Field(description="INDI driver executable, e.g. indi_asi_ccd.")
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="The INDI catalog's model chosen for this driver (iOptron GEM45 of "
        "indi_ioptronv3_telescope), only shown.",
    )
    device: str | None = Field(
        default=None,
        min_length=1,
        description="INDI device name. When omitted, the device of this driver that offers "
        "the role's interface is used; required when there are several.",
    )
    port: str | None = Field(
        default=None,
        min_length=1,
        description="Serial port for DEVICE_PORT, preferably a /dev/serial/by-id/ path.",
    )
    outputs: dict[OutputId, OutputConfig] | None = Field(
        default=None,
        description="Power role only: what each output (dc:1, dew:2, variable:1…) is called "
        "and feeds.",
    )
    crop: Crop | None = Field(
        default=None,
        description="Main camera only: the part of the sensor every exposure reads out, "
        "centred (aps_c on a full frame sensor…); None: the whole sensor.",
    )


class FocusSweep(ProfileModel):
    """How autofocus sweeps with a train's optics (ADR 0021)."""

    step: int = Field(ge=1, description="Focuser steps between points.")
    points: int = Field(default=9, ge=5, le=25)
    exposure: float = Field(default=2.0, gt=0, le=600, description="Seconds.")
    frames: int = Field(default=1, ge=1, le=10, description="Frames per point.")


class Optics(ProfileModel):
    focal_length: float = Field(gt=0, description="Native focal length in mm.")
    aperture: float | None = Field(default=None, gt=0, description="Aperture in mm.")
    reducer: float = Field(default=1.0, gt=0, description="Reducer or barlow factor.")
    autofocus: FocusSweep | None = Field(
        default=None, description="Imaging train: the autofocus sweep for these optics."
    )


class Solving(ProfileModel):
    """How NOCS plate solves to point (go and centre, solve, polar alignment)."""

    exposure: float = Field(
        default=2.0,
        gt=0,
        le=120,
        description="Seconds of the frames it solves, whatever the camera is set to; a "
        "request or a sequence step may ask for another.",
    )


class WeatherForecast(ProfileModel):
    """Where tonight's forecast comes from (ADR 0051)."""

    provider: ForecastProvider | None = Field(
        default=None,
        description="None: no forecast. open-meteo: Open-Meteo, free and without a key; the "
        "box sends it the active site's position rounded to 0.1° (about 10 km).",
    )


class Profile(ProfileModel):
    name: str = Field(min_length=1, max_length=80)
    devices: dict[Role, DeviceConfig] = Field(default_factory=dict[Role, DeviceConfig])
    imaging: Optics | None = Field(default=None, description="Optics of the imaging train.")
    guiding: Optics | None = Field(
        default=None, description="Optics of the guide scope, when the guide camera has its own."
    )
    guiding_through_imaging: bool = Field(
        default=False,
        description="The guide camera sees through the imaging optics: an off-axis guider, or "
        "a guide sensor built into the main camera. Guiding then uses the imaging optics.",
    )
    solving: Solving = Field(default_factory=Solving)
    forecast: WeatherForecast = Field(default_factory=WeatherForecast)

    @property
    def guiding_optics(self) -> Optics | None:
        """The optics the guide camera sees through."""
        return self.imaging if self.guiding_through_imaging else self.guiding

    @model_validator(mode="before")
    @classmethod
    def _split_power_box(cls, data: object) -> object:
        """A ``power_box`` role becomes ``power`` and ``weather`` on the same device."""
        if not isinstance(data, dict):
            return data
        fields = cast(dict[str, object], data)
        devices = fields.get("devices")
        if not isinstance(devices, dict):
            return fields
        roles = dict(cast(dict[str, object], devices))
        if LEGACY_POWER_BOX not in roles:
            return fields
        config = roles.pop(LEGACY_POWER_BOX)
        roles.setdefault(Role.POWER.value, config)
        roles.setdefault(Role.WEATHER.value, config)
        return {**fields, "devices": roles}

    @model_validator(mode="after")
    def _outputs_on_power_only(self) -> Self:
        for role, config in self.devices.items():
            if config.outputs is not None and role is not Role.POWER:
                raise ValueError(f"only the power role has outputs, not {role.value}")
            if config.crop is not None and role is not Role.MAIN_CAMERA:
                raise ValueError(f"only the main camera has a crop, not {role.value}")
        return self


class ProfileError(Exception):
    pass


def check_id(profile_id: str) -> str:
    if not PROFILE_ID.fullmatch(profile_id):
        raise ProfileError(
            f"invalid profile id {profile_id!r}: use lower-case letters, digits and dashes"
        )
    return profile_id


class ProfileStore:
    """Profiles on disk, plus the id of the active one."""

    def __init__(self, config_dir: Path) -> None:
        self._dir = config_dir / "profiles"
        self._active_file = config_dir / "active-profile"

    def load_all(self) -> dict[str, Profile]:
        profiles: dict[str, Profile] = {}
        if not self._dir.is_dir():
            return profiles
        for path in sorted(self._dir.glob("*.json")):
            if not PROFILE_ID.fullmatch(path.stem):
                continue
            try:
                profiles[path.stem] = Profile.model_validate_json(path.read_bytes())
            except (OSError, ValidationError) as e:
                log.warning("ignoring unreadable profile %s: %s", path, e)
        return profiles

    def __contains__(self, profile_id: str) -> bool:
        """Whether the profile is on disk, readable or not."""
        return self._path(profile_id).exists()

    def get(self, profile_id: str) -> Profile | None:
        path = self._path(profile_id)
        try:
            return Profile.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return None

    def put(self, profile_id: str, profile: Profile) -> None:
        data = json.dumps(profile.model_dump(mode="json", exclude_none=True), indent=2) + "\n"
        write_atomic(self._path(profile_id), data)

    def delete(self, profile_id: str) -> bool:
        try:
            self._path(profile_id).unlink()
        except FileNotFoundError:
            return False
        return True

    @property
    def active(self) -> str | None:
        """The selected profile, kept across restarts."""
        try:
            value = self._active_file.read_text().strip()
        except FileNotFoundError:
            return None
        return value if PROFILE_ID.fullmatch(value) else None

    @active.setter
    def active(self, profile_id: str | None) -> None:
        if profile_id is None:
            self._active_file.unlink(missing_ok=True)
        else:
            write_atomic(self._active_file, check_id(profile_id) + "\n")

    def _path(self, profile_id: str) -> Path:
        return self._dir / f"{check_id(profile_id)}.json"


def set_aside(path: Path, error: Exception) -> Path:
    """Move a file that cannot be read out of the way of the one written next, which would
    replace it; where it is now."""
    aside = path.with_name(path.name + ".unreadable")
    log.warning("cannot read %s (moved to %s): %s", path, aside.name, error)
    try:
        path.replace(aside)
    except OSError as e:
        log.warning("cannot move %s aside: %s", path, e)
    return aside


def write_atomic(path: Path, data: str) -> None:
    """Write through a temporary file, so a crash never leaves half a file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
