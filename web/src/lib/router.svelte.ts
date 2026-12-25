// Hash router (#/system): nocsd serves the built files as they are, without a
// fallback to index.html, so reloading any screen must not need the server.

import { isSystemSection, type SystemSection } from "./sections";

// The views of the header's menu, in its order (docs/ux.md §1).
export type View = "tonight" | "explore" | "sequence" | "plan" | "video" | "visits" | "session" | "profiles" | "system";
export const VIEWS: readonly View[] = [
  "tonight",
  "explore",
  "sequence",
  "plan",
  "video",
  "visits",
  "session",
  "profiles",
  "system",
];

// Profiles shows the active profile at #/profiles, another at #/profiles/<id> and a
// new one at #/profiles/new. System opens scrolled to one of its cards at
// #/system/<section> (#/system/site), and a saved site's editor over it at
// #/system/site/<id>, or #/system/site/new; off Plan, its targets
// (#/plan/edit), adding one (#/plan/add), a catalog object's page to add it
// (#/plan/object/<catalog id>), one from coordinates (#/plan/new) and a target's own
// page (#/plan/target/<id>); the sequence's groups off Sequences: #/sequence/edit; a
// session's report off Session: #/session/<id>.
// Autofocus (#/focus) and the focuser's calibration (#/focus/calibrate), guiding
// (#/guiding), polar alignment (#/polar) and flats
// (#/flats, or #/flats/<night> for that night's lights) are full-screen flows
// over whichever tab opened them.
export type Route =
  | { screen: Exclude<View, "profiles" | "system"> }
  | { screen: "profiles"; id?: string | null }
  | { screen: "system"; section?: SystemSection }
  | { screen: "dev" }
  | { screen: "focus" }
  | { screen: "focus-calibration" }
  | { screen: "guiding" }
  | { screen: "sequence-edit" }
  | { screen: "plan-edit" }
  | { screen: "plan-add" }
  | { screen: "plan-new" }
  | { screen: "plan-target"; id: string }
  | { screen: "report"; id: number }
  | { screen: "polar" }
  | { screen: "flats"; night: number | null }
  | { screen: "site"; id: string | null }
  | { screen: "target"; id: string };

const DEFAULT: Route = { screen: "tonight" };

function parse(hash: string): Route {
  const [first, second, third] = hash.replace(/^#\/?/, "").split("/");
  if (first === "dev") return { screen: "dev" };
  if (first === "focus" && second === "calibrate") return { screen: "focus-calibration" };
  if (first === "focus") return { screen: "focus" };
  if (first === "guiding") return { screen: "guiding" };
  if (first === "polar") return { screen: "polar" };
  if (first === "flats") return { screen: "flats", night: second && /^\d+$/.test(second) ? Number(second) : null };
  if (first === "sequence" && second === "edit") return { screen: "sequence-edit" };
  if (first === "session" && second && /^\d+$/.test(second)) return { screen: "report", id: Number(second) };
  if (first === "plan" && second === "edit") return { screen: "plan-edit" };
  if (first === "plan" && second === "add") return { screen: "plan-add" };
  if (first === "plan" && second === "new") return { screen: "plan-new" };
  if (first === "plan" && second === "object" && third) return { screen: "target", id: decodeURIComponent(third) };
  if (first === "plan" && second === "target" && third) return { screen: "plan-target", id: decodeURIComponent(third) };
  if (first === "profiles" && second) {
    return { screen: "profiles", id: second === "new" ? null : decodeURIComponent(second) };
  }
  if (first === "system" && second === "site" && third) {
    return { screen: "site", id: third === "new" ? null : decodeURIComponent(third) };
  }
  if (first === "system" && second && !third && isSystemSection(second)) return { screen: "system", section: second };
  const view = VIEWS.find((name) => name === first);
  return view ? { screen: view } : DEFAULT;
}

export function href(route: Route): string {
  if (route.screen === "profiles" && route.id !== undefined) {
    return `#/profiles/${route.id === null ? "new" : encodeURIComponent(route.id)}`;
  }
  if (route.screen === "site") return `#/system/site/${route.id === null ? "new" : encodeURIComponent(route.id)}`;
  if (route.screen === "target") return `#/plan/object/${encodeURIComponent(route.id)}`;
  if (route.screen === "plan-target") return `#/plan/target/${encodeURIComponent(route.id)}`;
  if (route.screen === "plan-edit") return "#/plan/edit";
  if (route.screen === "plan-add") return "#/plan/add";
  if (route.screen === "plan-new") return "#/plan/new";
  if (route.screen === "sequence-edit") return "#/sequence/edit";
  if (route.screen === "focus-calibration") return "#/focus/calibrate";
  if (route.screen === "report") return `#/session/${route.id}`;
  if (route.screen === "system" && route.section) return `#/system/${route.section}`;
  if (route.screen === "flats") return route.night === null ? "#/flats" : `#/flats/${route.night}`;
  return `#/${route.screen}`;
}

class Router {
  route: Route = $state(parse(location.hash));
  // Where a full-screen flow was opened from, to return there when it closes.
  private previous: Route | null = null;

  constructor() {
    addEventListener("hashchange", () => {
      this.previous = this.route;
      this.route = parse(location.hash);
    });
  }

  go(route: Route): void {
    location.hash = href(route);
  }

  // Back to the screen before this one, or to `fallback` when the page was
  // opened here (a reload, a bookmark).
  back(fallback: Route): void {
    const target = this.previous && this.previous.screen !== this.route.screen ? this.previous : fallback;
    this.go(target);
  }
}

export const router = new Router();
