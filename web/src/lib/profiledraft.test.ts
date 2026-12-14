import assert from "node:assert/strict";
import { test } from "node:test";
import {
  connectionSummary,
  draftOf,
  draftProblem,
  newProfileId,
  profileOf,
  sameDraft,
  trainFigures,
} from "./profiledraft.ts";
import type { Profile, RoleState } from "./types.ts";

const saved: Profile = {
  name: "Backyard",
  devices: {
    mount: { driver: "indi_lx200am5", model: "ZWO AM5", port: "/dev/serial/by-id/am5" },
    main_camera: { driver: "indi_asi_ccd", device: "ZWO CCD ASI2600MM Pro", crop: "aps_c" },
    power: { driver: "indi_pegasus_ppba", outputs: { "dc:1": { label: "Mount", feeds: ["mount"] } } },
  },
  imaging: { telescope: "Askar FRA400", focal_length: 400, aperture: 72, reducer: 0.7, autofocus: { step: 40, points: 9 } },
  guiding: { focal_length: 120, aperture: 30, autofocus: { step: 5 } },
  guiding_through_imaging: false,
  solving: { exposure: 3 },
  forecast: { provider: "open-meteo" },
};

test("a saved profile comes back from its draft as it was", () => {
  const draft = draftOf(saved);
  assert.equal(draftProblem(draft), null);
  const back = profileOf(draft, saved, 2);
  assert.deepEqual(back.devices, {
    mount: { driver: "indi_lx200am5", model: "ZWO AM5", port: "/dev/serial/by-id/am5", device: null },
    main_camera: { driver: "indi_asi_ccd", device: "ZWO CCD ASI2600MM Pro", crop: "aps_c", model: null, port: null },
    power: { driver: "indi_pegasus_ppba", outputs: { "dc:1": { label: "Mount", feeds: ["mount"] } }, model: null, device: null, port: null },
  });
  assert.deepEqual(back.imaging, saved.imaging);
  // The guide train's sweep is not edited here: it stays.
  assert.deepEqual(back.guiding, { ...saved.guiding, telescope: null, reducer: 1 });
  assert.deepEqual(back.solving, { exposure: 3 });
  assert.deepEqual(back.forecast, { provider: "open-meteo" });
});

test("edits are told from the saved draft", () => {
  const draft = draftOf(saved);
  assert.ok(sameDraft(draft, draftOf(saved)));
  draft.imaging.reducer = 0.8;
  assert.ok(!sameDraft(draft, draftOf(saved)));
});

test("the whole sensor, empty labels and no feeds are not written", () => {
  const draft = draftOf(saved);
  draft.devices.main_camera!.crop = "full";
  draft.devices.power!.outputs["dc:1"] = { label: " ", feeds: [] };
  const back = profileOf(draft, saved, 2);
  assert.equal(back.devices?.main_camera?.crop, null);
  assert.equal(back.devices?.power?.outputs, null);
});

test("an empty autofocus step drops the sweep, an empty solve exposure takes the default", () => {
  const draft = draftOf(saved);
  draft.imaging.sweep = { step: null, points: null, exposure: null, frames: null };
  draft.solveExposure = null;
  const back = profileOf(draft, saved, 2);
  assert.equal(back.imaging?.autofocus, null);
  assert.deepEqual(back.solving, { exposure: 2 });
});

test("what keeps a draft from being saved", () => {
  const draft = draftOf(null);
  assert.deepEqual(draftProblem(draft), { kind: "name" });
  draft.name = "New";
  assert.equal(draftProblem(draft), null);
  draft.devices.mount = { driver: "", model: null, device: "", port: "", crop: null, outputs: {} };
  assert.deepEqual(draftProblem(draft), { kind: "driver", role: "mount" });
  delete draft.devices.mount;
  draft.imaging.sweep.points = 9;
  assert.deepEqual(draftProblem(draft), { kind: "sweep", train: "imaging" });
  draft.imaging.sweep.step = 30;
  assert.deepEqual(draftProblem(draft), { kind: "optics", train: "imaging" });
  draft.imaging.focal_length = 400;
  draft.guiding.aperture = 30;
  assert.deepEqual(draftProblem(draft), { kind: "optics", train: "guiding" });
  // Through the imaging optics, the guide train's own fields do not count.
  draft.throughImaging = true;
  assert.equal(draftProblem(draft), null);
});

test("profile ids come from the name, without accents or clashes", () => {
  assert.equal(newProfileId("Patio Ñuñoa", []), "patio-nunoa");
  assert.equal(newProfileId("Backyard", ["backyard", "backyard-2"]), "backyard-3");
  assert.equal(newProfileId("!!!", []), "profile");
});

test("a train's figures: the reducer counts, and the field needs the sensor", () => {
  const sensor = { width: 6248, height: 4176, pixel_size: 3.76, bits: 16 };
  const figures = trainFigures(400, 72, 0.7, sensor)!;
  assert.equal(figures.focal, 280);
  assert.ok(Math.abs(figures.ratio! - 3.89) < 0.01);
  assert.ok(Math.abs(figures.scale! - 2.77) < 0.01);
  assert.ok(Math.abs(figures.field![0] - 4.81) < 0.01);
  assert.equal(trainFigures(400, null, null, null)?.field, null);
  assert.equal(trainFigures(null, 72, 1, sensor), null);
});

test("a connection: ready, failed and still coming up", () => {
  const device = (status: string): RoleState => ({ driver: "x", device: "X", status, error: null, unresponsive_since: null }) as RoleState;
  const summary = connectionSummary([
    ["mount", device("ready")],
    ["main_camera", device("connecting")],
    ["focuser", device("error")],
  ]);
  assert.equal(summary.ready, 1);
  assert.equal(summary.total, 3);
  assert.equal(summary.pending, 1);
  assert.deepEqual(
    summary.failed.map(([role]) => role),
    ["focuser"],
  );
});
