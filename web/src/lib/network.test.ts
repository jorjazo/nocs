import assert from "node:assert/strict";
import { test } from "node:test";
import { apBeside, canJoin, canTake, interfaces, onAir, withRole } from "./network.ts";
import type { NetworkState, WifiInterface } from "./types.ts";

function iface(extra: Partial<WifiInterface> = {}): WifiInterface {
  return { present: true, usb: false, ap_capable: true, role: "off", mode: "none", ssid: null, ...extra };
}

function network(station: string | null, ap: string | null, ifaces: Record<string, WifiInterface>): NetworkState {
  return { station, ap, interfaces: ifaces } as unknown as NetworkState;
}

const two = network("wlan0", null, {
  wlx1: iface({ usb: true }),
  wlan0: iface({ role: "station", mode: "station", ssid: "Home" }),
});

test("the computer's own Wi-Fi comes first", () => {
  assert.deepEqual(
    interfaces(two).map(([name]) => name),
    ["wlan0", "wlx1"],
  );
});

test("a role taken leaves the interface that had it off, or swaps the two", () => {
  assert.deepEqual(withRole(two, "wlx1", "station"), { station: "wlx1", ap: null });
  assert.deepEqual(withRole(two, "wlx1", "ap"), { station: "wlan0", ap: "wlx1" });
  assert.deepEqual(withRole(two, "wlan0", "off"), { station: null, ap: null });
  const both = network("wlx1", "wlan0", { wlan0: iface({ role: "ap" }), wlx1: iface({ usb: true, role: "station" }) });
  assert.deepEqual(withRole(both, "wlan0", "station"), { station: "wlan0", ap: "wlx1" });
  assert.deepEqual(withRole(both, "wlx1", "ap"), { station: "wlan0", ap: "wlx1" });
  assert.deepEqual(withRole(both, "wlx1", "off"), { station: null, ap: "wlan0" });
  // No swap onto an interface that cannot take the role, or is not plugged in.
  const weak = network("wlan0", "wlx1", { wlan0: iface({ ap_capable: false }), wlx1: iface({ usb: true }) });
  assert.deepEqual(withRole(weak, "wlx1", "station"), { station: "wlx1", ap: null });
  const gone = network("wlan0", "wlx1", { wlan0: iface(), wlx1: iface({ usb: true, present: false }) });
  assert.deepEqual(withRole(gone, "wlan0", "ap"), { station: null, ap: "wlan0" });
});

test("an interface keeps the box reachable, and takes what it can", () => {
  assert.equal(canTake(two, "wlan0", "off"), false); // nothing would be left
  assert.equal(canTake(two, "wlan0", "ap"), true);
  assert.equal(canTake(two, "wlx1", "ap"), true);
  const weak = network("wlan0", null, { ...two.interfaces, wlx1: iface({ usb: true, ap_capable: false }) });
  assert.equal(canTake(weak, "wlx1", "ap"), false);
  assert.equal(canTake(weak, "wlx1", "station"), true);
  const unplugged = network("wlan0", "wlx1", {
    wlan0: iface({ role: "station" }),
    wlx1: iface({ usb: true, present: false, ap_capable: false, role: "ap" }),
  });
  assert.equal(canTake(unplugged, "wlx1", "off"), true);
  assert.equal(canTake(unplugged, "wlx1", "station"), false);
  assert.equal(canTake(unplugged, "wlx1", "ap"), true); // the role it has
});

test("joining needs a station, and a phone stays on an access point of its own", () => {
  assert.equal(canJoin(two), true);
  assert.equal(apBeside(two), false);
  const beside = network("wlx1", "wlan0", { wlan0: iface({ role: "ap" }), wlx1: iface({ usb: true, role: "station" }) });
  assert.equal(apBeside(beside), true);
  assert.equal(canJoin(network(null, "wlan0", { wlan0: iface({ role: "ap" }) })), false);
  // Neither role's interface plugged in: the first one there is the station.
  assert.equal(canJoin(network(null, "wlx1", { wlan0: iface(), wlx1: iface({ present: false, role: "ap" }) })), true);
});

test("what the box is on", () => {
  assert.deepEqual(onAir(two), { ap: false, station: true, ssid: "Home" });
  const both = network("wlx1", "wlan0", {
    wlan0: iface({ mode: "ap" }),
    wlx1: iface({ mode: "station", ssid: null }),
  });
  assert.deepEqual(onAir(both), { ap: true, station: true, ssid: null });
});
