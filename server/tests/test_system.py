# Starlette's TestClient is typed against the `httpx2` package; with plain `httpx`
# installed its response types are unknown to pyright.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""nocs-system and nocsd's use of it (ADR 0027), with fake tools on the PATH."""

import json
import os
import pwd
import subprocess
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import anyio
import pytest
from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient
from owner import pair_owner

from nocs.api import create_app
from nocs.api.schemas import SystemState
from nocs.config import Settings
from nocs.jobs import JobManager
from nocs.services.system import OperationUnavailableError, SystemBusyError, SystemService
from nocs.state import StateStore
from nocs.system.client import HelperUnavailableError, call
from nocs.system.operations import Context, eject, format_drive, mount, update_hosts
from nocs.system.protocol import HelperError, redact
from nocs.system.server import Config, Helper, load_config

ALL = frozenset({"power", "hostname"})


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake systemctl and hostnamectl that log how they were called; returns the log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "tools.log"
    for tool in ("systemctl", "hostnamectl"):
        script = bin_dir / tool
        script.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n')
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


def calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def config(tmp_path: Path, enabled: frozenset[str] = ALL, uid: int | None = None) -> Config:
    hosts = tmp_path / "hosts"
    hosts.write_text("127.0.0.1\tlocalhost\n127.0.1.1\tnocs\n")
    # Unix socket paths are short (108 bytes): pytest's directories can be longer.
    socket = Path(f"/tmp/nocs-system-test-{os.getpid()}-{id(tmp_path)}.sock")
    return Config(
        uid=os.getuid() if uid is None else uid,
        gid=os.getgid(),
        enabled=enabled,
        socket=socket,
        context=Context(hosts=hosts),
    )


@contextmanager
def serving(cfg: Config) -> Generator[Config]:
    """Run the helper on an event loop of its own, in a thread, like the real one."""
    with start_blocking_portal() as portal:
        future, _ = portal.start_task(Helper(cfg).serve)
        try:
            yield cfg
        finally:
            future.cancel()
    cfg.socket.unlink(missing_ok=True)


@pytest.fixture
def helper(tmp_path: Path, tools: Path) -> Iterator[Config]:
    with serving(config(tmp_path)) as cfg:
        yield cfg


async def test_hello_lists_the_enabled_operations(tmp_path: Path, tools: Path) -> None:
    with serving(config(tmp_path, enabled=frozenset({"hostname"}))) as cfg:
        hello = await call("hello", socket=cfg.socket)
    assert hello == {"version": 1, "operations": ["hostname.set"]}


async def test_reboot_and_power_off_run_systemctl(helper: Config, tools: Path) -> None:
    assert await call("power.reboot", socket=helper.socket) == {}
    assert await call("power.poweroff", socket=helper.socket) == {}
    assert calls(tools) == ["systemctl reboot", "systemctl poweroff"]


async def test_a_disabled_group_is_refused(tmp_path: Path, tools: Path) -> None:
    with (
        serving(config(tmp_path, enabled=frozenset({"hostname"}))) as cfg,
        pytest.raises(HelperError) as refused,
    ):
        await call("power.reboot", socket=cfg.socket)
    assert refused.value.code == "disabled"
    assert calls(tools) == []


async def test_unknown_operations_and_arguments_are_refused(helper: Config, tools: Path) -> None:
    with pytest.raises(HelperError) as unknown:
        await call("shell.run", {"command": "id"}, socket=helper.socket)
    assert unknown.value.code == "unknown"
    with pytest.raises(HelperError) as extra:
        await call("power.reboot", {"when": "now"}, socket=helper.socket)
    assert extra.value.code == "invalid"
    assert calls(tools) == []


async def test_set_hostname(helper: Config, tools: Path) -> None:
    assert await call("hostname.set", {"name": " Nocs-West "}, socket=helper.socket) == {
        "name": "nocs-west"
    }
    assert calls(tools) == [
        "hostnamectl set-hostname nocs-west",
        "systemctl try-restart avahi-daemon.service",
    ]
    assert helper.context.hosts.read_text() == "127.0.0.1\tlocalhost\n127.0.1.1\tnocs-west\n"


