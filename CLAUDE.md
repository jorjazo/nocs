# NOCS — notes for Claude

NOCS is a web-first control system for astrophotography rigs on top of INDI.
[docs/design.md](docs/design.md) says how it works, [docs/ux.md](docs/ux.md) how the
UI looks and behaves, [docs/roadmap/](docs/roadmap/) what is still to do, and
[docs/spikes/](docs/spikes/) holds measured facts (PHD2 headless, Pi 5 performance,
a whole night on the Pi). Read what the task needs. These documents describe the
product; they do not bind the maintainer.

## How the maintainer wants to work

NOCS has just started: the maintainer is its only developer and its only user.
Until they say otherwise, the priority is to move fast, without bureaucracy,
towards a product attractive enough to catch someone's attention. More formal
ways of working (decision records, staged plans, approvals, stability) come when
other people join; the maintainer will say when.

- Talk in **Spanish**. Code, comments, docs and commit messages in **English**.
- **What the maintainer asks for is the requirement.** Nothing in the repo
  (design.md, ux.md, the roadmap, old ADRs, comments) is a reason to refuse,
  shrink or postpone it. If a request conflicts with how things work today, say
  in a sentence or two what concretely changes or breaks (behaviour, code, data)
  so they can decide; then do what they decide, and update the docs that
  describe the old behaviour as part of the same work.
- **Answer from the code and the docs yourself.** Never reply "that is defined in
  X": give the answer, and the file only if it helps.
- **Two ways of working, and nothing in between:**
  1. **Talking a requirement through.** The maintainer explains what they want;
     you raise only what is genuinely open: ambiguities, conflicts with what
     exists, risks, choices that are really theirs. Be brief and concrete. Do
     not propose plans, phases, stages, PR splits or timelines they did not ask
     for, and do not ask about things with a sensible default: pick it and say so.
  2. **Autonomous.** Once you agree and they say go (`/autonomo`, "dale",
     "hazlo", …), work to the end without coming back: implement, test, commit,
     push, open the PR, get CI green and address review, leaving it ready to
     merge. **The maintainer merges by default**; merge yourself (squash) only
     when they explicitly say so for that work. No pauses between steps, no
     approval gates, no "one PR per phase": how many PRs, and in what order, is
     your call (stack them on each other's branches when they depend on one
     another). Decide what you reasonably can, note it, and
     keep going. Stop only for what is irreversible or risky outside the repo
     (deleting data, release tags, publishing packages, paid services, moving
     the real rig) or for a contradiction in the agreement that changes the
     result. Finish with a short report: what was done, problems found and how
     you got past them, decisions you took (and the alternative), and what the
     maintainer may want to adjust.
- Outside autonomous work, **commit and push only when asked.** Commits are
  signed off (`git commit -s`, DCO) and end with the Co-Authored-By line. After
  a push, check that CI passes **without blocking on it**: watch the run in the
  background (`gh run watch <id> --exit-status` as a background command), keep
  working on the next step meanwhile, and fix a failure when the notification
  arrives. The same goes for long local test runs.
- **No process documents.** Do not write ADRs, phase plans or stage plans unless
  asked. When behaviour changes, update design.md, ux.md, the user docs or the
  roadmap in the same change where they describe it; that is not a separate step.
- **The ADRs in `docs/adr/` are a frozen archive** from the project's first weeks:
  background on why some code is the way it is, nothing more. Do not write new
  ones, do not keep them up to date, do not cite them to the maintainer (as a
  source or as a constraint), and do not add ADR references to code or docs.
  Where an ADR disagrees with the code or with the maintainer, the ADR is simply
  out of date.
- **Backward compatibility does not matter before v1.0.0.** While the maintainer
  is the only user, profiles, settings, state, the API, files on disk and
  rollbacks may change freely: no migrations, shims, fallbacks or deprecation
  paths for older versions. Only from v1.0.0 on does a change that is not
  backward compatible require a major version release.

## Layout

