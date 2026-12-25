"""Updates of the box from apt, only when the owner asks (ADR 0025).

Checking runs ``apt-get update`` and lists what would be upgraded. Installing and
rolling back run in a transient systemd unit of their own (``nocs-update``): an
upgrade of the ``nocs`` package restarts nocs-system and nocsd, and must not kill
the apt or dpkg that is doing it. Their progress and result are read back from that
unit and its journal, so they survive the restarts they cause.

Before installing, the installed version of ``nocs`` is kept; rolling back installs
it again from apt's cache with dpkg, with ``nocs-appliance`` of the same version when
the cache has it. What the install was to upgrade is kept too, and once it ends apt is
asked again what is left (no download: ``apt list`` reads its own lists).

Each package says whether it comes from a ``-security`` suite, and the status whether
Ubuntu asks for a reboot (``/run/reboot-required``, written when a new kernel is
installed): the app tells the owner what an install does before it starts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import anyio

from nocs.system.protocol import HelperError, Message

log = logging.getLogger("nocs.system")

UNIT = "nocs-update"
CHECK_TIMEOUT = 600.0
LOG_LINES = 40
_UPGRADABLE = re.compile(r"^(\S+)/(\S+)\s+(\S+)\s+\S+\s+\[upgradable from: (\S+)\]")

type Task = Literal["check", "install", "rollback"]


@dataclass(frozen=True, slots=True)
class UpdatePaths:
    state: Path = Path("/var/lib/nocs-system/updates.json")
    archives: Path = Path("/var/cache/apt/archives")
    reboot_required: Path = Path("/run/reboot-required")


class Updates:
    def __init__(self, paths: UpdatePaths | None = None) -> None:
        self._paths = paths or UpdatePaths()
        self._saved = self._load()
        self._checking = False
        self._error: str | None = None
        self._pending: Task | None = None
        self._wake = anyio.Event()

    # -- operations --------------------------------------------------------------

    async def status(self, _: Message) -> Message:
        unit = await self._unit()
        if self._checking or self._pending == "check":
            state = "checking"
        elif unit in ("active", "activating") or self._pending in ("install", "rollback"):
            state = "installing"
        elif unit == "failed":
            state = "failed"
        elif unit == "inactive" and self._saved.get("task") in ("install", "rollback"):
            state = "succeeded"
        else:
            state = "idle"
        if state in ("succeeded", "failed") and self._saved.get("relist"):
            await self._relist()
        return {
            "state": state,
            "task": self._saved.get("task"),
            "upgradable": self._saved.get("upgradable", []),
            "upgraded": self._saved.get("upgraded", []),
            "reboot_required": self._paths.reboot_required.exists(),
            "checked": self._saved.get("checked"),
            "installed": await _nocs_version(),
            "previous": self._saved.get("previous"),
            "error": self._error,
            "log": await self._log() if self._saved.get("task") in ("install", "rollback") else [],
        }

    async def check(self, args: Message) -> Message:
        # apt-get update beside the upgrade would fail on apt's lock, or replace the list
        # and lose what the install upgraded.
        await self._refuse_while_installing()
        return self._ask("check", args)

    async def install(self, args: Message) -> Message:
        await self._refuse_while_installing()
        return self._ask("install", args)

    async def rollback(self, args: Message) -> Message:
        if not self._saved.get("previous"):
            raise HelperError("invalid", "no earlier version of NOCS to go back to")
        await self._refuse_while_installing()
        return self._ask("rollback", args)

    async def _refuse_while_installing(self) -> None:
        """Refuse to the caller only: the running install's result must not read as this
        refusal (the actor's errors become the state's)."""
        if await self._installing():
            raise HelperError("invalid", "an update is being installed")

    def _ask(self, task: Task, args: Message) -> Message:
        if args:
            raise HelperError("invalid", f"unexpected arguments: {', '.join(sorted(args))}")
        if self._pending is not None or self._checking:
            raise HelperError("invalid", "an update is already being checked or installed")
        self._pending = task
        self._wake.set()
        return {"accepted": True}

    # -- the actor ---------------------------------------------------------------

    async def run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake = anyio.Event()
            task, self._error = self._pending, None
            try:
                if task == "check":
                    await self._check()
                elif task == "install":
                    await self._install()
                elif task == "rollback":
                    await self._rollback()
            except HelperError as e:
                log.warning("update %s: %s", task, e)
                self._error = str(e)
            except Exception as e:  # the actor must outlive any one failure
                log.exception("update %s failed", task)
                self._error = str(e)
            finally:
                self._pending = None

    async def _check(self) -> None:
        if await self._installing():  # started since the check was accepted
            log.info("update check skipped: an update is being installed")
            return
        self._checking, self._pending = True, None
        self._saved["task"] = None  # what was installed last is old news after a new look
        try:
            with anyio.fail_after(CHECK_TIMEOUT):
                await _run("apt-get", "update")
                listing = await _run("apt", "list", "--upgradable")
        except TimeoutError as e:
            raise HelperError("failed", "apt did not finish checking within 10 minutes") from e
        finally:
            self._checking = False
        self._saved |= {
            "upgradable": upgradable(listing),
            "checked": time.time(),
            "upgraded": [],
            "relist": False,
        }
        self._save()

    async def _relist(self) -> None:
        """What is left to upgrade once an install or a rollback ended."""
        try:
            listing = await _run("apt", "list", "--upgradable")
        except HelperError as e:
            log.warning("cannot list what is left to upgrade: %s", e)
            return
        self._saved |= {"upgradable": upgradable(listing), "relist": False}
        self._save()

    async def _install(self) -> None:
        if await self._installing():  # started since this one was accepted
            log.info("update install skipped: an update is being installed")
            return
        previous = await _nocs_version()
        # Not "upgrade", which never removes a package: when INDI 2.2.6 replaced libxisf0
        # with libxisf, "upgrade" kept libindi1 back but upgraded the drivers built against
        # the new one, and the ZWO cameras' driver crashed.
        await self._start("apt-get", "-y", "-o", "Dpkg::Options::=--force-confold", "dist-upgrade")
        # Only once it started: a unit that never ran must not read as a success.
        self._saved |= {
            "task": "install",
            "previous": previous,
            "upgraded": self._saved.get("upgradable", []),
            "relist": True,
        }
        self._save()

    async def _rollback(self) -> None:
        if await self._installing():  # started since this one was accepted
            log.info("update rollback skipped: an update is being installed")
            return
        previous = str(self._saved["previous"])
        version = previous.replace(":", "%3a")
        debs = sorted(self._paths.archives.glob(f"nocs_{version}_*.deb"))
        if not debs:
            raise HelperError("failed", f"NOCS {previous} is no longer in apt's cache")
        appliance = sorted(self._paths.archives.glob(f"nocs-appliance_{version}_all.deb"))
        await self._start("dpkg", "-i", str(debs[0]), *(str(deb) for deb in appliance[:1]))
        self._saved |= {"task": "rollback", "upgraded": [], "relist": True}
        self._save()

    async def _start(self, *argv: str) -> None:
        """Run ``argv`` as the ``nocs-update`` unit, outside nocs-system's own cgroup."""
        await _run("systemctl", "reset-failed", f"{UNIT}.service", check=False)
        await _run(
            "systemd-run",
            f"--unit={UNIT}",
            "--description=NOCS update",
            "--setenv=DEBIAN_FRONTEND=noninteractive",
            "--setenv=NEEDRESTART_MODE=l",
            *argv,
        )
        log.info("update started: %s", " ".join(argv))

    async def _installing(self) -> bool:
        return await self._unit() in ("active", "activating")

    async def _unit(self) -> str:
        state = await _run(
            "systemctl", "show", "--property=ActiveState", "--value", f"{UNIT}.service", check=False
        )
        return state.strip() or "inactive"

    async def _log(self) -> list[str]:
        output = await _run(
            "journalctl", "--unit", f"{UNIT}.service", "--output", "cat", "--no-pager",
            "--lines", str(LOG_LINES), "--boot", check=False,
        )  # fmt: skip
        return output.splitlines()[-LOG_LINES:]

    def _load(self) -> dict[str, object]:
        try:
            data = json.loads(self._paths.state.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}  # pyright: ignore[reportUnknownVariableType]

    def _save(self) -> None:
        self._paths.state.parent.mkdir(parents=True, exist_ok=True)
        new = self._paths.state.with_name(f".{self._paths.state.name}.new")
        new.write_text(json.dumps(self._saved, indent=2) + "\n")
        new.replace(self._paths.state)


def upgradable(listing: str) -> list[dict[str, object]]:
    """The packages ``apt list --upgradable`` lists, each with ``security`` when one of
    the suites it comes from is a security one (``resolute-updates,resolute-security``)."""
    return [
        {
            "name": m[1],
            "to": m[3],
            "from": m[4],
            "security": any(suite.endswith("-security") for suite in m[2].split(",")),
        }
        for line in listing.splitlines()
        if (m := _UPGRADABLE.match(line))
    ]


async def _nocs_version() -> str | None:
    version = await _run("dpkg-query", "--show", "--showformat=${Version}", "nocs", check=False)
    return version.strip() or None


async def _run(*argv: str, check: bool = True) -> str:
    try:
        # apt translates "[upgradable from: …]": its output is parsed, so no locale.
        result = await anyio.run_process(list(argv), check=False, env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError as e:
        if check:
            raise HelperError("failed", f"{argv[0]} is not installed") from e
        return ""
    if check and result.returncode != 0:
        lines = result.stderr.decode(errors="replace").strip().splitlines()
        detail = lines[-1] if lines else f"exit status {result.returncode}"
        raise HelperError("failed", f"{argv[0]}: {detail}")
    return result.stdout.decode(errors="replace")
