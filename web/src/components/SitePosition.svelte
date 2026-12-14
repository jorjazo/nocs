<script lang="ts">
  // A site's position (ADR 0038, 0042): latitude, longitude and elevation typed by
  // hand (decimal degrees or degrees, minutes and seconds), pasted (a Google Maps link
  // or a pair of coordinates, `lib/position`), or filled from the connected mount's own
  // site a USB GPS's fix or where this device is (over HTTPS), and then edited at will. A source that has nothing to give says why, or is left out
  // (`available`, for the box's first run, where neither is usually connected).
  import { untrack } from "svelte";
  import Button from "./Button.svelte";
  import NumberField from "./NumberField.svelte";
  import TextField from "./TextField.svelte";
  import { ApiError, expandMapsLink } from "../lib/api";
  import { formatDecimal, formatPlain } from "../lib/format";
  import { i18n } from "../lib/i18n";
  import { live } from "../lib/live.svelte";
  import { parseAngle, readPasted, type LatLon } from "../lib/position";
  import { canLocate } from "../lib/secure";
  import { deviceSource, gpsSource, mountSource, type Source, type SourceProblem } from "../lib/sites";

  let {
    latitude = $bindable(),
    longitude = $bindable(),
    elevation = $bindable(),
    valid = $bindable(true),
    editing = null,
    available = false,
  }: {
    latitude: number | null;
    longitude: number | null;
    elevation: number | null;
    // The three fields hold numbers within range (or nothing).
    valid?: boolean;
    // The saved site being edited, which a source may well be at already.
    editing?: string | null;
    // Show only the sources that have a position to give.
    available?: boolean;
  } = $props();

  const id = $props.id();
  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);
  const saved = $derived(live.app.sites?.saved ?? {});
  const active = $derived(live.app.sites?.active ?? null);

  const sources = $derived<{ key: "mount" | "gps"; label: string; name: string; source: Source }[]>([
    { key: "mount", label: t.sites.fromMount, name: t.sites.mount, source: mountSource(live.app.mount, saved, editing) },
    { key: "gps", label: t.sites.fromGps, name: t.sites.gps, source: gpsSource(live.app.gps, saved, editing) },
  ]);
  const shown = $derived(available ? sources.filter(({ source }) => "position" in source) : sources);

  let validity = $state({ latitude: true, longitude: true, elevation: true });
  $effect(() => {
    valid = validity.latitude && validity.longitude && validity.elevation;
  });

  // The fields show a filled position once they are made again.
  let fills = $state(0);

  function fill(source: Source): void {
    if (!("position" in source)) return;
    const position = source.position;
    [latitude, longitude] = [position.latitude, position.longitude];
    if (position.elevation !== null) elevation = position.elevation;
    fills += 1;
  }

  // This device's own position, asked for at each press: it may not be at the rig.
  type Place = { kind: "none" | "busy" } | { kind: "error"; code: number } | { kind: "found"; coords: GeolocationCoordinates };
  let place = $state.raw<Place>({ kind: "none" });

  // A position may take a while, or a permission: it does not write over what came
  // after it was asked for, nor after the fields are gone.
  let placeToken = 0;
  $effect(() => () => void (placeToken += 1));

  function locate(): void {
    const token = ++placeToken;
    pasteToken += 1; // a link still being read came before
    if (pasteNote?.kind === "busy") pasteNote = null;
    const before = [latitude, longitude];
    const wanted = () => token === placeToken && latitude === before[0] && longitude === before[1];
    place = { kind: "busy" };
    navigator.geolocation.getCurrentPosition(
      ({ coords }) => {
        if (!wanted()) {
          if (token === placeToken) place = { kind: "none" };
          return;
        }
        place = { kind: "found", coords };
        fill(deviceSource(coords, saved, editing));
      },
      ({ code }) => {
        if (token === placeToken) place = { kind: "error", code };
      },
      { enableHighAccuracy: true, timeout: 20_000, maximumAge: 0 },
    );
  }

  function forgetPlace(): void {
    placeToken += 1;
    if (place.kind === "busy") place = { kind: "none" };
  }

  function describePlace(): string {
    switch (place.kind) {
      case "none":
        return t.sites.deviceHint;
      case "busy":
        return t.sites.deviceLocating;
      case "found":
        return describe(t.sites.device, deviceSource(place.coords, saved, editing));
      case "error":
        // GeolocationPositionError: 1 permission denied, 2 unavailable, 3 timeout.
        return place.code === 1 ? t.sites.deviceDenied : t.sites.deviceFailed;
    }
  }

  // What was pasted, read as it changes; a short link waits for the box to expand it,
  // and only the latest one counts.
  let pasted = $state("");
  // The paste field shows once asked for.
  let pasteOpen = $state(false);
  type PasteNote = { kind: "busy" | "read" | "error"; text: string };
  let pasteNote = $state<PasteNote | null>(null);
  let pasteToken = 0;

  function fillPasted(position: LatLon): void {
    [latitude, longitude] = [position.latitude, position.longitude];
    fills += 1;
    pasteNote = {
      kind: "read",
      text: t.sites.pasteRead(`${formatDecimal(position.latitude, locale, 6)}°`, `${formatDecimal(position.longitude, locale, 6)}°`),
    };
  }

  $effect(() => {
    const text = pasted;
    return untrack(() => readPaste(text));
  });

  function readPaste(text: string): (() => void) | undefined {
    const token = ++pasteToken;
    if (text.trim() !== "") forgetPlace();
    if (text.trim() === "") {
      pasteNote = null;
      return;
    }
    const reading = readPasted(text);
    if ("position" in reading) {
      fillPasted(reading.position);
      return;
    }
    // Typing is not done yet: say what is wrong only once it pauses.
    pasteNote = null;
    const timer = setTimeout(() => {
      if (token !== pasteToken) return;
      if ("problem" in reading) {
        pasteNote = { kind: "error", text: t.sites.pasteProblem[reading.problem] };
        return;
      }
      pasteNote = { kind: "busy", text: t.sites.pasteExpanding };
      expandMapsLink(reading.short).then(
        (url) => {
          if (token !== pasteToken) return;
          const long = readPasted(url);
          if ("position" in long) fillPasted(long.position);
          else pasteNote = { kind: "error", text: t.sites.pasteProblem.noPosition };
        },
        (e: unknown) => {
          if (token !== pasteToken) return;
          const status = e instanceof ApiError ? e.status : 0;
          const text = status === 502 ? t.sites.pasteOffline : status === 422 ? t.sites.pasteDead : t.sites.pasteFailed;
          pasteNote = { kind: "error", text };
        },
      );
    }, 400);
    return () => clearTimeout(timer);
  }

  function problemText(problem: SourceProblem): string {
    return t.sites.sourceProblem[problem];
  }

  function describe(name: string, source: Source): string {
    if (!("position" in source)) return problemText(source.problem);
    const { position, near } = source;
    const text = t.sites.sourcePosition(
      name,
      `${formatDecimal(position.latitude, locale, 4)}°`,
      `${formatDecimal(position.longitude, locale, 4)}°`,
      position.elevation === null ? null : `${formatPlain(position.elevation, locale)} m`,
    );
    if (near === null) return text;
    const site = saved[near];
    return `${text} ${near === active ? t.sites.nearActive(site?.name || t.sites.unnamed) : t.sites.nearSaved(site?.name || t.sites.unnamed)}`;
  }
