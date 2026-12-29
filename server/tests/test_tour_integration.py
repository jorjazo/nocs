# Starlette's TestClient is typed against `httpx2`; see test_api.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""A night's list on the simulators: a tap goes, centres and stacks; the next one leaves it."""

import json
import os
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import hintastap
import pytest
from fastapi.testclient import TestClient
from owner import pair_owner
from sites import use_site
from test_pointing_integration import clear_alignment

from nocs.api import create_app
from nocs.config import Settings
from nocs.devices import Location
from nocs.mount.coords import horizontal_to_jnow, jnow_to_j2000

pytestmark = [pytest.mark.indi, pytest.mark.slow]

SIMULATORS = json.loads(
    (Path(__file__).parents[2] / "dev" / "profiles" / "simulators.json").read_text()
)
SITE = {"name": "Lab", "latitude": -30.2, "longitude": -70.7, "elevation": 2400}


def state(api: TestClient) -> dict[str, Any]:
    return api.get("/api/state").json()["state"]


def wait(api: TestClient, condition: Callable[[dict[str, Any]], bool], timeout: float = 45) -> None:
    deadline = time.monotonic() + timeout
    while not condition(current := state(api)):
        assert time.monotonic() < deadline, json.dumps(
            {"stack": current["stack"], "events": current["sequence"]["events"][-12:]}
        )
        time.sleep(0.1)


def finished(job_id: str) -> Callable[[dict[str, Any]], bool]:
    return lambda s: s["jobs"][job_id]["state"] != "running"


