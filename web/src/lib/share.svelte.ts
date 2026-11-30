// Sharing the image on screen through the phone's share sheet (HTTPS only). Getting a
// picture may take the box a few seconds, and browsers open the sheet only shortly
// after a tap: it is then kept for a while, and the next tap shares it.

import { canShareImages, offer } from "./secure";

// How long a picture waits for its second tap: later, the one on screen is another.
const KEPT_MS = 60_000;

export class ImageShare {
  readonly supported = canShareImages();
  state: "idle" | "getting" | "ready" = $state("idle");
  #file: File | null = null;
  #timer: ReturnType<typeof setTimeout> | undefined;

  // Share what `get` gives (null: it said why not); throws what it or the browser does.
  async share(get: () => Promise<File | null>): Promise<void> {
    if (this.state === "getting") return;
    let file = this.#file;
    this.forget();
    try {
      if (!file) {
        this.state = "getting";
        file = await get();
      }
      if (!file) return;
      const outcome = await offer(file, (data) => navigator.share(data));
      if (outcome === "needsTap") {
        this.#file = file;
        this.#timer = setTimeout(() => this.forget(), KEPT_MS);
      }
    } finally {
      this.state = this.#file ? "ready" : "idle";
    }
  }

  forget(): void {
    clearTimeout(this.#timer);
    this.#file = null;
    this.state = "idle";
  }
}
