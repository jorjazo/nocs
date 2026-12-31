"""HTTP and WebSocket API of nocsd."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Annotated

import anyio
from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import ValidationError

from nocs import __version__
from nocs.align.service import PolarAlignmentService
from nocs.api.accessories import accessories_router
from nocs.api.auth import REVOKED, AuthMiddleware, Sockets, auth_router, identity
from nocs.api.calibration import calibration_router
from nocs.api.finder import finder_router
from nocs.api.guiding import guiding_router
from nocs.api.https import HttpsMiddleware
from nocs.api.mount import mount_router
from nocs.api.observers import observer_patch, observer_state
from nocs.api.plan import plan_router
from nocs.api.power import power_router
from nocs.api.schemas import (
    AutofocusRun,
    CameraRoleName,
    CameraSettingsRequest,
    ConnectRequest,
    CoolingRequest,
    DestinationRequest,
    DetectedPort,
    DetectPortRequest,
    Driver,
    EjectRequest,
    ExposeRequest,
    FormatRequest,
    FrameGuiding,
    FrameRecord,
    FrameSaved,
    GpsSiteRequest,
    Health,
    Hello,
    JobStarted,
    LoopRequest,
    NightGroup,
    NightInfo,
    PatchMessage,
    PingMessage,
    SavedFrameTypeName,
    SerialPortInfo,
    ServerMessage,
    SetPropertyRequest,
    SiteCreated,
    SnapshotMessage,
    StateSnapshot,
    TargetRequest,
    TemperatureRecord,
    TemplateRequest,
)
from nocs.api.sequences import sequences_router
from nocs.api.sessions import sessions_router
from nocs.api.sites import sites_router
from nocs.api.sky import sky_router
from nocs.api.solver import align_router, saved_frames_router, solver_router
from nocs.api.stacking import stacking_router
from nocs.api.system import system_router
from nocs.api.targets import targets_router
from nocs.api.timelapse import timelapse_router
from nocs.api.tour import tour_router
from nocs.api.video import video_router
from nocs.api.visit import visit_router
from nocs.api.web import WebFiles
from nocs.auth import AuthStore
from nocs.calibration.flats import FlatsService
from nocs.calibration.groups import GroupMasterService
from nocs.calibration.service import CalibrationService, camera_facts
from nocs.clock import Clock
from nocs.config import Settings
from nocs.devices import Coordinates, DeviceError, FilterWheel, Focuser, Location
from nocs.equipment import (
    Connection,
    DriverRestartError,
    EquipmentBusyError,
    EquipmentService,
    Profile,
    ProfileError,
    ProfileStore,
    Role,
    serial_ports,
)
from nocs.equipment.profiles import FocusSweep
from nocs.filters.service import FilterWheelService
from nocs.filters.wheels import WheelStore
from nocs.finder import FinderService
from nocs.focus.autofocus import AutofocusService
from nocs.focus.calibration import FocuserCalibrationService, Scale
from nocs.focus.focusers import FocuserStore
from nocs.focus.service import FocuserNotReadyError, FocuserService
from nocs.forecast import PROVIDERS, ForecastProvider
from nocs.forecast.service import ForecastService
from nocs.guiding import GuidingService, Settle
from nocs.imaging import (
    FRAME_TYPES,
    CameraNotReadyError,
    CameraSettings,
    CaptureService,
    image_connector,
)
from nocs.imaging.capture import DitherPlan, NothingToSaveError, UploadDirs
from nocs.imaging.pictures import Pictures
from nocs.imaging.worker import ImageWorker
from nocs.indi.drivers import DriverControlError, DriverFifo, load_catalog
from nocs.jobs import JobManager, ResourceBusyError
from nocs.mount.service import MountNotReadyError, MountService
from nocs.plan import PlanService
from nocs.pointing import CenteringService, PointingService, SavedFrames
from nocs.pointing.eyepiece import EyepieceService
from nocs.power.service import (
    PowerCycleError,
    PowerNotReadyError,
    PowerService,
    WeatherService,
)
from nocs.preparation import PreparationService
from nocs.sequence import CheckpointFile, SequenceStore
from nocs.sequence.rig import Parts
from nocs.sequence.service import RESOURCES as SEQUENCE_RESOURCES
from nocs.sequence.service import SequenceService
from nocs.sequence.sky import Place
from nocs.services import watchdog
from nocs.services.gps import GpsService, NoFixError
from nocs.services.indi_bridge import IndiBridge, NotConnectedError
from nocs.services.system import OperationUnavailableError, SystemService
from nocs.services.tailscale import TailscaleService
from nocs.services.timekeeping import TimeKeeper
from nocs.sites import SiteService, SiteStore, known_zones
from nocs.sky import Target as SkyTarget
from nocs.solving import Astap, SolverService
from nocs.stacking.service import LiveStackService
from nocs.state import Patch, Resync, StateStore
from nocs.storage import (
    FocusRun,
    FrameFilter,
    FrameUnavailableError,
    Located,
    NightRow,
    StorageError,
    StorageService,
)
from nocs.storage.environment import EnvironmentLog
from nocs.storage.layout import clean
from nocs.storage.service import DriveBusyError, DriveChangedError, EjectUnavailableError
from nocs.system.client import HelperUnavailableError
from nocs.system.protocol import HelperError
from nocs.targets import TargetCatalog, bundled_catalog, loaded_catalog
from nocs.targets.catalog import separation
from nocs.timelapse import TimelapseService
from nocs.tour import TourService
from nocs.video import VideoService

log = logging.getLogger(__name__)

SEQUENCE_ROLES = [Role(r) for r in SEQUENCE_RESOURCES]

_HELLO_TIMEOUT = 5.0
# A ping after this long without a change: clients take a longer silence for a dead
# connection (web/src/lib/live.svelte.ts).
_KEEPALIVE = 10.0


def create_app(settings: Settings, store: StateStore | None = None) -> FastAPI:
    store = store if store is not None else StateStore()

    async def restart_hung_indiserver() -> None:
        """Where nocs-system can restart services: a hung indiserver gets in the way of
        everything, so it is restarted whatever runs (ADR 0030)."""
        if services.system is not None and services.system.offers("services.restart"):
            await services.system.restart_service("indiserver", force=True)

    bridge = IndiBridge(
        store, settings.indi_host, settings.indi_port, on_hung=restart_hung_indiserver
    )
    fifo = DriverFifo(settings.indi_fifo) if settings.indi_fifo is not None else None
    auth = AuthStore(settings.config_dir / "auth.json")
    sockets = Sockets(store)
    # Created in the lifespan: they publish to the store and spawn tasks on its loop.
    services = _Services()
    tailscale = TailscaleService(
        store,
        lambda op, args, timeout: system().perform(op, args, timeout=timeout),
        https_socket=settings.tailscale_socket,
    )

    def equipment() -> EquipmentService:
        assert services.equipment is not None
        return services.equipment

    def jobs() -> JobManager:
        assert services.jobs is not None
        return services.jobs

    def capture() -> CaptureService:
        assert services.capture is not None
        return services.capture

    def storage() -> StorageService:
        assert services.storage is not None
        return services.storage

    def timelapse() -> TimelapseService:
        assert services.timelapse is not None
        return services.timelapse

    def stacking() -> LiveStackService:
        assert services.stacking is not None
        return services.stacking

    def mount() -> MountService:
        assert services.mount is not None
        return services.mount

    def clock() -> Clock:
        assert services.clock is not None
        return services.clock

    def power() -> PowerService:
        assert services.power is not None
        return services.power

    def focuser() -> FocuserService:
        assert services.focuser is not None
        return services.focuser

    def filter_wheel() -> FilterWheelService:
        assert services.filter_wheel is not None
        return services.filter_wheel

    def ready_focuser() -> Focuser | None:
        try:
            return focuser().focuser()
        except FocuserNotReadyError:
            return None

    def flats() -> FlatsService:
        assert services.flats is not None
        return services.flats

    def guiding() -> GuidingService:
        assert services.guiding is not None
        return services.guiding

    def autofocus() -> AutofocusService:
        assert services.autofocus is not None
        return services.autofocus

    def focus_calibration() -> FocuserCalibrationService:
        assert services.focus_calibration is not None
        return services.focus_calibration

    def system() -> SystemService:
        assert services.system is not None
        return services.system

    def pointing() -> PointingService:
        assert services.pointing is not None
        return services.pointing

    def saved_frames() -> SavedFrames:
        assert services.saved_frames is not None
        return services.saved_frames

    def centering() -> CenteringService:
        assert services.centering is not None
        return services.centering

    def polar() -> PolarAlignmentService:
        assert services.polar is not None
        return services.polar

    def finder() -> FinderService:
        assert services.finder is not None
        return services.finder

    def plan() -> PlanService:
        assert services.plan is not None
        return services.plan

    def pictures() -> Pictures:
        assert services.pictures is not None
        return services.pictures

    def tours() -> TourService:
        assert services.tours is not None
        return services.tours

    def eyepiece() -> EyepieceService:
        assert services.eyepiece is not None
        return services.eyepiece

    def sequences() -> SequenceService:
        assert services.sequences is not None
        return services.sequences

    def sites() -> SiteService:
        assert services.sites is not None
        return services.sites

    def video() -> VideoService:
        assert services.video is not None
        return services.video

    def current_filter() -> str | None:
        """The filter in the beam, for a recording's name in the list."""
        wheel = equipment().ready_device(Role.FILTER_WHEEL)
        if wheel is None or bridge.client is None:
            return None
        try:
            return FilterWheel(bridge.client, wheel).filter
        except (DeviceError, KeyError):
            return None

    class RigRecovery:
        """Bringing a device back for a sequence (ADR 0030)."""

        async def restart_driver(self, role: Role) -> None:
            await equipment().restart_driver(role)

        async def power_cycle(self, role: Role, *, job: str | None = None) -> None:
            await power().power_cycle(role, job=job)

    class Framing:
        """What names and places what the camera has framed, for a sequence's aim."""

        def last_goto(self) -> str | None:
            return storage().target

        def nearest(self, ra: float, dec: float, radius: float) -> str | None:
            return _nearest_object(ra, dec, radius)

        def within(self, name: str, ra: float, dec: float, radius: float) -> bool:
            found = (loaded_catalog() or bundled_catalog()).get(name)
            return found is not None and separation(ra, dec, found.ra, found.dec) <= radius

        def position(self) -> Coordinates | None:
            return _pointing(services.mount)

    def sequence_parts() -> Parts:
        return Parts(
            capture=capture(),
            filters=filter_wheel(),
            focus=autofocus(),
            mount=mount(),
            guiding=guiding(),
            power=power(),
            recovery=RigRecovery(),
            centering=centering(),
            pointing=pointing(),
            flats=services.flats,
            stacking=services.stacking,
            masters=services.masters,
            framing=Framing(),
            videos=services.timelapse,
        )

    def sequence_place() -> Place | None:
        """Where the rig is, for a sequence's sky: the active site and its horizon."""
        site = sites().active
        if site is None:
            return None
        return Place(Location(site.latitude, site.longitude, site.elevation), site.horizon)

    def connect_rig() -> None:
        """After a restart, for a sequence to resume: the profile that was active."""
        active = equipment().active
        if active is not None and equipment().connection is Connection.DISCONNECTED:
            equipment().connect(active)

    def rig_ready() -> bool:
        """The roles a sequence uses that the profile has are ready, and the time is known."""
        profile = equipment().active_profile
        if profile is None:
            return False
        roles = [r for r in SEQUENCE_ROLES if r in profile.devices]
        if any(equipment().ready_device(role) is None for role in roles):
            return False
        return Role.MOUNT not in roles or clock().known

    def site_longitude() -> float | None:
        return sites().longitude()

    def imaging_sweep() -> FocusSweep | None:
        """From the profile as saved: a new sweep needs no reconnection."""
        active = equipment().active
        profile = ProfileStore(settings.config_dir).get(active) if active else None
        return profile.imaging.autofocus if profile and profile.imaging else None

    def imaging_scale() -> Scale | None:
        """The imaging train's focal ratio (as saved) and the main camera's pixel size,
        binned: frames' HFR is in binned pixels."""
        active = equipment().active
        profile = ProfileStore(settings.config_dir).get(active) if active else None
        optics = profile.imaging if profile else None
        pixel = store.get(("cameras", Role.MAIN_CAMERA.value, "sensor", "pixel_size"))
        if optics is None or optics.aperture is None or not isinstance(pixel, int | float):
            return None
        if pixel <= 0:
            return None
        binning = store.get(("cameras", Role.MAIN_CAMERA.value, "binning"))
        factor = binning[0] if isinstance(binning, list) and isinstance(binning[0], int) else 1
        return Scale(
            optics.focal_length * optics.reducer / optics.aperture, float(pixel) * max(1, factor)
        )

    def forecast_provider() -> ForecastProvider | None:
        """The active profile's, as saved (its summary in the state)."""
        active = equipment().active
        value = store.get(("equipment", "profiles", active, "forecast")) if active else None
        return next((p for p in PROVIDERS if p == value), None)

    def solve_exposure() -> float | None:
        """The active profile's, as saved (its summary in the state): no reconnection."""
        active = equipment().active
        value = store.get(("equipment", "profiles", active, "solve_exposure")) if active else None
        return float(value) if isinstance(value, int | float) else None

    async def record_focus_run(run: FocusRun) -> None:
        await anyio.to_thread.run_sync(storage().add_focus_run, run)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        services.clock = Clock(store)
        services.jobs = JobManager(store)
        services.sites = SiteService(
            store,
            SiteStore(settings.config_dir),
            # A go to, a sequence, polar alignment or sky flats work from the site.
            check=lambda: jobs().check_free([Role.MOUNT.value]),
        )
        services.system = SystemService(store, services.jobs, settings.system_socket)
        services.equipment = EquipmentService(
            store,
            ProfileStore(settings.config_dir),
            bridge,
            fifo,
            # A port search never tries the GPS's port (ADR 0048).
            reserved_ports=lambda: services.gps.devices if services.gps is not None else (),
        )
        services.worker = ImageWorker(settings.data_dir / "previews")
        services.worker.start()
        services.storage = StorageService(
            store,
            settings.config_dir,
            settings.data_dir,
            settings.storage_dir or settings.data_dir,
            site_longitude,
            now=services.clock.now,
            helper=services.system,
            busy=services.jobs.active,
        )
        await services.system.refresh()  # so that drives plugged in already get mounted
        await services.storage.start()
        services.capture = CaptureService(
            store,
            services.jobs,
            services.equipment,
            bridge,
            image_connector(settings.indi_host, settings.indi_port),
            services.worker,
            services.storage,
            settings.data_dir,
            _upload_dirs(settings),
            services.clock,
            site=lambda: sites().active,
        )
        services.mount = MountService(
            store,
            services.jobs,
            services.equipment,
            bridge,
            services.clock,
            services.sites,
            # Drivers in a container keep theirs there.
            None if settings.indi_shared_dir else Path.home() / ".indi" / "ParkData.xml",
        )
        services.power = PowerService(store, services.jobs, services.equipment, bridge)
        services.weather = WeatherService(store, services.equipment, bridge)
        services.focuser = FocuserService(
            store, services.jobs, services.equipment, bridge, FocuserStore(settings.config_dir)
        )
        services.autofocus = AutofocusService(
            store,
            services.jobs,
            services.focuser,
            services.capture,
            sweep=imaging_sweep,
            profile=lambda: equipment().active,
            record=record_focus_run,
        )
        services.focus_calibration = FocuserCalibrationService(
            store,
            services.jobs,
            services.focuser,
            services.capture,
            services.autofocus,
            scale=imaging_scale,
            profile=lambda: equipment().active,
        )
        services.environment = EnvironmentLog(store, services.storage, services.clock.now)
        services.environment.start()
        services.filter_wheel = FilterWheelService(
            store, services.jobs, services.equipment, bridge, WheelStore(settings.config_dir)
        )
        services.solver = SolverService(store, Astap.find(settings.astap, settings.astap_db))
        await services.solver.start()
        services.guiding = GuidingService(
            store,
            services.equipment,
            bridge,
            services.jobs,
            services.capture,
            host=settings.phd2_host,
            port=settings.phd2_port,
            settings_file=settings.phd2_settings,
            indi_host=settings.phd2_indi_host or settings.indi_host,
            indi_port=settings.phd2_indi_port or settings.indi_port,
        )
        services.saved_frames = SavedFrames(
            services.jobs,
            services.storage,
            services.worker,
            services.solver,
            settings.data_dir / "sky",
        )
        services.pointing = PointingService(
            store,
            services.jobs,
            services.capture,
            services.solver,
            services.mount,
            services.saved_frames,
            exposure=solve_exposure,
        )
        services.eyepiece = EyepieceService(
            store,
            services.jobs,
            services.pointing,
            services.capture,
            services.mount,
            services.clock,
            settings.config_dir,
            profile=lambda: equipment().active,
            site=lambda: sites().location(),
        )
        services.centering = CenteringService(
            store,
            services.jobs,
            services.pointing,
            services.mount,
            point=services.eyepiece.point,
        )
        services.finder = FinderService(
            store,
            services.jobs,
            services.capture,
            services.mount,
            services.clock,
            point=services.eyepiece.point,
        )
        services.polar = PolarAlignmentService(
            store,
            services.jobs,
            services.pointing,
            services.mount,
            services.clock,
            site=lambda: sites().location(),
            horizon=lambda: sites().horizon(),
        )
        services.preparation = PreparationService(
            store, services.solver, site=lambda: sites().location()
        )
        services.plan = PlanService(store, settings.config_dir, place=sequence_place)
        services.tours = TourService(
            store, settings.config_dir, now=services.clock.now, place=sequence_place
        )
        services.capture.use_guider(services.guiding)
        services.capture.use_pointing(lambda: _pointing(services.mount))
        services.capture.use_namer(_nearest_object)
        services.stacking = LiveStackService(
            store, services.worker, storage, settings.config_dir, settings.data_dir
        )
        await services.stacking.start()
        services.capture.use_stacker(services.stacking)
        services.pictures = Pictures(
            settings.data_dir / "pictures",
            services.worker,
            services.capture.kept,
            lambda: services.stacking,
        )
        await anyio.to_thread.run_sync(services.pictures.clear)
        services.masters = GroupMasterService(store, services.worker, storage, settings.data_dir)
        services.timelapse = TimelapseService(
            store, services.worker, storage, settings.data_dir, now=services.clock.now
        )
        services.flats = FlatsService(
            store,
            services.jobs,
            services.capture,
            filter_wheel,
            ready_focuser,
            services.storage,
            site=lambda: sites().location(),
            mount=mount,
            now=services.clock.now,
        )
        services.video = VideoService(
            store,
            services.jobs,
            lambda: capture().camera(Role.MAIN_CAMERA),
            lambda: capture().release_images(Role.MAIN_CAMERA),
            image_connector(settings.indi_host, settings.indi_port),
            services.storage,
            settings.data_dir,
            to_driver=_shared_path(settings),
            target=lambda: storage().target,
            filter=current_filter,
            now=services.clock.now,
        )
        await services.video.start()
        services.sequences = SequenceService(
            store,
            services.jobs,
            SequenceStore(settings.config_dir),
            CheckpointFile(settings.data_dir / "sequence" / "run.json"),
            services.clock,
            sequence_parts,
            recorder=services.storage,
            profile=lambda: equipment().active,
            place=sequence_place,
            scheduler=services.plan,
            tour=services.tours,
            tour_over=services.tours.clear,
        )
        task = asyncio.create_task(bridge.run(), name="indi-bridge")
        guiding_task = asyncio.create_task(services.guiding.run(), name="phd2")
        stacking_task = asyncio.create_task(services.stacking.run(), name="live-stack")
        timelapse_task = asyncio.create_task(services.timelapse.run(), name="timelapse")
        system_task = asyncio.create_task(services.system.run(), name="nocs-system")
        tailscale_task = asyncio.create_task(tailscale.run(), name="tailscale")
        time_keeper = TimeKeeper(
            services.clock,
            services.jobs,
            services.system,
            memory=settings.data_dir / "clock-set-from-client",
        )
        time_task = asyncio.create_task(time_keeper.run(), name="timekeeping")
        services.gps = GpsService(store, services.sites, settings.gpsd_host, settings.gpsd_port)
        gps_task = asyncio.create_task(services.gps.run(), name="gpsd")
        forecast = ForecastService(
            store,
            settings.data_dir,
            services.clock,
            provider=forecast_provider,
            site=lambda: sites().active,
        )
        forecast_task = asyncio.create_task(forecast.run(), name="forecast")
        # The zones a site may name come partly from the system's tz files: read them
        # once now, in a thread, so a site's validation never waits on the card.
        zones_task = asyncio.create_task(anyio.to_thread.run_sync(known_zones), name="zones")
        preparation_task = asyncio.create_task(services.preparation.run(), name="preparation")
        watchdog_task = asyncio.create_task(watchdog.run(), name="systemd-watchdog")
        recovery_task = asyncio.create_task(
            services.sequences.recover(connect_rig, rig_ready), name="sequence-recovery"
        )
        try:
            yield
        finally:
            # Live stacks are saved first, while the worker holds them and the frame
            # in its hands (if any) finishes: cancelling mid-save left temporary files
            # and a stack saved twice.
            with contextlib.suppress(Exception):
                await stacking().close()
            with contextlib.suppress(Exception):
                await timelapse().close()
            for background in (
                preparation_task,
                stacking_task,
                timelapse_task,
                recovery_task,
                watchdog_task,
                gps_task,
                forecast_task,
                zones_task,
                time_task,
                system_task,
                tailscale_task,
                guiding_task,
            ):
                background.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await background
            services.guiding.close()
            await mount().close()
            power().close()
            services.weather.close()
            await services.environment.close()
            await focuser().close()
            await filter_wheel().close()
            await jobs().close()
            await video().close()
            await capture().close()
            await equipment().close()
            await storage().close()
            await anyio.to_thread.run_sync(services.worker.close)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    calibration_library = CalibrationService(
        storage,
        lambda sequence_id: sequences().get(sequence_id),
        lambda sequence_id, sequence: sequences().put(sequence_id, sequence),
        camera_facts(capture),
        lambda: clock().now(),
        site_longitude,
    )

    app = FastAPI(title="NOCS", version=__version__, lifespan=lifespan)
    app.add_middleware(AuthMiddleware, auth=auth)
    app.add_middleware(
        HttpsMiddleware,
        socket=settings.tailscale_socket,
        https_name=lambda: tailscale.https_name,
    )
    app.include_router(auth_router(auth, sockets, tailscale))
    app.include_router(mount_router(mount, clock, sockets, guiding))
    app.include_router(power_router(power))
    app.include_router(guiding_router(guiding))
    app.include_router(system_router(system, tailscale))
    app.include_router(solver_router(pointing, centering, guiding))
    app.include_router(saved_frames_router(saved_frames))
    app.include_router(align_router(polar))
    app.include_router(finder_router(finder, guiding))
    app.include_router(accessories_router(focuser, filter_wheel, autofocus, focus_calibration))
    app.include_router(sequences_router(sequences))
    app.include_router(sessions_router(storage, lambda: clock().now()))
    app.include_router(calibration_router(lambda: calibration_library, flats))
    app.include_router(sky_router(lambda: sites().active, clock, _catalog_target))
    app.include_router(sites_router(sites))
    app.include_router(targets_router())
    app.include_router(plan_router(plan, sequences))
    app.include_router(
        tour_router(
            tours,
            sequences,
            centering,
            finder,
            mount,
            eyepiece,
            jobs,
            lambda: sites().location(),
        )
    )
    app.include_router(visit_router(pictures, video))
    app.include_router(stacking_router(stacking, storage))
    app.include_router(timelapse_router(timelapse))
    app.include_router(video_router(video, lambda: explore_allowed("Video")))

    @app.get("/api/autofocus/runs")
    async def focus_runs(  # pyright: ignore[reportUnusedFunction]
        before: int | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 20
    ) -> list[AutofocusRun]:
        with _catalog_errors():
            runs = await anyio.to_thread.run_sync(storage().focus_runs, limit, before)
        return [_focus_run(run) for run in runs]

    @app.get("/api/temperatures")
    async def temperatures(  # pyright: ignore[reportUnusedFunction]
        since: datetime | None = None, until: datetime | None = None
    ) -> list[TemperatureRecord]:
        """Samples from ``since`` (default: 12 hours ago) to ``until``, oldest first."""
        start = since or clock().now() - timedelta(hours=12)
        with _catalog_errors():
            samples = await anyio.to_thread.run_sync(
                storage().temperatures, _iso(start), _iso(until) if until else None
            )
        return [TemperatureRecord(**dataclasses.asdict(sample)) for sample in samples]

    @app.get("/api/health")
    async def health() -> Health:  # pyright: ignore[reportUnusedFunction]
        return Health(version=__version__, indi_connected=bridge.client is not None)

    @app.get("/api/state")
    async def state(request: Request) -> StateSnapshot:  # pyright: ignore[reportUnusedFunction]
        owner = identity(request).role == "owner"
        snapshot = store.snapshot()
        return StateSnapshot(
            version=store.version, state=snapshot if owner else observer_state(snapshot)
        )

    @app.post("/api/indi/devices/{device}/properties/{name}", status_code=status.HTTP_202_ACCEPTED)
    async def set_property(  # pyright: ignore[reportUnusedFunction]
        device: str, name: str, request: SetPropertyRequest
    ) -> None:
        try:
            await bridge.set_property(device, name, request.values)
        except NotConnectedError as e:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
        except KeyError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e.args[0])) from e
        except ValueError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e

    @app.get("/api/profiles")
    async def list_profiles() -> dict[str, Profile]:  # pyright: ignore[reportUnusedFunction]
        return equipment().profiles()

    @app.get("/api/profiles/{profile_id}")
    async def get_profile(profile_id: str) -> Profile:  # pyright: ignore[reportUnusedFunction]
        try:
            profile = equipment().profile(profile_id)
        except ProfileError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
        if profile is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no profile {profile_id}")
        return profile

    @app.put("/api/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def put_profile(  # pyright: ignore[reportUnusedFunction]
        profile_id: str, profile: Profile
    ) -> Response:
        try:
            equipment().save_profile(profile_id, profile)
        except ProfileError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.delete("/api/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_profile(profile_id: str) -> Response:  # pyright: ignore[reportUnusedFunction]
        try:
            deleted = equipment().delete_profile(profile_id)
        except ProfileError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
        except EquipmentBusyError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        if not deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no profile {profile_id}")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/api/equipment/connect", status_code=status.HTTP_202_ACCEPTED)
    async def connect(request: ConnectRequest) -> None:  # pyright: ignore[reportUnusedFunction]
        try:
            equipment().connect(request.profile, unpark=True)
        except (KeyError, ProfileError) as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no profile {request.profile}") from e
        except EquipmentBusyError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e

    @app.post("/api/equipment/disconnect", status_code=status.HTTP_202_ACCEPTED)
    async def disconnect() -> None:  # pyright: ignore[reportUnusedFunction]
        await guiding().release()  # PHD2 lets go of the camera and mount first (ADR 0023)
        equipment().disconnect()

    @app.post("/api/equipment/roles/{role}/restart", status_code=status.HTTP_204_NO_CONTENT)
    async def restart_driver(role: Role) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Restart the driver of a device that stopped answering (ADR 0030)."""
        try:
            jobs().check_free([role.value])
            await equipment().restart_driver(role)
        except (ResourceBusyError, DriverRestartError) as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/api/equipment/roles/{role}/power-cycle", status_code=status.HTTP_204_NO_CONTENT)
    async def power_cycle(role: Role) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Cut the power of a device that stopped answering for a few seconds, then
        restart its driver (ADR 0030). Never the mount."""
        try:
            jobs().check_free([role.value])
            await power().power_cycle(role)
        except (ResourceBusyError, PowerCycleError, DriverRestartError) as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        except PowerNotReadyError as e:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
        except (DeviceError, ConnectionError) as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/api/jobs/{job_id}/cancel", status_code=status.HTTP_202_ACCEPTED)
    async def cancel_job(job_id: str) -> None:  # pyright: ignore[reportUnusedFunction]
        try:
            running = jobs().cancel(job_id)
        except KeyError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no job {job_id}") from e
        if not running:
            raise HTTPException(status.HTTP_409_CONFLICT, f"job {job_id} has already finished")

    @app.post("/api/cameras/{role}/settings", status_code=status.HTTP_204_NO_CONTENT)
    async def camera_settings(  # pyright: ignore[reportUnusedFunction]
        role: CameraRoleName, request: CameraSettingsRequest
    ) -> Response:
        settings = CameraSettings(
            exposure=request.exposure,
            gain=request.gain,
            offset=request.offset,
            binning=request.binning,
            crop=request.crop,
            frame_type=FRAME_TYPES[request.frame_type] if request.frame_type else None,
        )
        with _camera_errors():
            await capture().configure(Role(role), settings)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/api/cameras/{role}/cooling", status_code=status.HTTP_204_NO_CONTENT)
    async def camera_cooling(  # pyright: ignore[reportUnusedFunction]
        role: CameraRoleName, request: CoolingRequest
    ) -> Response:
        with _camera_errors():
            await capture().set_cooling(Role(role), request.on, request.target, request.ramp)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    def explore_allowed(view: str = "Explore") -> None:
        """Explore and Video exclude Sequences: no frames of theirs while a sequence
        holds the rig, waits paused or asks the user something."""
        if services.sequences is not None and services.sequences.active:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"a sequence is running: {view} takes no frames until it ends",
            )

    @app.post("/api/cameras/{role}/expose", status_code=status.HTTP_202_ACCEPTED)
    async def camera_expose(  # pyright: ignore[reportUnusedFunction]
        role: CameraRoleName, request: ExposeRequest
    ) -> JobStarted:
        explore_allowed()
        frame_type = FRAME_TYPES[request.frame_type] if request.frame_type else None
        dither = None
        if request.dither is not None:
            settle = request.dither.settle
            dither = DitherPlan(
                request.dither.every,
                request.dither.pixels,
                Settle(settle.pixels, settle.time, settle.timeout),
                request.dither.ra_only,
            )
        with _camera_errors():
            job_id = capture().expose(
                Role(role), request.exposure, frame_type, request.save, request.count, dither
            )
        return JobStarted(job=job_id)

    @app.post("/api/cameras/{role}/loop", status_code=status.HTTP_202_ACCEPTED)
    async def camera_loop(  # pyright: ignore[reportUnusedFunction]
        role: CameraRoleName, request: LoopRequest
    ) -> JobStarted:
        explore_allowed()
        frame_type = FRAME_TYPES[request.frame_type] if request.frame_type else None
        with _camera_errors():
            job_id = capture().loop(Role(role), request.exposure, frame_type)
        return JobStarted(job=job_id)

    @app.post("/api/cameras/{role}/save", status_code=status.HTTP_201_CREATED)
    async def camera_save(role: CameraRoleName) -> FrameSaved:  # pyright: ignore[reportUnusedFunction]
        """Save the frame on screen, the one behind the preview (Explore, ADR 0054)."""
        try:
            saved = await capture().save_shown(Role(role))
        except (NothingToSaveError, StorageError) as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        # Solved before it was saved: its solution goes with it, for the framing chart.
        pointing().keep_saved(saved.id, saved.path, saved.taken)
        return FrameSaved(id=saved.id, path=saved.relative, destination=saved.destination)

    @app.get("/api/previews/{name}")
    async def preview(name: str) -> FileResponse:  # pyright: ignore[reportUnusedFunction]
        path = services.worker.preview_path(name) if services.worker is not None else None
        if path is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such preview")
        # Each preview has a name of its own and never changes; only clients may keep it.
        headers = {"Cache-Control": "private, max-age=31536000, immutable"}
        return FileResponse(path, media_type="image/jpeg", headers=headers)

    @app.put("/api/storage/destination", status_code=status.HTTP_204_NO_CONTENT)
    async def storage_destination(  # pyright: ignore[reportUnusedFunction]
        request: DestinationRequest,
    ) -> Response:
        try:
            await storage().choose(request.destination)
        except StorageError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/api/gps/site")
    async def gps_site(  # pyright: ignore[reportUnusedFunction]
        request: GpsSiteRequest | None = None,
    ) -> SiteCreated:
        """Make the saved site the GPS is at the active one, or else save the GPS's position
        as a new site and make it active (ADR 0038); the mount follows. Returns its id."""
        assert services.gps is not None
        try:
            site_id = services.gps.use_site(request.name if request is not None else "")
        except (NoFixError, ResourceBusyError) as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        return SiteCreated(id=site_id)

    @app.post(
        "/api/storage/destinations/{destination_id}/eject",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def storage_eject(  # pyright: ignore[reportUnusedFunction]
        destination_id: str, request: EjectRequest | None = None
    ) -> Response:
        """Unmount a USB drive and power it off, so it can be unplugged (ADR 0027)."""
        try:
            await storage().eject(destination_id, force=request is not None and request.force)
        except DriveBusyError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        except (EjectUnavailableError, HelperUnavailableError, OperationUnavailableError) as e:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
        except ValueError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
        except HelperError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        except StorageError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/api/storage/drives/{disk}/format", status_code=status.HTTP_204_NO_CONTENT)
    async def storage_format(  # pyright: ignore[reportUnusedFunction]
        disk: str, request: FormatRequest
    ) -> Response:
        """Erase a USB drive (all of it) into one exFAT filesystem and mount it again."""
        try:
            await storage().format(disk, request.label, request.identity, force=request.force)
        except DriveBusyError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        except DriveChangedError as e:  # forcing would not help: look again
            raise HTTPException(status.HTTP_412_PRECONDITION_FAILED, str(e)) from e
        except (EjectUnavailableError, HelperUnavailableError, OperationUnavailableError) as e:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
        except ValueError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
        except HelperError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        except StorageError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.put("/api/storage/target", status_code=status.HTTP_204_NO_CONTENT)
    async def storage_target(request: TargetRequest) -> Response:  # pyright: ignore[reportUnusedFunction]
        try:
            await storage().set_target(request.target)
        except ValueError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.put("/api/storage/template", status_code=status.HTTP_204_NO_CONTENT)
    async def storage_template(  # pyright: ignore[reportUnusedFunction]
        request: TemplateRequest,
    ) -> Response:
        try:
            await storage().set_template(request.template)
        except ValueError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/api/nights")
    async def nights() -> list[NightInfo]:  # pyright: ignore[reportUnusedFunction]
        with _catalog_errors():
            rows = await anyio.to_thread.run_sync(storage().nights)
        return [_night_info(row) for row in rows]

    @app.get("/api/frames")
    async def frames(  # pyright: ignore[reportUnusedFunction]
        night: int | None = None,
        target: str | None = None,
        type: SavedFrameTypeName | None = None,
        filter: str | None = None,
        before: int | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> list[FrameRecord]:
        query = FrameFilter(night, target, type, filter, before, limit)
        with _catalog_errors():
            found = await anyio.to_thread.run_sync(storage().frames, query)
        return [_frame_record(frame) for frame in found]

    @app.get("/api/frames/{frame_id}/file")
    async def frame_file(frame_id: int) -> FileResponse:  # pyright: ignore[reportUnusedFunction]
        with _catalog_errors():
            _, path = await anyio.to_thread.run_sync(storage().frame_file, frame_id)
        # Starlette answers range requests, so interrupted downloads can resume.
        media_type = "video/mp4" if path.suffix == ".mp4" else "application/fits"
        return FileResponse(path, media_type=media_type, filename=path.name)

    @app.get("/api/frames/{frame_id}/video")
    async def frame_video(frame_id: int) -> FileResponse:  # pyright: ignore[reportUnusedFunction]
        """A timelapse's video, to play in the browser rather than download."""
        with _catalog_errors():
            row, path = await anyio.to_thread.run_sync(storage().frame_file, frame_id)
            if row.frame_type != "timelapse":
                raise KeyError(frame_id)
        return FileResponse(
            path, media_type="video/mp4", filename=path.name, content_disposition_type="inline"
        )

    @app.get("/api/nights/{night_id}/zip")
    async def night_zip(  # pyright: ignore[reportUnusedFunction]
        night_id: int,
        target: str | None = None,
        type: SavedFrameTypeName | None = None,
        filter: str | None = None,
        calibration: bool = False,
    ) -> StreamingResponse:
        """``calibration`` adds the darks, flats and bias of other nights that match its
        lights (ADR 0036)."""
        service = storage()
        with _catalog_errors():
            found = await anyio.to_thread.run_sync(service.nights, night_id)
            if not found:
                raise KeyError(night_id)
            query = FrameFilter(night=night_id, target=target, frame_type=type, filter=filter)
            frames = await anyio.to_thread.run_sync(service.frames, query)
            if calibration:
                ids = {f.row.id for f in frames}
                matched = await anyio.to_thread.run_sync(calibration_library.frames, night_id)
                frames += [f for f in matched if f.row.id not in ids]
            size, chunks = await anyio.to_thread.run_sync(service.zip, frames)
        name = "_".join(
            part
            for part in ("NOCS", found[0].night, type, clean(target or ""), clean(filter or ""))
            if part
        )
        headers = {
            "Content-Length": str(size),
            "Content-Disposition": f'attachment; filename="{name}.zip"',
        }
        # A plain iterator: Starlette reads it in a worker thread, off the event loop.
        return StreamingResponse(chunks, media_type="application/zip", headers=headers)

    @app.get("/api/indi/drivers")
    async def drivers() -> list[Driver]:  # pyright: ignore[reportUnusedFunction]
        catalog = await anyio.to_thread.run_sync(load_catalog, settings.indi_drivers_dir)
        return [Driver(**asdict(entry)) for entry in catalog]

    @app.get("/api/indi/drivers/{driver}/devices")
    async def list_driver_devices(driver: str, role: Role) -> list[str]:  # pyright: ignore[reportUnusedFunction]
        """The devices a catalog driver defines that can play ``role`` (a ZWO camera
        driver: one per camera plugged in); a driver that does not run is started for
        the question and stopped after. Empty when it defines none in time."""
        catalog = await anyio.to_thread.run_sync(load_catalog, settings.indi_drivers_dir)
        if not any(entry.driver == driver for entry in catalog):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{driver} is not in the INDI catalog")
        try:
            return await equipment().list_devices(driver, role)
        except ConnectionError as e:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
        except DriverControlError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        except TimeoutError:
            return []

    @app.get("/api/system/serial-ports")
    async def ports() -> list[SerialPortInfo]:  # pyright: ignore[reportUnusedFunction]
        return [SerialPortInfo(path=p.path, device=p.device) for p in serial_ports()]

    @app.post("/api/equipment/detect-port")
    async def detect_port(request: DetectPortRequest) -> DetectedPort:  # pyright: ignore[reportUnusedFunction]
        """Find the serial port a catalog driver's device answers on, trying them one by
        one (ADR 0048); progress is in the state (``equipment.detecting``). A driver that
        does not run is started for the question and stopped after."""
        catalog = await anyio.to_thread.run_sync(load_catalog, settings.indi_drivers_dir)
        if not any(entry.driver == request.driver for entry in catalog):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"{request.driver} is not in the INDI catalog"
            )
        try:
            port = await equipment().detect_port(
                request.driver, request.role, request.device, request.exclude
            )
        except ConnectionError as e:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
        except DriverControlError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        except DeviceError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
        return DetectedPort(port=port)

    @app.websocket("/api/ws")
    async def ws(websocket: WebSocket) -> None:  # pyright: ignore[reportUnusedFunction]
        who = identity(websocket)
        with sockets.track(who) as revoked:
            await websocket.accept()
            hello = Hello()
            try:
                with anyio.move_on_after(_HELLO_TIMEOUT):
                    hello = Hello.model_validate_json(await websocket.receive_text())
            except ValidationError:
                pass
            except WebSocketDisconnect:
                return
            owner = who.role == "owner"
            since = hello.since if hello.epoch == _epoch(store, owner=owner) else None
            await _stream_state(websocket, store, since, revoked, owner=owner)

    if settings.web_dir is not None and settings.web_dir.is_dir():
        app.mount("/", WebFiles(directory=settings.web_dir, html=True), name="web")

    return app


@dataclass
class _Services:
    worker: ImageWorker | None = None
    pictures: Pictures | None = None
    jobs: JobManager | None = None
    equipment: EquipmentService | None = None
    capture: CaptureService | None = None
    storage: StorageService | None = None
    mount: MountService | None = None
    power: PowerService | None = None
    weather: WeatherService | None = None
    clock: Clock | None = None
    focuser: FocuserService | None = None
    filter_wheel: FilterWheelService | None = None
    solver: SolverService | None = None
    pointing: PointingService | None = None
    saved_frames: SavedFrames | None = None
    centering: CenteringService | None = None
    eyepiece: EyepieceService | None = None
    tours: TourService | None = None
    polar: PolarAlignmentService | None = None
    finder: FinderService | None = None
    preparation: PreparationService | None = None
    plan: PlanService | None = None
    autofocus: AutofocusService | None = None
    focus_calibration: FocuserCalibrationService | None = None
    guiding: GuidingService | None = None
    environment: EnvironmentLog | None = None
    system: SystemService | None = None
    sequences: SequenceService | None = None
    flats: FlatsService | None = None
    gps: GpsService | None = None
    sites: SiteService | None = None
    stacking: LiveStackService | None = None
    masters: GroupMasterService | None = None
    timelapse: TimelapseService | None = None
    video: VideoService | None = None


def _iso(time: datetime) -> str:
    """As the catalog keeps times: UTC, to the second (naive times are taken as UTC)."""
    if time.tzinfo is None:
        time = time.replace(tzinfo=UTC)
    return time.astimezone(UTC).isoformat(timespec="seconds")


def _focus_run(run: FocusRun) -> AutofocusRun:
    assert run.id is not None
    fields = dataclasses.asdict(run)
    fields["run"] = json.loads(run.run)
    return AutofocusRun.model_validate(fields)


def _shared_path(settings: Settings) -> Callable[[Path], str]:
    """A path of nocsd's as indiserver's drivers see it (for the SER files they write)."""
    shared, local = settings.indi_shared_dir, settings.indi_shared_dir_local
    if shared is None or local is None:
        return str
    root = local.resolve()

    def to_driver(path: Path) -> str:
        try:
            return str(PurePosixPath(shared) / path.resolve().relative_to(root))
        except ValueError:
            return str(path)

    return to_driver


def _upload_dirs(settings: Settings) -> UploadDirs | None:
    if settings.indi_upload_dir is None:
        return None
    driver = PurePosixPath(settings.indi_upload_dir)
    local = settings.indi_upload_dir_local or Path(settings.indi_upload_dir)
    return UploadDirs(driver, local)


@contextlib.contextmanager
def _camera_errors() -> Generator[None]:
    """Map failures of camera commands to HTTP errors."""
    try:
        yield
    except ResourceBusyError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    except CameraNotReadyError as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
    except ProfileError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
    except (DeviceError, ConnectionError) as e:
        # The device (or indiserver) failed or refused: an upstream error.
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e


@contextlib.contextmanager
def _catalog_errors() -> Generator[None]:
    """Map failures of catalog queries and downloads to HTTP errors."""
    try:
        yield
    except KeyError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"not in the catalog: {e}") from e
    except FileNotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except FrameUnavailableError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    except StorageError as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e


