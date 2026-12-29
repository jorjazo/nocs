# Starlette's TestClient is typed against the `httpx2` package; with plain `httpx`
# installed its response types are unknown to pyright.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Tonight's sky against published almanacs.

Reference times are the U.S. Naval Observatory's (aa.usno.navy.mil, yearly tables
and the moon phases API, retrieved 2026-10-31), given to the minute for sea level.
The site is the one USNO rounds Cerro Tololo to (W070°49', S30°10'); Tromsø
(N69°39', E18°58') for the polar cases. Transits were checked against astropy.
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from owner import pair_owner

from nocs.api import create_app
from nocs.api.schemas import SkyMatch, SkyPointing
from nocs.config import Settings
from nocs.devices import Coordinates, Location
from nocs.mount.coords import jnow_to_j2000
from nocs.sequence.sky import Place, altitude
from nocs.sites import HorizonPoint, Site, SiteFile, SiteStore
from nocs.sky import Target, horizon_altitude, night, tonight, visibility
from nocs.sky.almanac import TWILIGHTS
from nocs.sky.bodies import Body, position, separation
from nocs.sky.ephemeris import illumination, planet, pressure, refraction, sky
from nocs.targets import bundled_catalog

TOLOLO = Location(-(30 + 10 / 60), -(70 + 49 / 60), 0)
TROMSO = Location(69 + 39 / 60, 18 + 58 / 60, 0)
DIAGUITAS = Location(-30.03, -70.67, 700)
HILL = [
    HorizonPoint(azimuth=0, altitude=30),
    HorizonPoint(azimuth=60, altitude=10),
    HorizonPoint(azimuth=300, altitude=10),
]
NGC_292 = Target(0.8818, -72.8)  # the Small Magellanic Cloud
NGC_253 = Target(0.7925, -25.288)
M_31 = Target(0.7123, 41.269)

MINUTE = 60.0


def at(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def near(value: float | None, text: str, tolerance: float = MINUTE) -> bool:
    return value is not None and abs(value - at(text)) <= tolerance


# -- Almanac --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (
            date(2026, 11, 15),
            {
                "sunset": "2026-11-15T23:17",
                "sunrise": "2026-11-16T09:38",
                "civil": ("2026-11-15T23:44", "2026-11-16T09:12"),
                "nautical": ("2026-11-16T00:15", "2026-11-16T08:41"),
                "astronomical": ("2026-11-16T00:48", "2026-11-16T08:08"),
            },
        ),
        (
            date(2026, 6, 15),
            {
                "sunset": "2026-06-15T21:50",
                "sunrise": "2026-06-16T11:38",
                "civil": ("2026-06-15T22:16", "2026-06-16T11:11"),
                "nautical": ("2026-06-15T22:46", "2026-06-16T10:42"),
                "astronomical": ("2026-06-15T23:16", "2026-06-16T10:12"),
            },
        ),
    ],
)
def test_sun_matches_usno(day: date, expected: dict[str, str | tuple[str, str]]) -> None:
    n = night(TOLOLO, day)
    assert near(n.sunset, str(expected["sunset"]))
    assert near(n.sunrise, str(expected["sunrise"]))
    for name in TWILIGHTS:
        interval = n.twilights[name]
        dusk, dawn = expected[name]
        assert interval is not None
        assert near(interval.start, dusk), name
        assert near(interval.end, dawn), name
    assert n.darkness == "astronomical"
    assert n.dark == n.twilights["astronomical"]


@pytest.mark.parametrize(
    ("day", "moonset", "moonrise"),
    [
        (date(2026, 11, 15), "2026-11-16T04:38", "2026-11-16T15:30"),
        (date(2026, 6, 15), "2026-06-15T22:24", "2026-06-16T13:22"),
    ],
)
def test_moon_rise_and_set_match_usno(day: date, moonset: str, moonrise: str) -> None:
    moon = night(TOLOLO, day).moon
    assert near(moon.set, moonset)
    assert near(moon.rise, moonrise)


