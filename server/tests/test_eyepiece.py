"""The eyepiece's place in the guide scope's frame: marked once, targets go there."""

from pathlib import Path

import pytest
from test_centering import TAKEN, TARGET, Rig

from nocs.api.schemas import AppState
from nocs.clock import Clock
from nocs.devices import Coordinates, FrameType, Location
from nocs.equipment import Role
from nocs.imaging import Disc, Shot
from nocs.jobs import JobContext
from nocs.mount.coords import jnow_to_j2000
from nocs.pointing import CenteringService, CenterOptions
from nocs.pointing.eyepiece import MOON_EXPOSURE, EyepieceService
from nocs.sky.bodies import Body, position
from nocs.solving import separation
from nocs.solving.solution import Wcs

SITE = Location(-30.0277, -70.6733, 700)


class Frames:
    """The Moon's disc, wherever it is put."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.at: tuple[float, float] | None = (749.5, 249.5)

    async def take(
        self,
        context: JobContext,
        role: Role,
        seconds: float,
        frame_type: FrameType | None = None,
        label: str = "",
    ) -> Shot:
        return await self.rig.capture.take(context, role, seconds, frame_type, label)

    async def disc(self, shot: Shot, radius: float) -> Disc:
        x, y = self.at or (None, None)
        return Disc(1000, 1000, 0.1, self.at is not None, x, y, 100.0)

    async def show(self, role: Role, shot: Shot) -> None:
        return None


class Setup:
    def __init__(self, directory: Path) -> None:
        self.rig = Rig(directory)
        self.rig.store.set(("cameras", "main_camera", "field"), {"width": 1.0, "height": 1.0})
        self.frames = Frames(self.rig)
        self.profile: str | None = "c11"
        self.directory = directory
        self.eyepiece = self.service()
        self.rig.service = CenteringService(
            self.rig.store,
            self.rig.jobs,
            self.rig.pointing,
            self.rig.mount,
            point=self.eyepiece.point,
        )

    def service(self) -> EyepieceService:
        rig = self.rig
        return EyepieceService(
            rig.store,
            rig.jobs,
            rig.pointing,
            self.frames,
            rig.mount,
            Clock(rig.store),
            self.directory,
            profile=lambda: self.profile,
            site=lambda: SITE,
        )


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


@pytest.mark.parametrize("dec", [-89.0, -45.0, 0.0, 60.0])
def test_pixels_and_sky_go_both_ways(dec: float) -> None:
    wcs = Wcs(500.5, 400.5, 10.0, dec, -8e-4, 6e-4, 6e-4, 8e-4)
    for x, y in ((1, 1), (900, 30), (500.5, 400.5)):
        assert wcs.to_pixel(*wcs.to_sky(x, y)) == pytest.approx((x, y), abs=1e-6)
    with pytest.raises(ValueError, match="other side"):
        wcs.to_pixel(12 + 10 / 15, -dec)


async def test_marked_once_targets_land_in_the_eyepiece(setup: Setup) -> None:
    rig = setup.rig
    # The owner brought the star to the eyepiece: the camera looks 0.2° south of it.
    star = Coordinates(rig.mount.sky.ra, rig.mount.sky.dec + 0.2)
    job = setup.eyepiece.mark("Star", at=star)
    await rig.jobs.wait(job)
    assert rig.job(job)["state"] == "succeeded", rig.job(job)["error"]
    x, y = setup.eyepiece.point() or (0, 0)
    assert (x, y) == pytest.approx((0.4995, 0.6995), abs=1e-3)
    AppState.model_validate({"eyepiece": rig.store.snapshot()["eyepiece"]})
    # The mount was told what the eyepiece sees.
    assert rig.mount.syncs == [star]

    done = await rig.center()
    assert done["state"] == "succeeded", done["error"]
    # The frame's centre is where the camera looks: 0.2° south of the target.
    sky = rig.mount.sky
    assert separation(sky.ra, sky.dec, TARGET.ra, TARGET.dec) == pytest.approx(0.2, abs=0.01)
    assert sky.dec < TARGET.dec
    assert rig.state()["attempts"][-1]["error"]["angle"] < 1
    said = rig.mount.position()
    assert separation(said.ra, said.dec, TARGET.ra, TARGET.dec) * 60 < 1


async def test_without_syncs_it_lands_there_too(setup: Setup) -> None:
    rig = setup.rig
    job = setup.eyepiece.mark("Star", at=Coordinates(rig.mount.sky.ra, rig.mount.sky.dec + 0.2))
    await rig.jobs.wait(job)
    done = await rig.center(method="offset")
    assert done["state"] == "succeeded", done["error"]
    assert rig.mount.sky.dec == pytest.approx(TARGET.dec - 0.2, abs=0.02)


async def test_it_is_kept_by_profile_until_forgotten(setup: Setup) -> None:
    rig = setup.rig
    await rig.jobs.wait(setup.eyepiece.mark("Star", at=rig.mount.sky))
    assert setup.service().point() == setup.eyepiece.point()
    setup.profile = "gt81"
    assert setup.eyepiece.point() is None
    setup.profile = "c11"
    await setup.eyepiece.forget()
    assert setup.eyepiece.point() is None
    assert setup.service().point() is None


async def test_an_object_outside_the_frame_is_refused(setup: Setup) -> None:
    rig = setup.rig
    far = Coordinates(rig.mount.sky.ra, rig.mount.sky.dec + 3)
    job = setup.eyepiece.mark("M 42", at=far)
    await rig.jobs.wait(job)
    assert "M 42 is not in the camera's frame" in rig.job(job)["error"]
    assert setup.eyepiece.point() is None
    assert rig.mount.syncs == []


async def test_the_moon_marks_it_by_its_disc(setup: Setup) -> None:
    job = setup.eyepiece.mark("Moon", body=Body.MOON)
    await setup.rig.jobs.wait(job)
    assert setup.rig.job(job)["state"] == "succeeded", setup.rig.job(job)["error"]
    assert setup.eyepiece.point() == pytest.approx((0.75, 0.25))
    assert setup.rig.capture.seconds == [MOON_EXPOSURE]
    assert len(setup.rig.mount.syncs) == 1
    setup.frames.at = None
    job = setup.eyepiece.mark("Moon", body=Body.MOON)
    await setup.rig.jobs.wait(job)
    assert "the Moon is not in" in setup.rig.job(job)["error"]
    assert setup.eyepiece.point() == pytest.approx((0.75, 0.25))  # the one before stays
    with pytest.raises(ValueError, match="Sun"):
        setup.eyepiece.mark("Sun", body=Body.SUN)


async def test_a_planet_marks_it_where_it_is_among_the_stars(setup: Setup) -> None:
    rig = setup.rig
    now = TAKEN
    jnow = position(Body.SATURN, SITE, now).jnow
    saturn = jnow_to_j2000(jnow.ra, jnow.dec, now)
    # The camera truly looks at it, in the coordinates of the stars it is solved by.
    rig.mount.said, rig.mount.error = saturn, (0.0, 0.0)
    job = setup.eyepiece.mark("Saturn", body=Body.SATURN)
    await rig.jobs.wait(job)
    assert rig.job(job)["state"] == "succeeded", rig.job(job)["error"]
    assert setup.eyepiece.point() == pytest.approx((0.5, 0.5), abs=0.01)


async def test_a_place_that_cannot_be_kept_is_not_used(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = setup.rig
    await rig.jobs.wait(setup.eyepiece.mark("Star", at=rig.mount.sky))
    before = setup.eyepiece.point()

    def full(path: Path, data: str) -> None:
        raise OSError("no space left")

    monkeypatch.setattr("nocs.pointing.eyepiece.write_atomic", full)
    sky = rig.mount.sky
    job = setup.eyepiece.mark("Star", at=Coordinates(sky.ra, sky.dec + 0.1))
    await rig.jobs.wait(job)
    assert rig.job(job)["state"] == "failed"
    assert setup.eyepiece.point() == before
    with pytest.raises(OSError, match="no space"):
        await setup.eyepiece.forget()
    assert setup.eyepiece.point() == before


async def test_a_file_that_cannot_be_read_is_kept_aside(setup: Setup) -> None:
    (setup.directory / "eyepiece.json").write_text("{broken")
    assert setup.service().point() is None
    assert (setup.directory / "eyepiece.json.unreadable").read_text() == "{broken"


def test_the_options_may_name_another_place() -> None:
    assert CenterOptions(point=(0.1, 0.2)).solve_options.point == (0.1, 0.2)
