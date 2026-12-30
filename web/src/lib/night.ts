// A night's list in the client: targets gone to by hand, a tap each (docs/ux.md,
// "By hand"), and what can be worked out without the page.

import type { PlanSide } from "./planside.svelte.ts";
import type { Route } from "./router.svelte.ts";
import { isActive, isPlanRun } from "./sequence.ts";
import type { AppState, CurrentStack, NightList, SequenceEvent, SequenceRun, SkyVisibility, TourCurrent, TourTarget } from "./types.ts";

export type TourBody = NonNullable<TourTarget["body"]>;
export const TOUR_BODIES: readonly TourBody[] = [
  "moon",
  "mercury",
  "venus",
  "mars",
  "jupiter",
  "saturn",
  "uranus",
  "neptune",
];
export const DEFAULT_EXPOSURE = 10;
export const MAX_EXPOSURE = 600;
// Of a list, the server's.
export const MAX_TARGETS = 50;

// The evening's date where the site is: until noon it is still last night's.
export function evening(now: Date, zone?: string): string {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit" });
  return parts.format(new Date(now.getTime() - 12 * 3600_000));
}

// The active site's time zone.
export function siteZone(sites: AppState["sites"]): string | undefined {
  return (sites?.active ? sites.saved[sites.active]?.zone : null) ?? undefined;
}

// What GET /api/sky/visibility takes for a target.
export function skyKey(target: TourTarget): string {
  if (target.body) return `body:${target.body}`;
  return `${(target.ra ?? 0).toFixed(4)},${(target.dec ?? 0).toFixed(4)}`;
}

export type Up =
  | { state: "up"; altitude: number; until: string | null }
  | { state: "later"; from: string }
  | { state: "down" };

// How a target stands at `now`: how high and until when it is up (null: all night),
// when it rises, or that it does not come up any more. Before the night starts, as at
// its start.
export function upNow(night: SkyVisibility, index: number, now: number): Up | null {
  const target = night.targets[index];
  const times = night.times.map((time) => Date.parse(time));
  if (!target || !times.length) return null;
  const above = times.map((_, i) => (target.altitude[i] ?? -90) > Math.max(0, target.horizon[i] ?? 0));
  let at = times.findIndex((time) => time >= now);
  if (at < 0) at = times.length - 1;
  if (above[at]) {
    const sets = above.findIndex((up, i) => i > at && !up);
    return { state: "up", altitude: target.altitude[at] ?? 0, until: sets < 0 ? null : (night.times[sets] ?? null) };
  }
  const rises = above.findIndex((up, i) => i > at && up);
  return rises < 0 ? { state: "down" } : { state: "later", from: night.times[rises] ?? "" };
}

// Minutes until it sets, when that is soon enough to say so.
export function setsSoon(up: Up | null, now: number, within = 20): number | null {
  if (up?.state !== "up" || up.until === null) return null;
  const minutes = Math.round((Date.parse(up.until) - now) / 60_000);
  return minutes <= within ? Math.max(0, minutes) : null;
}

// A list's targets without when each was visited: the server's.
function unvisited(list: NightList): Omit<TourTarget, "visited">[] {
  return (list.targets ?? []).map(({ visited: _, ...target }) => target);
}

// Whether two lists say the same, but for when each target was visited.
export function sameList(a: NightList, b: NightList): boolean {
  const said = (list: NightList): string => canonical({ ...list, targets: unvisited(list) });
  return said(a) === said(b);
}

// JSON with sorted keys, without what is null or missing.
function canonical(value: unknown): string {
  return JSON.stringify(value, (_, part: unknown) => {
    if (typeof part !== "object" || part === null || Array.isArray(part)) return part;
    const entries = Object.entries(part).filter(([, one]) => one !== null && one !== undefined);
    return Object.fromEntries(entries.sort(([x], [y]) => (x < y ? -1 : 1)));
  });
}

// What a list's run has not got past: its last failure, or what was done about it, with
// nothing that worked or another target since. A target given up for a while counts.
export function troubleOf(events: Pick<SequenceEvent, "kind" | "message" | "data">[]): string | null {
  for (const event of [...events].reverse()) {
    if (event.data["goes_on"]) continue; // told, but nothing the run has to get past
    if (event.kind === "failed" || event.kind === "recovery") return event.message;
    if (event.kind === "target" && ["left_out", "none"].includes(String(event.data["why"]))) continue;
    if (event.kind === "trigger" || event.kind === "skipped") continue;
    return null;
  }
  return null;
}

