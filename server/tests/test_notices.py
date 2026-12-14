# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Notices for the Android app: what the state's changes are worth telling."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from owner import pair_owner

from nocs.api import create_app
from nocs.api.schemas import Notice as NoticeModel
from nocs.config import Settings
from nocs.devices import Location
from nocs.notices import GUIDING_LOST_AFTER, STORAGE_LOW, Activity, Kind, NoticeService
from nocs.sequence import sky
from nocs.state import Json, StateStore

T0 = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
SITE = sky.Place(Location(-30.0277, -70.6733, 700))


def service(store: StateStore, **kwargs: Any) -> NoticeService:
    notices = NoticeService(store, now=lambda: T0, **kwargs)
    notices.check(T0)
    return notices


def kinds(notices: NoticeService) -> list[Kind]:
    return [n.kind for n in notices.recent()]


def job(state: str, *, kind: str = "expose", result: Json = None, error: str | None = None) -> Json:
    return {
        "kind": kind,
        "resources": ["main_camera", "filter_wheel", "focuser"],
        "state": state,
        "result": result,
        "error": error,
    }


def run(state: str = "running", *, outcome: str | None = None, done: int = 0) -> Json:
    return {
        "run": "r1",
        "sequence": "s1",
        "name": "M 42",
        "state": state,
        "outcome": outcome,
        "error": "the camera failed" if outcome == "failed" else None,
        "plans": {
            "targets.0.3": {
                "target": "M 42",
                "frame_type": "light",
                "rows": [{"filter": "Ha", "exposure": 300.0, "count": 3, "done": done}],
            }
        },
    }


def test_an_explore_exposure_is_told_when_it_ends() -> None:
    store = StateStore()
    store.set(("cameras", "main_camera", "exposure"), 120.0)
    notices = service(store)
    store.set(("jobs",), {"j1": job("running")})
    notices.check(T0)
    assert notices.activity == {Activity.EXPOSURE}
    series: Json = {"frames": [{"id": i} for i in range(5)], "dithers": 0}
    store.set(("jobs",), {"j1": job("succeeded", result=series)})
    notices.check(T0)
    [told] = notices.recent()
    assert (told.kind, told.exposure, told.count) == (Kind.EXPOSURE_DONE, 120.0, 5)
    assert told.error is None
    assert notices.activity == set()


def test_a_failed_exposure_says_why_and_a_cancelled_one_says_nothing() -> None:
    store = StateStore()
    notices = service(store)
    store.set(("jobs",), {"j1": job("running"), "j2": job("running")})
    notices.check(T0)
    store.set(("jobs",), {"j1": job("failed", error="timed out"), "j2": job("cancelled")})
    notices.check(T0)
    [told] = notices.recent()
    assert told.error == "timed out"


def test_loops_and_jobs_already_over_at_start_are_not_told() -> None:
    store = StateStore()
    store.set(("jobs",), {"j0": job("running")})
    store.set(("jobs",), {"j0": job("succeeded")})
    notices = service(store)
    store.set(("jobs",), {"j0": job("succeeded"), "j1": job("running", kind="loop")})
    notices.check(T0)
    store.set(("jobs",), {"j0": job("succeeded"), "j1": job("cancelled", kind="loop")})
    notices.check(T0)
    assert notices.recent() == []


def test_a_group_done_and_a_completed_run() -> None:
    store = StateStore()
    store.set(("sequence",), {"run": run(done=1), "events": []})
    notices = service(store)
    assert notices.activity == {Activity.SEQUENCE}
    store.set(("sequence", "run"), run(done=2))
    notices.check(T0)
    assert notices.recent() == []
    store.set(("sequence", "run"), run(done=3))
    notices.check(T0)
    store.set(("sequence", "run"), run("finished", outcome="completed", done=3))
    notices.check(T0)
    group, ended = notices.recent()
    assert (group.kind, group.target, group.filter, group.exposure, group.count) == (
        Kind.GROUP_DONE,
        "M 42",
        "Ha",
        300.0,
        3,
    )
    assert (ended.kind, ended.name, ended.outcome, ended.dawn) == (
        Kind.SEQUENCE_ENDED,
        "M 42",
        "completed",
        False,
    )
    assert [n.id for n in notices.recent()] == [1, 2]
    assert notices.activity == set()


def test_the_plan_ending_at_dawn() -> None:
    store = StateStore()
    plan = run() | {"sequence": "plan"}  # pyright: ignore[reportOperatorIssue]
    store.set(("sequence",), {"run": plan, "events": []})
    notices = service(store)
    assert notices.activity == {Activity.PLAN}
    dawn: Json = {"kind": "condition", "message": "", "data": {"condition": "until_dawn"}}
    store.set(("sequence", "events"), [dawn])
    store.set(("sequence", "run"), plan | {"state": "finished", "outcome": "completed"})  # pyright: ignore[reportOperatorIssue]
    notices.check(T0)
    [ended] = notices.recent()
    assert (ended.kind, ended.dawn) == (Kind.PLAN_ENDED, True)


