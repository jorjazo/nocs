// Which side of Plan this device uses: the automatic plan, or the nights' lists gone to
// by hand. The Plan tab leads there; kept in the browser as the other per-device choices.

export type PlanSide = "auto" | "hand";

const KEY = "nocs.planSide";

function read(): PlanSide {
  try {
    return localStorage.getItem(KEY) === "hand" ? "hand" : "auto";
  } catch {
    return "auto"; // storage blocked (private mode)
  }
}

class PlanSidePref {
  side: PlanSide = $state(read());

  set(side: PlanSide): void {
    this.side = side;
    try {
      localStorage.setItem(KEY, side);
    } catch {
      // Not persisted; the choice still applies until the page reloads.
    }
  }
}

export const planSide = new PlanSidePref();