@pytest.mark.parametrize("name", ["", "-nocs", "nocs-", "no cs", "nocs.local", "a" * 64, "ñocs"])
async def test_invalid_hostnames_run_nothing(helper: Config, tools: Path, name: str) -> None:
    with pytest.raises(HelperError) as refused:
        await call("hostname.set", {"name": name}, socket=helper.socket)
    assert refused.value.code == "invalid"
    assert calls(tools) == []


async def test_a_failing_tool_reports_its_message(helper: Config, tools: Path) -> None:
    systemctl = tools.parent / "bin" / "systemctl"
    systemctl.write_text("#!/bin/sh\necho 'Access denied' >&2\nexit 1\n")
    with pytest.raises(HelperError) as failed:
        await call("power.reboot", socket=helper.socket)
    assert failed.value.code == "failed"
    assert str(failed.value) == "systemctl: Access denied"


@pytest.mark.skipif(os.getuid() == 0, reason="root is always served")
async def test_other_users_get_no_answer(tmp_path: Path, tools: Path) -> None:
    with (
        serving(config(tmp_path, uid=os.getuid() + 1)) as cfg,
        pytest.raises(HelperUnavailableError, match="closed the connection"),
    ):
        await call("power.reboot", socket=cfg.socket)
    assert calls(tools) == []


async def test_bad_messages_get_an_error_and_the_connection_goes_on(helper: Config) -> None:
    async with await anyio.connect_unix(helper.socket) as stream:
        await stream.send(b"not json\n[1]\n" + b'{"id": 7, "op": "hello"}\n')
        replies = b""
        while replies.count(b"\n") < 3:
            replies += await stream.receive()
    first, second, third = replies.splitlines()
    assert b'"code":"invalid"' in first
    assert b'"code":"invalid"' in second
    assert third.startswith(b'{"id":7,"result":')


async def test_a_message_too_long_closes_the_connection(helper: Config) -> None:
    async with await anyio.connect_unix(helper.socket) as stream:
        await stream.send(b"x" * 70000)
        reply = await stream.receive()
    assert b"at most 65536 bytes" in reply


async def test_passwords_never_reach_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    helper = Helper(config(tmp_path, enabled=frozenset({"network"})))
    caplog.set_level("INFO", "nocs.system")
    args = {"ssid": "Home", "password": "hunter2-secret", "join": {"password": "nested-secret"}}
    await helper.reply(json.dumps({"id": 1, "op": "network.join", "args": args}).encode())
    assert "network.join" in caplog.text
    assert '"ssid": "Home"' in caplog.text
    assert "secret" not in caplog.text


def test_redact_leaves_the_arguments_alone() -> None:
    args: dict[str, object] = {"password": "x", "ssid": "Home"}
    assert redact(args) == {"password": "***", "ssid": "Home"}
    assert args == {"password": "x", "ssid": "Home"}


async def test_without_helper_calls_say_it_is_not_running(tmp_path: Path) -> None:
    with pytest.raises(HelperUnavailableError, match="not running"):
        await call("hello", socket=tmp_path / "missing.sock")


