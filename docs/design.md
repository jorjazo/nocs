# NOCS — Product and Architecture Design

Status: draft · Last updated: 2026-10-27

This document describes what NOCS is, who it is for, and how it is built.
It is kept up to date with the code: when behaviour changes, this document
changes with it. (The early [ADRs](adr/) are a frozen archive, not maintained.)

---

## 1. Vision

Dedicated astrophotography appliances proved that most imagers want a rig that
"just works" from a phone: connect, polar align, focus, pick a target, start a
sequence, go to sleep. They also lock users into one vendor's hardware.

The open ecosystem (INDI, KStars/Ekos, PHD2, ASTAP) already supports almost
every device and has every algorithm needed, but is aimed at experts and
desktop screens.

**NOCS brings appliance-level simplicity to the open ecosystem**: a server that
runs on any Linux computer at the telescope, controls any INDI-supported
hardware, and is operated through a beautiful, touch-first web app.

### Goals

1. A first-time user can go from power-on to an unattended imaging session
   using only a phone, guided by the app.
2. The session is owned by the server: clients can connect, disconnect, or
   switch devices without affecting it.
3. Works fully offline in the field. Network access is never required.
4. Hardware-agnostic: anything with an INDI driver can be used.
5. Open source, open formats, no lock-in.

### Non-goals (for now)

- EAA / live stacking.
- Multiple simultaneous imaging rigs on one server (dual rig).
- Observatory automation: roofs, domes, weather safety (see §13).
- Image post-processing beyond what is needed for previews and quality metrics.
- Windows / ASCOM support.

## 2. Target user and UX principles

The primary user is the **appliance user**: someone who wants to image, not to
configure software. Advanced users must be able to reach every relevant
setting, but defaults must be good enough that most never need to.

Principles:

1. **Workflows over devices.** The main navigation follows the night
   (setup → align → focus → frame → sequence → monitor), not the device tree.
2. **Opinionated defaults, visible escape hatches.** Every automatic decision
   can be inspected and overridden under an "advanced" disclosure.
3. **Never lose a night.** Failures (clouds, lost guide star, cable glitch)
   trigger recovery, not aborts. Abort only what is unsafe.
4. **Phone first, one hand, in the dark.** Large touch targets, red night mode,
   no hover-dependent interactions, readable at arm's length.
5. **Tell the user what is happening.** Long operations show progress, current
   step and estimated time; failures explain the cause and the next step.
6. **Everything is observable.** All state is visible from any client; logs and
   session reports are always available.

## 3. System overview

```
┌──────────────── Clients: PWA in any browser (phone / tablet / desktop) ───────────────┐
│  Svelte + TypeScript · touch-first · night mode · i18n (en, es) · no local state       │
└───────────────┬───────────────────────────────┬───────────────────────┬───────────────┘
        REST (commands, config)      WebSocket (state, events)    HTTP (previews, files)
┌───────────────┴───────────────────────────────┴───────────────────────┴───────────────┐
│ nocsd — core daemon (Python, asyncio, unprivileged)                                    │
│                                                                                        │
│  API layer ─── State store (single source of truth, versioned) ─── Event bus           │
│                                                                                        │
│  Workflows: sequencer · autofocus · polar alignment · solve & center · meridian flip   │
│             guiding control · safety                                                   │
│                                                                                        │
│  Imaging pipeline: FITS write · debayer · stretch · preview · star metrics (HFR)       │
│  Storage & catalog: files on disk + SQLite                                             │
│  Equipment: profiles, optical trains, device roles                                     │
│  Device layer: device abstraction ── INDI adapter (async XML protocol client)          │
└──────────┬──────────────────────────────┬─────────────────────────┬───────────────────┘
           │ INDI XML :7624               │ JSON-RPC :4400          │ CLI
┌──────────┴───────────┐        ┌─────────┴─────────┐     ┌─────────┴─────────┐
│ indiserver + drivers │        │ PHD2 (guiding)    │     │ ASTAP (solving)   │
└──────────────────────┘        └───────────────────┘     └───────────────────┘

┌───────────────────────────────────────────────────────────────────────────────────────┐
│ nocs-system — privileged helper: network · storage · time · health · updates · power   │
│ (local API, consumed only by nocsd)                                                    │
└───────────────────────────────────────────────────────────────────────────────────────┘
```

## 4. Components

### 4.1 nocsd (core daemon)

