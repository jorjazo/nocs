// What browsers keep for secure contexts (HTTPS, through Tailscale): the clipboard,
// sharing, the device's location and keeping the screen on. Over plain HTTP, which is
// how the box is reached on its own network, the app leaves them out; the Android
// app keeps the screen on itself.

import { androidApp } from "./android.ts";

export const canCopy = (): boolean => window.isSecureContext && "clipboard" in navigator;

export const canLocate = (): boolean => window.isSecureContext && "geolocation" in navigator;

export const canKeepAwake = (): boolean =>
  androidApp() !== null || (window.isSecureContext && "wakeLock" in navigator);

// Sharing pictures: some browsers share only text, or nothing.
export function canShareImages(): boolean {
  if (!window.isSecureContext || typeof navigator.canShare !== "function") return false;
  return navigator.canShare({ files: [new File([""], "NOCS.jpg", { type: "image/jpeg" })] });
}

export type Offered = "shared" | "cancelled" | "needsTap";

// Offer a file through the system's share sheet. Browsers open it only shortly after a
// tap: a picture that took longer to get needs another one.
export async function offer(file: File, share: (data: ShareData) => Promise<void>): Promise<Offered> {
  try {
    await share({ files: [file] });
    return "shared";
  } catch (e) {
    const name = e instanceof Error || e instanceof DOMException ? e.name : "";
    // Cancelled, or a sheet is open already (a double tap).
    if (name === "AbortError" || name === "InvalidStateError") return "cancelled";
    if (name === "NotAllowedError") return "needsTap";
    throw e;
  }
}
