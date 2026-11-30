"""Reboot, power off, rename and network the box through nocs-system (ADR 0027,
ADR 0028), share its frames (ADR 0039), put it on a tailnet; diagnostics."""

from __future__ import annotations

import contextlib
import socket
from collections.abc import Callable, Generator
from typing import Literal

from fastapi import APIRouter, HTTPException, Response, status

from nocs.api.schemas import (
    AccessPointRequest,
    HostnameRequest,
    NetworkForgetRequest,
    NetworkJoinRequest,
    NetworkRolesRequest,
    NetworkSetupRequest,
    ShareRequest,
    ShutdownRequest,
    TailscaleHttpsRequest,
    TailscaleLogin,
    WifiNetwork,
)
from nocs.services.system import OperationUnavailableError, SystemBusyError, SystemService
from nocs.services.tailscale import TailscaleService
from nocs.system.client import HelperUnavailableError
from nocs.system.network import check_password, check_ssid
from nocs.system.protocol import HelperError, validate_hostname


def system_router(system: Callable[[], SystemService], tailscale: TailscaleService) -> APIRouter:
    router = APIRouter(prefix="/api/system")

    @router.post("/reboot", status_code=status.HTTP_204_NO_CONTENT)
    async def reboot(request: ShutdownRequest | None = None) -> Response:  # pyright: ignore[reportUnusedFunction]
        with _system_errors():
            await system().reboot(force=request is not None and request.force)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/poweroff", status_code=status.HTTP_204_NO_CONTENT)
    async def power_off(request: ShutdownRequest | None = None) -> Response:  # pyright: ignore[reportUnusedFunction]
        with _system_errors():
            await system().power_off(force=request is not None and request.force)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/services/{service}/restart", status_code=status.HTTP_204_NO_CONTENT)
    async def restart_service(  # pyright: ignore[reportUnusedFunction]
        service: Literal["indiserver", "phd2"], request: ShutdownRequest | None = None
    ) -> Response:
        """Restart indiserver (every device reconnects) or PHD2 (ADR 0030)."""
        with _system_errors():
            await system().restart_service(service, force=request is not None and request.force)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # -- updates (ADR 0025) -----------------------------------------------------

    @router.post("/updates/{task}", status_code=status.HTTP_202_ACCEPTED)
    async def update(  # pyright: ignore[reportUnusedFunction]
        task: Literal["check", "install", "rollback"], request: ShutdownRequest | None = None
    ) -> Response:
        """Check, install (nocsd restarts at the end) or go back to the previous NOCS."""
        with _system_errors():
            await system().update(task, force=request is not None and request.force)
        return Response(status_code=status.HTTP_202_ACCEPTED)

    # -- network (ADR 0028) -----------------------------------------------------

    @router.post("/network/join", status_code=status.HTTP_202_ACCEPTED)
    async def network_join(request: NetworkJoinRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        args: dict[str, object] = {"ssid": request.ssid}
        if request.password is not None:
            args["password"] = request.password
        with _system_errors():
            await system().network("network.join", args)
        return Response(status_code=status.HTTP_202_ACCEPTED)

    @router.post("/network/setup", status_code=status.HTTP_202_ACCEPTED)
    async def network_setup(request: NetworkSetupRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        """The first run: the box's name, the country and password of the access point,
        then maybe a network. All of it is checked first, so that a mistake changes
        nothing; the name goes first, so that the access point restarts under it."""
        with _system_errors():
            name = _check_setup(request)
            if name is not None and name != socket.gethostname():
                await system().set_hostname(name)
            await system().network(
                "network.access_point",
                {"country": request.country, "password": request.password},
            )
            if request.join is not None:
                args: dict[str, object] = {"ssid": request.join.ssid}
                if request.join.password is not None:
                    args["password"] = request.join.password
                await system().network("network.join", args)
        return Response(status_code=status.HTTP_202_ACCEPTED)

    @router.post("/network/scan")
    async def network_scan() -> list[WifiNetwork]:  # pyright: ignore[reportUnusedFunction]
        """Scan for the Wi-Fi networks in range now, strongest first; the access point
        keeps its clients. Only when the owner asks: a few seconds."""
        with _system_errors():
            networks = await system().scan_networks()
        return [WifiNetwork.model_validate(n) for n in networks]

    @router.post("/network/forget", status_code=status.HTTP_204_NO_CONTENT)
    async def network_forget(request: NetworkForgetRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        with _system_errors():
            await system().network("network.forget", {"ssid": request.ssid})
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.put("/network/access-point", status_code=status.HTTP_204_NO_CONTENT)
    async def network_access_point(request: AccessPointRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        args = {k: v for k, v in request.model_dump().items() if v is not None}
        if not args:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "nothing to change")
        with _system_errors():
            await system().network("network.access_point", args)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.put("/network/roles", status_code=status.HTTP_204_NO_CONTENT)
    async def network_roles(request: NetworkRolesRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Which Wi-Fi interface is the station and which the access point; the others
        are off. Applied in a moment: a phone on an access point that moves must follow
        it."""
        with _system_errors():
            await system().network("network.roles", {"station": request.station, "ap": request.ap})
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # -- SMB share (ADR 0039) ----------------------------------------------------

    @router.put("/share", status_code=status.HTTP_204_NO_CONTENT)
    async def share(request: ShareRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Switch the read-only SMB share of the frames on or off."""
        with _system_errors():
            await system().share(request.on)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # -- Tailscale ----------------------------------------------------------------

    @router.post("/tailscale/login")
    async def tailscale_login() -> TailscaleLogin:  # pyright: ignore[reportUnusedFunction]
        """Start joining a tailnet, or ask again while a sign-in waits: the link where
        the owner signs in (up to 20 s; the box needs the internet)."""
        with _system_errors():
            return TailscaleLogin(auth_url=await tailscale.login())

    @router.post("/tailscale/logout", status_code=status.HTTP_204_NO_CONTENT)
    async def tailscale_logout() -> Response:  # pyright: ignore[reportUnusedFunction]
        """Take the box off its tailnet."""
        with _system_errors():
            await tailscale.logout()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.put("/tailscale/https", status_code=status.HTTP_204_NO_CONTENT)
    async def tailscale_https(request: TailscaleHttpsRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Answer HTTPS on the tailnet, or stop. The first time waits for a certificate
        (up to two minutes), and publishes the box's name in the public certificate logs."""
        with _system_errors():
            await tailscale.set_https(request.on)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/diagnostics")
    async def diagnostics() -> Response:  # pyright: ignore[reportUnusedFunction]
        """A zip with versions, the state and the last day of the services' logs."""
        name, data = await system().diagnostics()
        headers = {"Content-Disposition": f'attachment; filename="{name}"'}
        return Response(data, media_type="application/zip", headers=headers)

    @router.put("/hostname", status_code=status.HTTP_204_NO_CONTENT)
    async def set_hostname(request: HostnameRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        with _system_errors():
            await system().set_hostname(request.name)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router


def _check_setup(request: NetworkSetupRequest) -> str | None:
    """What nocs-system would refuse, refused before the first step is applied; the new
    host name as it will be stored."""
    try:
        check_password(request.password)
        if request.join is not None:
            check_ssid(request.join.ssid)
            if request.join.password is not None:
                check_password(request.join.password)
        return None if request.hostname is None else validate_hostname(request.hostname)
    except HelperError as e:
        raise ValueError(str(e)) from e


@contextlib.contextmanager
def _system_errors() -> Generator[None]:
    try:
        yield
    except SystemBusyError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    except (OperationUnavailableError, HelperUnavailableError) as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
    except HelperError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