A single Python asyncio process running as an unprivileged `nocs` user. It owns
all session state and is the only component clients talk to.

Internal modules, with dependencies flowing downward only:

| Module | Responsibility |
|---|---|
| `api` | REST endpoints, WebSocket hub, static file serving, auth |
| `workflows` | Long-running jobs: sequencer, autofocus, polar alignment, solve & center, meridian flip |
| `guiding` | PHD2 process lifecycle and JSON-RPC client |
| `solving` | ASTAP invocation, solution parsing, hints from optical train and mount |
| `imaging` | Exposure orchestration, FITS writing, preview generation, star metrics |
| `storage` | File layout, destinations, SQLite catalog of sessions and frames |
| `equipment` | Equipment profiles, optical trains, device role assignment |
| `devices` | Typed device abstraction (Camera, Mount, Focuser, FilterWheel, PowerBox, Weather…) |
| `devices.indi` | INDI adapter: async XML protocol client, property mapping to typed devices |
| `state` | Versioned state store, snapshots and patches, event bus |
| `system` | Client for nocs-system |

The typed device abstraction keeps INDI specifics out of the workflows. It is
the seam where an ASCOM Alpaca or INDIGO adapter could be added later.

### 4.2 nocs-system (privileged helper)

A small separate service with the minimum privileges needed, exposing a local
API (Unix socket) to nocsd only. It wraps OS facilities through D-Bus where
possible:

- **Network:** access point mode (default on first boot), station mode (join
  an existing Wi-Fi network), automatic fallback to AP when the known network is
  lost, a role for each Wi-Fi interface (the Pi's own and USB adapters), Ethernet.
  Via NetworkManager.
- **Storage:** detection, mounting, ejection and formatting of USB drives;
  free-space monitoring. Formatting erases the whole drive into one exFAT
  partition (MBR, GPT above 2 TiB): files of any size, read and written by
  Windows, macOS and Linux. Its frames leave the catalog, and a choice of that
  drive follows it to its new filesystem. nocs-system formats only a USB disk
  whose filesystems are all unmounted or mounted by NOCS, never the disk of `/`, and
  only while it is still the disk the client showed (udev's serial and the size):
  another drive plugged in under the same name is refused.
- **Time and location:** set system clock and site location from the client's
  clock and GPS on connect (the Pi has no network time in the field); gpsd
  support for USB GPS receivers.
- **Health:** CPU temperature, throttling, under-voltage, memory, disk.
- **USB hotplug:** detect known devices (e.g. ZWO cameras) and suggest drivers.
- **Updates, reboot and shutdown.**

### 4.3 Web client (PWA)

- Svelte + TypeScript, built to static files served by nocsd.
- Installable as a PWA on iOS, Android and desktop; no app store needed.
- Holds no authoritative state: it renders the server's state and sends
  commands.
- Red night mode as a first-class theme; i18n from day one (English, Spanish).
- Designed from mockups of the key flows before implementation (see roadmap).

### 4.4 External engines

| Engine | Use | Integration |
|---|---|---|
| `indiserver` + drivers | All device I/O | Managed by nocsd (start/stop drivers per equipment profile); INDI XML protocol over TCP |
| PHD2 | Guiding, dithering, guide calibration | Managed process, JSON-RPC event server on port 4400. PHD2 connects to the guide camera and mount through INDI itself |
| ASTAP | Plate solving | Command-line invocation with hints (RA/Dec from mount, FOV from optical train); blind solve as fallback |

Each engine runs as a separate process, which keeps licenses cleanly separated
and lets a crash be contained and restarted.

## 5. Equipment model

- **Equipment profile:** a named set of devices with their INDI drivers and
  settings (e.g. "AM5 + 2600MC portable", "GEM45 backyard").
- **Optical train:** a light path with its role and optics:
  `telescope (focal length, aperture, reducer) → [filter wheel] → [focuser] → camera`.
  A profile has one **imaging train** and one **guiding train** (guide scope or
  OAG). FOV and pixel scale are derived from the train and feed the solver,
  framing and guiding.
- **Device roles:** a device can serve one role in a profile (main camera,
  guide camera, mount, focuser, filter wheel, power box, weather sensor…).
- **Crop:** the main camera reads out a centred crop of its sensor for every
  exposure NOCS takes (Explore, sequences, the plan, focus, solving, flats and darks):
  the whole sensor, or a common format smaller than it (full frame, APS-C, 4/3, 1″,
  2/3″, 1/2″) sized from the pixel size and fitted to ZWO's rules (width a multiple
  of 8, even height and corner). The profile keeps it; Explore changes it. Lights,
  flats and darks therefore always come at one size, and the field of view (solving,
  framing, the finder) is the crop's. It is set before each exposure only when the
  camera reads something else (the Video view's region, a format change), allowing
  for the driver trimming a binned frame.
Profiles are stored server-side, exportable as files.

- **Site:** latitude, longitude, elevation and horizon. Sites belong to the box,
  not to profiles: it keeps a list of saved sites and one active site (ADR 0038).

## 6. Client–server protocol

Three channels, each used for what it does best:

1. **REST (HTTP + JSON)** for commands and configuration.
   - Short commands return their result directly.
   - Long operations (exposures, autofocus, slews, sequences) create a **job**
     and return its id immediately. Progress and results arrive as events.
2. **WebSocket** for state and events.
   - On connect, the client receives a full **snapshot** of the state with a
     version number.
   - Afterwards it receives incremental **patches**, each with a sequence
     number. On reconnect, the client asks for patches since its last version;
     if they are no longer available, it gets a new snapshot.
   - The server pings after 10 s without a change; a client that hears nothing for
     25 s drops the socket and reconnects, since a connection can die without closing
     (the box's address moved to another Wi-Fi interface, the phone slept).
   - Events (job progress, log messages, alerts) travel on the same channel.
   - One exception: the mount's slew pad has a WebSocket of its own, whose
     messages double as a dead man's switch (ADR 0015).
3. **Plain HTTP** for binary data: preview images, FITS files, logs, session
   reports. The WebSocket only announces that a new resource is available.
   This keeps binary data cacheable and out of the state channel.

The message schema is defined once (Pydantic models) and exported as an
OpenAPI / JSON Schema, from which the TypeScript client types are generated.

The transport is an implementation detail behind the protocol, so a future
remote-access transport (e.g. WebRTC data channels through a relay) is a
contained change.

### Concurrency between clients

Multiple clients may be connected and all see the same state. Jobs **lock** the
resources they use (e.g. a running sequence owns the mount, main camera,
focuser and filter wheel). Commands touching a locked resource are rejected
with an explanation, or offered as "pause the sequence and do it" where it makes
sense.

## 7. Imaging pipeline

1. Exposure via INDI; the image arrives as a FITS blob.
2. FITS written to the storage destination with complete headers (object,
   coordinates, filter, temperature, gain, offset, focuser position, optics,
   site, timestamps).
3. Preview generation in a worker process: debayer (for color cameras),
   downscale, automatic stretch (midtones transfer, as in common screen
   stretches), WebP/JPEG encode.
4. Star metrics with `sep`: star count, median HFR / FWHM, eccentricity. Used
   for autofocus, quality gates and the session report.
5. Catalog entry in SQLite; event to clients.

Budget target on a Raspberry Pi 5: preview available within ~2 s after a 26 MP
frame is downloaded. To be validated early.

## 8. Storage

- **Destinations:** the internal storage (the microSD on the Pi) is supported
  and used when no external drive is mounted; an external USB SSD is preferred
  automatically and recommended for speed and card wear, never required. NOCS
  keeps a free-space reserve so the OS disk never fills up.
- Default layout: `<destination>/NOCS/<night>/Light/<target>/<filter>/`,
  `Flat/<filter>/`, `Dark/`, `Bias/`, with configurable filename templates
  ([ADR 0013](adr/0013-storage-and-catalog.md)).
- SQLite catalog: nights, targets, frames, metrics, events.
- Video recordings (SER) go to `<night>/Video/<target>/` on the same destination,
  written by the driver; they are listed by the Video view, not in the catalog.
- A timelapse's video (MP4) goes to `<night>/Timelapse/<target>/<filter>/` and is in the
  catalog with its night's frames, but is not counted as one of them.
- Access: download through the web app; SMB share for desktop access (later).

## 9. Workflows

### 9.1 Solve and center

Expose → solve with ASTAP using mount position and train FOV as hints → sync
mount → slew to correct → repeat until within tolerance. Blind solve fallback.

A telescope one looks through can be pointed with a camera on a guide scope: the main
camera of its profile. The two never point quite alike, so the owner brings an object to
the middle of the eyepiece (with NOCS's pad or the mount's hand controller), says so, and
NOCS takes a frame and keeps where in it the object is (`eyepiece.json`, a place per
profile, as fractions of the frame). From then on centring, the Moon's disc included, is
to that place instead of the frame's centre, and syncs (a solve and sync by hand too) give
the mount what the eyepiece sees.

### 9.2 Polar alignment

Three-point method: solve at three RA positions, compute the mount axis error,
then live-correct with repeated solves while the user adjusts the altitude and
azimuth knobs. The UI shows the error with a clear "which way to turn" visual.

### 9.3 Autofocus

V-curve sweep around the current position, HFR measured per point, hyperbolic
(or parabolic) fit, move to the minimum with backlash compensation. Quality
checks reject bad runs (clouds, too few stars) and restore the previous
position. Temperature from the EAF / power box sensors is recorded per frame.

### 9.4 Guiding

PHD2 runs as a managed process. NOCS generates/selects the PHD2 profile from
the guiding train, connects equipment, runs calibration when needed, starts and
stops guiding, dithers between frames and monitors guiding RMS. Guiding graphs
are shown in NOCS from PHD2's events.

### 9.5 Sequencer

Model inspired by the most capable existing sequencers: a sequence is a tree
of **containers** and **instructions**, with **conditions** and **triggers**.

- Instructions: slew & center, expose N frames, change filter, autofocus,
  park, warm camera, wait until time/altitude…
- Conditions: loop count, until time, while target above altitude, until dawn.
- Triggers: autofocus on temperature change / filter change / HFR degradation
  / elapsed time; meridian flip; dither every N frames; re-center on drift.
- Recovery policies: lost guide star → pause and retry; clouds (no stars) →
  wait and retry; solve failure → retry, then skip target.

The UI exposes this power through simple templates first: the Sequences view's
groups of frames of what the camera has framed (lights per filter, darks, bias,
flats), which stop and ask the user to ready the rig when the kind of frames
changes. The full tree editor is an advanced view for later.

A group of lights can leave a **delay** between its frames, counted from the end of an
exposure to the start of the next: reading and saving the frame happen within it, and
without one the frames follow each other as fast as they can.

A group of lights can be a **timelapse**: frames of what the camera sees, whatever it is.
They are saved as any light, but not stacked, and nothing in the group solves, centres,
dithers or refocuses between them, nor takes few stars for clouds. The autofocus and
guiding at the start are tried when the sequence asks for them, and the frames go on
without them on a failure (a device that does not answer is recovered first). Guiding
lost later is said in the run's events, and a PHD2 that went away is looked for again
every five minutes.

The mount stays as it is: tracking, or still (then neither the flip nor the minimum
altitude apply). A tracking mount flips in the gap between two frames when the sequence
flips. When it does not, tracking stops at the flip's limit past the meridian to protect
the telescope, guiding ends, and the frames go on where the camera looks, whatever becomes
of the target; those of a timelapse that follows, too. The limit is for a target that
crosses the meridian during the run: one already past it is on the other side of the pier.
It holds in the darks and bias that follow, and stops again a tracking that comes back on
after a restart or a pause. Lights that follow wait for the target to be high enough and go
back to it, or solve what is framed when the mount was still from the start. A timelapse
after flats goes back to what was framed only while that is high enough. Dusk, dawn and
the minimum altitude are the sequence's.

Once a timelapse with two frames or more is over (stopped, cancelled and cut short by a
restart included), `TimelapseService` makes its video in the background, one at a time,
while the run goes on (`timelapse/`). It reads the frames twice: once to measure each one's
stretch, and again to write them with that stretch smoothed along the series, since a
stretch of its own for each frame makes the video flicker. Frames are debayered and reduced
to at most 1920 pixels wide in the worker process and piped to `ffmpeg` (H.264, `nice`), as
OpenCV's own build cannot write H.264, which any phone plays. The bit rate has a ceiling
(25 Mbit/s): a noisy sky would take several times that. The room it needs is checked before
starting. Frames that cannot be read, or of another size than most, are left out, and the
widget says how many it has. The queue is on disk: a restart starts the video over, and one
whose frames are on an unplugged drive waits for it up to a week after it was asked for,
letting the others pass. One that fails, or is cut short three times, stays in the
sequence's widget with the reason until the user tries it again or discards it; the frames
are never touched.

The Plan's targets (in priority, each with lines of lights, over many nights) run
as a sequence too, with a **schedule**: its targets are not in the tree but asked
of the plan as it runs. The first target that is up with frames left runs in a
container built for it (centre, guide, its lines, with the night's triggers);
every 10 minutes and whenever a line ends the schedule looks again, and between
frames goes to a target that now comes first. The plan counts each line's frames
across nights, so editing it while it runs changes what comes next, not the
sequence. A plan the user stops leaves the rig as it is; its end runs only when it
ends by itself.

The nights' lists are for showing the sky to people: targets gone to by hand, a tap
each, kept in `tours.json`. Nothing is chosen by NOCS and no frame is counted. A list that
stacks runs as a sequence too, with the same schedule: it offers the target tapped last,
with a line of frames without an end, and a tap makes the schedule look at once, dropping
the frame in progress. Each target gets a new live stack, which is saved when it is left;
its frames are not, unless the list says so. It does not focus on its own, and what
fails (clouds, a solve, guiding, a device, a setting the camera refuses) is tried again
every 30 s until it works, the target is edited or another one is tapped; frames that
cannot be stored end the list, which says why. Only a meridian flip has a few tries: after them the target is
left for a while, the guard stops the tracking meanwhile, and it still has to flip when it
is taken again. After a restart it goes on only when it was interrupted less than
15 minutes ago: a box switched off at the end of the night does not move the telescope the
next time. Stop is answered once the mount confirms that it stopped, and refused, with the
list still followed, while it does not (unless the mount is not connected any more). A list for the eyepiece runs no sequence: each tap is a go to
and centre (the finder for the Moon), after which nothing holds the mount.

Explore, Sequences, Plan and Video exclude each other: Explore and Video take no
frames while a run is active, and a run does not start while either holds the
main camera. A tap on a night's list ends Explore's loop instead of being refused.

A run's checkpoint that cannot be written (a full card) costs only going on after a
restart: the run says so and goes on.

### 9.7 Video (lucky imaging)

The Moon, the Sun and the planets are taken as video: thousands of frames of a few
milliseconds, of which a stacker on a computer keeps the sharpest. INDI's stream
manager does the heavy part in the driver: it reads the camera as fast as it goes
and records SER files itself, straight into the storage destination
(`<night>/Video/<target>/`), so no frame crosses the INDI connection or nocsd's
event loop. nocsd sets the stream up (exposure, gain, 8 or 16 bits, the region),
turns a few frames a second into linear previews with their histogram, the share
saturated and a sharpness number for focusing by hand, and watches each file grow,
stopping it before a FAT drive's 4 GB limit or a full drive. The sharpness is the
strength of the object's edges where it stands above the sky, after a blur that takes
out each pixel's noise, divided by its brightness and averaged over the last second's
previews: at planetary exposures (a millisecond at high gain) a whole frame's Laplacian
measured only the noise, and moved with exposure and gain rather than focus. A saturated
object changes it, as it changes the edges.

- The region of interest is read out by the camera (`CCD_FRAME`): that is what makes
  the stream fast (the ZWO ASI2600MC Duo on the lab Pi: 125 fps at 640×480, 58 at
  1080p, 11 at full frame). ZWO's SDK reads the whole sensor again after a change of
  format or speed, so the region is set last, right before the stream. Drivers that
  stream the whole sensor anyway get it cut by the stream manager.
- A new exposure, region or depth restarts the stream: ZWO's driver reads the
  exposure only when its stream starts. Gain applies at once.
- ZWO cameras stream with `BandWidth` at 90 and `HighSpeedMode` on (their defaults
  halve the frame rate); the video puts both back when it stops.
- The video format of ZWO, Player One and SVBony cameras (`CCD_VIDEO_FORMAT`) is the
  format of exposures too, and their drivers save it and load it when they connect.
  So the video ends at the camera's full depth (RAW16, or Y16) whatever it found, and
  every exposure sets it when it is another: a video cut short by an unplugged camera
  cannot leave the frames after it in 8 bits. The ASI120 and ASI130, and cameras whose
  driver does not take it, keep theirs.
- The depth offered is what is recorded: RAW8 or RAW16 where the camera has video
  formats, else the sensor's own (the stream manager records frames as read).
- Each recording is listed with its frames, its frame rate from the file's
  timestamps and the frames dropped (what the driver measured minus what the file
  holds): a drive slower than the camera shows there.
- Streaming is a job holding the main camera; a recording also holds the mount, the
  focuser and the wheel. There is no guiding and no autofocus here.
- Previews reach the browser by long polling (`/api/video/frame?after=<n>`), so a
  slow phone gets fewer frames and the state is not flooded.

### 9.6 Safety (foundation for observatories)

A core notion of **safe / unsafe**: an unsafe condition (e.g. user-configured
weather limits from a sensor, end of night) pauses the active sequence and
parks the mount. Observatory devices will plug into this later.

## 10. Security

- **First-run setup** sets an owner passphrase.
- Clients **pair** once with the passphrase and receive a long-lived device
  token (an `HttpOnly` cookie); tokens can be listed and revoked.
- On a tailnet, the owner's devices pair **without the passphrase**: nocsd asks
  tailscaled who a client at a tailnet address is (`tailscale whois`), and pairs it
  when that node belongs to the user who owns the box's node (neither node tagged)
  and the request names the box by its MagicDNS name or tailnet address, which a page
  rebound to the box's address cannot (the short name is refused: a hostile network's
  DNS may own it). A connection from the box itself is not one, and on its port
  nocsd ignores `X-Forwarded-For`. Only once a passphrase is set; other users of the tailnet pair
  with the passphrase. The device is an ordinary paired device,
  listed and revoked like the rest.
- Optional **observer** role, off by default: read-only access without pairing
  for showing the night to others. Observers see only the Visitors view (the
  image, or the Video view's stream at a slower pace, what it is of, how it was
  taken, the night's list when one is followed, the weather) and may download its full-size JPEG, never a FITS. Their state has no site coordinates, Wi-Fi names or tailnet
  (ADR 0047), and the JPEG no location.
- Commands and WebSockets are refused from other origins (CSRF).
- Browsers keep geolocation, the wake lock, sharing files and the clipboard for secure
  contexts: the web app offers them only where it was opened over HTTPS, which today is
  through Tailscale (§11). On the box's own network it does without them, and without
  offline installation, until there is HTTPS on the LAN.
- Over HTTPS the device's cookie is `__Host-nocs_device` (`Secure`), apart from plain
  HTTP's `nocs_device` with the same token: browsers refuse a plain cookie where a
  `Secure` one of its name exists, so one name for both would leave plain HTTP unable
  to pair once HTTPS is off again.
- Authentication exists from the first release because remote access is a
  long-term goal; local-only operation must still be frictionless.

## 11. Networking

- First boot: access point `NOCS-xxxx` with a printed default password; the
  web app is reachable at a fixed address and at `nocs.local` (mDNS).
- Raspberry Pi Imager's customisation (home Wi-Fi, host name, user and SSH key)
  is applied by cloud-init at the first boot only; then cloud-init is turned off,
  and the network and the name are NOCS's.
- Station mode to join home Wi-Fi; Ethernet supported.
- If the station network is lost, fall back to access point automatically.
- Each Wi-Fi interface (the Pi's own, USB adapters) has a role: at most one is the
  station, which joins the known networks (all interfaces share them: they are bound
  to the station's interface), at most one the access point, and the rest are off.
  By default the Pi's own is the station and none is the access point. The fallback
  above is the station's while no interface is the access point, or its adapter is
  unplugged; with an access point of its own, a phone on it stays there while the
  station joins a network, and gets internet through it (NetworkManager's shared
  mode). When neither role's interface is plugged in, the first one there is the
  station, so the box stays reachable.
- A station that stays connected but receives nothing for a minute, not even its
  gateway's answer to a ping, joins its network again: the Pi's Wi-Fi has stalled
  that way with NetworkManager still calling it connected. Wi-Fi power saving is off.
- **Tailscale** for reaching the box from anywhere: the image installs it, and the
  owner joins a tailnet from Rig (nocs-system runs `tailscale login
  --accept-dns=false` and the app shows its sign-in link to the owner who asked,
  never in the state, since whoever opens it first gets the box; the box needs the
  internet then) or leaves it. nocsd reads `tailscale status` itself (no privileges needed), so
  a PC where the owner ran `tailscale up` gets the same pairing. The firewall opens
  Tailscale's UDP port 41641 for direct connections, and TCP 443 on `tailscale0` only.
- **HTTPS on the tailnet** (off until the owner turns it on from Rig, since the box's
  name then goes for good into the public certificate logs): nocs-system gets the
  certificate first (`tailscale cert`, up to two minutes; other operations do not wait
  for it) and then runs `tailscale serve`, with which tailscaled answers port 443 of the
  tailnet, renews the certificate and passes each request to nocsd's Unix socket
  (`/run/nocsd/https.sock`). Only root gets into the socket's directory, so on that
  socket, and nowhere else, nocsd believes `X-Forwarded-For`, `-Host` and `-Proto`:
  pairing without the passphrase works as over plain HTTP. nocs-system serves that path
  only, whatever it is asked. While HTTPS is on (and the tailnet still gives certificates), pages asked for over plain HTTP by the
  box's MagicDNS name redirect to it (temporarily; not the API, nor the other names).
  On a PC the owner runs the `tailscale serve` command Rig shows. The certificate is
  for the name: a renamed box has HTTPS off until it is turned on again.
- Several NOCS boxes may share a network (two rigs at home): the host name and
  its mDNS name are configurable (a nocs-system operation), so each box is
  reachable as e.g. `nocs-west.local`. A pairing belongs to the name the client
  used (ADR 0014).

## 12. Deployment

- **Base OS:** Ubuntu Server LTS (arm64 and amd64), because the official INDI
  PPA provides the complete driver set (including the ZWO and gphoto drivers)
  for it. One base for Raspberry Pi images and PC installs.
- **Raspberry Pi image:** Ubuntu Server for Pi customized with INDI, PHD2,
  ASTAP + star database and NOCS preinstalled. Booting from USB SSD supported.
- **Packages:** `.deb` packages for NOCS components from a project apt
  repository.
- **Development:** a container image (Ubuntu + INDI + simulators + PHD2 +
  ASTAP) so development and CI work on any Linux host without real hardware.

## 13. Future directions

In rough order of expected value:

1. Remote access outside the LAN without Tailscale (a relay), with the same protocol;
   Tailscale covers it today (§11).
2. DSLR support polish (Canon via gphoto).
3. EAA / live stacking.
4. Observatory: roll-off roofs, domes, safety monitors, weather-driven
   automation.
5. Additional device backends (ASCOM Alpaca, INDIGO).
6. Multiple rigs per server; multi-server dashboard.

## 14. Repository layout

Monorepo:

```
server/      Python package `nocs`: nocsd, and nocs-system in `nocs.system` (ADR 0027)
web/         Svelte PWA
packaging/   .deb packaging and Raspberry Pi image build
dev/         Development containers, simulator setups, scripts
docs/        Design, ADRs, roadmap, user documentation
```

## 15. Testing strategy

- **Unit tests** for algorithms (HFR, curve fitting, polar alignment math,
  sequencer logic) with recorded data.
- **Integration tests** against INDI simulators (telescope, CCD with a
  synthetic star field, focuser, filter wheel) in CI.
- **Hardware-in-the-loop** tests in the lab with the reference rig.
- **Field tests** at the end of each phase.

Reference hardware (lab):

| Role | Devices |
|---|---|
| Server | Raspberry Pi 5 8 GB (microSD + USB storage) |
| Mounts | ZWO AM5, ZWO AM7, iOptron GEM45G |
| Main cameras | ZWO (cooled and uncooled); Canon DSLR (later) |
| Guiding | ZWO guide camera on guide scope; OAG (secondary) |
| Focuser | ZWO EAF (with temperature sensor) |
| Filter wheel | ZWO EFW |
| Power / environment | Pegasus Pocket Powerbox Advance Gen2 (with temperature/humidity sensor) |

## 16. Open questions and spikes

- ~~**PHD2 headless**~~ — resolved (2026-10): works under Xvfb with profiles
  generated by nocsd and imported with `phd2 -l`. See
  [spikes/phd2-headless.md](spikes/phd2-headless.md).
- ~~**ASTAP on Pi 5**~~ and ~~**preview performance**~~ — resolved (2026-10):
  ~1.3 s hinted / ~4 s blind solves with D50; 26 MP previews in 0.35–0.7 s. See
  [spikes/pi5-performance.md](spikes/pi5-performance.md).
- **AM5 / AM7 driver behavior** in INDI: meridian flip limits, homing, parking.
- **USB bandwidth** on Pi 5 with main camera + guide camera + EAF + EFW + PPBA.
- ~~**Ubuntu release**~~ — resolved (2026-10): the INDI PPA publishes only for the
  current Ubuntu release, now 26.04 LTS, with third-party drivers bundled in
  `indi-3rdparty-drivers` for amd64 and arm64. NOCS follows the current LTS.