@pytest.mark.parametrize(
    ("when", "phase", "fraction"),
    [
        ("2026-11-09T07:02", 0, 0.0),
        ("2026-11-17T11:48", 90, 0.5),
        ("2026-11-24T14:53", 180, 1.0),
        ("2026-12-01T06:08", 270, 0.5),
    ],
)
def test_moon_phases_match_usno(when: str, phase: float, fraction: float) -> None:
    s = sky(TOLOLO, [at(when)])
    lit, angle = illumination(s.sun.geocentric, s.moon.geocentric)
    # The Moon's elongation changes by 0.05° in about 6 minutes.
    assert abs((angle[0] - phase + 180) % 360 - 180) < 0.05
    assert abs(lit[0] - fraction) < 0.01


def test_moon_in_the_almanac() -> None:
    n = night(TOLOLO, date(2026, 11, 15))
    # Waxing crescent, first quarter on the 17th; set before dawn.
    assert 0.3 < n.moon.fraction < 0.45
    assert 60 < n.moon.phase < 90
    assert near(n.moon.up[0].end, "2026-11-16T04:38")
    assert n.dark is not None
    assert len(n.dark_moonless) == 1
    assert near(n.dark_moonless[0].start, "2026-11-16T04:38")
    assert n.dark_moonless[0].end == n.dark.end


def test_chart_runs_from_sunset_to_sunrise_every_ten_minutes() -> None:
    n = night(TOLOLO, date(2026, 11, 15))
    times = n.sky.times
    assert set(np.diff(times)) == {600.0}
    assert times[0] % 600 == 0
    assert n.sunset is not None
    assert n.sunrise is not None
    assert times[0] <= n.sunset < times[0] + 1200
    assert times[-1] - 1200 < n.sunrise <= times[-1]


def test_the_night_changes_at_local_noon() -> None:
    # Local mean noon at -70.82° is 16:43 UTC.
    assert tonight(TOLOLO, datetime(2026, 11, 16, 16, 40, tzinfo=UTC)) == date(2026, 11, 15)
    assert tonight(TOLOLO, datetime(2026, 11, 16, 16, 46, tzinfo=UTC)) == date(2026, 11, 16)


def test_midnight_sun_has_no_night() -> None:
    n = night(TROMSO, date(2026, 6, 21))
    assert n.below_horizon is None
    assert (n.sunset, n.sunrise) == (None, None)
    assert all(interval is None for interval in n.twilights.values())
    assert (n.darkness, n.dark, n.dark_moonless) == (None, None, [])
    assert n.lowest[1] > 0
    assert n.sky.times[0] <= n.span.start
    assert n.sky.times[-1] >= n.span.end
    v = visibility(n, [Target(18, 60)])[0]
    assert (v.windows, v.above_minimum, v.moon_separation_min) == ([], 0, None)


def test_polar_night_is_dark_all_through() -> None:
    n = night(TROMSO, date(2026, 12, 21))
    assert n.below_horizon == n.span
    assert (n.sunset, n.sunrise) == (None, None)
    assert n.darkness == "astronomical"
    assert n.dark is not None
    assert near(n.dark.start, "2026-12-21T15:56")
    assert near(n.dark.end, "2026-12-22T05:29")


def test_white_nights_fall_back_to_nautical_darkness() -> None:
    n = night(TROMSO, date(2026, 9, 10))
    assert n.twilights["astronomical"] is None
    assert n.darkness == "nautical"
    assert n.dark == n.twilights["nautical"]


def test_refraction_and_elevation() -> None:
    sea = refraction(np.array([-0.57, 0.0, 45.0, 90.0]), pressure(0))
    assert abs(sea[0] * 60 - 34.5) < 0.5  # the almanacs' 34' at the horizon
    assert abs(sea[2] * 60 - 1.0) < 0.05
    assert abs(sea[3]) < 1e-3
    assert 925 < pressure(700) < 935
    # Thinner air at 700 m: sunset a little earlier than at sea level.
    high = night(Location(TOLOLO.latitude, TOLOLO.longitude, 700), date(2026, 11, 15))
    low = night(TOLOLO, date(2026, 11, 15))
    assert high.sunset is not None
    assert low.sunset is not None
    assert 5 < low.sunset - high.sunset < 30


# -- Visibility ---------------------------------------------------------------------


