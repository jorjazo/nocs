// Typed REST client over the generated wire types. Every failure is an
// ApiError: status 0 means the request never reached nocsd.

import type {
  AccessPointRequest,
  ActiveSiteRequest,
  Almanac,
  AuthStatus,
  AutofocusRequest,
  AutofocusRun,
  CameraRoleName,
  CameraSettingsRequest,
  CatalogMatch,
  CatalogObject,
  CatalogSource,
  CenterRequest,
  ClockReport,
  ClockRequest,
  ConnectRequest,
  DetectedPort,
  DetectPortRequest,
  CoolingRequest,
  DitherNowRequest,
  Driver,
  EjectRequest,
  FormatRequest,
  UsbDisk,
  EquatorialGoto,
  ExposeRequest,
  FilterNamesRequest,
  FilterSelectRequest,
  FrameRecord,
  FrameSaved,
  FrameTypeName,
  SavedFrameTypeName,
  StackSaved,
  FocuserBacklashRequest,
  FocusCalibrationRequest,
  FocuserMoveRequest,
  GpsSiteRequest,
  GuideRequest,
  GuideSteps,
  HorizontalGoto,
  MountMoveRequest,
  HostnameRequest,
  JobStarted,
  MapsLink,
  MapsLinkRequest,
  LoopRequest,
  MountSiteRequest,
  NetworkForgetRequest,
  NetworkJoinRequest,
  NetworkRolesRequest,
  NetworkSetupRequest,
  NightInfo,
  ObserverRequest,
  OutputRequest,
  PairedDevice,
  PairRequest,
  EyepieceMarkRequest,
  NightList,
  NightPlan,
  TourGoRequest,
  PolarAlignRequest,
  Profile,
  Role,
  Sequence,
  SequenceEstimate,
  SequencePauseRequest,
  SequenceStopRequest,
  SerialPortInfo,
  SessionReport,
  SessionSummary,
  ShareRequest,
  TailscaleHttpsRequest,
  TailscaleLogin,
  TailscalePairRequest,
  ShutdownRequest,
  Site,
  SiteCreated,
  SkyChart,
  SkyMatch,
  SkyPointing,
  SkyVisibility,
  SolvedFrames,
  SolveRequest,
  TargetRequest,
  Template,
  Group,
  TrackingRequest,
  CalibrationPlan,
  CalibrationReport,
  CalibrationSequence,
  CalibrationSequenceRequest,
  FinderRequest,
  FlatPlan,
  FlatWindows,
  WifiNetwork,
  StackLook,
  StackSwitchRequest,
  VideoRecordRequest,
  VideoRecordStarted,
  VideoSettingsRequest,
} from "./types";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    // Seconds, from Retry-After (throttled passphrase attempts).
    readonly retryAfter: number | null = null,
  ) {
    super(message);
  }

  get network(): boolean {
    return this.status === 0;
  }
}

type Unauthorized = () => void;
let onUnauthorized: Unauthorized = () => {};

// Called on any 401: this device is no longer (or not yet) paired.
export function setUnauthorizedHandler(handler: Unauthorized): void {
  onUnauthorized = handler;
}

// FastAPI puts a string in `detail`, or a list of validation errors.
function detailText(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const messages = detail.map((item: unknown) =>
      typeof item === "object" && item !== null && "msg" in item ? String(item.msg) : String(item),
    );
    return messages.join("; ");
  }
  return fallback;
}

async function request<T>(method: string, url: string, body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url, {
      method,
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    throw new ApiError(0, e instanceof Error ? e.message : String(e));
  }
  if (!response.ok) {
    const payload = (await response.json().catch(() => ({}))) as { detail?: unknown };
    // Not nocsd's own answer (those have a detail), but Tailscale's, over HTTPS: it
    // reaches no nocsd.
    if (response.status >= 502 && response.status <= 504 && payload.detail === undefined) {
      throw new ApiError(0, response.statusText);
    }
    const retry = Number(response.headers.get("Retry-After"));
    const error = new ApiError(
      response.status,
      detailText(payload.detail, response.statusText),
      Number.isFinite(retry) && retry > 0 ? retry : null,
    );
    if (response.status === 401) onUnauthorized();
    throw error;
  }
  if (response.status === 204 || response.headers.get("Content-Length") === "0") {
    return undefined as T;
  }
  const text = await response.text();
  return (text ? JSON.parse(text) : undefined) as T;
}