// Until when the run leaves its target alone, given up for a while; null: it does not.
export function leftUntil(events: Pick<SequenceEvent, "kind" | "data">[]): string | null {
  for (const event of [...events].reverse()) {
    if (event.kind === "recovery" || event.data["goes_on"] || (event.kind === "target" && event.data["why"] === "none")) continue;
    const until = event.data["until"];
    return event.kind === "target" && event.data["why"] === "left_out" && typeof until === "string" ? until : null;
  }
  return null;
}

// The stack visitors see: the one in progress, or between two targets of a list that
// stacks, the one `before`, until the next has its first image.
export function stackToShow(
  stack: CurrentStack | null,
  before: CurrentStack | null,
  tour: Pick<TourCurrent, "mode"> | null,
): CurrentStack | null {
  if (stack?.preview) return stack;
  return tour?.mode === "stack" ? before : null;
}

// Where Plan's tab leads: to what runs (the plan, or the list the telescope follows),
// else to the side this device uses.
export function planHome(
  run: SequenceRun | null | undefined,
  tour: Pick<TourCurrent, "list"> | null | undefined,
  side: PlanSide,
): Route {
  if (isActive(run) && isPlanRun(run)) return { screen: "plan" };
  if (tour) return { screen: "night", id: tour.list };
  return { screen: side === "hand" ? "nights" : "plan" };
}

const KIND = "nocs-night-list";

// A list as a file, for the other telescope's box.
export function exportList(list: NightList): string {
  return `${JSON.stringify({ kind: KIND, night: list.night, targets: unvisited(list) }, null, 2)}\n`;
}

function within(value: unknown, min: number, max: number): value is number {
  return typeof value === "number" && value >= min && value <= max;
}

// What a file says of a target, if it is one the server would take: a file may have been
// edited by hand. Settings that make no sense are left at their defaults.
function readTarget(value: unknown): Omit<TourTarget, "id"> | null {
  if (typeof value !== "object" || value === null) return null;
  const { name, object, body, ra, dec, exposure, gain, offset, filter } = value as Record<string, unknown>;
  if (typeof name !== "string" || name.length > 80 || !/[\p{L}\p{N}]/u.test(name)) return null;
  const known = TOUR_BODIES.find((one) => one === body);
  if (body ? !known : !within(ra, 0, 24) || ra === 24 || !within(dec, -90, 90)) return null;
  return {
    name: name.trim(),
    object: typeof object === "string" && object.length <= 50 ? object : null,
    ...(known ? { body: known } : { ra: ra as number, dec: dec as number }),
    exposure: within(exposure, 0.001, MAX_EXPOSURE) ? exposure : DEFAULT_EXPOSURE,
    gain: within(gain, 0, 1e6) ? gain : null,
    offset: within(offset, 0, 1e6) ? offset : null,
    filter: typeof filter === "string" && filter.length > 0 && filter.length <= 80 ? filter : null,
  };
}

// The targets of such a file that `list` can take: a list that stacks takes neither the
// Moon nor the planets, one it has already is not repeated, and it holds so many. Null:
// not such a file.
export function importTargets(
  text: string,
  list: NightList,
  id: (taken: Iterable<string>) => string,
): { targets: TourTarget[]; left: number } | null {
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    return null;
  }
  if (typeof data !== "object" || data === null) return null;
  const file = data as { kind?: unknown; targets?: unknown };
  if (file.kind !== KIND || !Array.isArray(file.targets)) return null;
  const have = list.targets ?? [];
  const keys = new Set(have.map(skyKey));
  const ids = new Set(have.map((target) => target.id));
  const targets: TourTarget[] = [];
  for (const value of file.targets as unknown[]) {
    const target = readTarget(value);
    if (!target || have.length + targets.length >= MAX_TARGETS) continue;
    if (list.mode !== "eyepiece" && target.body) continue;
    const fresh = { ...target, id: id(ids) };
    if (keys.has(skyKey(fresh))) continue;
    ids.add(fresh.id);
    keys.add(skyKey(fresh));
    targets.push(fresh);
  }
  return { targets, left: file.targets.length - targets.length };
}
