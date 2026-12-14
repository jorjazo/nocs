<script lang="ts">
  // Profiles → an optical train (docs/ux.md §7, "Profiles"): the telescope's name,
  // focal length, aperture and reducer, and what they give with the camera's sensor
  // (focal length, ratio, field, scale). The imaging train also has its autofocus
  // sweep; the guiding train may look through the imaging optics (an off-axis guider).
  import NumberField from "../../components/NumberField.svelte";
  import TextField from "../../components/TextField.svelte";
  import Toggle from "../../components/Toggle.svelte";
  import { formatDecimal } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { REDUCERS, trainFigures, type ProfileDraft } from "../../lib/profiledraft";
  import type { SensorInfo } from "../../lib/types";

  let {
    draft = $bindable(),
    train,
    sensor,
    valid = $bindable(true),
    disabled = false,
  }: {
    draft: ProfileDraft;
    train: "imaging" | "guiding";
    // The train's camera's sensor, once it has been connected.
    sensor: SensorInfo | null;
    // Every number in the card is one.
    valid?: boolean;
    disabled?: boolean;
  } = $props();

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);
  const optics = $derived(draft[train]);
  const through = $derived(train === "guiding" && draft.throughImaging);
  // Through the imaging optics, the guide camera sees with them.
  const seen = $derived(through ? draft.imaging : optics);
  const figures = $derived(trainFigures(seen.focal_length, seen.aperture, seen.reducer, sensor));
  const line = $derived.by(() => {
    if (!figures) return t.profiles.noOptics;
    const parts = [`${formatDecimal(figures.focal, locale, 0)} mm`];
    if (figures.ratio) parts.push(`f/${formatDecimal(figures.ratio, locale, 1)}`);
    if (figures.field) parts.push(figures.field.map((d) => `${formatDecimal(d, locale, 1)}°`).join(" × "));
    if (figures.scale) parts.push(`${formatDecimal(figures.scale, locale, 2)}″/px`);
    return parts.join(" · ");
  });

  const KEYS = ["focal", "aperture", "reducer", "step", "points", "exposure", "frames"] as const;
  let validity = $state<Record<(typeof KEYS)[number], boolean>>(
    Object.fromEntries(KEYS.map((key) => [key, true])) as Record<(typeof KEYS)[number], boolean>,
  );
  $effect(() => {
    valid = through || Object.values(validity).every(Boolean);
  });

  function setReducer(value: number): void {
    draft[train].reducer = value === 1 ? null : value;
  }
  const reducer = $derived(optics.reducer ?? 1);
</script>

<section class="train" aria-labelledby="{train}-title">
  <header>
    <h3 class="title-sm" id="{train}-title">{train === "imaging" ? t.profiles.imaging : t.profiles.guiding}</h3>
    <p class="mono figures" class:accent={train === "imaging"}>{line}</p>
  </header>

  <fieldset {disabled}>
    {#if train === "guiding"}
      <div class="oag">
        <Toggle
          label={t.profiles.throughImaging}
          hint={t.profiles.throughImagingHint}
          checked={draft.throughImaging}
          onchange={(value) => (draft.throughImaging = value)} />
      </div>
    {/if}

    {#if through}
      <p class="muted">{t.profiles.usesImaging}</p>
    {:else}
      <TextField
        label={t.profiles.telescope}
        bind:value={draft[train].telescope}
        maxlength={80}
        placeholder={train === "imaging" ? t.profiles.telescopePlaceholder : t.profiles.guidePlaceholder}
        hint={train === "imaging" ? t.profiles.telescopeHint : undefined} />
      <div class="pair">
        <NumberField
          label={t.editor.focalLength}
          bind:value={draft[train].focal_length}
          bind:valid={validity.focal}
          min={1}
          max={100000}
          unit="mm"
          placeholder={t.editor.noOptics} />
        <NumberField
          label={t.editor.aperture}
          bind:value={draft[train].aperture}
          bind:valid={validity.aperture}
          min={1}
          max={10000}
          unit="mm" />
      </div>
      <div class="reducer">
        <span class="label muted" id="{train}-reducer">{t.editor.reducer}</span>
        <div class="chips" role="group" aria-labelledby="{train}-reducer">
          {#each REDUCERS as value (value)}
            <button
              type="button"
              class="chip mono"
              aria-pressed={reducer === value}
              onclick={() => setReducer(value)}>{formatDecimal(value, locale, value % 1 ? 1 : 0)}×</button>
          {/each}
          <div class="factor">
            <NumberField
              label={t.profiles.reducerFactor}
              bind:value={draft[train].reducer}
              bind:valid={validity.reducer}
              min={0.1}
              max={10}
              unit="×"
              placeholder="1" />
          </div>
        </div>
      </div>

      {#if train === "imaging"}
        <div class="sweep">
          <h4 class="label">{t.profiles.sweep}</h4>
          <div class="pair">
            <NumberField
              label={t.profiles.sweepStep}
              bind:value={draft.imaging.sweep.step}
              bind:valid={validity.step}
              min={1}
              max={100000}
              integer
              placeholder={t.profiles.sweepNone} />
            <NumberField
              label={t.profiles.sweepPoints}
              bind:value={draft.imaging.sweep.points}
              bind:valid={validity.points}
              min={5}
              max={25}
              integer
              placeholder="9" />
            <NumberField
              label={t.profiles.sweepExposure}
              bind:value={draft.imaging.sweep.exposure}
              bind:valid={validity.exposure}
              min={0.01}
              max={600}
              unit="s"
              placeholder="2" />
            <NumberField
              label={t.profiles.sweepFrames}
              bind:value={draft.imaging.sweep.frames}
              bind:valid={validity.frames}
              min={1}
              max={10}
              integer
              placeholder="1" />
          </div>
          <p class="caption muted">{t.profiles.sweepHint}</p>
        </div>
      {/if}
    {/if}
  </fieldset>
</section>

<style>
  .train {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    min-width: 0;
    padding: var(--space-4);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  header {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .title-sm {
    font-size: 15px;
    line-height: 20px;
    font-weight: 600;
  }
  .figures {
    color: var(--muted);
    font-size: 12px;
    line-height: 16px;
  }
  .figures.accent {
    color: var(--accent);
  }
  fieldset {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    min-width: 0;
    margin: 0;
    padding: 0;
    border: 0;
  }
  .oag {
    padding: 0 var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--surface);
  }
  .pair {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: var(--space-3);
  }
  .reducer {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .chips {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .chip {
    min-width: 44px;
    min-height: 32px;
    padding: 0 var(--space-2);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--surface);
    color: var(--text);
    font-size: 13px;
    cursor: pointer;
  }
  .chip[aria-pressed="true"] {
    border-color: var(--accent);
    background: var(--accent);
    color: var(--on-accent);
  }
  .chip:disabled {
    cursor: default;
    opacity: 0.6;
  }
  /* The factor's own field, its label for screen readers only. */
  .factor {
    width: 96px;
  }
  .factor :global(.label) {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
  .factor :global(.control) {
    min-height: 32px;
  }
  .factor :global(input) {
    min-height: 30px;
  }
  .sweep {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding-top: var(--space-3);
    border-top: 1px solid var(--line);
  }
  h4 {
    margin: 0;
  }
</style>
