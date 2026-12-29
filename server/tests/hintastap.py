"""A stand-in for ASTAP that solves every frame where its hint says the mount points,
a little off: for runs on the simulators whose fields D05 often fails to solve."""

import stat
import sys
from pathlib import Path

SCRIPT = """\
import math, sys
args = sys.argv[1:]
if "-h" in args:
    print("ASTAP astrometric solver version CLI-2026.09.01")
    sys.exit(0)
def value(name):
    return float(args[args.index(name) + 1])
with open(args[args.index("-f") + 1], "rb") as f:
    header = f.read(2880 * 4)
size = {}
for i in range(0, len(header), 80):
    card = header[i:i + 80].decode("ascii", "replace")
    if card[:6] in ("NAXIS1", "NAXIS2"):
        size[card[:6]] = int(card[10:30])
width, height = size["NAXIS1"], size["NAXIS2"]
scale = value("-fov") / height
ra, dec = value("-ra") * 15, value("-spd") - 90 + 0.2 / 60
lines = {
    "PLTSOLVD": "T", "CRPIX1": (width + 1) / 2, "CRPIX2": (height + 1) / 2,
    "CRVAL1": ra, "CRVAL2": dec, "CD1_1": -scale, "CD1_2": 0, "CD2_1": 0, "CD2_2": -scale,
}
with open(args[args.index("-o") + 1] + ".ini", "w") as f:
    f.write("".join(f"{key}={value}\\n" for key, value in lines.items()))
"""


def install(directory: Path) -> Path:
    """The solver in ``directory`` with a star database's file; returns the executable."""
    executable = directory / "astap_cli"
    executable.write_text(f"#!{sys.executable}\n{SCRIPT}")
    executable.chmod(executable.stat().st_mode | stat.S_IEXEC)
    (directory / "d05_0101.1476").touch()
    return executable


if __name__ == "__main__":
    print(install(Path(sys.argv[1])))
