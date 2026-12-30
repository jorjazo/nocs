import assert from "node:assert/strict";
import { test } from "node:test";
import { evening, exportList, importTargets, leftUntil, planHome, sameList, setsSoon, siteZone, skyKey, stackToShow, troubleOf, upNow } from "./night.ts";
import { newId } from "./plan.ts";
import type { AppState, CurrentStack, NightList, SequenceEvent, SequenceRun, SkyVisibility, TourTarget } from "./types.ts";

const M42: TourTarget = { id: "m42", name: "M 42", object: "NGC 1976", ra: 5.588, dec: -5.39, exposure: 5 };
const SATURN: TourTarget = { id: "sat", name: "Saturn", body: "saturn", exposure: 10 };

function list(mode: "stack" | "eyepiece", ...targets: TourTarget[]): NightList {
  return { id: "a", night: "2026-12-28", mode, targets };
}

test("after midnight it is still the evening before's night", () => {
  assert.equal(evening(new Date("2026-12-29T05:00:00Z"), "America/Santiago"), "2026-12-28");
  assert.equal(evening(new Date("2026-12-29T23:00:00Z"), "America/Santiago"), "2026-12-29");
  // A site that names no zone of its own still has one.
  const sites = { active: "a", saved: { a: { timezone: null, zone: "America/Santiago" } } } as unknown as AppState["sites"];
  assert.equal(siteZone(sites), "America/Santiago");
});

test("a target is up until it sets, comes up later or not at all", () => {
  const times = ["2026-12-29T00:00:00Z", "2026-12-29T01:00:00Z", "2026-12-29T02:00:00Z", "2026-12-29T03:00:00Z"];
  const sky = (altitude: number[], horizon = [0, 0, 0, 0]) =>
    ({ times, targets: [{ altitude, horizon }] }) as unknown as SkyVisibility;
  const at = Date.parse("2026-12-29T00:30:00Z");
  assert.deepEqual(upNow(sky([50, 40, 10, -5]), 0, at), { state: "up", altitude: 40, until: times[3] });
  assert.deepEqual(upNow(sky([50, 40, 30, 20]), 0, at), { state: "up", altitude: 40, until: null });
  assert.deepEqual(upNow(sky([50, 40, 30, 20], [0, 0, 35, 35]), 0, at), { state: "up", altitude: 40, until: times[2] });
  assert.deepEqual(upNow(sky([-9, -5, 3, 20]), 0, at), { state: "later", from: times[2] });
  assert.deepEqual(upNow(sky([9, -5, -8, -20]), 0, at), { state: "down" });
  assert.equal(upNow(sky([1, 1, 1, 1]), 3, at), null);
  // Once the night is over, as at its end.
  assert.deepEqual(upNow(sky([50, 40, 10, -5]), 0, Date.parse("2026-12-29T09:00:00Z")), { state: "down" });
  const up = upNow(sky([50, 40, 10, -5]), 0, at);
  assert.equal(setsSoon(up, at), null);
  assert.equal(setsSoon(up, Date.parse("2026-12-29T02:50:00Z")), 10);
});

test("a list goes to the other box, without what it cannot take", () => {
  const text = exportList(list("eyepiece", { ...M42, visited: "2026-12-29T01:00:00Z" }, SATURN));
  assert.ok(!text.includes("visited"));
  const all = importTargets(text, list("eyepiece"), newId);
  assert.deepEqual(all?.targets.map(skyKey), [skyKey(M42), "body:saturn"]);
  const stacked = importTargets(text, list("stack"), newId);
  assert.deepEqual([stacked?.targets.length, stacked?.left], [1, 1]);
  const again = importTargets(text, list("eyepiece", M42), newId);
  assert.deepEqual(again?.targets.map((t) => t.name), ["Saturn"]);
  assert.equal(importTargets("{}", list("stack"), newId), null);
  assert.equal(importTargets("no", list("stack"), newId), null);
});

test("a file edited by hand gives what makes sense of it", () => {
  const file = (...targets: unknown[]) => JSON.stringify({ kind: "nocs-night-list", targets });
  const bad = [null, 3, {}, { name: "★", ra: 1, dec: 2 }, { name: "No Dec", ra: 1 }, { name: "Far", ra: 25, dec: 0 }, { name: "Pluto", body: "pluto" }];
  const found = importTargets(file(...bad, { ...M42, exposure: "long", gain: -4, visited: "x", more: 1 }), list("eyepiece"), newId);
  assert.equal(found?.left, bad.length);
  const [target] = found?.targets ?? [];
  assert.deepEqual({ ...target, id: "" }, {
    id: "", name: "M 42", object: "NGC 1976", ra: 5.588, dec: -5.39, exposure: 10, gain: null, offset: null, filter: null,
  });
  const many = Array.from({ length: 60 }, (_, i) => ({ name: `T ${i}`, ra: 1, dec: i }));
  const some = importTargets(file(...many), list("stack", M42), newId);
  assert.deepEqual([some?.targets.length, some?.left], [49, 11]);
});