def test_a_failed_run_is_told_and_a_stopped_one_is_not() -> None:
    store = StateStore()
    store.set(("sequence",), {"run": run(), "events": []})
    notices = service(store)
    store.set(("sequence", "run"), run("finished", outcome="failed"))
    notices.check(T0)
    [ended] = notices.recent()
    assert (ended.outcome, ended.error) == ("failed", "the camera failed")
    store.set(("sequence", "run"), run() | {"run": "r2"})  # pyright: ignore[reportOperatorIssue]
    notices.check(T0)
    store.set(("sequence", "run"), run("finished", outcome="stopped") | {"run": "r2"})  # pyright: ignore[reportOperatorIssue]
    notices.check(T0)
    assert len(notices.recent()) == 1


def test_a_run_over_before_the_service_started_is_not_told() -> None:
    store = StateStore()
    store.set(("sequence",), {"run": run("finished", outcome="completed"), "events": []})
    notices = service(store)
    notices.check(T0)
    assert notices.recent() == []


def test_guiding_lost_only_after_a_while_and_once() -> None:
    store = StateStore()
    store.set(("guiding", "app_state"), "Guiding")
    notices = service(store)
    assert notices.activity == {Activity.GUIDING}
    store.set(("guiding", "app_state"), "LostLock")
    notices.check(T0)
    notices.check(T0 + timedelta(seconds=GUIDING_LOST_AFTER - 1))
    assert notices.recent() == []
    notices.check(T0 + timedelta(seconds=GUIDING_LOST_AFTER))
    notices.check(T0 + timedelta(seconds=GUIDING_LOST_AFTER + 60))
    assert kinds(notices) == [Kind.GUIDING_LOST]
    store.set(("guiding", "app_state"), "Guiding")
    notices.check(T0 + timedelta(seconds=100))
    store.set(("guiding", "app_state"), "LostLock")
    notices.check(T0 + timedelta(seconds=110))
    assert kinds(notices) == [Kind.GUIDING_LOST]


def equipment(connection: str, mount: str) -> Json:
    return {
        "connection": connection,
        "devices": {"mount": {"device": "ZWO AM5", "status": mount, "error": "no answer"}},
    }


def test_a_device_lost_while_connected() -> None:
    store = StateStore()
    store.set(("equipment",), equipment("connected", "ready"))
    notices = service(store)
    store.set(("equipment",), equipment("connected", "unresponsive"))
    notices.check(T0)
    [told] = notices.recent()
    assert (told.kind, told.role, told.name, told.error) == (
        Kind.DEVICE_LOST,
        "mount",
        "ZWO AM5",
        "no answer",
    )


def test_disconnecting_the_profile_is_not_a_device_lost() -> None:
    store = StateStore()
    store.set(("equipment",), equipment("connected", "ready"))
    notices = service(store)
    store.set(("equipment",), equipment("disconnecting", "ready"))
    notices.check(T0)
    store.set(("equipment",), equipment("disconnecting", "disconnected"))
    notices.check(T0)
    assert notices.recent() == []


def test_indiserver_lost_while_connected() -> None:
    store = StateStore()
    store.set(("equipment",), equipment("connected", "ready"))
    store.set(("indi", "server", "connected"), True)
    notices = service(store)
    store.set(("indi", "server", "connected"), False)
    notices.check(T0)
    [told] = notices.recent()
    assert (told.kind, told.role) == (Kind.DEVICE_LOST, None)


def storage(free: int, error: str | None = None) -> Json:
    return {
        "destination": "usb",
        "destinations": [{"id": "usb", "label": "NIGHTS", "free": free}],
        "error": error,
    }


def test_storage_low_once_until_freed() -> None:
    store = StateStore()
    store.set(("storage",), storage(10 * STORAGE_LOW))
    notices = service(store)
    store.set(("storage",), storage(STORAGE_LOW - 1))
    notices.check(T0)
    store.set(("storage",), storage(STORAGE_LOW - 2))
    notices.check(T0)
    [told] = notices.recent()
    assert (told.kind, told.name, told.free) == (Kind.STORAGE_LOW, "NIGHTS", STORAGE_LOW - 1)
    store.set(("storage",), storage(10 * STORAGE_LOW))
    notices.check(T0)
    store.set(("storage",), storage(STORAGE_LOW - 1))
    notices.check(T0)
    assert kinds(notices) == [Kind.STORAGE_LOW, Kind.STORAGE_LOW]


