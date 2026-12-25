import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "nocs"


def _default_data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "nocs"


class Settings(BaseSettings):
    """nocsd configuration, read from ``NOCS_*`` environment variables."""

    model_config = SettingsConfigDict(env_prefix="NOCS_")

    host: str = "127.0.0.1"
    port: int = 8000
    indi_host: str = "localhost"
    indi_port: int = 7624
    indi_fifo: Path | None = None
    """indiserver's driver FIFO (``indiserver -f``); without it, drivers cannot be started."""
    indi_drivers_dir: Path = Path("/usr/share/indi")
    """Where the INDI driver catalog (``drivers.xml`` and third-party XML files) lives."""
    indi_upload_dir: Path | None = None
    """Where the main camera's driver saves frames itself (UPLOAD_LOCAL), as indiserver
    sees it. Without it, and always for the guide camera, frames arrive as BLOBs (ADR 0012)."""
    indi_upload_dir_local: Path | None = None
    """The same directory as nocsd sees it, when that differs (indiserver in a container)."""
    indi_shared_dir: Path | None = None
    """A directory indiserver sees at another path than nocsd (a container), as it sees it:
    paths below ``indi_shared_dir_local`` reach drivers below it (the Video view's SER
    files). Without both, drivers get nocsd's own paths, as on the box."""
    indi_shared_dir_local: Path | None = None
    astap: Path | None = None
    """The ASTAP command-line solver; by default ``astap_cli`` on the PATH or in /opt/astap."""
    astap_db: Path | None = None
    """ASTAP's star databases; by default next to the solver or in /opt/astap."""
    phd2_host: str = "localhost"
    phd2_port: int = 4400
    """PHD2's JSON-RPC event server (ADR 0022)."""
    phd2_settings: Path | None = None
    """The settings file PHD2's service imports at start. nocsd writes it from the active
    profile; without it, nocsd uses PHD2 as the user set it up."""
    phd2_indi_host: str | None = None
    """indiserver as PHD2 reaches it, when that differs from ``indi_host`` (containers)."""
    phd2_indi_port: int | None = None
    gpsd_host: str = "localhost"
    gpsd_port: int = 2947
    """gpsd, for a USB GPS's position (ADR 0029); without it, the GPS is simply absent."""
    system_socket: Path = Path("/run/nocs-system/socket")
    """nocs-system's socket (ADR 0027); without it, NOCS cannot reboot the box or rename it."""
    tailscale_socket: Path | None = None
    """Where nocsd also listens, for Tailscale to bring it requests over HTTPS
    (``tailscale serve``); in a directory of nocsd's own, so that only root connects.
    Without it, NOCS offers no HTTPS."""
    config_dir: Path = Field(default_factory=_default_config_dir)
    data_dir: Path = Field(default_factory=_default_data_dir)
    """The server's own data: frame catalog, previews, frames on their way."""
    storage_dir: Path | None = None
    """The internal storage destination (ADR 0013); defaults to the data directory."""
    web_dir: Path | None = None
    android_apk: Path | None = None
    """The Android app the box offers its owner's phone (``GET /api/android.apk``)."""
    log_level: str = "info"
