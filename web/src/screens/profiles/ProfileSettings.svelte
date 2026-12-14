<script lang="ts">
  // Profiles → the profile's settings (docs/ux.md §7, "Profiles"): its name, the
  // exposure it plate solves with, the main camera's crop, the weather forecast, and
  // what each of the power box's outputs is called and feeds (ADR 0017).
  import NumberField from "../../components/NumberField.svelte";
  import TextField from "../../components/TextField.svelte";
  import { SOLVE_EXPOSURE } from "../../lib/equipment";
  import { formatDecimal } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import type { ProfileDraft } from "../../lib/profiledraft";
  import type { Crop, PowerOutput, Role } from "../../lib/types";

  let {
    draft = $bindable(),
    connected,
    valid = $bindable(true),
    disabled = false,
  }: {
    draft: ProfileDraft;
    // This profile is the one connected: the camera's crops and the box's outputs are known.
    connected: boolean;
    valid?: boolean;
    disabled?: boolean;
  } = $props();

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);

  // -- Crop ----------------------------------------------------------------------------

  const CROPS: readonly Crop[] = ["full", "full_frame", "aps_c", "four_thirds", "one_inch", "two_thirds_inch", "half_inch"];
  const camera = $derived(connected ? (live.app.cameras?.main_camera ?? null) : null);
  // The crops the camera offers, with their size, once connected; every format before.
  const crops = $derived(
    camera && camera.crops.length > 0
      ? camera.crops.map((crop) => ({ value: crop.name, label: `${t.profiles.crops[crop.name]} · ${crop.width}×${crop.height} px` }))
      : CROPS.map((crop) => ({ value: crop, label: t.profiles.crops[crop] })),
  );
  const crop = $derived(draft.devices.main_camera?.crop ?? "full");

  function setCrop(value: string): void {
    const main = draft.devices.main_camera;
    const chosen = CROPS.find((c) => c === value);
    if (main && chosen) main.crop = chosen === "full" ? null : chosen;
  }

  // -- Power outputs -------------------------------------------------------------------

  const power = $derived(connected ? (live.app.power ?? null) : null);
  // The outputs the box reports, or else those the profile names.
  const outputs = $derived.by((): { id: string; live: PowerOutput | null }[] => {
    const box = draft.devices.power;
    if (!box) return [];
    const reported = power?.outputs ?? [];
    const ids = [...reported.map((output) => output.id), ...Object.keys(box.outputs)];
    return [...new Set(ids)].map((id) => ({ id, live: reported.find((output) => output.id === id) ?? null }));
  });
  // What an output may feed: the profile's devices but the box and its sensor.
  const feedable = $derived(
    (Object.keys(draft.devices) as Role[]).filter((role) => role !== "power" && role !== "weather"),
  );

  function outputDraft(id: string) {
    const box = draft.devices.power;
    if (!box) return null;
    box.outputs[id] ??= { label: "", feeds: [] };
    return box.outputs[id];
  }

  function toggleFeed(id: string, role: Role): void {
    const output = outputDraft(id);
    if (!output) return;
    output.feeds = output.feeds.includes(role) ? output.feeds.filter((r) => r !== role) : [...output.feeds, role];
  }

  function outputState(output: PowerOutput | null): string {
    if (!output) return "";
    const parts = [output.on ? t.profiles.outputOn : t.profiles.outputOff];
    if (output.on && output.duty !== null) parts.push(`${formatDecimal(output.duty, locale, 0)} %`);
    return parts.join(" · ");
  }

  function kindName(id: string): string {
    const [kind, number] = id.split(":");
    return t.profiles.outputKind(kind ?? id, number ?? "");
  }
</script>

<section class="settings" aria-labelledby="settings-title">
  <h2 class="heading" id="settings-title">{t.profiles.settings}</h2>
  <fieldset {disabled}>
    <div class="grid">
      <TextField label={t.editor.name} bind:value={draft.name} maxlength={80} placeholder={t.editor.namePlaceholder} />
      <NumberField
        label={t.profiles.solveExposure}
        bind:value={draft.solveExposure}
        bind:valid
        min={0.01}
        max={120}
        unit="s"
        placeholder={String(SOLVE_EXPOSURE)}
        hint={t.profiles.solveExposureHint} />
      {#if draft.devices.main_camera}
        <label class="select">
          <span class="label muted">{t.profiles.crop}</span>
          <select class="select-field" value={crop} onchange={(event) => setCrop(event.currentTarget.value)}>
            {#each crops as option (option.value)}<option value={option.value}>{option.label}</option>{/each}
          </select>
          <span class="caption muted">{t.profiles.cropHint}</span>
        </label>
      {/if}
      <label class="select">
        <span class="label muted">{t.profiles.forecast}</span>
        <select
          class="select-field"
          value={draft.forecast ? "open-meteo" : "none"}
          onchange={(event) => (draft.forecast = event.currentTarget.value === "open-meteo")}>
          <option value="open-meteo">Open-Meteo</option>
          <option value="none">{t.profiles.noForecast}</option>
        </select>
        <span class="caption muted">{t.profiles.forecastHint}</span>
      </label>
    </div>

    {#if outputs.length > 0}
      <div class="outputs">
        <h3 class="label">{t.profiles.outputs}</h3>
        <ul>
          {#each outputs as { id, live: output } (id)}
            {@const saved = draft.devices.power?.outputs[id]}
            <li class="output">
              <div class="output-head">
                <span class="mono caption muted">{kindName(id)}</span>
                {#if output}<span class="caption muted">{outputState(output)}</span>{/if}
              </div>
              <TextField
                label={t.profiles.outputName}
                bind:value={
                  () => saved?.label ?? "",
                  (value) => {
                    const draftOutput = outputDraft(id);
                    if (draftOutput) draftOutput.label = value;
                  }
                }
                placeholder={output?.label ?? ""}
                maxlength={40} />
              {#if feedable.length > 0}
                <div class="feeds" role="group" aria-label={t.profiles.feeds}>
                  <span class="caption muted">{t.profiles.feeds}</span>
                  {#each feedable as role (role)}
                    <button
                      type="button"
                      class="feed"
                      aria-pressed={saved?.feeds.includes(role) ?? false}
                      onclick={() => toggleFeed(id, role)}>{t.roles[role]}</button>
                  {/each}
                </div>
              {/if}
            </li>
          {/each}
        </ul>
        <p class="caption muted">{t.profiles.outputsHint}</p>
      </div>
    {/if}
  </fieldset>
</section>

<style>
  .settings {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  fieldset {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    min-width: 0;
    margin: 0;
    padding: 0;
    border: 0;
  }
  .grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-3) var(--space-4);
    align-items: start;
  }
  .select {
    display: flex;
    flex-direction: column;
    gap: 6px;
    min-width: 0;
  }
  .outputs {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }
  h3 {
    margin: 0;
  }
  ul {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .output {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .output-head {
    display: flex;
    justify-content: space-between;
    gap: var(--space-2);
  }
  .feeds {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
  }
  .feed {
    min-height: 28px;
    padding: 0 var(--space-3);
    border: 1px solid var(--line);
    border-radius: 999px;
    background: var(--surface);
    color: var(--text);
    font-size: 12px;
    cursor: pointer;
  }
  .feed[aria-pressed="true"] {
    border-color: transparent;
    background: var(--accent-container);
    color: var(--on-accent-container);
  }
  .feed:disabled {
    cursor: default;
    opacity: 0.6;
  }
  @media (min-width: 768px) {
    .grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    ul {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
  @media (min-width: 1200px) {
    .grid {
      grid-template-columns: repeat(4, minmax(0, 1fr));
    }
  }
</style>
