"""What nocsd and nocs-system say to each other over the Unix socket (ADR 0027).

One JSON object per line. A request is ``{"id": <int>, "op": <name>, "args": {…}}``;
its reply ``{"id": <int>, "result": {…}}`` or ``{"id": <int>, "error": {"code",
"message"}}``. ``hello`` tells the protocol version and the operations enabled.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal, cast

VERSION = 1
SOCKET = Path("/run/nocs-system/socket")
MAX_LINE = 64 * 1024
"""Bytes in one message, newline included."""

HELLO = "hello"
GROUPS: dict[str, str] = {
    "power.reboot": "power",
    "power.poweroff": "power",
    "hostname.set": "hostname",
    "storage.mount": "storage",
    "storage.eject": "storage",
    "storage.format": "storage",
    "time.set": "time",
    "services.restart": "services",
    "network.status": "network",
    "network.join": "network",
    "network.forget": "network",
    "network.scan": "network",
    "network.access_point": "network",
    "network.roles": "network",
    "update.status": "update",
    "update.check": "update",
    "update.install": "update",
    "update.rollback": "update",
    "share.status": "share",
    "share.enable": "share",
    "share.refresh": "share",
    "tailscale.login": "tailscale",
    "tailscale.logout": "tailscale",
    "tailscale.https": "tailscale",
}
"""Every operation nocs-system knows, with the group that enables it."""

CONCURRENT = frozenset({"tailscale.https"})
"""Operations that do not hold up the others: a certificate takes up to a minute or two."""

SECRETS = frozenset({"password"})
"""Arguments never written to a log: the journal reaches the diagnostics bundle."""

type ErrorCode = Literal["invalid", "unknown", "disabled", "failed"]
type Message = dict[str, object]

_HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class HelperError(Exception):
    """An operation that nocs-system refused or could not perform."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: ErrorCode = code


def validate_hostname(name: str) -> str:
    """A host name as one DNS label, lowercased: it is also the box's mDNS name."""
    name = name.strip().lower()
    if not _HOSTNAME.fullmatch(name):
        raise HelperError(
            "invalid",
            "a name is 1 to 63 letters, digits and hyphens, and does not start or end"
            " with a hyphen",
        )
    return name


LABEL = "NOCS"
"""A formatted drive's label when none is given."""
LABEL_LENGTH = 11
"""exFAT labels hold up to 11 UTF-16 code units."""


def validate_label(label: str) -> str:
    """An exFAT volume label: ``NOCS`` when blank, printable, at most 11 UTF-16 units."""
    label = label.strip() or LABEL
    if not label.isprintable():
        raise HelperError("invalid", "a label has no control characters")
    if len(label.encode("utf-16-le")) // 2 > LABEL_LENGTH:
        raise HelperError("invalid", f"a label has at most {LABEL_LENGTH} characters")
    return label


def disk_identity(sys_class_block: Path, udev_data: Path, name: str) -> str | None:
    """What tells one disk from another that gets the same name (``sda``) when plugged
    in: udev's serial and the size, as nocsd and nocs-system both read them; ``None``
    when the disk is not there."""
    node = sys_class_block / name
    try:
        number = (node / "dev").read_text().strip()
        sectors = int((node / "size").read_text())
    except (OSError, ValueError):
        return None
    serial = ""
    try:
        for line in (udev_data / f"b{number}").read_text(errors="replace").splitlines():
            if line.startswith("E:ID_SERIAL="):
                serial = line.removeprefix("E:ID_SERIAL=")
    except OSError:
        pass
    return f"{serial}/{sectors * 512}"


def redact(args: Message) -> Message:
    """``args`` with every secret replaced by ``***``, nested objects included."""
    return {
        key: "***"
        if key in SECRETS
        else redact(cast(Message, value))
        if isinstance(value, dict)
        else value
        for key, value in args.items()
    }


def encode(message: Message) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


def decode(line: bytes) -> Message:
    """One message; ``HelperError("invalid")`` if it is not a JSON object."""
    try:
        message = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise HelperError("invalid", f"not JSON: {e}") from e
    if not isinstance(message, dict):
        raise HelperError("invalid", "a message is a JSON object")
    return cast(Message, message)