def _night_info(row: NightRow) -> NightInfo:
    groups = [
        NightGroup(
            frame_type=group.frame_type,  # pyright: ignore[reportArgumentType]
            target=group.target,
            filter=group.filter,
            frames=group.frames,
            size=group.size,
            exposure=group.exposure,
        )
        for group in row.groups
    ]
    return NightInfo(
        id=row.id,
        night=row.night,
        site=row.site,
        first_frame=row.first_frame,
        last_frame=row.last_frame,
        # Stacks and videos are made of the others.
        frames=sum(g.frames for g in groups if g.frame_type not in ("stack", "timelapse")),
        size=sum(g.size for g in groups),
        groups=groups,
        zip_url=f"/api/nights/{row.id}/zip",
    )


def _frame_record(frame: Located) -> FrameRecord:
    row = frame.row
    return FrameRecord(
        id=row.id,
        night=row.night,
        target=row.target,
        frame_type=row.frame_type,  # pyright: ignore[reportArgumentType]
        filter=row.filter,
        exposure=row.exposure,
        started=row.started,
        size=row.size,
        path=str(row.path),
        volume=row.volume_label,
        available=frame.path is not None,
        url=f"/api/frames/{row.id}/file",
        image_url=f"/api/frames/{row.id}/image" if row.frame_type == "stack" else None,
        video_url=f"/api/frames/{row.id}/video" if row.frame_type == "timelapse" else None,
        camera=row.camera,
        profile=row.profile,
        gain=row.gain,
        offset=row.offset,
        binning=row.binning,
        temperature=row.temperature,
        width=row.width,
        height=row.height,
        stars=row.stars,
        hfr=row.hfr,
        guiding=(
            FrameGuiding(
                rms_ra=row.guide_rms_ra,
                rms_dec=row.guide_rms_dec,
                rms_total=row.guide_rms_total,
                steps=row.guide_steps,
                lost=row.guide_lost or 0,
            )
            if row.guide_steps is not None
            else None
        ),
    )