// -- Authentication (ADR 0014) ------------------------------------------------

export function getAuth(): Promise<AuthStatus> {
  return request("GET", "/api/auth");
}

// Setting up the passphrase also pairs this device.
export function setUp(body: PairRequest): Promise<PairedDevice> {
  return request("POST", "/api/auth/setup", body);
}

export function pair(body: PairRequest): Promise<PairedDevice> {
  return request("POST", "/api/auth/pair", body);
}

// The owner's device on the box's tailnet pairs without the passphrase.
export function pairTailscale(body: TailscalePairRequest): Promise<PairedDevice> {
  return request("POST", "/api/auth/pair/tailscale", body);
}

export function listDevices(): Promise<PairedDevice[]> {
  return request("GET", "/api/auth/devices");
}

export function revokeDevice(id: string): Promise<void> {
  return request("DELETE", `/api/auth/devices/${encodeURIComponent(id)}`);
}

export function setObserver(enabled: boolean): Promise<void> {
  return request("PUT", "/api/auth/observer", { enabled } satisfies ObserverRequest);
}

// -- This computer, through nocs-system (ADR 0027) -----------------------------

// Unmounts a USB drive and powers it off; refused (409) while a frame is being
// saved to it, and while a job runs unless forced.
export function ejectDrive(id: string, force = false): Promise<void> {
  return request("POST", `/api/storage/destinations/${encodeURIComponent(id)}/eject`, {
    force,
  } satisfies EjectRequest);
}

// Erases the whole USB disk into one exFAT filesystem, mounted again. Refused (409)
// while a job runs, unless forced, and while a frame is being saved to it; 412 when
// another drive is plugged in under its name (identity is the one the state showed).
export function formatDrive(disk: UsbDisk, label: string, force = false): Promise<void> {
  return request("POST", `/api/storage/drives/${encodeURIComponent(disk.name)}/format`, {
    label,
    identity: disk.identity,
    force,
  } satisfies FormatRequest);
}

// Refused (409) while a job runs, unless forced.
export function reboot(force = false): Promise<void> {
  return request("POST", "/api/system/reboot", { force } satisfies ShutdownRequest);
}

export function powerOff(force = false): Promise<void> {
  return request("POST", "/api/system/poweroff", { force } satisfies ShutdownRequest);
}

// Restarting indiserver drops every device; refused (409) while a job runs, unless forced.
export function restartService(service: "indiserver" | "phd2", force = false): Promise<void> {
  return request("POST", `/api/system/services/${service}/restart`, { force } satisfies ShutdownRequest);
}

export function setHostname(name: string): Promise<void> {
  return request("PUT", "/api/system/hostname", { name } satisfies HostnameRequest);
}

// -- Sites (ADR 0038) -------------------------------------------------------------

// A new saved site; returns its id.
export async function addSite(site: Site): Promise<string> {
  return (await request<SiteCreated>("POST", "/api/sites", site)).id;
}

// The time zones a site may name (ADR 0052).
export function getSiteZones(): Promise<string[]> {
  return request("GET", "/api/sites/zones");
}

// The long link a Google Maps short link leads to, which only the box can follow:
// 422 for a dead link, 502 when Google cannot be reached (no internet).
export async function expandMapsLink(url: string): Promise<string> {
  return (await request<MapsLink>("POST", "/api/sites/maps-link", { url } satisfies MapsLinkRequest)).url;
}

// The active site only while no job holds the mount (409).
export function putSite(id: string, site: Site): Promise<void> {
  return request("PUT", `/api/sites/${encodeURIComponent(id)}`, site);
}

export function deleteSite(id: string): Promise<void> {
  return request("DELETE", `/api/sites/${encodeURIComponent(id)}`);
}

// Refused (409) while a job holds the mount; the mount follows.
export function activateSite(id: string | null): Promise<void> {
  return request("PUT", "/api/sites/active", { id } satisfies ActiveSiteRequest);
}

