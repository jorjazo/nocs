// Per-device preferences: theme, language, whether the framing chart may fetch
// survey images from the internet, whether the screen stays on, and which of Rig's and Tonight's sections are
// open. They are about this screen, not the rig, so they live in the browser
// rather than on the server.

import { isOpen, parseOpen, type OpenSections, type RigSection } from "./rigsections";
import * as tonight from "./tonightsections";

export type Theme = "dusk" | "night";
export type Locale = "en" | "es";

export const THEMES: readonly Theme[] = ["dusk", "night"];
export const LOCALES: readonly Locale[] = ["en", "es"];

// The browser's top bar follows the theme (Android Chrome, Safari).
const THEME_COLOR: Record<Theme, string> = { dusk: "#0D0B08", night: "#000000" };

function read<T extends string>(key: string, allowed: readonly T[]): T | null {
  try {
    const value = localStorage.getItem(key);
    return allowed.find((item) => item === value) ?? null;
  } catch {
    return null; // storage blocked (private mode): fall back to defaults
  }
}

function readRaw(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function write(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Not persisted; the choice still applies until the page reloads.
  }
}

function browserLocale(): Locale {
  for (const language of navigator.languages) {
    const base = language.slice(0, 2).toLowerCase();
    const match = LOCALES.find((locale) => locale === base);
    if (match) return match;
  }
  return "en";
}

class Prefs {
  theme: Theme = $state(read("nocs.theme", THEMES) ?? "dusk");
  locale: Locale = $state(read("nocs.locale", LOCALES) ?? browserLocale());
  // Off until the user turns it on: the rig is often offline, and it asks IRSA, ESA or CDS.
  survey: boolean = $state(read("nocs.survey", ["on"] as const) === "on");
  // The user's own solved frames under the chart: on unless turned off (they come from nocsd).
  ownFrames: boolean = $state(read("nocs.ownFrames", ["off"] as const) !== "off");
  // Keep the screen on while the app is in view (where the browser can, over HTTPS).
  awake: boolean = $state(read("nocs.awake", ["on"] as const) === "on");
  #sections: OpenSections = $state(parseOpen(readRaw("nocs.rigSections")));
  #tonight: OpenSections = $state(parseOpen(readRaw("nocs.tonightSections")));

  constructor() {
    this.#apply();
  }

  setTheme(theme: Theme): void {
    this.theme = theme;
    write("nocs.theme", theme);
    this.#apply();
  }

  toggleTheme(): void {
    this.setTheme(this.theme === "night" ? "dusk" : "night");
  }

  setLocale(locale: Locale): void {
    this.locale = locale;
    write("nocs.locale", locale);
    this.#apply();
  }

  setSurvey(on: boolean): void {
    this.survey = on;
    write("nocs.survey", on ? "on" : "off");
  }

  setAwake(on: boolean): void {
    this.awake = on;
    write("nocs.awake", on ? "on" : "off");
  }

  setOwnFrames(on: boolean): void {
    this.ownFrames = on;
    write("nocs.ownFrames", on ? "on" : "off");
  }

  sectionOpen(section: RigSection): boolean {
    return isOpen(this.#sections, section);
  }

  setSectionOpen(section: RigSection, open: boolean): void {
    this.#sections = { ...this.#sections, [section]: open };
    write("nocs.rigSections", JSON.stringify(this.#sections));
  }

  tonightOpen(section: tonight.TonightSection): boolean {
    return tonight.isOpen(this.#tonight, section);
  }

  setTonightOpen(section: tonight.TonightSection, open: boolean): void {
    this.#tonight = { ...this.#tonight, [section]: open };
    write("nocs.tonightSections", JSON.stringify(this.#tonight));
  }

  #apply(): void {
    const root = document.documentElement;
    root.dataset.theme = this.theme;
    root.lang = this.locale;
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", THEME_COLOR[this.theme]);
  }
}

export const prefs = new Prefs();