def test_storage_error() -> None:
    store = StateStore()
    store.set(("storage",), storage(10 * STORAGE_LOW))
    notices = service(store)
    store.set(("storage",), storage(10 * STORAGE_LOW, "the drive went away"))
    notices.check(T0)
    notices.check(T0)
    [told] = notices.recent()
    assert (told.kind, told.error) == (Kind.STORAGE_ERROR, "the drive went away")


def test_dawn_at_the_site() -> None:
    store = StateStore()
    dawn = sky.dawn(SITE, T0, "astronomical")
    assert dawn > T0
    notices = service(store, place=lambda: SITE)
    notices.check(dawn - timedelta(seconds=1))
    assert notices.recent() == []
    notices.check(dawn + timedelta(seconds=5))
    notices.check(dawn + timedelta(seconds=10))
    assert kinds(notices) == [Kind.DAWN]


def test_no_dawn_while_the_time_is_unknown_or_long_past() -> None:
    store = StateStore()
    dawn = sky.dawn(SITE, T0, "astronomical")
    notices = service(store, place=lambda: SITE, time_known=lambda: False)
    notices.check(dawn + timedelta(seconds=5))
    late = service(store, place=lambda: SITE)
    late.check(dawn + timedelta(hours=2))
    assert notices.recent() == late.recent() == []


def test_notices_match_their_wire_schema() -> None:
    store = StateStore()
    store.set(("sequence",), {"run": run(done=2), "events": []})
    notices = service(store)
    store.set(("sequence", "run"), run("finished", outcome="failed", done=3))
    notices.check(T0)
    for told in notices.recent():
        NoticeModel.model_validate(told.wire())


# -- the WebSocket and the app's download ---------------------------------------------


@pytest.fixture
def store() -> StateStore:
    return StateStore()


@pytest.fixture
def client(tmp_path: Path, store: StateStore) -> Iterator[TestClient]:
    apk = tmp_path / "nocs.apk"
    apk.write_bytes(b"PK apk")
    settings = Settings(indi_host="127.0.0.1", indi_port=9, android_apk=apk)
    with TestClient(create_app(settings, store)) as client:
        yield client


def test_the_notices_websocket_sends_the_activity_then_notices(
    client: TestClient, store: StateStore
) -> None:
    pair_owner(client)
    assert client.portal is not None
    with client.websocket_connect("/api/notices") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        status = ws.receive_json()
        assert status["type"] == "status"
        assert status["activity"] == []
        boot = status["boot"]
        client.portal.call(lambda: store.set(("jobs",), {"j1": job("running")}))
        assert ws.receive_json() == {"type": "status", "boot": boot, "activity": ["exposure"]}
        client.portal.call(lambda: store.set(("jobs",), {"j1": job("succeeded")}))
        messages = [ws.receive_json(), ws.receive_json()]
        notice = next(m for m in messages if m["type"] == "notice")["notice"]
        assert (notice["id"], notice["kind"], notice["count"]) == (1, "exposure_done", 1)

    # Connecting again: what came after the last notice the app holds; holding none
    # of this boot, nothing (not every notice kept, as new).
    with client.websocket_connect("/api/notices") as ws:
        ws.send_text(json.dumps({"type": "hello", "boot": boot, "after": None}))
        assert ws.receive_json()["type"] == "status"
        client.portal.call(lambda: store.set(("jobs",), {"j2": job("running")}))
        assert ws.receive_json()["type"] == "status"
    with client.websocket_connect("/api/notices") as ws:
        ws.send_text(json.dumps({"type": "hello", "boot": boot, "after": 0}))
        assert ws.receive_json()["type"] == "status"
        assert ws.receive_json()["notice"]["id"] == 1
    with client.websocket_connect("/api/notices") as ws:
        ws.send_text(json.dumps({"type": "hello", "boot": "another", "after": 7}))
        assert ws.receive_json()["type"] == "status"
        assert ws.receive_json()["notice"]["id"] == 1


def test_the_notices_websocket_is_the_owners(client: TestClient) -> None:
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/api/notices"):
        pass


def test_the_box_offers_the_android_app_to_anyone(client: TestClient) -> None:
    health = client.get("/api/health").json()
    assert health["android_app"] is True
    assert health["name"]
    response = client.get("/api/android.apk")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.android.package-archive"
    assert response.content == b"PK apk"


def test_without_the_app_there_is_nothing_to_download() -> None:
    with TestClient(create_app(Settings(indi_host="127.0.0.1", indi_port=9))) as client:
        assert client.get("/api/health").json()["android_app"] is False
        assert client.get("/api/android.apk").status_code == 404