// The saved site the GPS is at becomes the active one, or else its position is
// saved as a new site (named `name`) and made active; returns the site's id.
export async function useGpsSite(name = ""): Promise<string> {
  return (await request<SiteCreated>("POST", "/api/gps/site", { name } satisfies GpsSiteRequest)).id;
}

// The box leaves its access point to join in a moment (202): the phone must follow it.
export function joinNetwork(ssid: string, password: string | null): Promise<void> {
  return request("POST", "/api/system/network/join", { ssid, password } satisfies NetworkJoinRequest);
}

// The first run on the appliance: the access point's country and own password, and
// maybe a network to join. Accepted at once (202); the access point then restarts.
export function setUpNetwork(body: NetworkSetupRequest): Promise<void> {
  return request("POST", "/api/system/network/setup", body);
}

// Scans now, a few seconds, strongest first; the access point keeps its clients.
export function scanNetworks(): Promise<WifiNetwork[]> {
  return request("POST", "/api/system/network/scan");
}

export function forgetNetwork(ssid: string): Promise<void> {
  return request("POST", "/api/system/network/forget", { ssid } satisfies NetworkForgetRequest);
}

// Applied at once when the box is an access point: phones on it must join it again.
export function setAccessPoint(body: AccessPointRequest): Promise<void> {
  return request("PUT", "/api/system/network/access-point", body);
}

// Which Wi-Fi interface is the station and which the access point; the others are off.
export function setNetworkRoles(roles: NetworkRolesRequest): Promise<void> {
  return request("PUT", "/api/system/network/roles", roles);
}

// The read-only SMB share of the frames (ADR 0039): on or off, at any time.
export function setShare(on: boolean): Promise<void> {
  return request("PUT", "/api/system/share", { on } satisfies ShareRequest);
}

// Joining a tailnet, or asking again while a sign-in waits: the link where the owner
// signs in. Never in the state: whoever opens it first gets the box.
export function tailscaleLogin(): Promise<TailscaleLogin> {
  return request("POST", "/api/system/tailscale/login");
}

export function tailscaleLogout(): Promise<void> {
  return request("POST", "/api/system/tailscale/logout");
}

// HTTPS on the tailnet: switching it on waits for a certificate, up to two minutes.
export function setTailscaleHttps(on: boolean): Promise<void> {
  return request("PUT", "/api/system/tailscale/https", { on } satisfies TailscaleHttpsRequest);
}

// Updates from apt (ADR 0025): accepted at once (202). Installing restarts nocsd at
// the end; it and going back are refused (409) while a job runs, unless forced.
export function runUpdate(task: "check" | "install" | "rollback", force = false): Promise<void> {
  return request("POST", `/api/system/updates/${task}`, { force } satisfies ShutdownRequest);
}

// A zip for bug reports: versions, the state and the last day of logs.
export const DIAGNOSTICS_URL = "/api/system/diagnostics";

// -- Equipment ----------------------------------------------------------------

export function getProfile(id: string): Promise<Profile> {
  return request("GET", `/api/profiles/${encodeURIComponent(id)}`);
}

export function putProfile(id: string, profile: Profile): Promise<void> {
  return request("PUT", `/api/profiles/${encodeURIComponent(id)}`, profile);
}

export function deleteProfile(id: string): Promise<void> {
  return request("DELETE", `/api/profiles/${encodeURIComponent(id)}`);
}

export function listDrivers(): Promise<Driver[]> {
  return request("GET", "/api/indi/drivers");
}

// The devices a driver defines that can play the role; one that does not run is
// started for the question and stopped after.
export function listDriverDevices(driver: string, role: Role): Promise<string[]> {
  return request("GET", `/api/indi/drivers/${encodeURIComponent(driver)}/devices?role=${role}`);
}

export function listSerialPorts(): Promise<SerialPortInfo[]> {
  return request("GET", "/api/system/serial-ports");
}

/** The serial port a driver's device answers on, found by trying them (ADR 0048). */
export async function detectPort(request_: DetectPortRequest): Promise<string> {
  const found = await request<DetectedPort>("POST", "/api/equipment/detect-port", request_);
  return found.port;
}

