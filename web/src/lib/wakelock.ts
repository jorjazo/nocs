// Keeps the screen on while the page is in view (HTTPS only, or in the Android app).
// The browser takes the lock away whenever the page is hidden: it is asked for again
// when it comes back.

import { androidApp } from "./android.ts";
import { canKeepAwake } from "./secure.ts";

// Until the returned function is called.
export function keepAwake(): () => void {
  const app = androidApp();
  if (app) {
    app.keepScreenOn(true);
    return () => app.keepScreenOn(false);
  }
  if (!canKeepAwake()) return () => {};
  let lock: WakeLockSentinel | null = null;
  let stopped = false;

  async function ask(): Promise<void> {
    if (stopped || document.visibilityState !== "visible" || (lock && !lock.released)) return;
    try {
      const got = await navigator.wakeLock.request("screen");
      if (stopped || (lock && !lock.released)) void got.release();
      else lock = got;
    } catch {
      // Refused (a low battery, say): asked for again when the page comes back.
    }
  }

  const visible = () => void ask();
  document.addEventListener("visibilitychange", visible);
  void ask();
  return () => {
    stopped = true;
    document.removeEventListener("visibilitychange", visible);
    void lock?.release();
  };
}
