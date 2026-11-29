import assert from "node:assert/strict";
import { test } from "node:test";
import { en } from "./i18n/en.ts";
import { es } from "./i18n/es.ts";
import { bodyName, bodySummary, showsVideo, videoFileName } from "./visits.ts";

test("a body's name and what a visitor may ask about it", () => {
  const jupiter = { name: "jupiter" as const, diameter: 45.6, distance: 628_000_000, illuminated: null };
  assert.equal(bodyName("jupiter", es), "Júpiter");
  assert.equal(bodyName("sun", es), "El Sol");
  assert.equal(bodySummary(jupiter, en, "en"), "Planet · 46″ · 628 million km away · its light takes 34 min");
  const moon = { name: "moon" as const, diameter: 1865, distance: 384_431, illuminated: 0.873 };
  assert.equal(bodySummary(moon, es, "es"), "Nuestro satélite natural · 31′ · a 384.400 km · su luz tarda 1,3 s · iluminada al 87 %");
  const neptune = { name: "neptune" as const, diameter: 2.3, distance: 4_420_000_000, illuminated: null };
  assert.equal(bodySummary(neptune, en, "en"), "Planet · 2.3″ · 4,420 million km away · its light takes 4 h 5 min");
  const mars = { name: "mars" as const, diameter: 7.8, distance: 1_800_000, illuminated: null };
  assert.ok(bodySummary(mars, en, "en").includes("1.8 million km away"));
});

test("the video while it streams, then its last image until another capture", () => {
  const before = "2026-11-28T22:00:00+00:00";
  const after = "2026-11-28T23:00:00+00:00";
  assert.equal(showsVideo(true, null, false, before), true);
  assert.equal(showsVideo(false, null, true, before), false);
  assert.equal(showsVideo(false, { capture: before }, true, before), true);
  assert.equal(showsVideo(false, { capture: null }, true, null), true);
  assert.equal(showsVideo(false, { capture: before }, true, after), false);
  assert.equal(showsVideo(false, { capture: null }, true, after), false);
  assert.equal(showsVideo(false, { capture: before }, false, before), false);
});

test("a kept video image is named as the box names its pictures", () => {
  const when = new Date("2026-11-28T23:05:07.250Z");
  assert.equal(videoFileName("Júpiter", when), "NOCS_Jupiter_20261128_230507.jpg");
  assert.equal(videoFileName("El Sol", when), "NOCS_El_Sol_20261128_230507.jpg");
  assert.equal(videoFileName(null, when), "NOCS_video_20261128_230507.jpg");
});