export function connectProfile(profile: string): Promise<void> {
  return request("POST", "/api/equipment/connect", { profile } satisfies ConnectRequest);
}

export function disconnectEquipment(): Promise<void> {
  return request("POST", "/api/equipment/disconnect");
}

// Bring back a device that stopped answering (ADR 0030).
export function restartDriver(role: Role): Promise<void> {
  return request("POST", `/api/equipment/roles/${role}/restart`);
}

export function powerCycle(role: Role): Promise<void> {
  return request("POST", `/api/equipment/roles/${role}/power-cycle`);
}

export function setIndiProperty(
  device: string,
  name: string,
  values: Record<string, string | number | boolean>,
): Promise<void> {
  const url = `/api/indi/devices/${encodeURIComponent(device)}/properties/${encodeURIComponent(name)}`;
  return request("POST", url, { values });
}

// -- Focuser and filter wheel --------------------------------------------------

export async function moveFocuser(body: FocuserMoveRequest): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/focuser/move", body);
  return started.job;
}

export function abortFocuser(): Promise<void> {
  return request("POST", "/api/focuser/abort");
}

export function setFocuserBacklash(body: FocuserBacklashRequest): Promise<void> {
  return request("PUT", "/api/focuser/backlash", body);
}

// Measures the focuser's backlash each way and its scale (ADR 0044); what the
// request leaves out comes from the imaging train's sweep.
export async function startFocusCalibration(body: FocusCalibrationRequest): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/focuser/calibrate", body);
  return started.job;
}

// Turns off the driver's own backlash compensation: NOCS takes backlash up itself.
export function disableDriverBacklash(): Promise<void> {
  return request("DELETE", "/api/focuser/driver-backlash");
}

// -- Autofocus (ADR 0021) ---------------------------------------------------------

// What the request leaves out comes from the imaging train's sweep and the
// focuser's backlash.
export async function startAutofocus(body: AutofocusRequest): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/autofocus", body);
  return started.job;
}

// Finished runs, newest first.
export function autofocusRuns(limit = 1): Promise<AutofocusRun[]> {
  return request("GET", `/api/autofocus/runs?limit=${limit}`);
}

export async function selectFilter(body: FilterSelectRequest): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/filter-wheel/select", body);
  return started.job;
}

export function setFilterNames(body: FilterNamesRequest): Promise<void> {
  return request("PUT", "/api/filter-wheel/names", body);
}

// -- Cameras and jobs -----------------------------------------------------------

export function setCameraSettings(role: CameraRoleName, body: CameraSettingsRequest): Promise<void> {
  return request("POST", `/api/cameras/${role}/settings`, body);
}

export function setCooling(role: CameraRoleName, body: CoolingRequest): Promise<void> {
  return request("POST", `/api/cameras/${role}/cooling`, body);
}

// The frame type is the camera's current one; `save` defaults to the server's
// choice (the main camera saves, the guide camera never does). A series of the
// main camera may dither between its frames while PHD2 guides (ADR 0024).
// A frame, or `count` of them, of a camera. Explore takes lights and saves nothing at
// the time (ADR 0054): what is worth keeping is saved afterwards with `saveShown`.
export async function expose(
  role: CameraRoleName,
  exposure: number,
  options: { save?: boolean; count?: number; light?: boolean } = {},
): Promise<string> {
  const body: ExposeRequest = { exposure };
  if (options.save !== undefined) body.save = options.save;
  if (options.count !== undefined && options.count > 1) body.count = options.count;
  if (options.light) body.frame_type = "light";
  const started = await request<JobStarted>("POST", `/api/cameras/${role}/expose`, body);
  return started.job;
}

export async function loop(role: CameraRoleName, exposure: number, light = false): Promise<string> {
  const body: LoopRequest = light ? { exposure, frame_type: "light" } : { exposure };
  const started = await request<JobStarted>("POST", `/api/cameras/${role}/loop`, body);
  return started.job;
}

// Save the frame on screen, the one behind the main camera's preview (ADR 0054).
export function saveShown(): Promise<FrameSaved> {
  return request("POST", "/api/cameras/main_camera/save");
}

