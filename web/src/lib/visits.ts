// The Visitors view's words for what the telescope shows: the Sun, the Moon or a
// planet with what a visitor may ask about it, and when the Video view's stream is
// what they see.

import { formatDecimal, formatDuration } from "./format.ts";
import type { Messages } from "./i18n/en.ts";
import type { PointedBody } from "./types.ts";

const LIGHT_KM_S = 299_792.458;

export function bodyName(name: PointedBody["name"], t: Messages): string {
  if (name === "sun") return t.tonight.pointing.sun;
  if (name === "moon") return t.tonight.pointing.moon;
  return t.live.bodies[name];
}

// "Planet · 46″ · 628 million km away · its light takes 35 min".
export function bodySummary(body: PointedBody, t: Messages, locale: string): string {
  const v = t.visits;
  const kind = body.name === "sun" ? v.bodies.sun : body.name === "moon" ? v.bodies.moon : v.bodies.planet;
  const size =
    body.diameter >= 60
      ? `${formatDecimal(body.diameter / 60, locale, 0)}′`
      : `${formatDecimal(body.diameter, locale, body.diameter < 10 ? 1 : 0)}″`;
  const millions = body.distance / 1e6;
  const distance =
    millions >= 1
      ? v.distanceMillion(formatDecimal(millions, locale, millions < 10 ? 1 : 0))
      : v.distanceKm(formatDecimal(Math.round(body.distance / 100) * 100, locale, 0));
  const seconds = body.distance / LIGHT_KM_S;
  const light = v.lightTime(seconds < 10 ? `${formatDecimal(seconds, locale, 1)} s` : formatDuration(seconds));
  const lit = body.illuminated === null ? null : v.lit(formatDecimal(body.illuminated * 100, locale, 0));
  return [kind, size, distance, light, lit].filter((part) => part !== null).join(" · ");
}

// Whether the viewer shows the video: while the Video view holds the camera, and once
// it stopped, its last image until another capture comes. `stopped`: the last
// capture's time when the video stopped (the box's clock, never compared with this
// device's).
export function showsVideo(
  on: boolean,
  stopped: { capture: string | null } | null,
  image: boolean,
  lastCapture: string | null,
): boolean {
  if (on) return true;
  return stopped !== null && image && lastCapture === stopped.capture;
}

// The name of a video image kept: NOCS_<what>_<UTC time>.jpg, as the box names the
// stack and the captures (letters without their accents: "Júpiter" is Jupiter).
export function videoFileName(what: string | null, when: Date): string {
  const cleaned = (what ?? "")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/[^A-Za-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
  const stamp = when.toISOString().replace(/[-:]/g, "").replace("T", "_").slice(0, 15);
  return `NOCS_${cleaned || "video"}_${stamp}.jpg`;
}