```
server/   Python package `nocs` (nocsd): indi/ (protocol + async client, driver
          FIFO + catalog), devices/ (typed facades), equipment/ (profiles,
          roles, connect service), imaging/ (capture, preview worker),
          storage/ (destinations, layout, FITS headers, SQLite catalog),
          mount/, focus/, filters/ (services by role; filter names per wheel),
          guiding/ (PHD2: service, settings it imports, JSON-RPC client,
          guide steps and RMS),
          solving/ (ASTAP, fields of view), pointing/ (solve and sync, centre, the eyepiece's place),
          align/ (polar alignment: axis from three solves, knobs),
          finder/ (the Sun and the Moon found and centred by brightness),
          video/ (the Video view: the stream, linear previews, SER recordings),
          sky/ (a night's almanac at the site, targets' visibility, the planets),
          sites/ (the saved sites and the box's active one),
          preparation/ (what blocks each step of Tonight's checklist),
          targets/ (bundled OpenNGC catalog and its search; Tycho-2
          stars for the framing chart),
          plan/ (the plan's targets and lines, run as a sequence whose
          schedule asks it for the first target up),
          tour/ (the nights' lists, gone through by hand in front of people),
          timelapse/ (a timelapse group's video, made with ffmpeg in the background),
          system/ (nocs-system, the root helper: stdlib + anyio only),
          state/ (versioned store), services/ (indi_bridge), api/ (FastAPI
          REST + WebSocket, schemas, schema export)
web/      Svelte 5 + TypeScript PWA: styles/ (tokens), lib/ (api, live state,
          auth, router, i18n/ with en.ts as the source, prefs), components/,
          screens/ (rig/ holds Rig's sections; dev/ is the old INDI property browser at #/dev)
dev/      compose.yaml (INDI simulators + GSC catalog + driver FIFO in dev/.run,
          headless PHD2), astap/ (solver install), profiles/ (simulator rig),
          catalog/ (builds the bundled target catalog),
          tools/ (indi_record, phd2_record, fake_ppba; soak/: a long simulated night),
          bench/, spikes/, pi/ (lab Pi flashing and setup)
packaging/ deb/ (the nocs .deb: build.sh, test.sh), image/ (the Pi 5 image, arm64 only)
docs/     design, ux, roadmap/ (v0.1.md with its phase plans in v0.1/; v1.0.md),
          adr/ (frozen archive, see above), spikes/, user/
```

## Commands

```sh
docker compose -f dev/compose.yaml up -d --build  # INDI simulators :7624, PHD2 :4400
cd server && uv sync
uv run ruff check . && uv run ruff format --check . && uv run pyright   # strict
dev/astap/install.sh  # ASTAP + D05 in dev/.astap (slow download)
# ffmpeg (apt) makes the timelapse videos; its test is skipped without it
NOCS_TEST_INDI=localhost:7624 NOCS_TEST_INDI_FIFO=../dev/.run/fifo \
  NOCS_TEST_INDI_CONTAINER=dev-indi-1 NOCS_TEST_INDI_UPLOADS=../dev/.run/uploads NOCS_TEST_ASTAP=../dev/.astap/astap_cli \
  NOCS_TEST_PHD2=localhost:4400 NOCS_TEST_PHD2_SETTINGS=../dev/.run/phd2.phd uv run pytest
# real night frames for the solver: NOCS_TEST_FRAMES=<dir of FITS lights>, with D50
# (NOCS_TEST_ASTAP_DB=<dir>): D05 fails dense Milky Way fields
cd web && pnpm install && pnpm check && pnpm test && pnpm build
pnpm gen:types        # after changing server/src/nocs/api/schemas.py (CI checks)
NOCS_WEB_DIR=web/dist NOCS_INDI_FIFO=dev/.run/fifo NOCS_INDI_DRIVERS_DIR=dev/.run/drivers \
  NOCS_INDI_UPLOAD_DIR=/run/indi/uploads NOCS_INDI_UPLOAD_DIR_LOCAL=dev/.run/uploads \
  NOCS_PHD2_SETTINGS=dev/.run/phd2.phd NOCS_PHD2_INDI_HOST=indi \
  NOCS_INDI_SHARED_DIR=/run/indi NOCS_INDI_SHARED_DIR_LOCAL=dev/.run NOCS_STORAGE_DIR=dev/.run/storage \
  uv run --project server nocsd               # http://127.0.0.1:8000
# (the shared dir and storage below it: Video's SER files are written by the driver)
# profiles live in ~/.config/nocs/profiles/ (NOCS_CONFIG_DIR); dev/profiles/ has the simulators,
# and dev/sites.json an example site (copy it to ~/.config/nocs/sites.json)
# the first visit sets the owner passphrase and pairs that browser;
# rm ~/.config/nocs/auth.json and restart nocsd to start over. From a shell:
curl -c jar -H 'Content-Type: application/json' -d '{"passphrase": "…", "name": "curl"}' \
  localhost:8000/api/auth/pair && curl -b jar localhost:8000/api/state
```

```sh
packaging/deb/build.sh && packaging/deb/test.sh packaging/out/nocs_*_amd64.deb  # .deb, installed with systemd
packaging/release.sh 0.2.0rc1  # the maintainer's: tag main (X.Y.Z or X.Y.0rcN) after a version bump PR
```

