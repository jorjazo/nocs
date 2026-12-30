import assert from "node:assert/strict";
import { test } from "node:test";
import { formatSince, formatTime, hourOf, nextWholeHour, setTimeZone, timeZone } from "./format.ts";

test("times show in the site's time zone, else the browser's", () => {
  try {
    setTimeZone("America/Santiago");
    assert.equal(timeZone(), "America/Santiago");
    // UTC−3 in November (summer time).
    assert.equal(formatTime("2026-11-16T03:00:00Z", "en-GB"), "00:00");
    assert.equal(hourOf(Date.parse("2026-11-16T03:00:00Z")), 0);
    assert.equal(nextWholeHour(Date.parse("2026-11-16T03:10:00Z")), Date.parse("2026-11-16T04:00:00Z"));
    // Kolkata is UTC+5:30: its hours start at half past the UTC hour.
    setTimeZone("Asia/Kolkata");
    assert.equal(nextWholeHour(Date.parse("2026-11-16T03:10:00Z")), Date.parse("2026-11-16T03:30:00Z"));
    assert.equal(hourOf(Date.parse("2026-11-16T03:30:00Z")), 9);
    setTimeZone("Mars/Olympus_Mons");
    assert.equal(timeZone(), undefined);
    setTimeZone(null);
    assert.equal(timeZone(), undefined);
  } finally {
    setTimeZone(null);
  }
});

test("how long ago: minutes, then the time from two hours on", () => {
  try {
    setTimeZone("America/Santiago");
    const at = "2026-11-16T03:00:00Z";
    const after = (seconds: number) => formatSince(at, Date.parse(at) + seconds * 1000, "en-GB");
    assert.equal(after(0), "<1m");
    assert.equal(after(59), "<1m");
    assert.equal(after(60), "1m");
    assert.equal(after(5 * 60 + 40), "5m");
    assert.equal(after(59 * 60 + 59), "59m");
    assert.equal(after(3600), "1h");
    assert.equal(after(3600 + 20 * 60), "1h 20m");
    assert.equal(after(2 * 3600 - 1), "1h 59m");
    assert.equal(after(2 * 3600), "00:00");
    // This device's clock is behind the box's.
    assert.equal(after(-90), "<1m");
  } finally {
    setTimeZone(null);
  }
});
