# Starlette's TestClient is typed against the `httpx2` package; with plain `httpx`
# installed its response types are unknown to pyright.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from fastapi.testclient import TestClient
from owner import pair_owner
from test_catalog import FRAME

from nocs.api import create_app
from nocs.api.schemas import SolvedFrames
from nocs.config import Settings
from nocs.state import StateStore
from nocs.storage.catalog import Catalog, FrameSolution


def unreachable_indi() -> Settings:
    # Port 9 (discard) is closed on test machines: the bridge keeps retrying in the background.
    return Settings(indi_host="127.0.0.1", indi_port=9)


@pytest.fixture
def store() -> StateStore:
    return StateStore()


@pytest.fixture
def client(store: StateStore) -> Iterator[TestClient]:
    with TestClient(create_app(unreachable_indi(), store)) as client:
        pair_owner(client)
        yield client


def in_app_loop(client: TestClient, fn: Callable[[], None]) -> None:
    """Run ``fn`` on the application's event loop (the store is not thread-safe)."""
    assert client.portal is not None
    client.portal.call(fn)


def test_health_reports_indi_disconnected(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["indi_connected"] is False


def test_state_snapshot_includes_indi_server(client: TestClient) -> None:
    body = client.get("/api/state").json()
    server = body["state"]["indi"]["server"]
    assert (server["port"], server["connected"]) == (9, False)


def test_set_property_without_indi_is_503(client: TestClient) -> None:
    response = client.post(
        "/api/indi/devices/CCD/properties/CONNECTION", json={"values": {"CONNECT": True}}
    )
    assert response.status_code == 503


def test_formatting_a_drive_needs_nocs_system(client: TestClient) -> None:
    response = client.post(
        "/api/storage/drives/sda/format", json={"label": "NIGHTS", "identity": "x"}
    )
    assert response.status_code == 503
    assert "cannot format" in response.json()["detail"]
    response = client.post(
        "/api/storage/drives/sda/format", json={"label": "A" * 12, "identity": "x"}
    )
    assert response.status_code == 422


def test_center_needs_a_camera_and_a_target(client: TestClient) -> None:
    response = client.post("/api/solver/center", json={"ra": 0.5, "dec": -45})
    assert response.status_code == 503, response.text
    assert client.post("/api/solver/center", json={"ra": 24, "dec": 0}).status_code == 422
    assert client.post("/api/solver/center", json={"dec": 0}).status_code == 422
    bad = {"ra": 1, "dec": 0, "method": "nudge"}
    assert client.post("/api/solver/center", json=bad).status_code == 422


def test_the_finder_needs_a_camera_and_a_body(client: TestClient) -> None:
    response = client.post("/api/finder", json={"body": "moon"})
    assert response.status_code == 503, response.text
    assert client.post("/api/finder", json={"body": "mars"}).status_code == 422
    assert client.post("/api/finder", json={"body": "sun", "radius": 45}).status_code == 422
    assert client.post("/api/finder", json={"body": "sun", "exposure": 0}).status_code == 422


def test_the_sun_warning_is_acknowledged(client: TestClient) -> None:
    assert client.post("/api/mount/sun-warning").status_code == 204


def test_set_property_validates_body(client: TestClient) -> None:
    response = client.post("/api/indi/devices/CCD/properties/CONNECTION", json={"values": {}})
    assert response.status_code == 422


def test_websocket_snapshot_then_patches(client: TestClient, store: StateStore) -> None:
    with client.websocket_connect("/api/ws") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        snapshot = ws.receive_json()
        assert snapshot["type"] == "snapshot"
        version = snapshot["version"]

        in_app_loop(client, lambda: store.set(("demo", "value"), 42))
        patch = ws.receive_json()
        assert patch == {
            "type": "patch",
            "version": version + 1,
            "ops": [{"op": "set", "path": ["demo", "value"], "value": 42}],
        }


def test_websocket_pings_while_nothing_changes(
    client: TestClient, store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("nocs.api.app._KEEPALIVE", 0.05)
    with client.websocket_connect("/api/ws") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        version = ws.receive_json()["version"]
        assert ws.receive_json() == {"type": "ping"}
        in_app_loop(client, lambda: store.set(("demo", "value"), 1))
        message = ws.receive_json()
        while message["type"] == "ping":
            message = ws.receive_json()
        assert message["version"] == version + 1


def test_websocket_resume_sends_only_missed_patches(client: TestClient, store: StateStore) -> None:
    def changes() -> None:
        store.set(("a",), 1)
        store.set(("b",), 2)

    in_app_loop(client, changes)
    since = store.version - 1
    with client.websocket_connect("/api/ws") as ws:
        ws.send_text(json.dumps({"type": "hello", "epoch": store.epoch, "since": since}))
        message: dict[str, Any] = ws.receive_json()
        assert message["type"] == "patch"
        assert message["version"] == since + 1
        assert message["ops"][0]["path"] == ["b"]


def test_websocket_ignores_versions_from_another_epoch(
    client: TestClient, store: StateStore
) -> None:
    in_app_loop(client, lambda: store.set(("a",), 1))
    with client.websocket_connect("/api/ws") as ws:
        ws.send_text(json.dumps({"type": "hello", "epoch": "previous-run", "since": 0}))
        message = ws.receive_json()
        assert message["type"] == "snapshot"
        assert message["epoch"] == store.epoch


@pytest.mark.indi
def test_connect_simulator_through_api(indi_address: tuple[str, int]) -> None:
    host, port = indi_address
    with TestClient(create_app(Settings(indi_host=host, indi_port=port))) as client:
        pair_owner(client)
        deadline = time.monotonic() + 10
        while True:
            state = client.get("/api/state").json()["state"]
            devices = state["indi"]["devices"]
            if "Focuser Simulator" in devices:
                break
            assert time.monotonic() < deadline, "simulator devices did not appear"
            time.sleep(0.1)

        response = client.post(
            "/api/indi/devices/Focuser Simulator/properties/CONNECTION",
            json={"values": {"CONNECT": True, "DISCONNECT": False}},
        )
        assert response.status_code == 202

        while True:
            state = client.get("/api/state").json()["state"]
            connection = state["indi"]["devices"]["Focuser Simulator"]["properties"]["CONNECTION"]
            if connection["elements"]["CONNECT"]["value"] is True:
                break
            assert time.monotonic() < deadline + 10, "focuser did not connect"
            time.sleep(0.1)


def test_solved_frames_for_the_framing_chart(client: TestClient, tmp_path: Path) -> None:
    # nocsd's catalog, written to beside it (SQLite in WAL mode).
    catalog = Catalog(tmp_path / "data" / "catalog.sqlite")
    solved = catalog.add_frame(FRAME)
    catalog.add_frame(replace(FRAME, path=PurePosixPath("b.fits")))
    catalog.set_solution(solved, FrameSolution(0.71, 41.27, 1.2, 10.0, False, 6248, 4176))
    image = tmp_path / "data" / "sky" / f"{solved}.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"\xff\xd8 a JPEG")
    catalog.close()

    response = client.get("/api/frames/solved", params={"ra": 0.7, "dec": 41.3, "target": "m31"})
    assert response.status_code == 200, response.text
    body = SolvedFrames.model_validate(response.json())
    [frame] = body.frames
    assert (frame.id, frame.target, frame.rotation) == (solved, "M31", 10.0)
    assert frame.fov == pytest.approx([6248 * 1.2 / 3600, 4176 * 1.2 / 3600])
    assert frame.image == f"/api/frames/{solved}/sky.jpg"
    # The other light of M31 can be solved; its drive is not mounted here.
    assert (body.unsolved, body.candidate) == (1, None)
    assert client.get("/api/frames/solved", params={"ra": 12, "dec": 0}).json()["frames"] == []

    assert client.get(frame.image).content == b"\xff\xd8 a JPEG"
    assert client.get("/api/frames/999/sky.jpg").status_code == 404
    assert client.get("/api/frames/solved", params={"ra": 25, "dec": 0}).status_code == 422


def test_go_and_resume_guiding_is_refused_before_guiding_stops(client: TestClient) -> None:
    """Checked first: a go to that cannot start must not stop guiding for nothing."""
    goto = {"frame": "j2000", "ra": 0.5, "dec": -45, "resume_guiding": True}
    response = client.post("/api/mount/goto", json=goto)
    assert response.status_code == 503, response.text
    assert "mount is not connected" in response.json()["detail"]
    center = {"ra": 0.5, "dec": -45, "resume_guiding": True}
    assert client.post("/api/solver/center", json=center).status_code == 503
    jnow = {"frame": "altaz", "alt": 90, "az": 0, "resume_guiding": True}
    assert client.post("/api/mount/goto", json=jnow).status_code == 422  # not for the zenith
