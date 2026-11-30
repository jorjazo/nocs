// Sharing the image on screen through the phone's share sheet (HTTPS only). Getting a
// picture may take the box a few seconds, and browsers open the sheet only shortly
// after a tap: it is then kept for a while, and the next tap shares it.

import { canShareImages, offer } from "./secure";

// How long a picture waits for its second tap: later, the one on screen is another.
const KEPT_MS = 15_000;

export class ImageShare {
  readonly supported = canShareImages();
  state: "idle" | "getting" | "ready" = $state("idle");
  #file: File | null = null;
  #timer: ReturnType<typeof setTimeout> | undefined;
  #turn = 0;

  // Share what `get` gives (null: it said why not); throws what it or the browser does.
  async share(get: () => Promise<File | null>): Promise<void> {
    if (this.state === "getting") return;
    const kept = this.#file;
    this.forget();
    const turn = this.#turn;
    this.state = "getting";
    let file: File | null = null;
    try {
      file = kept ?? (await get());
    } finally {
      if (turn === this.#turn) this.state = "idle";
    }
    // Forgotten meanwhile: the screen shows something else, or is gone.
    if (!file || turn !== this.#turn) return;
    const outcome = await offer(file, (data) => navigator.share(data));
    if (outcome !== "needsTap") return;
    // Refused right after a tap: another one would not help.
    if (kept) throw new Error("the browser refused to share the picture");
    if (turn !== this.#turn) return;
    this.#file = file;
    this.state = "ready";
    this.#timer = setTimeout(() => this.forget(), KEPT_MS);
  }

  // What is on screen is another thing now.
  forget(): void {
    this.#turn += 1;
    clearTimeout(this.#timer);
    this.#file = null;
    this.state = "idle";
  }
}