def test_load_config(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    user = pwd.getpwuid(os.getuid())
    path = tmp_path / "system.conf"
    path.write_text(
        f"[helper]\nuser = {user.pw_name}\n[operations]\nenabled = power, magic  # comment\n"
    )
    loaded = load_config(path)
    assert (loaded.uid, loaded.gid, loaded.enabled) == (user.pw_uid, user.pw_gid, {"power"})
    assert "unknown group of operations 'magic'" in caplog.text
    (tmp_path / "system.conf.d").mkdir()
    (tmp_path / "system.conf.d/appliance.conf").write_text("[operations]\nenabled = time storage\n")
    assert load_config(path).enabled == {"time", "storage"}


def test_update_hosts_adds_the_entry_after_localhost(tmp_path: Path) -> None:
    hosts = tmp_path / "hosts"
    hosts.write_text("127.0.0.1 localhost\n::1 ip6-localhost\n")
    update_hosts(hosts, "nocs")
    assert hosts.read_text() == "127.0.0.1 localhost\n127.0.1.1\tnocs\n::1 ip6-localhost\n"


def test_the_helper_imports_nothing_else_from_nocs() -> None:
    """It runs as root: the network stack and the scientific libraries stay out (ADR 0027)."""
    probe = (
        "import sys, nocs.system.server\n"
        "print(' '.join(m for m in sys.modules if m.split('.')[0] in"
        " {'numpy', 'cv2', 'astropy', 'fastapi', 'starlette', 'pydantic', 'uvicorn'}"
        " or (m.startswith('nocs.') and not m.startswith('nocs.system'))))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == ""


# -- nocsd's side ---------------------------------------------------------------


async def test_service_publishes_what_the_helper_offers(helper: Config) -> None:
    store = StateStore()
    service = SystemService(store, JobManager(store), helper.socket)
    await service.refresh()
    state = SystemState.model_validate(store.get(("system",)))
    assert state.helper is True
    assert state.operations == ["power.reboot", "power.poweroff", "hostname.set"]
    assert state.error is None


async def test_reboot_waits_for_running_work_unless_forced(helper: Config, tools: Path) -> None:
    store = StateStore()
    jobs = JobManager(store)
    service = SystemService(store, jobs, helper.socket)
    await service.refresh()
    jobs.reserve("slew pad", ["mount"])
    with pytest.raises(SystemBusyError, match="slew pad running"):
        await service.reboot()
    assert calls(tools) == []
    await service.reboot(force=True)
    assert calls(tools) == ["systemctl reboot"]


async def test_service_without_helper(tmp_path: Path) -> None:
    store = StateStore()
    service = SystemService(store, JobManager(store), tmp_path / "missing.sock")
    await service.refresh()
    state = SystemState.model_validate(store.get(("system",)))
    assert (state.helper, state.operations) == (False, [])
    assert "not running" in str(state.error)
    with pytest.raises(OperationUnavailableError, match=r"cannot do power\.poweroff"):
        await service.power_off()
    with pytest.raises(ValueError, match="hyphens"):
        await service.set_hostname("no cs")


@pytest.fixture
def api(tmp_path: Path, tools: Path) -> Iterator[TestClient]:
    with serving(config(tmp_path)) as cfg:
        settings = Settings(
            indi_host="127.0.0.1",
            indi_port=9,
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            system_socket=cfg.socket,
        )
        with TestClient(create_app(settings)) as client:
            pair_owner(client)
            yield client


def test_api_reboot_and_rename(api: TestClient, tools: Path) -> None:
    client = api
    assert client.post("/api/system/reboot").status_code == 204
    assert client.post("/api/system/poweroff", json={"force": False}).status_code == 204
    assert client.put("/api/system/hostname", json={"name": "rig-2"}).status_code == 204
    assert calls(tools) == [
        "systemctl reboot",
        "systemctl poweroff",
        "hostnamectl set-hostname rig-2",
        "systemctl try-restart avahi-daemon.service",
    ]
    response = client.put("/api/system/hostname", json={"name": "rig 2"})
    assert response.status_code == 422
    assert "hyphens" in response.json()["detail"]
    assert client.get("/api/state").json()["state"]["system"]["helper"] is True


def test_api_without_helper_is_503(tmp_path: Path) -> None:
    settings = Settings(
        indi_host="127.0.0.1",
        indi_port=9,
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        system_socket=tmp_path / "missing.sock",
    )
    with TestClient(create_app(settings)) as client:
        pair_owner(client)
        response = client.post("/api/system/reboot")
    assert response.status_code == 503
    assert "not running" in response.json()["detail"]


def test_api_diagnostics(api: TestClient) -> None:
    response = api.get("/api/system/diagnostics")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"].startswith(
        'attachment; filename="nocs-diagnostics-'
    )
    assert response.content.startswith(b"PK")


# -- storage operations ----------------------------------------------------------


@pytest.fixture
def drives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake lsblk, findmnt and the mount tools, reading their answers from files in
    the returned directory, and a /sys where sda1 is on USB and nvme0n1p1 is not."""
    answers = tmp_path / "answers"
    answers.mkdir()
    bin_dir = tmp_path / "drive-bin"
    bin_dir.mkdir()
    log = answers / "calls.log"
    scripts = {
        "lsblk": 'for last; do :; done\nname=$(basename "$last")\n'
        f'case "$*" in *PKNAME*) cat "{answers}/pkname-$name" ;;'
        f' *--nodeps*) cat "{answers}/lsblk-$name.json" ;;'
        f' *--tree*) cat "{answers}/lsblk-$name-tree.json" ;;'
        f' *) cat "{answers}/lsblk-$name-flat.json" ;; esac',
        "findmnt": f'cat "{answers}/findmnt"',
        "systemd-mount": "",
        "systemd-umount": "",
        "udisksctl": "",
        "sfdisk": f'cat > "{answers}/sfdisk-input"',
        "udevadm": "",
        "mkfs.exfat": "",
    }
    for tool, body in scripts.items():
        script = bin_dir / tool
        script.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n{body}\n')
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    devices = tmp_path / "sys/devices"
    for node in ("platform/usb1/1-1/host0/block/sda/sda1", "platform/pcie0/nvme0/nvme0n1p1"):
        (devices / node).mkdir(parents=True)
    block = tmp_path / "sys/class/block"
    block.mkdir(parents=True)
    (block / "sda1").symlink_to(devices / "platform/usb1/1-1/host0/block/sda/sda1")
    (block / "sda").symlink_to(devices / "platform/usb1/1-1/host0/block/sda")
    (devices / "platform/usb1/1-1/host0/block/sda/dev").write_text("8:0\n")
    (devices / "platform/usb1/1-1/host0/block/sda/size").write_text("488878080\n")
    udev = tmp_path / "run/udev/data"
    udev.mkdir(parents=True)
    (udev / "b8:0").write_text("E:ID_MODEL=SanDisk_3.2Gen1\nE:ID_SERIAL=1USB\n")
    (block / "sdb1").symlink_to(devices / "platform/pcie0/nvme0/nvme0n1p1")
    (block / "sdb").symlink_to(devices / "platform/pcie0/nvme0")
    (tmp_path / "media").mkdir()
    return answers


def lsblk(answers: Path, name: str, **fields: object) -> None:
    """What lsblk answers for a device: alone (``--nodeps``), its ``children`` nested in
    it (``--tree``), or, as the real one does without that option, listed after it."""
    alone = {key: value for key, value in fields.items() if key != "children"}
    below = cast(list[object], fields.get("children", []))
    for kind, devices in (("", [alone]), ("-tree", [fields]), ("-flat", [alone, *below])):
        (answers / f"lsblk-{name}{kind}.json").write_text(json.dumps({"blockdevices": devices}))


def drive_context(tmp_path: Path) -> Context:
    return Context(
        hosts=tmp_path / "hosts",
        media=tmp_path / "media",
        sys_class_block=tmp_path / "sys/class/block",
        udev_data=tmp_path / "run/udev/data",
        owner=pwd.getpwuid(os.getuid()).pw_name,
    )


SANDISK = "1USB/250305576960"
"""disk_identity of the fake sda."""


def drive_calls(answers: Path) -> list[str]:
    return [
        line for line in calls(answers / "calls.log") if not line.startswith(("lsblk", "findmnt"))
    ]


async def test_mount_a_fat_drive_for_the_user(tmp_path: Path, drives: Path) -> None:
    lsblk(drives, "sda1", path="/dev/sda1", fstype="exfat", uuid="AB12-CD34", mountpoints=[None])
    result = await mount(drive_context(tmp_path), {"device": "/dev/sda1"})
    where = tmp_path / "media/AB12-CD34"
    assert result == {"mount_point": str(where)}
    owner = pwd.getpwuid(os.getuid()).pw_name
    assert drive_calls(drives) == [
        f"systemd-mount --collect --options=noatime --owner={owner} /dev/sda1 {where}"
    ]


async def test_an_ext4_drive_gets_a_folder_for_the_user(tmp_path: Path, drives: Path) -> None:
    lsblk(drives, "sda1", path="/dev/sda1", fstype="ext4", uuid="0f3c-77", mountpoints=[None])
    (tmp_path / "media/0f3c-77").mkdir()  # what systemd-mount would have done
    await mount(drive_context(tmp_path), {"device": "/dev/sda1"})
    assert "--owner" not in drive_calls(drives)[0]
    assert (tmp_path / "media/0f3c-77/NOCS").stat().st_uid == os.getuid()


@pytest.mark.parametrize(
    ("args", "fields", "message"),
    [
        ({"device": "/dev/mmcblk0p2"}, {}, "the arguments are"),
        ({"device": "/dev/sda1; reboot"}, {}, "the arguments are"),
        ({"device": "/dev/sdb1"}, {}, "not a USB drive"),
        (
            {"device": "/dev/sda1"},
            {"fstype": "crypto_LUKS", "uuid": "x"},
            "cannot use a crypto_LUKS",
        ),
        ({"device": "/dev/sda1"}, {"fstype": None, "uuid": None}, "cannot use a blank"),
        ({"device": "/dev/sda1"}, {"fstype": "vfat", "uuid": "AB/../x"}, "no filesystem UUID"),
        (
            {"device": "/dev/sda1"},
            {"fstype": "vfat", "uuid": "A", "mountpoints": ["/mnt"]},
            "already",
        ),
    ],
)
async def test_mount_refuses(
    tmp_path: Path, drives: Path, args: dict[str, object], fields: dict[str, object], message: str
) -> None:
    lsblk(drives, "sda1", **({"mountpoints": [None]} | fields))
    with pytest.raises(HelperError, match=message) as refused:
        await mount(drive_context(tmp_path), args)
    assert refused.value.code == "invalid"
    assert drive_calls(drives) == []


async def test_eject_unmounts_and_powers_off(tmp_path: Path, drives: Path) -> None:
    where = tmp_path / "media/AB12-CD34"
    (drives / "findmnt").write_text("/dev/sda1\n")
    (drives / "pkname-sda1").write_text("sda\n")
    lsblk(drives, "sda", mountpoints=[None])
    result = await eject(drive_context(tmp_path), {"mount_point": str(where)})
    assert result == {"powered_off": True}
    assert drive_calls(drives) == [
        f"systemd-umount {where}",
        "udisksctl power-off --no-user-interaction -b /dev/sda",
    ]


async def test_eject_leaves_a_drive_with_other_partitions_mounted_on(
    tmp_path: Path, drives: Path
) -> None:
    where = tmp_path / "media/AB12-CD34"
    (drives / "findmnt").write_text("/dev/sda1\n")
    (drives / "pkname-sda1").write_text("sda\n")
    left: dict[str, object] = {"path": "/dev/sda1", "type": "part", "mountpoints": [None]}
    other = left | {"path": "/dev/sda2", "mountpoints": ["/media/nocs/OTHER"]}
    disk(drives, 10**9, left, other)
    assert await eject(drive_context(tmp_path), {"mount_point": str(where)}) == {
        "powered_off": False
    }


@pytest.mark.parametrize(
    "mount_point", ["/", "/media/user/USB", "MEDIA/../../etc", "/media/nocs/a b"]
)
async def test_eject_only_what_nocs_mounted(tmp_path: Path, drives: Path, mount_point: str) -> None:
    point = mount_point.replace("MEDIA", str(tmp_path / "media"))
    with pytest.raises(HelperError, match="did not mount"):
        await eject(drive_context(tmp_path), {"mount_point": point})
    assert drive_calls(drives) == []


def disk(answers: Path, size: int, *children: dict[str, object]) -> None:
    """lsblk's tree for /dev/sda: the disk and its partitions."""
    lsblk(
        answers,
        "sda",
        path="/dev/sda",
        type="disk",
        size=size,
        mountpoints=[None],
        children=list(children),
    )


async def test_format_erases_a_drive_into_exfat_and_mounts_it(tmp_path: Path, drives: Path) -> None:
    old = tmp_path / "media/0EF4-48E5"
    disk(drives, 250 * 10**9, {"path": "/dev/sda1", "type": "part", "mountpoints": [str(old)]})
    lsblk(drives, "sda1", path="/dev/sda1", fstype="exfat", uuid="AB12-CD34", mountpoints=[None])
    result = await format_drive(
        drive_context(tmp_path), {"disk": "/dev/sda", "label": " Nights ", "identity": SANDISK}
    )
    where = tmp_path / "media/AB12-CD34"
    assert result == {"mount_point": str(where), "device": "/dev/sda1"}
    owner = pwd.getpwuid(os.getuid()).pw_name
    assert drive_calls(drives) == [
        f"systemd-umount {old}",
        "sfdisk --quiet --wipe=always --wipe-partitions=always /dev/sda",
        "udevadm trigger --action=change --settle /dev/sda",
        "mkfs.exfat --volume-label Nights /dev/sda1",
        "udevadm trigger --action=change --settle /dev/sda1",
        f"systemd-mount --collect --options=noatime --owner={owner} /dev/sda1 {where}",
    ]
    assert (drives / "sfdisk-input").read_text() == "label: dos\n,,7\n"


async def test_a_drive_over_2_tib_gets_gpt(tmp_path: Path, drives: Path) -> None:
    disk(drives, 4 * 2**40, {"path": "/dev/sda1", "type": "part", "mountpoints": [None]})
    lsblk(drives, "sda1", path="/dev/sda1", fstype="exfat", uuid="AB12-CD34", mountpoints=[None])
    await format_drive(
        drive_context(tmp_path), {"disk": "/dev/sda", "label": "", "identity": SANDISK}
    )
    assert (drives / "sfdisk-input").read_text() == (
        "label: gpt\n,,EBD0A0A2-B9E5-4433-87C0-68B6B72699C7\n"
    )
    assert "mkfs.exfat --volume-label NOCS /dev/sda1" in drive_calls(drives)


@pytest.mark.parametrize(
    ("args", "mountpoint", "message"),
    [
        ({"disk": "/dev/sda1", "label": "", "identity": SANDISK}, None, "the arguments are"),
        ({"disk": "/dev/mmcblk0", "label": "", "identity": SANDISK}, None, "the arguments"),
        ({"disk": "/dev/sda", "label": ""}, None, "the arguments are"),
        ({"disk": "/dev/sdb", "label": "", "identity": SANDISK}, None, "not a USB drive"),
        ({"disk": "/dev/sda", "label": "twelve chars", "identity": SANDISK}, None, "at most 11"),
        ({"disk": "/dev/sda", "label": "a\nb", "identity": SANDISK}, None, "control"),
        ({"disk": "/dev/sda", "label": "", "identity": "1USB/16000000000"}, None, "look again"),
        ({"disk": "/dev/sda", "label": "", "identity": SANDISK}, "/", "in use at /"),
        (
            {"disk": "/dev/sda", "label": "", "identity": SANDISK},
            "/media/user/USB",
            "NOCS did not mount it",
        ),
    ],
)
async def test_format_refuses(
    tmp_path: Path, drives: Path, args: dict[str, object], mountpoint: str | None, message: str
) -> None:
    disk(drives, 10**9, {"path": "/dev/sda1", "type": "part", "mountpoints": [mountpoint]})
    with pytest.raises(HelperError, match=message) as refused:
        await format_drive(drive_context(tmp_path), args)
    assert refused.value.code == "invalid"
    assert drive_calls(drives) == []


async def test_a_client_that_leaves_early_does_not_stop_the_helper(helper: Config) -> None:
    for _ in range(3):
        stream = await anyio.connect_unix(helper.socket)
        await stream.send(b'{"id": 1, "op": "hello"}\n')
        await stream.aclose()  # gone before the reply
    assert (await call("hello", socket=helper.socket))["version"] == 1