test("visitors keep the last stack until the next one shows", () => {
  const stack = (target: string, url: string | null) => ({ target, preview: url && { url } }) as unknown as CurrentStack;
  const [last, next] = [stack("M 42", "/a.jpg"), stack("47 Tuc", null)];
  assert.equal(stackToShow(last, null, { mode: "stack" }), last);
  assert.equal(stackToShow(null, last, { mode: "stack" }), last);
  assert.equal(stackToShow(next, last, { mode: "stack" }), last);
  assert.equal(stackToShow(next, last, null), null);
  assert.equal(stackToShow(null, last, { mode: "eyepiece" }), null);
});

test("a list is the same whatever the order of its fields and when its targets were visited", () => {
  const server = { mode: "stack", night: "2026-12-28", id: "a", targets: [{ gain: null, visited: "2026-12-29T01:00:00Z", ...M42 }] };
  assert.ok(sameList(list("stack", M42), server as NightList));
  assert.ok(!sameList(list("stack", { ...M42, exposure: 20 }), server as NightList));
  assert.ok(!sameList(list("stack", M42, SATURN), list("stack", SATURN, M42)));
});

test("what fails is said until something works or another target is taken", () => {
  const event = (kind: string, message: string, data = {}) => ({ kind, message, data }) as unknown as SequenceEvent;
  const failed = event("failed", "no stars");
  assert.equal(troubleOf([]), null);
  assert.equal(troubleOf([event("frame", "1"), failed]), "no stars");
  assert.equal(troubleOf([failed, event("skipped", ""), event("target", "", { why: "left_out" }), event("target", "", { why: "none" })]), "no stars");
  assert.equal(troubleOf([failed, event("target", "", { why: "asked" })]), null);
  assert.equal(troubleOf([failed, event("frame", "2")]), null);
  assert.equal(troubleOf([failed, event("trigger", "flip: 6 min past")]), "no stars");
  assert.equal(troubleOf([failed, event("recovery", "tracking stopped")]), "tracking stopped");
  // A checkpoint that could not be written stops nothing.
  const unsaved = event("failed", "cannot keep where the run is", { kind: "storage", goes_on: true });
  assert.equal(troubleOf([event("frame", "1"), unsaved]), null);
  assert.equal(troubleOf([failed, unsaved]), "no stars");
});

test("a target given up says until when it is left alone", () => {
  const event = (kind: string, data = {}) => ({ kind, data }) as unknown as SequenceEvent;
  const left = event("target", { why: "left_out", until: "2026-12-29T02:15:00Z" });
  assert.equal(leftUntil([left, event("target", { why: "none" }), event("recovery")]), "2026-12-29T02:15:00Z");
  assert.equal(leftUntil([left, event("failed", { goes_on: true })]), "2026-12-29T02:15:00Z");
  assert.equal(leftUntil([left, event("target", { why: "asked" })]), null);
  assert.equal(leftUntil([event("failed")]), null);
});

test("Plan's tab leads to what runs, else to this device's side", () => {
  const run = (sequence: string, state: string) => ({ sequence, state }) as unknown as SequenceRun;
  const following = { list: "a" };
  // The list followed, stacked or in the eyepiece (which has no run), whatever the side.
  assert.deepEqual(planHome(run("tour", "running"), following, "auto"), { screen: "night", id: "a" });
  assert.deepEqual(planHome(null, following, "hand"), { screen: "night", id: "a" });
  assert.deepEqual(planHome(run("plan", "finished"), following, "auto"), { screen: "night", id: "a" });
  // The plan itself, also paused, on a device that uses the lists.
  assert.deepEqual(planHome(run("plan", "paused"), null, "hand"), { screen: "plan" });
  assert.deepEqual(planHome(run("plan", "finished"), null, "hand"), { screen: "nights" });
  assert.deepEqual(planHome(null, null, "hand"), { screen: "nights" });
  assert.deepEqual(planHome(null, null, "auto"), { screen: "plan" });
});