def _epoch(store: StateStore, *, owner: bool) -> str:
    """The epoch a client resumes from: observers' patches build on a redacted snapshot
    (ADR 0047), so a client that changed role never resumes on what it held before."""
    return store.epoch if owner else f"{store.epoch}-observer"


async def _stream_state(
    websocket: WebSocket,
    store: StateStore,
    since: int | None,
    revoked: anyio.Event,
    *,
    owner: bool,
) -> None:
    """Send the client what it is missing, then every change as it happens, until revoked.

    Observers get the state without the owner's location and networks (ADR 0047)."""
    subscription = store.subscribe()

    async def send(message: ServerMessage) -> None:
        await websocket.send_text(message.model_dump_json())

    def snapshot() -> SnapshotMessage:
        state = store.snapshot()
        return SnapshotMessage(
            epoch=_epoch(store, owner=owner),
            version=store.version,
            state=state if owner else observer_state(state),
        )

    def patch(item: Patch) -> PatchMessage:
        return PatchMessage.from_patch(item if owner else observer_patch(item))

    async def sender() -> None:
        missed = store.patches_since(since) if since is not None else None
        if missed is None:
            last = store.version
            await send(snapshot())
        else:
            last = since if since is not None else 0
            for item in missed:
                await send(patch(item))
                last = item.version
        while True:
            item: Patch | Resync | None = None
            with anyio.move_on_after(_KEEPALIVE):
                item = await subscription.get()
            if item is None:
                await send(PingMessage())
            elif isinstance(item, Resync):
                last = store.version
                await send(snapshot())
            elif item.version > last:
                await send(patch(item))
                last = item.version

    # Structured with an anyio task group, the concurrency model of the ASGI server
    # itself: cancellation of this handler (shutdown, client gone) then propagates
    # exactly as the server expects, and both halves always stop together.
    try:
        async with anyio.create_task_group() as group:

            async def receiver() -> None:
                # Clients have nothing more to say yet; this only detects disconnection.
                with contextlib.suppress(WebSocketDisconnect):
                    while True:
                        await websocket.receive_text()
                group.cancel_scope.cancel()

            async def watcher() -> None:
                await revoked.wait()
                group.cancel_scope.cancel()

            group.start_soon(sender)
            group.start_soon(receiver)
            group.start_soon(watcher)
    except* WebSocketDisconnect:
        pass  # the client went away while we were sending
    except* Exception as errors:
        log.warning("websocket closed with error: %r", errors.exceptions)
    finally:
        subscription.close()
    if revoked.is_set():
        # The client may be gone already; then there is nobody to tell.
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            await websocket.close(REVOKED, "revoked")


def _catalog_target(name: str) -> SkyTarget | None:
    """A catalog object's position, for the sky's visibility (run off the event loop:
    the first call loads the catalog)."""
    catalog: TargetCatalog = loaded_catalog() or bundled_catalog()
    found = catalog.get(name)
    return SkyTarget(found.ra, found.dec) if found else None


def _nearest_object(ra: float, dec: float, radius: float) -> str | None:
    """The label of the catalog object nearest a J2000 point within ``radius`` degrees
    (blocking: the first use loads the catalog)."""
    found = (loaded_catalog() or bundled_catalog()).nearest(ra, dec, radius)
    return found.label if found is not None else None


def _pointing(mount: MountService | None) -> Coordinates | None:
    """Where the mount points (J2000), if there is a mount that says."""
    if mount is None:
        return None
    try:
        return mount.position()
    except (MountNotReadyError, DeviceError, KeyError):
        return None
