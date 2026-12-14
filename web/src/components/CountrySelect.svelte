<script lang="ts">
  // The country whose Wi-Fi channels the radio uses (ADR 0028): one of those the
  // kernel knows, by its name in the app's language.
  import { countryChoices } from "../lib/countries";
  import { i18n } from "../lib/i18n";

  let {
    label,
    hint,
    value = $bindable(""),
  }: {
    label: string;
    hint?: string;
    // A country code, or "" while none is chosen.
    value?: string;
  } = $props();

  const id = $props.id();
  const t = $derived(i18n.t);
  const choices = $derived(countryChoices(i18n.locale));
</script>

<label class="select">
  <span class="label muted">{label}</span>
  <select class="select-field" bind:value aria-describedby={hint ? `${id}-hint` : undefined}>
    <option value="" disabled>{t.wifi.chooseCountry}</option>
    {#each choices as choice (choice.code)}
      <option value={choice.code}>{choice.name}</option>
    {/each}
  </select>
  {#if hint}<span class="hint muted" id="{id}-hint">{hint}</span>{/if}
</label>

<style>
  /* Drawn like TextField. */
  .select {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  select {
    width: 100%;
  }
  .hint {
    font-size: 13px;
    line-height: 18px;
  }
</style>
