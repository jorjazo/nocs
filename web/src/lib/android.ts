// The Android app (android/ in the repository) shows NOCS in a WebView and adds what
// a page cannot do over plain HTTP: it keeps the screen on, and tells its owner what
// happens with the phone locked. Inside it, the page finds this bridge.

export interface AndroidBridge {
  // Keep the screen on while the app is in view (off: the phone's own timeout).
  keepScreenOn(on: boolean): void;
  // The app's own settings: which notices it shows, the boxes it knows.
  openSettings(): void;
}

declare global {
  interface Window {
    NocsAndroid?: AndroidBridge;
  }
}

export function androidApp(): AndroidBridge | null {
  return typeof window !== "undefined" ? (window.NocsAndroid ?? null) : null;
}

// The box serves the app when its package has it (Health.android_app).
export const ANDROID_APP_URL = "/api/android.apk";