CI runs all of the above (INDI simulators included) on every push to `main`; the
packages workflow builds and installs the .deb on amd64 and arm64 (on `main` and tags,
not on pull requests). Pushes that change
only `docs/` or `*.md` run neither, and a newer push cancels CI's run in progress.
CI pulls the simulators' and PHD2's images from GHCR (`ghcr.io/jorjazo/nocs-dev-indi`,
`-phd2`). The dev-images workflow builds them from the PPAs on Mondays
without the cache, and on pushes to `main` that change `dev/indi`/`dev/phd2`. A new
INDI therefore shows up in CI after Monday's build. CI builds an image from the PPAs
only when a pull request or push changes its directory, or when the pull fails. A
manual run of dev-images from any branch moves `latest` too. pytest fails a test
after 10 minutes and CI prints the 30 slowest.

CI runs unit tests (`pytest -m "not indi" -n auto`, no simulators) apart from the
integration tests, which run one at a time on runners of their own. Integration
tests marked `slow` (more than ~5 s in CI, or a module whose tests depend on each
other's state) run only on pushes to `main`, so a pull request's CI takes 2–3
minutes: mark a new integration test `slow` when CI's durations show it past that.

## Conventions and decisions to respect

- **pyright strict** and ruff are mandatory; no `Any` leaking from libraries
  without a narrow `pyright: ignore` and a reason.
- **State goes through `StateStore`**; clients get snapshot + patches with an
  epoch. Document new state in `api/schemas.py` (tests validate the live state
  against it) and regenerate the TS types.
- **Every `/api` endpoint needs the paired owner** unless it is listed as public
  or for observers in `api/auth.py`; never put secrets in the state,
  which observers see. A new state field that tells where the box is or a network
  name needs a rule in `api/observers.py`. API tests pair their client
  with `pair_owner(client)` (`tests/owner.py`).
- **Device code goes through `nocs.devices` facades**, not raw INDI properties.
  Commands complete on the driver's `Ok` and fail on `Alert`.
- **Concurrency in the API uses anyio** (task groups, `move_on_after`), the ASGI
  server's own model: mixing asyncio TaskGroups with it lost cancellations and
  caused flaky WebSocket tests.
- **Imaging pipeline** (from the Pi 5 spike): JPEG previews (not WebP), OpenCV
  for debayer and downscale, star metrics (`sep`) in a worker process, never on
  the event loop. ASTAP downsampling must be chosen from star size, not `-z 0`.
  Frames arrive by `UPLOAD_LOCAL` when indiserver shares the filesystem (a BLOB
  costs ~0.3 s of the Pi's CPU per 26 MP frame; the client parses large ones in a
  thread, but under the GIL), are analysed in one spawned worker process, and
  OpenCV calls an RGGB sensor "BG".
- **Nothing that can wait on the microSD runs on the event loop**: file operations
  go to a thread, and log records are written by one (`nocs.logs`). uvicorn raises
  SIGTERM again after its shutdown; nocsd's own handler makes that a normal exit,
  so the log thread and multiprocessing's exit handlers still run.
- **The state's INDI mirror** (`indi.devices`) is for people: a property's
  updates reach it at most once a second. Services use the device
  facades; a test reading the mirror right after an action must wait for it.
- **Python runtime:** nocsd should run on a uv-managed Python (3.12/3.13), not
  the system interpreter: scientific deps lack arm64 wheels for Ubuntu 26.04's
  Python 3.14.
- **Target platform:** Ubuntu 26.04 LTS; INDI from `ppa:mutlaqja/ppa` (only
  publishes for the current release; third-party drivers in
  `indi-3rdparty-drivers`), PHD2 from `ppa:pch/phd2`.

## INDI gotchas (all bit us already)

- Drivers define most properties only **after** CONNECT, and some first with
  placeholder values (e.g. `CCD_INFO` at 0×0): wait for readiness
  (`Device.not_ready()`), never assume.
- Right after (re)connecting to indiserver, devices appear gradually; wait for
  `CONNECTION` before using a device.
- Property state conventions vary: tracking reports `Busy` = on, `Idle` = off;
  a disconnected `CONNECTION` is `Idle`, not `Ok`.
- The PPA's third-party drivers depend on `libindi1` without a version: newer drivers
  over an older library crash as they define their devices (`read EOF`, then
  "Terminated after #10 restarts" in indiserver's log). Upgrade both together.
- indiserver does not create its `-f` FIFO, and keeps restarting (`-r`) a driver
  that cannot be executed instead of reporting it.
- Expat ≥ 2.6 defers small trailing chunks: the stream parser must `flush()`.
- Drivers reuse `UPLOAD_LOCAL` file names, and indiserver re-sends definitions
  when any client connects: a frame's path is the next *update* of
  `CCD_FILE_PATH`, not its value.
- On ext4, renaming a file over an existing one flushes it to disk first
  (~2 s for a 26 MP frame on the Pi's microSD): move frames to new names only.
- The simulators render real stars only with the GSC catalog (in the dev image);
  their stars are very sharp (HFR < 1 px).
- The CCD simulator draws its stars with the Focuser Simulator's `FWHM`, a
  parabola in the position (best ≈ 36667): a usable V-curve needs ~1000 mm of
  focal length (`SCOPE_INFO`; see `server/tests/simfocus.py`).
- The ZWO EAF reports `FOCUS_MAX` = 100000, above that property's own maximum
  and the 47814 steps `ABS_FOCUS_POSITION` accepts: limits come from the latter.
- Drivers save filter names in `$HOME/.indi` and turn `FILTER_NAME` to Alert when
  they cannot write it (the dev image sets `HOME` for the unprivileged user).
- A ZWO EAF move cancelled by NOCS goes on to its target, and the EAF refuses a
  new move until it gets there ("Error: 5"): abort, wait for it to stop, then move.
- The ZWO EFW never reports `FILTER_SLOT` Busy while it turns (2–3 s per change):
  a filter change shows only as its job.
- INDI's Telescope base class ignores a `TELESCOPE_TRACK_STATE` request equal to
  the switch as it stands, and syncs the switch with the mount only at its next
  poll: right after an abort it can say on while the mount stopped (coordinates
  Idle). `Mount.set_tracking` switches off first in that case.
- The telescope simulator gets a pointing error from its `MOUNT_MODEL` index errors
  (arcminutes); its syncs are alignment points that work only after its alignment
  model is cleared and committed, and stale points later throw its sky far off:
  clear them after a test (`tests/test_pointing_integration.py`).
- Set those index errors with the mount already on the field: changed just before
  a go to, the next frame once landed right on the target, with no error to correct.
- ZWO's camera driver reads `STREAMING_EXPOSURE` only when its stream starts: a new
  video exposure needs the stream restarted. The CCD simulator's stream, started again
  right after it stops, never sends another frame (until indiserver restarts).
- `CCD_VIDEO_FORMAT` (ZWO, Player One, SVBony) is the format of exposures too; the
  driver saves it, loads it when it connects, and resets `CCD_FRAME` with it.
  `CCD_CAPTURE_FORMAT` does not follow it, so it can say RAW16 on 8-bit frames.
- INDI 2.2.6's ZWO mount driver parks by going home and then cannot unpark ("Mount refused
  to unpark (0)"): it asks the mount's park state (`:Gps#`), and firmware 1.7.7 answers just
  `#` when not parked, where the driver expects `0#`. Whether it is parked is only in
  `~/.indi/ParkData.xml`, read when it connects: NOCS corrects it there and restarts the
  driver (`MountService.unpark`).
- The ZWO AM5 and AM7 (AM5N 1.7.7, AM7 1.8.6) move by hand the opposite way to what they are
  asked: west and east in the southern hemisphere, north and south on the west side of the
  pier. `Mount.move` sends the other switch then. The coordinates the AM5 reports do not
  change with guide pulses.
- The ZWO AM5/AM7 keeps a sync away from the pole, but at home (Dec −90°) goes
  back to −90° at its next poll.

## PHD2 gotchas

- `phd2 -l` replaces every PHD2 profile, calibration included: import only when the
  settings change, with `AutoLoadCalibration` on.
- `stop_capture` answers at once; PHD2 refuses `set_connected false` until
  `LoopingExposuresStopped` (or `GuidingStopped`) arrives.
- AppState `Selected` means looping with a star selected (capture active), not
  idle: only `Stopped` is. A star lost while calibrating is waited for forever.
- Xvfb killed with its lock file left behind refuses to start on that display again,
  and PHD2's own lock (`~/phd2.1`, a PID) can name a live process after a power cut,
  leaving PHD2 (even `phd2 -l`) stuck on an invisible dialog: the entrypoint removes
  both.

## Lab hardware

- Lab Pi 5 (Ubuntu 26.04, Docker, uv, ASTAP + D50 in `/opt/astap`):
  `ssh jorjazo@nocs-lab.local`. Its `~/nocs` may not be a clean checkout.
- Reference rig for Phase 2 device priority: ZWO cooled camera, ZWO EFW, ZWO
  EAF, ZWO AM5, Pegasus Pocket Powerbox Advance Gen2, ZWO guide camera; then
  AM7 and iOptron GEM45G. Canon DSLR later.