</script>

{#snippet source(key: string, label: string, disabled: boolean, busy: boolean, note: string, onclick: () => void)}
  <div class="source">
    <Button small {disabled} {busy} describedby="{id}-{key}" {onclick}>{label}</Button>
    <span class="caption muted" id="{id}-{key}" aria-live="polite">{note}</span>
  </div>
{/snippet}

<div class="sources" role="group" aria-label={t.sites.position}>
  {#each shown as { key, label, name, source: from } (key)}
    {@render source(key, label, !("position" in from), false, describe(name, from), () => {
      forgetPlace();
      fill(from);
    })}
  {/each}
  {#if canLocate()}
    {@render source("device", t.sites.fromDevice, false, place.kind === "busy", describePlace(), locate)}
  {:else if !available}
    {@render source("device", t.sites.fromDevice, true, false, t.sites.deviceNeedsHttps, () => {})}
  {/if}
  <div class="source">
    <Button small describedby="{id}-paste" onclick={() => (pasteOpen = !pasteOpen)}>
      <span aria-hidden="true">{pasteOpen ? "−" : "+"}</span>{t.sites.paste}
    </Button>
  </div>
</div>
{#if pasteOpen}
  <div class="paste">
    <TextField
      label={t.sites.paste}
      bind:value={pasted}
      autocomplete="off"
      placeholder={t.sites.pastePlaceholder}
      error={pasteNote?.kind === "error" ? pasteNote.text : undefined}
      hint={pasteNote && pasteNote.kind !== "error" ? pasteNote.text : t.sites.pasteHint} />
  </div>
{/if}
{#key fills}
  <div class="grid">
    <NumberField
      label={t.sites.latitude}
      bind:value={latitude}
      bind:valid={validity.latitude}
      min={-90}
      max={90}
      parse={(text) => parseAngle(text, "latitude")}
      inputmode="text"
      unit={latitude === null ? "°" : latitude < 0 ? "° S" : "° N"}
      hint={t.sites.latitudeHint} />
    <NumberField
      label={t.sites.longitude}
      bind:value={longitude}
      bind:valid={validity.longitude}
      min={-180}
      max={180}
      parse={(text) => parseAngle(text, "longitude")}
      inputmode="text"
      unit={longitude === null ? "°" : longitude < 0 ? `° ${t.sites.westLetter}` : "° E"}
      hint={t.sites.longitudeHint} />
    <NumberField
      label={t.sites.elevation}
      bind:value={elevation}
      bind:valid={validity.elevation}
      min={-500}
      max={9000}
      unit="m" />
  </div>
{/key}

<style>
  .sources {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
    gap: var(--space-3);
  }
  .source {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
  }
  .source :global(.button) {
    width: 100%;
  }
  .paste {
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
    gap: var(--space-3);
  }
</style>
