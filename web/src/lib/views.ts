// Which of the header menu's views a screen belongs to (docs/ux.md §1): a target's
// page is Plan's, a site's editor System's, the guided flows Tonight's.

import type { Route, View } from "./router.svelte";

export function viewOf(route: Route): View {
  switch (route.screen) {
    case "dev":
    case "site":
      return "system";
    case "target":
    case "plan-edit":
    case "plan-add":
    case "plan-new":
    case "plan-target":
      return "plan";
    case "sequence-edit":
      return "sequence";
    case "report":
    case "flats":
      return "session";
    case "focus":
    case "focus-calibration":
    case "guiding":
    case "polar":
      return "tonight";
    default:
      return route.screen;
  }
}