export function cancelJob(job: string): Promise<void> {
  return request("POST", `/api/jobs/${job}/cancel`);
}

// -- Guiding with PHD2 (ADR 0022–0024) ---------------------------------------------

export function connectGuiding(): Promise<void> {
  return request("POST", "/api/guiding/connect");
}

export function disconnectGuiding(): Promise<void> {
  return request("POST", "/api/guiding/disconnect");
}

// Ends PHD2's fallback to the guide camera's video stream, which outlives a reconnection.
export function restartGuiding(): Promise<void> {
  return request("POST", "/api/guiding/restart");
}

export function loopGuiding(exposure?: number): Promise<void> {
  return request("POST", "/api/guiding/loop", exposure === undefined ? {} : { exposure });
}

export function setGuidingExposure(exposure: number): Promise<void> {
  return request("PUT", "/api/guiding/exposure", { exposure });
}

// Starting to guide is a job: it ends once PHD2 has settled; guiding goes on.
export async function startGuiding(body: GuideRequest = {}): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/guiding/guide", body);
  return started.job;
}

export function stopGuiding(): Promise<void> {
  return request("POST", "/api/guiding/stop");
}

// Up to `pixels` of the main camera; the job ends once PHD2 has settled.
export async function ditherNow(body: DitherNowRequest): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/guiding/dither", body);
  return started.job;
}

// The guiding run's graph: entries numbered above `after`, oldest first.
export function guideSteps(after = 0): Promise<GuideSteps> {
  return request("GET", `/api/guiding/steps?after=${after}`);
}

// -- Power box (ADR 0017) ------------------------------------------------------

export function setOutput(id: string, change: OutputRequest): Promise<void> {
  return request("PUT", `/api/power/outputs/${encodeURIComponent(id)}`, change);
}

export function setAutoDew(on: boolean): Promise<void> {
  return request("PUT", "/api/power/auto-dew", { on });
}

// -- Mount and clock (ADR 0015) --------------------------------------------------

// This client's clock and time zone, reported whenever it connects: the server
// corrects its own timestamps when the system clock is off, and sets the mount's.
export function reportClock(): Promise<ClockReport> {
  const body: ClockRequest = {
    utc: new Date().toISOString(),
    utc_offset: -new Date().getTimezoneOffset() / 60,
  };
  return request("POST", "/api/clock", body);
}

export async function gotoMount(body: EquatorialGoto | HorizontalGoto): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/mount/goto", body);
  return started.job;
}

export function abortMount(): Promise<void> {
  return request("POST", "/api/mount/abort");
}

export function setTracking(body: TrackingRequest): Promise<void> {
  return request("PUT", "/api/mount/tracking", body);
}

// stopGuiding: stop PHD2 first, else a guiding mount refuses (ADR 0023).
export async function parkMount(stopGuiding = false): Promise<string> {
  const body: MountMoveRequest = { stop_guiding: stopGuiding };
  const started = await request<JobStarted>("POST", "/api/mount/park", body);
  return started.job;
}

export function unparkMount(): Promise<void> {
  return request("POST", "/api/mount/unpark");
}

export async function homeMount(stopGuiding = false): Promise<string> {
  const body: MountMoveRequest = { stop_guiding: stopGuiding };
  const started = await request<JobStarted>("POST", "/api/mount/home", body);
  return started.job;
}

export function sendMountTime(): Promise<void> {
  return request("POST", "/api/mount/time");
}

// Without a site, the active one.
export function sendMountSite(body: MountSiteRequest = {}): Promise<void> {
  return request("PUT", "/api/mount/site", body);
}

// -- Plate solving (ADR 0018) ---------------------------------------------------

// A frame of the main camera, solved; with `sync`, the mount is synced to it.
export async function solve(body: SolveRequest = {}): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/solver/solve", body);
  return started.job;
}

// Syncs the mount to the last solution, if it has not moved since that frame.
export function syncToSolution(): Promise<void> {
  return request("POST", "/api/solver/sync");
}

// Goes to a J2000 target and centres it in the main camera's frame (stage 3.3).
export async function centerOn(body: CenterRequest): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/solver/center", body);
  return started.job;
}

// -- The Sun and the Moon (ADR 0049) -------------------------------------------------