def test_exit_targets_from_diaguitas() -> None:
    n = night(DIAGUITAS, date(2026, 11, 15))
    smc, sculptor = visibility(n, [NGC_292, NGC_253], horizon=HILL)
    assert n.dark is not None

    # Transits checked against astropy (geometric altitudes 47.37° and 85.11°).
    assert near(smc.transit, "2026-11-16T01:55:57", 2)
    assert abs(smc.transit_altitude - 47.39) < 0.02
    assert near(sculptor.transit, "2026-11-16T01:50:56", 2)
    assert abs(sculptor.transit_altitude - 85.12) < 0.02

    # Both are up from the start of the dark window; NGC 253 sinks below 30° first,
    # and then behind the hill in the west before dawn; the SMC never does.
    for v in (smc, sculptor):
        assert v.best is not None
        assert v.best.start == n.dark.start
    assert smc.above_horizon == pytest.approx(n.dark.duration)
    assert 6 * 3600 < sculptor.above_horizon < n.dark.duration - 60
    assert smc.best is not None
    assert sculptor.best is not None
    assert near(smc.best.end, "2026-11-16T07:35", 5 * MINUTE)
    assert near(sculptor.best.end, "2026-11-16T06:24", 5 * MINUTE)
    assert smc.above_minimum == pytest.approx(smc.observable)
    assert 50 < sculptor.moon_separation < 65
    assert sculptor.moon_separation_min is not None
    assert sculptor.moon_separation_min <= sculptor.moon_separation


def test_the_hill_hides_m31() -> None:
    n = night(DIAGUITAS, date(2026, 11, 15))
    flat = visibility(n, [M_31], min_altitude=0)[0]
    hill = visibility(n, [M_31], min_altitude=0, horizon=HILL)[0]
    # It culminates at ~19° due north, behind the hill (30° there).
    assert abs(flat.transit_altitude - 18.59) < 0.02
    north = float(flat.azimuth[np.argmax(flat.altitude)])
    assert min(north, 360 - north) < 5
    assert flat.above_horizon > 3 * 3600
    assert (hill.above_horizon, hill.windows, hill.best) == (0, [], None)
    assert hill.above_minimum == flat.above_minimum


def test_never_rising_and_circumpolar_targets() -> None:
    n = night(DIAGUITAS, date(2026, 11, 15))
    assert n.dark is not None
    north, south_pole = visibility(n, [Target(12, 80), Target(6, -89)], min_altitude=20)
    assert north.altitude.max() < 0
    assert (north.above_horizon, north.windows) == (0, [])
    assert south_pole.observable == pytest.approx(n.dark.duration)
    assert abs(south_pole.altitude.max() - south_pole.altitude.min()) < 2.5


def test_horizon_profile_interpolates_all_round() -> None:
    azimuths = np.array([0, 30, 60, 180, 300, 330, 359])
    assert horizon_altitude(HILL, azimuths).tolist() == pytest.approx(
        [30, 20, 10, 10, 10, 20, 30 - 20 / 60]
    )
    assert horizon_altitude(None, azimuths).tolist() == [0] * 7
    assert horizon_altitude([HorizonPoint(azimuth=90, altitude=5)], azimuths).tolist() == [5] * 7


def test_site_horizon_is_sorted_and_checked() -> None:
    site = Site(
        latitude=-30,
        longitude=-70,
        horizon=[HorizonPoint(azimuth=200, altitude=5), HorizonPoint(azimuth=10, altitude=20)],
    )
    assert [p.azimuth for p in site.horizon or []] == [10, 200]
    with pytest.raises(ValueError, match="same azimuth"):
        Site(
            latitude=0,
            longitude=0,
            horizon=[HorizonPoint(azimuth=10, altitude=1), HorizonPoint(azimuth=10, altitude=2)],
        )
    with pytest.raises(ValueError, match="at least one"):
        Site(latitude=0, longitude=0, horizon=[])
    with pytest.raises(ValueError, match="less than 360"):
        HorizonPoint(azimuth=360, altitude=0)


def test_the_example_site_has_a_hill() -> None:
    path = Path(__file__).parents[2] / "dev" / "sites.json"
    site = SiteFile.model_validate_json(path.read_text()).sites["diaguitas"]
    assert site.horizon is not None
    assert horizon_altitude(site.horizon, np.array([0.0]))[0] == 30


# -- API ------------------------------------------------------------------------


@pytest.fixture
def client(config_dir: Path) -> Iterator[TestClient]:
    site = Site(name="Lab", latitude=-30.03, longitude=-70.67, elevation=700, horizon=HILL)
    SiteStore(config_dir).save(SiteFile(active="lab", sites={"lab": site}))
    with TestClient(create_app(Settings(indi_host="127.0.0.1", indi_port=9))) as client:
        pair_owner(client)
        yield client


