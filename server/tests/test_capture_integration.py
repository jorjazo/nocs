# Starlette's TestClient is typed against `httpx2`; see test_api.py.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Camera settings, cooling and exposures through the API, against the simulators."""

import io
import json
import math
import os
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from astropy.io import fits  # pyright: ignore[reportMissingTypeStubs]
from fastapi.testclient import TestClient
from owner import pair_owner
from sites import use_site

from nocs.api import create_app
from nocs.api.schemas import AppState
from nocs.config import Settings
from nocs.devices.camera import Region
from nocs.devices.crop import reads
from nocs.imaging.capture import CaptureService

pytestmark = pytest.mark.indi

SIMULATORS = json.loads(
    (Path(__file__).parents[2] / "dev" / "profiles" / "simulators.json").read_text()
)
CROP = "half_inch"
"""The simulator's 1280x1024 sensor of 5.2 µm offers only this crop."""
SITE = {"name": "Lab", "latitude": -30.2, "longitude": -70.7, "elevation": 2400}
_fits: Any = fits  # untyped library; see nocs.imaging.pipeline


def state(api: TestClient) -> dict[str, Any]:
    return api.get("/api/state").json()["state"]


def wait(api: TestClient, condition: Callable[[dict[str, Any]], bool], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not condition(current := state(api)):
        assert time.monotonic() < deadline, {k: current.get(k) for k in ("cameras", "jobs")}
        time.sleep(0.1)


def camera(api: TestClient, role: str = "main_camera") -> dict[str, Any]:
    return state(api)["cameras"][role]


def cropped(api: TestClient) -> dict[str, Any]:
    """The region of the main camera's crop ``CROP``, as the state offers it."""
    offered = {c["name"]: c for c in camera(api)["crops"]}
    return {k: offered[CROP][k] for k in ("x", "y", "width", "height")}


def set_frame(api: TestClient, values: dict[str, float]) -> None:
    path = "/api/indi/devices/CCD Simulator/properties/CCD_FRAME"
    assert api.post(path, json={"values": values}).status_code == 202
    wait(api, lambda s: s["cameras"]["main_camera"]["region"]["width"] == values["WIDTH"])


def _same_size(read: dict[str, Any], wanted: dict[str, Any], *, binning: int) -> bool:
    region = Region(read["x"], read["y"], read["width"], read["height"])
    return reads(region, Region(**wanted), binning)


def job(api: TestClient, job_id: str) -> dict[str, Any]:
    return state(api)["jobs"][job_id]


def finished(job_id: str) -> Callable[[dict[str, Any]], bool]:
    return lambda s: s["jobs"][job_id]["state"] != "running"


def _separation(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Angle between two positions, all in degrees."""
    a1, d1, a2, d2 = map(math.radians, (ra1, dec1, ra2, dec2))
    cosine = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(a1 - a2)
    return math.degrees(math.acos(min(1.0, max(-1.0, cosine))))


# The dev container's frame upload directory, as indiserver sees it.
DRIVER_UPLOADS = "/run/indi/uploads"


@pytest.fixture(scope="module", params=["blob", "local"])
def transfer(request: pytest.FixtureRequest) -> Path | None:
    """How frames reach nocsd (ADR 0012); ``local`` needs NOCS_TEST_INDI_UPLOADS."""
    if request.param == "blob":
        return None
    value = os.environ.get("NOCS_TEST_INDI_UPLOADS")
    if not value:
        pytest.skip("NOCS_TEST_INDI_UPLOADS not set (e.g. ../dev/.run/uploads)")
    return Path(value)


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory: pytest.TempPathFactory, transfer: Path | None) -> Path:
    return tmp_path_factory.mktemp("data")


@pytest.fixture(scope="module")
def api(
    tmp_path_factory: pytest.TempPathFactory, data_dir: Path, transfer: Path | None
) -> Iterator[TestClient]:
    value = os.environ.get("NOCS_TEST_INDI")
    if not value:
        pytest.skip("NOCS_TEST_INDI not set")
    host, _, port = value.rpartition(":")
    settings = Settings(
        indi_host=host,
        indi_port=int(port),
        config_dir=tmp_path_factory.mktemp("config"),
        data_dir=data_dir,
        indi_upload_dir=Path(DRIVER_UPLOADS) if transfer else None,
        indi_upload_dir_local=transfer,
    )
    profile = {**SIMULATORS, "devices": dict(SIMULATORS["devices"])}
    profile["devices"].pop("weather")  # needs the FIFO; not relevant here
    with TestClient(create_app(settings)) as client:
        pair_owner(client)
        use_site(client, SITE)
        # Never a drive that happens to be mounted on the test machine.
        response = client.put("/api/storage/destination", json={"destination": "internal"})
        assert response.status_code == 204, response.text
        assert client.put("/api/profiles/sim", json=profile).status_code == 204
        assert client.post("/api/equipment/connect", json={"profile": "sim"}).status_code == 202
        wait(client, lambda s: s["equipment"]["connection"] == "connected", timeout=60)
        wait(client, lambda s: {"main_camera", "guide_camera"} <= set(s.get("cameras", {})))
        try:
            yield client
        finally:
            # Leave the shared simulator as other tests expect it.
            client.post(
                "/api/cameras/main_camera/settings",
                json={"exposure": 2, "binning": 1, "crop": "full", "frame_type": "light"},
            )
            client.post("/api/cameras/main_camera/cooling", json={"on": False})


def test_camera_state(api: TestClient) -> None:
    current = state(api)
    AppState.model_validate(current)
    main = current["cameras"]["main_camera"]
    assert main["device"] == "CCD Simulator"
    assert main["sensor"]["width"] > 0
    assert main["gain"] is not None
    assert main["gain_range"]["max"] > main["gain_range"]["min"]
    assert main["exposing"] is False
    assert main["can_cool"] is True
    assert current["cameras"]["guide_camera"]["device"] == "Guide Simulator"

    # Connecting pointed the camera at the rig's devices and optics (FITS headers); the
    # mirror shows a property's last update of a burst up to a second late (ADR 0037).
    def pointed(s: dict[str, Any]) -> bool:
        properties = s["indi"]["devices"]["CCD Simulator"]["properties"]
        snooped = {k: e["value"] for k, e in properties["ACTIVE_DEVICES"]["elements"].items()}
        return (
            snooped["ACTIVE_TELESCOPE"] == "Telescope Simulator"
            and snooped["ACTIVE_FOCUSER"] == "Focuser Simulator"
            and snooped["ACTIVE_FILTER"] == "Filter Simulator"
            and properties["SCOPE_INFO"]["elements"]["FOCAL_LENGTH"]["value"] == 250
        )

    wait(api, pointed, timeout=5)


def test_settings(api: TestClient) -> None:
    response = api.post(
        "/api/cameras/main_camera/settings",
        json={
            "exposure": 5,
            "gain": 120,
            "offset": 10,
            "binning": 2,
            "crop": CROP,
            "frame_type": "dark",
        },
    )
    assert response.status_code == 204, response.text
    # Read out at once, centred.
    region = cropped(api)
    assert region["x"] > 0
    assert region["y"] > 0
    wait(api, lambda s: _same_size(s["cameras"]["main_camera"]["region"], region, binning=2))
    assert camera(api)["crop"] == CROP
    main = camera(api)
    assert (
        main["exposure"],
        main["gain"],
        main["offset"],
        main["binning"],
        main["frame_type"],
    ) == (5, 120, 10, [2, 2], "dark")


def test_invalid_settings(api: TestClient) -> None:
    # The simulator's sensor is smaller than an APS-C; the guide camera has no crops.
    assert api.post("/api/cameras/main_camera/settings", json={"crop": "aps_c"}).status_code == 422
    assert api.post("/api/cameras/main_camera/settings", json={"crop": "huge"}).status_code == 422
    assert api.post("/api/cameras/guide_camera/settings", json={"crop": CROP}).status_code == 422
    assert camera(api, "guide_camera")["crops"] == []
    assert api.post("/api/cameras/main_camera/settings", json={"gain": 1e9}).status_code == 422
    assert api.post("/api/cameras/main_camera/settings", json={"binning": 99}).status_code == 422
    assert api.post("/api/cameras/main_camera/settings", json={"exposure": -1}).status_code == 422
    assert api.post("/api/cameras/telescope/settings", json={}).status_code == 422


def test_expose_and_save(api: TestClient, data_dir: Path) -> None:
    api.post("/api/cameras/main_camera/settings", json={"crop": CROP, "binning": 1})
    region = cropped(api)
    # Whatever region the camera was left with (the Video view's), exposures read the crop.
    set_frame(api, {"X": 0, "Y": 0, "WIDTH": 320, "HEIGHT": 240})
    assert api.put("/api/storage/target", json={"target": "M 31"}).status_code == 204
    response = api.post(
        "/api/cameras/main_camera/expose", json={"exposure": 1, "frame_type": "light"}
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["job"]
    # The exposure used becomes the camera's, for every client to show.
    assert camera(api)["exposure"] == 1
    wait(api, finished(job_id))
    result = job(api, job_id)
    assert result["state"] == "succeeded", result
    frame = result["result"]
    assert frame["destination"] == "internal"
    relative = Path(frame["path"])
    night, kind, target, filter = relative.parts[:4]
    assert (kind, target) == ("Light", "M_31")
    assert filter  # from the simulated wheel, through the FITS header
    path = data_dir / "NOCS" / relative
    assert path.read_bytes().startswith(b"SIMPLE")
    assert (frame["exposure"], frame["frame_type"], frame["size"]) == (
        1,
        "light",
        path.stat().st_size,
    )
    with _fits.open(path) as hdus:
        header = hdus[0].header
        assert (header["OBJECT"], header["SITENAME"], header["FILTER"]) == ("M 31", "Lab", filter)
        assert (header["NAXIS1"], header["NAXIS2"]) == (region["width"], region["height"])
        assert header["SWCREATE"].startswith("NOCS ")
        assert header["FOCALLEN"] == 250
        assert header["SITEELEV"] == SITE["elevation"]
        # The driver converts the mount's JNow to J2000, as NOCS does (ADR 0015).
        mount = state(api)["mount"]
        assert header["EQUINOX"] == 2000
        # As an angle: near the pole (a freshly parked simulator) RA alone means little.
        separation = _separation(
            header["RA"], header["DEC"], mount["ra_j2000"] * 15, mount["dec_j2000"]
        )
        assert separation < 0.05
    assert camera(api)["last_frame"] == frame
    current = state(api)
    AppState.model_validate(current)
    assert current["storage"]["target"] == "M 31"
    preview = camera(api)["preview"]
    assert (preview["exposure"], preview["frame_type"]) == (1, "light")
    # Narrower than a preview: not scaled down.
    assert (preview["width"], preview["height"]) == (region["width"], region["height"])
    assert len(preview["histogram"]) == 256
    assert preview["histogram_step"] >= 1
    assert preview["minimum"] <= preview["maximum"]
    response = api.get(preview["url"])
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content.startswith(b"\xff\xd8")  # JPEG
    assert "immutable" in response.headers["cache-control"]
    assert api.get("/api/previews/" + "0" * 32 + ".jpg").status_code == 404

    # In the catalog, with the worker's metrics.
    [record] = api.get("/api/frames", params={"limit": 1}).json()
    assert (record["id"], record["path"], record["target"], record["night"]) == (
        frame["id"],
        frame["path"],
        "M 31",
        night,
    )
    assert record["available"] is True
    assert record["stars"] == preview["stars"]
    assert record["hfr"] == preview["hfr"]

    # Downloads: the file, resumable, and the night as a zip.
    download = api.get(record["url"])
    assert download.status_code == 200
    assert download.content == path.read_bytes()
    assert download.headers["content-type"] == "application/fits"
    assert path.name in download.headers["content-disposition"]
    part = api.get(record["url"], headers={"Range": "bytes=0-5"})
    assert (part.status_code, part.content) == (206, b"SIMPLE")
    assert api.get("/api/frames/999999/file").status_code == 404

    [info] = [n for n in api.get("/api/nights").json() if n["night"] == night]
    assert info["frames"] >= 1
    archive = api.get(info["zip_url"], params={"type": "light", "target": "M 31"})
    assert archive.status_code == 200
    assert int(archive.headers["content-length"]) == len(archive.content)
    assert f"NOCS_{night}_light_M_31.zip" in archive.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(archive.content)) as z:
        assert frame["path"] in z.namelist()
        assert z.read(frame["path"]) == path.read_bytes()
    assert api.get("/api/nights/999999/zip").status_code == 404


def test_storage_commands(api: TestClient) -> None:
    assert api.put("/api/storage/destination", json={"destination": "nope"}).status_code == 409
    assert api.put("/api/storage/template", json={"template": "{nope}"}).status_code == 422
    assert api.put("/api/storage/target", json={"target": "///"}).status_code == 422
    assert api.get("/api/frames", params={"type": "nope"}).status_code == 422
    # Guide camera frames are previews only.
    guide = api.post("/api/cameras/guide_camera/expose", json={"exposure": 0.1, "save": True})
    assert guide.status_code == 422


def test_busy_camera_refuses_commands_and_cancel_aborts(api: TestClient) -> None:
    job_id = api.post("/api/cameras/main_camera/expose", json={"exposure": 30}).json()["job"]
    wait(api, lambda s: s["cameras"]["main_camera"]["exposing"])
    busy = api.post("/api/cameras/main_camera/settings", json={"gain": 100})
    assert busy.status_code == 409
    assert job_id in busy.json()["detail"]
    assert api.post("/api/cameras/main_camera/expose", json={"exposure": 1}).status_code == 409
    # A filter change or a focuser move would spoil the frame.
    assert job(api, job_id)["resources"] == ["filter_wheel", "focuser", "main_camera"]
    assert api.post("/api/filter-wheel/select", json={"slot": 2}).status_code == 409
    assert api.post("/api/focuser/move", json={"steps": 10}).status_code == 409
    # The guide camera is a different resource.
    guide = api.post("/api/cameras/guide_camera/expose", json={"exposure": 0.1, "save": False})
    assert guide.status_code == 202

    assert api.post(f"/api/jobs/{job_id}/cancel").status_code == 202
    wait(api, finished(job_id))
    assert job(api, job_id)["state"] == "cancelled"
    wait(api, lambda s: not s["cameras"]["main_camera"]["exposing"], timeout=10)
    assert api.post(f"/api/jobs/{job_id}/cancel").status_code == 409
    assert api.post("/api/jobs/nope/cancel").status_code == 404

    guide_job = guide.json()["job"]
    wait(api, finished(guide_job))
    assert job(api, guide_job)["state"] == "succeeded"
    assert job(api, guide_job)["result"]["path"] is None


def test_guide_camera_frames_are_blobs(api: TestClient, transfer: Path | None) -> None:
    """PHD2 needs the guide camera's BLOBs: it never saves frames itself (ADR 0012)."""

    def upload_mode(s: dict[str, Any]) -> str:
        prop = s["indi"]["devices"]["Guide Simulator"]["properties"]["UPLOAD_MODE"]
        return next(name for name, e in prop["elements"].items() if e["value"])

    # Connecting left it sending BLOBs; set it back to saving files to check exposures too.
    assert upload_mode(state(api)) == "UPLOAD_CLIENT"
    response = api.post(
        "/api/indi/devices/Guide Simulator/properties/UPLOAD_MODE",
        json={"values": {"UPLOAD_CLIENT": False, "UPLOAD_LOCAL": True, "UPLOAD_BOTH": False}},
    )
    assert response.status_code == 202, response.text
    wait(api, lambda s: upload_mode(s) == "UPLOAD_LOCAL")

    before = camera(api, "guide_camera")["preview"]
    response = api.post("/api/cameras/guide_camera/loop", json={"exposure": 0.1})
    assert response.status_code == 202, response.text
    job_id = response.json()["job"]
    seen: set[str] = set()

    def new_previews(s: dict[str, Any]) -> bool:
        preview = s["cameras"]["guide_camera"]["preview"]
        if preview is not None and preview != before:
            seen.add(preview["url"])
        return len(seen) >= 2

    wait(api, new_previews)
    wait(api, lambda s: upload_mode(s) == "UPLOAD_CLIENT", timeout=5)
    assert api.post(f"/api/jobs/{job_id}/cancel").status_code == 202
    wait(api, finished(job_id))
    preview = camera(api, "guide_camera")["preview"]
    assert preview["color"] is False
    if transfer is not None:
        assert not list(transfer.glob("guide_camera_*"))


def test_cooling(api: TestClient) -> None:
    response = api.post(
        "/api/cameras/main_camera/cooling", json={"on": True, "target": -10, "ramp": 2}
    )
    assert response.status_code == 204, response.text
    wait(api, lambda s: s["cameras"]["main_camera"]["ramp"] == 2)
    assert camera(api)["target"] == -10
    assert api.post("/api/cameras/main_camera/cooling", json={"on": True}).status_code == 422
    assert api.post("/api/cameras/main_camera/cooling", json={"on": False}).status_code == 204
    assert camera(api)["target"] is None


def test_loop_makes_previews_and_keeps_nothing(
    api: TestClient, data_dir: Path, transfer: Path | None
) -> None:
    api.post("/api/cameras/main_camera/settings", json={"crop": CROP, "binning": 1})
    before = camera(api)["preview"]
    saved = sorted((data_dir / "NOCS").rglob("*.fits"))
    response = api.post("/api/cameras/main_camera/loop", json={"exposure": 0.2})
    assert response.status_code == 202, response.text
    job_id = response.json()["job"]
    seen: set[str] = set()

    def new_previews(s: dict[str, Any]) -> bool:
        preview = s["cameras"]["main_camera"]["preview"]
        if preview is not None and preview != before:
            seen.add(preview["url"])
        return len(seen) >= 3

    wait(api, new_previews)
    assert job(api, job_id)["message"].startswith("frame ")
    # Focusing while looping: only the camera is locked.
    assert job(api, job_id)["resources"] == ["main_camera"]
    assert api.post("/api/cameras/main_camera/expose", json={"exposure": 1}).status_code == 409
    assert api.post(f"/api/jobs/{job_id}/cancel").status_code == 202
    wait(api, finished(job_id))
    assert job(api, job_id)["state"] == "cancelled"
    # Loop frames are analysed and then deleted, never saved: only the frame behind
    # the preview stays, to solve it. A driver may still save the frame that was
    # downloading when the loop stopped; the next exposure of that camera clears it.
    time.sleep(1)
    assert sorted((data_dir / "NOCS").rglob("*.fits")) == saved
    last = api.post("/api/cameras/main_camera/expose", json={"exposure": 0.1, "save": False})
    wait(api, finished(last.json()["job"]))
    wait(api, lambda s: s["cameras"]["main_camera"]["solvable"])
    left = [
        path
        for directory in (data_dir / "incoming", transfer)
        if directory is not None
        for path in directory.glob("main_camera_*")
    ]
    assert len(left) == 1, left


def test_a_frame_being_written_as_its_exposure_is_cancelled_is_deleted(
    api: TestClient, transfer: Path | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    writing, go_on = threading.Event(), threading.Event()
    written: list[Path] = []
    name = "_claim" if transfer is not None else "_write_incoming"
    place = cast("Callable[..., Path]", getattr(CaptureService, name))

    def slow(*args: object) -> Path:
        writing.set()
        assert go_on.wait(20)
        written.append(place(*args))
        return written[-1]

    monkeypatch.setattr(CaptureService, name, slow)
    try:
        response = api.post("/api/cameras/main_camera/loop", json={"exposure": 0.1})
        assert response.status_code == 202, response.text
        assert writing.wait(20)
        job_id = response.json()["job"]
        assert api.post(f"/api/jobs/{job_id}/cancel").status_code == 202
        wait(api, finished(job_id))  # it does not wait for the write
        assert written == []
    finally:
        go_on.set()
    deadline = time.monotonic() + 10
    while not written or written[0].exists():
        assert time.monotonic() < deadline, "the frame was left behind"
        time.sleep(0.02)


def test_save_the_frame_on_screen(api: TestClient, data_dir: Path) -> None:
    """Explore's Save (ADR 0054): the frame behind the preview, after the fact."""
    api.post(
        "/api/cameras/main_camera/settings",
        json={"crop": CROP, "binning": 1, "frame_type": "light"},
    )
    assert api.put("/api/storage/target", json={"target": "NGC 253"}).status_code == 204
    shown = api.post("/api/cameras/main_camera/expose", json={"exposure": 0.1, "save": False})
    wait(api, finished(shown.json()["job"]))
    wait(api, lambda s: s["cameras"]["main_camera"]["solvable"])
    preview = camera(api)["preview"]
    assert (preview["binning"], preview["frame_width"]) == (1, cropped(api)["width"])
    assert camera(api)["saved"] is False
    # Saved as it was when it arrived, whatever the gain is by then.
    gain = camera(api)["gain"]
    other = gain + 10 if gain + 10 <= camera(api)["gain_range"]["max"] else gain - 10
    assert api.post("/api/cameras/main_camera/settings", json={"gain": other}).status_code == 204
    response = api.post("/api/cameras/main_camera/save")
    assert response.status_code == 201, response.text
    saved = response.json()
    relative = Path(saved["path"])
    assert relative.parts[1:3] == ("Light", "NGC_253")
    assert (data_dir / "NOCS" / relative).read_bytes().startswith(b"SIMPLE")
    wait(api, lambda s: s["cameras"]["main_camera"]["saved"])
    api.post("/api/cameras/main_camera/settings", json={"gain": gain})
    [record] = api.get("/api/frames", params={"limit": 1}).json()
    assert (record["id"], record["target"]) == (saved["id"], "NGC 253")
    assert (record["stars"], record["hfr"]) == (preview["stars"], preview["hfr"])
    assert record["gain"] == pytest.approx(gain)
    # Saved once; the guide camera's frames are never saved.
    assert api.post("/api/cameras/main_camera/save").status_code == 409
    assert api.post("/api/cameras/guide_camera/save").status_code == 409
    assert api.put("/api/storage/target", json={"target": None}).status_code == 204
