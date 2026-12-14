// How wide a screen's page may grow (docs/ux.md §5, "Breakpoints and page width").
//
// - "narrow": one readable column, at most --page-width (forms, lists, settings).
// - "wide": from 1200 px, up to --page-width-wide, for a screen laid out in columns
//   that uses the space of a large screen (Session).
// - "columns": from 768 px, up to --page-width-columns, for settings in cards side by
//   side (Profiles; System, with a site's editor over it).
// - "full": edge to edge, without the page's margins (the viewer of Explore, Sequences,
//   Plan, Video and Visitors).
//
// Below those widths "wide" and "columns" are the same as "narrow".
import type { Route } from "./router.svelte";

export type PageWidth = "narrow" | "wide" | "columns" | "full";

export function pageWidth(route: Route): PageWidth {
  if (
    route.screen === "explore" ||
    route.screen === "sequence" ||
    route.screen === "plan" ||
    route.screen === "video" ||
    route.screen === "visits"
  ) {
    return "full";
  }
  if (route.screen === "session") return "wide";
  if (route.screen === "profiles" || route.screen === "system" || route.screen === "site") return "columns";
  return "narrow";
}