// The owner read the Sun's warning: go to near the Sun until the site's date changes.
export function acknowledgeSun(): Promise<void> {
  return request("POST", "/api/mount/sun-warning");
}

// Finds the Sun or the Moon by its brightness and centres it in the main camera.
export async function findBody(body: FinderRequest): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/finder", body);
  return started.job;
}

// -- Polar alignment (ADR 0034) ----------------------------------------------------

// From where the mount points: three solved frames, then the knobs frame by frame.
export async function startPolarAlign(body: PolarAlignRequest): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/align/polar", body);
  return started.job;
}

// Ends the knobs' phase: back to the start (unless asked not to).
export function finishPolarAlign(): Promise<void> {
  return request("POST", "/api/align/polar/finish");
}

// -- Frames and nights (ADR 0013) -----------------------------------------------------

// The target name for lights, which names their folder; null clears it.
export function setTarget(target: string | null): Promise<void> {
  return request("PUT", "/api/storage/target", { target } satisfies TargetRequest);
}

// Nights with saved frames, newest first.
export function getNights(): Promise<NightInfo[]> {
  return request("GET", "/api/nights");
}

export type FrameQuery = {
  night?: number;
  target?: string;
  type?: SavedFrameTypeName;
  filter?: string;
  // Paging: frames older than this id.
  before?: number;
  limit?: number;
};

// Catalogued frames, newest first.
export function getFrames(query: FrameQuery): Promise<FrameRecord[]> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined) params.set(key, String(value));
  }
  return request("GET", `/api/frames?${params}`);
}

// The owner's solved frames around a J2000 point, for the framing chart (3.7c), and how
// many lights of `target` are still to solve.
export function getSolvedFrames(ra: number, dec: number, radius: number, target?: string): Promise<SolvedFrames> {
  const params = new URLSearchParams({ ra: String(ra), dec: String(dec), radius: String(radius) });
  if (target) params.set("target", target);
  return request("GET", `/api/frames/solved?${params}`);
}

// Solve a saved light for the framing chart; a `solve_saved` job.
export async function solveSavedFrame(id: number): Promise<string> {
  const started = await request<JobStarted>("POST", `/api/frames/${id}/solve`);
  return started.job;
}

// -- Targets (ADR 0019, 0020) ---------------------------------------------------------

export function searchTargets(query: string, limit = 20): Promise<CatalogMatch[]> {
  return request("GET", `/api/targets/search?${new URLSearchParams({ q: query, limit: String(limit) })}`);
}

// Stars and deep-sky objects within `radius` degrees of a J2000 point.
export function getSkyChart(ra: number, dec: number, radius: number, magnitude: number, limit: number): Promise<SkyChart> {
  const params = { ra: String(ra), dec: String(dec), radius: String(radius), magnitude: String(magnitude), limit: String(limit) };
  return request("GET", `/api/targets/chart?${new URLSearchParams(params)}`);
}

export function getTarget(designation: string): Promise<CatalogObject> {
  return request("GET", `/api/targets/objects/${encodeURIComponent(designation)}`);
}

export function getTargetSources(): Promise<CatalogSource[]> {
  return request("GET", "/api/targets/sources");
}

// -- Tonight's sky and target (stages 3.5, 3.6) ------------------------------------------

// The night the server's clock is in, at the active site.
export function getTonight(): Promise<Almanac> {
  return request("GET", "/api/sky/tonight");
}

// What a frame around a J2000 point shows: the Sun, the Moon or a planet, catalog
// objects. `follows`: the body the mount tracks at its rate, there whatever the point.
export function getSkyPointing(
  ra: number,
  dec: number,
  radius: number,
  follows: "sun" | "moon" | null = null,
): Promise<SkyPointing> {
  const params = new URLSearchParams({ ra: String(ra), dec: String(dec), radius: String(radius) });
  if (follows) params.set("follows", follows);
  return request("GET", `/api/sky/pointing?${params}`);
}

// Catalog objects, the Sun and the Moon matching a search that are above the horizon
// at the active site now (Explore's go to, ADR 0054).
export function searchUp(query: string, limit = 10): Promise<SkyMatch[]> {
  return request("GET", `/api/sky/search?${new URLSearchParams({ q: query, limit: String(limit) })}`);
}

