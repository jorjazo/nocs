"""INDI's own record of which mounts are parked: ``~/.indi/ParkData.xml``.

A mount's driver writes it when it parks or unparks, and reads it when it connects::

    <parkdata>
        <device name="ZWO AM5">
            <parkstatus>true</parkstatus>
        </device>
    </parkdata>
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from xml.etree import ElementTree

log = logging.getLogger(__name__)


def mark_unparked(path: Path, device: str) -> bool:
    """Record ``device`` as unparked, for its driver to read when it next connects.

    Returns whether it was recorded as parked; if not, or if the file cannot be read or
    written, nothing changes. Blocking: run it in a thread.
    """
    try:
        root = ElementTree.fromstring(path.read_text())
        found = False
        for element in root.iter("device"):
            status = element.find("parkstatus")
            if element.get("name") != device or status is None:
                continue
            if (status.text or "").strip() == "true":
                status.text = "false"
                found = True
        if not found:
            return False
        new = path.with_name(f"{path.name}.nocs")
        # INDI's own parser reads it: no declaration, no self-closing elements.
        new.write_text(
            ElementTree.tostring(root, encoding="unicode", short_empty_elements=False) + "\n"
        )
        os.replace(new, path)
    except (OSError, ValueError, ElementTree.ParseError) as e:
        log.warning("cannot record %s as unparked in %s: %s", device, path, e)
        return False
    return True