@pytest.fixture(scope="module")
def api(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    value = os.environ.get("NOCS_TEST_INDI")
    if not value:
        pytest.skip("NOCS_TEST_INDI not set")
    host, _, port = value.rpartition(":")
    settings = Settings(
        indi_host=host,
        indi_port=int(port),
        config_dir=tmp_path_factory.mktemp("config"),
        data_dir=tmp_path_factory.mktemp("data"),
        astap=hintastap.install(tmp_path_factory.mktemp("astap")),
    )
    devices = {k: v for k, v in SIMULATORS["devices"].items() if k in {"main_camera", "mount"}}
    profile = {**SIMULATORS, "devices": devices, "solving": {"exposure": 0.5}}
    with TestClient(create_app(settings)) as client:
        pair_owner(client)
        use_site(client, SITE)
        response = client.put("/api/storage/destination", json={"destination": "internal"})
        assert response.status_code == 204, response.text
        assert client.put("/api/profiles/tour", json=profile).status_code == 204
        assert client.post("/api/equipment/connect", json={"profile": "tour"}).status_code == 202
        wait(client, lambda s: s.get("mount") is not None and "main_camera" in s.get("cameras", {}))
        utc = datetime.now(UTC).isoformat()
        assert client.post("/api/clock", json={"utc": utc, "utc_offset": -3}).status_code == 200
        if state(client)["mount"]["parked"]:
            assert client.post("/api/mount/unpark").status_code == 204
        response = client.post(
            "/api/cameras/main_camera/settings",
            json={"crop": "full", "binning": 1, "frame_type": "light"},
        )
        assert response.status_code in (200, 202, 204), response.text
        # Each centring and each mark syncs, which adds to the simulator's alignment.
        clear_alignment(client)
        try:
            yield client
        finally:
            client.post("/api/tour/stop")
            client.post("/api/mount/abort")
            clear_alignment(client)


def target(target_id: str, az: float) -> dict[str, Any]:
    """A target up now, west of the meridian: nothing to flip."""
    now = datetime.now(UTC)
    jnow = horizontal_to_jnow(60, az, Location(-30.2, -70.7, 2400), now)
    at = jnow_to_j2000(jnow.ra, jnow.dec, now)
    return {"id": target_id, "name": target_id.upper(), "ra": at.ra, "dec": at.dec, "exposure": 5}


def keep(api: TestClient, mode: str, *targets: dict[str, Any]) -> None:
    body = {"id": mode, "night": "2026-12-28", "mode": mode, "targets": list(targets)}
    response = api.put(f"/api/tours/{mode}", json=body)
    assert response.status_code == 204, response.text


def stacked(name: str, frames: int) -> Callable[[dict[str, Any]], bool]:
    def condition(s: dict[str, Any]) -> bool:
        stack = s["stack"]["current"]
        return stack is not None and stack["target"] == name and stack["frames"] >= frames

    return condition


def saved(api: TestClient, frame_type: str) -> list[str]:
    [night] = api.get("/api/nights").json()
    return [g["target"] for g in night["groups"] if g["frame_type"] == frame_type]


def test_a_tap_stacks_until_the_next(api: TestClient) -> None:
    keep(api, "stack", target("one", 250), target("two", 230))
    response = api.post("/api/tours/stack/go", json={"target": "one"})
    assert response.status_code == 202, response.text
    job = response.json()["job"]
    wait(api, stacked("ONE", 2))
    assert state(api)["tour"]["current"]["target"] == "one"
    # The same run goes on.
    response = api.post("/api/tours/stack/go", json={"target": "two"})
    assert response.json()["job"] == job
    wait(api, stacked("TWO", 2))
    assert api.delete("/api/tours/stack").status_code == 409
    assert api.post("/api/tour/stop").status_code == 204
    current = state(api)
    assert current["tour"]["current"] is None
    assert current["sequence"]["run"]["state"] == "finished"
    assert current["mount"]["tracking"] is True
    # Both stacks are kept, and none of their frames.
    assert sorted(saved(api, "stack")) == ["ONE", "TWO"]
    assert saved(api, "light") == []


def test_the_eyepiece_is_taught_once(api: TestClient) -> None:
    first, second = target("one", 250), target("two", 230)
    keep(api, "eyepiece", first, second)
    response = api.post("/api/tours/eyepiece/go", json={"target": "one"})
    assert response.status_code == 202, response.text
    wait(api, finished(response.json()["job"]))
    assert state(api)["centering"]["state"] == "succeeded", state(api)["centering"]
    clear_alignment(api)  # a sync before would pull this short way back
    # By hand, to the eyepiece: the camera ends up a quarter of a degree away.
    aside = {"frame": "j2000", "ra": first["ra"], "dec": first["dec"] + 0.25}
    response = api.post("/api/mount/goto", json=aside)
    assert response.status_code == 202, response.text
    wait(api, finished(response.json()["job"]))
    # The stand-in solves where the mount says it is, which follows at its next poll.
    wait(api, lambda s: abs(s["mount"]["dec_j2000"] - aside["dec"]) < 0.03, timeout=10)
    body = {"name": "One", "ra": first["ra"], "dec": first["dec"]}
    response = api.post("/api/eyepiece", json=body)
    assert response.status_code == 202, response.text
    wait(api, finished(response.json()["job"]))
    current = state(api)
    assert current["eyepiece"]["tour"]["offset"] == pytest.approx(15, abs=2), current["jobs"]
    # Nothing holds the mount: whoever wants to adjust it can.
    assert not any(
        "mount" in job["resources"] for job in current["jobs"].values() if job["state"] == "running"
    )
    # The next target goes there too: centred in the camera it is a quarter of a degree
    # off. No further here: the stand-in's sky follows every sync, so it never gets there.
    clear_alignment(api)
    response = api.post("/api/tours/eyepiece/go", json={"target": "two"})
    assert response.status_code == 202, response.text
    job = response.json()["job"]

    def looked(s: dict[str, Any]) -> bool:
        return s["centering"]["job"] == job and bool(s["centering"]["attempts"])

    wait(api, looked)
    first_look = state(api)["centering"]["attempts"][0]
    assert first_look["error"]["angle"] == pytest.approx(15, abs=2), first_look
    assert api.post("/api/tour/stop").status_code == 204
    assert api.delete("/api/eyepiece").status_code == 204
    assert state(api)["eyepiece"] == {}


def test_stop_ends_the_way_there(api: TestClient) -> None:
    keep(api, "eyepiece", target("one", 260), target("two", 100))
    first = api.post("/api/tours/eyepiece/go", json={"target": "one"}).json()["job"]
    # Another tap on the way: the telescope turns to that one.
    second = api.post("/api/tours/eyepiece/go", json={"target": "two"}).json()["job"]
    assert state(api)["jobs"][first]["state"] == "cancelled"
    wait(api, lambda s: s["mount"]["slewing"])
    assert api.post("/api/tour/stop").status_code == 204
    current = state(api)
    assert current["jobs"][second]["state"] == "cancelled"
    assert current["tour"]["current"] is None
    wait(api, lambda s: not s["mount"]["slewing"], timeout=5)