// Tonight's altitude curves of targets: catalog ids, "RA,Dec" (J2000 hours, degrees) or
// "body:<name>" for the Moon or a planet.
// `night`: that date's instead.
export function getVisibility(targets: string[], minAltitude?: number, night?: string): Promise<SkyVisibility> {
  const params = new URLSearchParams(targets.map((target) => ["target", target]));
  if (minAltitude !== undefined) params.set("min_altitude", String(minAltitude));
  if (night !== undefined) params.set("date", night);
  return request("GET", `/api/sky/visibility?${params}`);
}

// -- The plan -----------------------------------------------------------------

// Keep the plan; its lines keep the frames they have (the server counts them).
export function savePlan(plan: NightPlan): Promise<void> {
  return request("PUT", "/api/plan", plan);
}

// Forget the frames a target's lines have.
export function resetPlanTarget(id: string): Promise<void> {
  return request("POST", `/api/plan/targets/${encodeURIComponent(id)}/reset`);
}

// Run the plan: a sequence job (paused, resumed and stopped as a sequence).
export async function startPlan(): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/plan/start");
  return started.job;
}

// -- The nights' lists, gone to by hand -----------------------------------------

export function saveTour(list: NightList): Promise<void> {
  return request("PUT", `/api/tours/${encodeURIComponent(list.id)}`, list);
}

export function deleteTour(id: string): Promise<void> {
  return request("DELETE", `/api/tours/${encodeURIComponent(id)}`);
}

// Go to a target of the list now, leaving the one before.
export async function goTour(id: string, target: string): Promise<string> {
  const body: TourGoRequest = { target };
  return (await request<JobStarted>("POST", `/api/tours/${encodeURIComponent(id)}/go`, body)).job;
}

export function stopTour(): Promise<void> {
  return request("POST", "/api/tour/stop");
}

// What is in the middle of the eyepiece now: targets are centred there from then on.
export async function markEyepiece(body: EyepieceMarkRequest): Promise<string> {
  return (await request<JobStarted>("POST", "/api/eyepiece", body)).job;
}

export function forgetEyepiece(): Promise<void> {
  return request("DELETE", "/api/eyepiece");
}

// -- Sequences (ADR 0031) -----------------------------------------------------

export function listSequences(): Promise<Record<string, Sequence>> {
  return request("GET", "/api/sequences");
}

// Builds the sequence from the template and keeps both under `id`.
export function saveTemplate(id: string, template: Template): Promise<void> {
  return request("PUT", `/api/sequences/${encodeURIComponent(id)}/template`, template);
}

export function deleteSequence(id: string): Promise<void> {
  return request("DELETE", `/api/sequences/${encodeURIComponent(id)}`);
}

export function estimateTemplate(template: Template): Promise<SequenceEstimate> {
  return request("POST", "/api/sequences/estimate", template);
}

// The steps a template makes, without keeping them.
export function expandTemplate(template: Template): Promise<Sequence> {
  return request("POST", "/api/sequences/expand", template);
}

export async function startSequence(id: string): Promise<string> {
  const started = await request<JobStarted>("POST", `/api/sequences/${encodeURIComponent(id)}/start`);
  return started.job;
}

export function pauseSequence(body: SequencePauseRequest = {}): Promise<void> {
  return request("POST", "/api/sequence/pause", body);
}

export function resumeSequence(): Promise<void> {
  return request("POST", "/api/sequence/resume");
}

export function stopSequence(body: SequenceStopRequest = {}): Promise<void> {
  return request("POST", "/api/sequence/stop", body);
}

// Runs of sequences, newest first, and their reports (phase 5.15).
export function listSessions(limit = 20): Promise<SessionSummary[]> {
  return request("GET", `/api/sessions?limit=${limit}`);
}

export function sessionReport(id: number): Promise<SessionReport> {
  return request("GET", `/api/sessions/${id}/report`);
}

export function sessionCsvUrl(id: number): string {
  return `/api/sessions/${id}/frames.csv`;
}

// -- Calibration frames (ADR 0036) --------------------------------------------------------