def test_almanac_endpoint(client: TestClient) -> None:
    response = client.get("/api/sky/tonight", params={"date": "2026-11-15"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["night"] == "2026-11-15"
    assert body["site"]["name"] == "Lab"
    assert body["darkness"] == "astronomical"
    assert body["dark"] == body["astronomical"]
    assert body["sunset"].startswith("2026-11-15T23:")
    assert len(body["times"]) == len(body["sun_altitude"]) == len(body["moon"]["altitude"])
    assert body["moon"]["set"].startswith("2026-11-16T04:")


def test_almanac_defaults_to_tonight(client: TestClient) -> None:
    body = client.get("/api/sky/tonight").json()
    expected = tonight(DIAGUITAS, datetime.now(UTC))
    assert body["night"] == expected.isoformat()


def test_visibility_endpoint(client: TestClient) -> None:
    response = client.get(
        "/api/sky/visibility",
        params={"target": ["0.8818,-72.8", "0.7123,41.269"], "date": "2026-11-15"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["min_altitude"] == 30
    smc, m31 = body["targets"]
    assert smc["target"] == "0.8818,-72.8"
    assert smc["transit"].startswith("2026-11-16T01:5")
    assert smc["best"] is not None
    assert smc["observable"] > 6 * 3600
    assert len(smc["altitude"]) == len(smc["horizon"]) == len(body["times"])
    assert (m31["above_horizon"], m31["best"]) == (0, None)


def test_visibility_of_catalog_objects(client: TestClient) -> None:
    params = {"target": ["ngc292", "0.8818,-72.8"], "date": "2026-11-15"}
    response = client.get("/api/sky/visibility", params=params)
    assert response.status_code == 200, response.text
    by_id, by_position = response.json()["targets"]
    assert by_id["target"] == "ngc292"
    assert (by_id["ra"], by_id["dec"]) == pytest.approx((0.8791, -72.8286), abs=1e-3)
    assert by_id["transit"][:15] == by_position["transit"][:15]


def test_visibility_of_a_planet(client: TestClient) -> None:
    params = {"target": ["body:saturn", "body:moon"], "date": "2026-11-15"}
    response = client.get("/api/sky/visibility", params=params)
    assert response.status_code == 200, response.text
    saturn, moon = response.json()["targets"]
    when = datetime.fromisoformat(saturn["transit"])
    jnow = position(Body.SATURN, DIAGUITAS, when).jnow
    at = jnow_to_j2000(jnow.ra, jnow.dec, when)
    assert (saturn["ra"], saturn["dec"]) == pytest.approx((at.ra, at.dec), abs=0.02)
    assert abs(saturn["ra"] - moon["ra"]) > 0.1


@pytest.mark.parametrize(
    "params",
    [
        {"target": "Nowhere Nebula"},
        {"target": "body:pluto"},
        {"target": "25,10"},
        {"target": "1,-91"},
        {"target": "1,2", "min_altitude": "95"},
        {"target": "1,2", "date": "1800-01-01"},
        {},
    ],
)
def test_visibility_refuses_bad_requests(client: TestClient, params: dict[str, str]) -> None:
    assert client.get("/api/sky/visibility", params=params).status_code == 422


def test_sky_needs_a_site(config_dir: Path) -> None:
    site = Site(name="Away", latitude=-30.03, longitude=-70.67)
    SiteStore(config_dir).save(SiteFile(sites={"away": site}))
    with TestClient(create_app(Settings(indi_host="127.0.0.1", indi_port=9))) as client:
        pair_owner(client)
        assert client.get("/api/sky/tonight").status_code == 409


def test_observers_may_read_the_sky(client: TestClient) -> None:
    client.put("/api/auth/observer", json={"enabled": True})
    client.cookies.clear()
    tonight = client.get("/api/sky/tonight", params={"date": "2026-11-15"})
    assert tonight.status_code == 200
    assert tonight.json()["site"] is None  # observers do not see where (ADR 0047)
    assert client.get("/api/profiles").status_code == 401


def test_pointing_names_what_a_frame_shows(client: TestClient) -> None:
    response = client.get("/api/sky/pointing", params={"ra": 5.5881, "dec": -5.3911, "radius": 0.5})
    assert response.status_code == 200, response.text
    pointing = SkyPointing.model_validate(response.json())
    assert pointing.objects[0].label == "M 42"
    assert len(pointing.objects) <= 5


def test_pointing_at_the_moon(client: TestClient) -> None:
    now = datetime.now(UTC)
    moon = position(Body.MOON, DIAGUITAS, now)
    at = jnow_to_j2000(moon.jnow.ra, moon.jnow.dec, now)
    response = client.get("/api/sky/pointing", params={"ra": at.ra, "dec": at.dec, "radius": 0.2})
    body = SkyPointing.model_validate(response.json()).body
    assert body is not None
    assert body.name == "moon"
    assert 1700 < body.diameter < 2100  # about half a degree
    assert 350_000 < body.distance < 410_000
    assert body.illuminated is not None
    assert 0 <= body.illuminated <= 1
    assert (
        client.get("/api/sky/pointing", params={"ra": 1, "dec": 0, "radius": 11}).status_code == 422
    )


def test_search_finds_only_what_is_up(client: TestClient) -> None:
    response = client.get("/api/sky/search", params={"q": "ngc 1", "limit": 50})
    assert response.status_code == 200, response.text
    matches = [SkyMatch.model_validate(m) for m in response.json()]
    assert matches, "some NGC 1xxx object is always above the horizon somewhere in the sky"
    now = datetime.now(UTC)
    for match in matches:
        assert match.object is not None
        assert match.frame == "j2000"
        assert match.altitude > 0
        alt, _ = altitude(Place(DIAGUITAS, None), match.ra, match.dec, now)
        assert alt == pytest.approx(match.altitude, abs=1.0)  # refraction aside
    # What the catalog matched that is down is left out.
    up = {m.object.id for m in matches if m.object is not None}
    for match in bundled_catalog().search("ngc 1", 200):
        alt, _ = altitude(Place(DIAGUITAS, None), match.target.ra, match.target.dec, now)
        if alt < -1:
            assert match.target.id not in up
    assert len(matches) <= 50


def test_search_finds_the_sun_by_either_name(client: TestClient) -> None:
    sun = position(Body.SUN, DIAGUITAS, datetime.now(UTC))
    for query in ("Sol", "sun"):
        bodies = [m["body"] for m in client.get("/api/sky/search", params={"q": query}).json()]
        assert ("sun" in bodies) == (sun.alt > 0)
    # One letter is not enough: "m" lists Messier objects, not the Moon.
    assert all(m["body"] is None for m in client.get("/api/sky/search", params={"q": "m"}).json())


def test_search_finds_the_moon_when_it_is_up(client: TestClient) -> None:
    moon = position(Body.MOON, DIAGUITAS, datetime.now(UTC))
    found = client.get("/api/sky/search", params={"q": "Luna"}).json()
    bodies = [m["body"] for m in found if m["body"]]
    assert bodies == (["moon"] if moon.alt > 0 else [])
    if bodies:
        assert found[0]["frame"] == "jnow"
        assert found[0]["ra"] == pytest.approx(moon.jnow.ra, abs=0.01)


def test_search_needs_a_site(config_dir: Path) -> None:
    site = Site(name="Away", latitude=-30.03, longitude=-70.67)
    SiteStore(config_dir).save(SiteFile(sites={"away": site}))
    with TestClient(create_app(Settings(indi_host="127.0.0.1", indi_port=9))) as client:
        pair_owner(client)
        assert client.get("/api/sky/search", params={"q": "m 42"}).status_code == 409
        assert client.get("/api/sky/search", params={"q": ""}).status_code == 422


def test_planets_jupiter_and_saturn_in_the_great_conjunction() -> None:
    """2020-12-21: Jupiter passed 6.1' from Saturn (USNO)."""
    when = datetime(2020, 12, 21, 18, 0, tzinfo=UTC)
    jupiter = position(Body.JUPITER, DIAGUITAS, when)
    saturn = position(Body.SATURN, DIAGUITAS, when)
    assert separation(jupiter.jnow, saturn.jnow) * 60 == pytest.approx(6.1, abs=0.3)
    assert jupiter.semidiameter * 3600 == pytest.approx(16.4, abs=0.5)


def test_venus_and_mercury_stay_near_the_sun() -> None:
    for day in range(0, 365, 7):
        when = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day)
        sun = position(Body.SUN, DIAGUITAS, when)
        assert separation(position(Body.VENUS, DIAGUITAS, when).jnow, sun.jnow) < 48
        assert separation(position(Body.MERCURY, DIAGUITAS, when).jnow, sun.jnow) < 29


def test_search_finds_the_planets_that_are_up(client: TestClient) -> None:
    for body, query in ((Body.JUPITER, "Júpiter"), (Body.SATURN, "saturno"), (Body.MARS, "marte")):
        seen = position(body, DIAGUITAS, datetime.now(UTC))
        found = client.get("/api/sky/search", params={"q": query}).json()
        bodies = [m["body"] for m in found if m["body"]]
        assert bodies == ([body.value] if seen.alt > 0 else [])
        if bodies:
            assert found[0]["frame"] == "jnow"
            assert found[0]["ra"] == pytest.approx(seen.jnow.ra, abs=0.01)


def test_planets_at_many_instants_at_once() -> None:
    times = [datetime(2026, 11, 21, h, tzinfo=UTC).timestamp() for h in (0, 6, 12)]
    together = planet(sky(DIAGUITAS, times), "jupiter")
    for i, t in enumerate(times):
        alone = planet(sky(DIAGUITAS, [t]), "jupiter")
        assert together.alt[i] == pytest.approx(alone.alt[0], abs=1e-6)
        assert together.az[i] == pytest.approx(alone.az[0], abs=1e-6)


def test_pointing_at_a_planet(client: TestClient) -> None:
    now = datetime.now(UTC)
    jupiter = position(Body.JUPITER, DIAGUITAS, now)
    at = jnow_to_j2000(jupiter.jnow.ra, jupiter.jnow.dec, now)
    response = client.get("/api/sky/pointing", params={"ra": at.ra, "dec": at.dec, "radius": 0.1})
    body = SkyPointing.model_validate(response.json()).body
    assert body is not None
    assert body.name == "jupiter"
    assert 29 < body.diameter < 51  # arcseconds, from conjunction to opposition
    assert body.distance > 5e8
    assert body.illuminated is None


def test_a_planet_in_a_wide_fields_corner_is_not_what_it_is_of(client: TestClient) -> None:
    now = datetime.now(UTC)
    jupiter = position(Body.JUPITER, DIAGUITAS, now)
    at = jnow_to_j2000(jupiter.jnow.ra, jupiter.jnow.dec, now)
    # A catalog object some degrees away, at the centre of a field that reaches Jupiter.
    catalog = bundled_catalog()
    centre = next(
        t for t in catalog.near(at.ra, at.dec, 8) if separation(Coordinates(t.ra, t.dec), at) > 3
    )
    radius = separation(Coordinates(centre.ra, centre.dec), at) + 0.5
    params = {"ra": centre.ra, "dec": centre.dec, "radius": radius}
    pointing = SkyPointing.model_validate(client.get("/api/sky/pointing", params=params).json())
    assert pointing.body is None or pointing.body.name in ("sun", "moon")
    assert pointing.objects


def test_pointing_at_the_body_the_mount_follows(client: TestClient) -> None:
    # A disc centred by its brightness leaves the mount's coordinates off it: its
    # tracking rate says what it follows.
    now = datetime.now(UTC)
    sun = position(Body.SUN, DIAGUITAS, now)
    at = jnow_to_j2000(sun.jnow.ra, sun.jnow.dec + 1.5, now)
    where = {"ra": at.ra, "dec": at.dec, "radius": 0.5}
    away = SkyPointing.model_validate(client.get("/api/sky/pointing", params=where).json())
    assert away.body is None or away.body.name != "sun"
    response = client.get("/api/sky/pointing", params={**where, "follows": "sun"})
    body = SkyPointing.model_validate(response.json()).body
    assert body is not None
    assert body.name == "sun"
    assert 1.4e8 < body.distance < 1.53e8
    # A solar rate left on after a go to far from the Sun names nothing.
    far = jnow_to_j2000(
        sun.jnow.ra, sun.jnow.dec + 30 if sun.jnow.dec < 0 else sun.jnow.dec - 30, now
    )
    params = {"ra": far.ra, "dec": far.dec, "radius": 0.5, "follows": "sun"}
    elsewhere = SkyPointing.model_validate(client.get("/api/sky/pointing", params=params).json())
    assert elsewhere.body is None or elsewhere.body.name != "sun"
