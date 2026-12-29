// A night's list in the client: targets gone to by hand, a tap each (docs/ux.md,
// "By hand"), and what can be worked out without the page.

import type { AppState, NightList, SequenceEvent, SkyVisibility, TourTarget } from "./types.ts";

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

// The evening's date where the site is: until noon it is still last night's.
export function evening(now: Date, zone?: string): string {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit" });
  return parts.format(new Date(now.getTime() - 12 * 3600_000));
}

// The active site's time zone, if it says one.
export function siteZone(sites: AppState["sites"]): string | undefined {
  return (sites?.active ? sites.saved[sites.active]?.timezone : null) ?? undefined;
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

// Whether two lists say the same, but for when each target was visited: the server's.
export function sameList(a: NightList, b: NightList): boolean {
  const said = ({ targets, ...rest }: NightList): string =>
    canonical({ ...rest, targets: (targets ?? []).map(({ visited: _, ...target }) => target) });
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
    if (event.kind === "failed" || event.kind === "recovery") return event.message;
    if (event.kind === "target" && ["left_out", "none"].includes(String(event.data["why"]))) continue;
    if (event.kind === "trigger" || event.kind === "skipped") continue;
    return null;
  }
  return null;
}

const KIND = "nocs-night-list";

// A list as a file, for the other telescope's box.
export function exportList(list: NightList): string {
  const targets = (list.targets ?? []).map(({ visited: _, ...target }) => target);
  return `${JSON.stringify({ kind: KIND, night: list.night, targets }, null, 2)}\n`;
}

// The targets of such a file that `list` can take: a list that stacks takes neither the
// Moon nor the planets, and one it has already is not repeated. Null: not such a file.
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
  for (const target of file.targets as TourTarget[]) {
    if (list.mode !== "eyepiece" && target.body) continue;
    if (keys.has(skyKey(target))) continue;
    const fresh = { ...target, id: id(ids), visited: null };
    ids.add(fresh.id);
    keys.add(skyKey(fresh));
    targets.push(fresh);
  }
  return { targets, left: file.targets.length - targets.length };
}