// What matches a night's lights (or a saved sequence's planned ones), and what is missing.
export function getCalibration(query: { night: number } | { sequence: string }): Promise<CalibrationReport> {
  const params = new URLSearchParams(Object.entries(query).map(([k, v]) => [k, String(v)]));
  return request("GET", `/api/calibration?${params}`);
}

// What the "calibration" sequence would take for the chosen groups, not kept.
export function planCalibrationSequence(body: CalibrationSequenceRequest): Promise<CalibrationPlan> {
  return request("POST", "/api/calibration/plan", body);
}

// Groups for the flats, bias and darks a saved sequence's lights still lack.
export function missingCalibration(sequence: string): Promise<Group[]> {
  return request("GET", `/api/calibration/missing?${new URLSearchParams({ sequence })}`);
}

// Keeps the missing darks and bias as the "calibration" sequence, not started.
export function makeCalibrationSequence(body: CalibrationSequenceRequest): Promise<CalibrationSequence> {
  return request("POST", "/api/calibration/sequence", body);
}

export async function startFlats(plan: FlatPlan): Promise<string> {
  const started = await request<JobStarted>("POST", "/api/flats", plan);
  return started.job;
}

export function flatWindows(): Promise<FlatWindows> {
  return request("GET", "/api/flats/window");
}

// -- Live stacking (ADR 0040) ----------------------------------------------------------

export function setStacking(on: boolean): Promise<void> {
  return request("PUT", "/api/stack", { on } satisfies StackSwitchRequest);
}

// A timelapse's video that could not be made: made after all, or forgotten.
export function retryVideo(id: string): Promise<void> {
  return request("POST", `/api/timelapse/${encodeURIComponent(id)}/retry`);
}

export function discardVideo(id: string): Promise<void> {
  return request("DELETE", `/api/timelapse/${encodeURIComponent(id)}`);
}

// The next frame starts a new stack.
export function resetStack(): Promise<void> {
  return request("POST", "/api/stack/reset");
}

// The stack as it is now, as a FITS and a JPEG in the night's Stack/<target>/; it goes on.
export function saveStack(): Promise<StackSaved> {
  return request("POST", "/api/stack/save");
}

// Kept by the server for every client; the current stack is shown with it at once.
export function setStackLook(look: StackLook): Promise<void> {
  return request("PUT", "/api/stack/look", look);
}

// -- Video (lucky imaging) --------------------------------------------------------

// Streaming is a job that holds the main camera until it is stopped.
export async function startVideo(): Promise<string> {
  return (await request<JobStarted>("POST", "/api/video/start")).job;
}

export function stopVideo(): Promise<void> {
  return request("POST", "/api/video/stop");
}

export function setVideoSettings(body: VideoSettingsRequest): Promise<void> {
  return request("PUT", "/api/video/settings", body);
}

export async function recordVideo(body: VideoRecordRequest): Promise<string> {
  return (await request<VideoRecordStarted>("POST", "/api/video/record", body)).id;
}

export function stopRecording(): Promise<void> {
  return request("POST", "/api/video/record/stop");
}

export function deleteRecording(id: string): Promise<void> {
  return request("DELETE", `/api/video/recordings/${encodeURIComponent(id)}`);
}

export function recordingUrl(id: string): string {
  return `/api/video/recordings/${encodeURIComponent(id)}`;
}

// The next preview of the video after frame `after`: null when none came for a
// while (the server answers 204), or when `signal` aborts the wait.
export async function nextVideoFrame(
  after: number,
  signal: AbortSignal,
  path = "/api/video/frame",
): Promise<{ seq: number; image: Blob } | null> {
  let response: Response;
  try {
    response = await fetch(`${path}?after=${after}`, { signal, cache: "no-store" });
  } catch (e) {
    if (signal.aborted) return null;
    throw new ApiError(0, e instanceof Error ? e.message : String(e));
  }
  if (response.status === 204) return null;
  if (!response.ok) {
    if (response.status === 401) onUnauthorized();
    throw new ApiError(response.status, response.statusText);
  }
  return { seq: Number(response.headers.get("X-Frame") ?? after), image: await response.blob() };
}
