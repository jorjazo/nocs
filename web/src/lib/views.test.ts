import assert from "node:assert/strict";
import { test } from "node:test";
import { viewOf } from "./views.ts";

test("a view's own screen is that view", () => {
  assert.equal(viewOf({ screen: "tonight" }), "tonight");
  assert.equal(viewOf({ screen: "profiles", id: "sim" }), "profiles");
  assert.equal(viewOf({ screen: "system", section: "network" }), "system");
});

test("screens that hang off a view belong to it", () => {
  assert.equal(viewOf({ screen: "site", id: null }), "system");
  assert.equal(viewOf({ screen: "dev" }), "system");
  assert.equal(viewOf({ screen: "plan-target", id: "m42" }), "plan");
  assert.equal(viewOf({ screen: "sequence-edit" }), "sequence");
  assert.equal(viewOf({ screen: "report", id: 2 }), "session");
  assert.equal(viewOf({ screen: "polar" }), "tonight");
});
