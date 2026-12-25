<script lang="ts">
  // System → Preferences: about this screen, not the rig (they live in the browser):
  // the language, the theme, keeping the screen on; and the INDI properties, for
  // troubleshooting.
  import Card from "../../components/Card.svelte";
  import Icon from "../../components/Icon.svelte";
  import SegmentedControl from "../../components/SegmentedControl.svelte";
  import Toggle from "../../components/Toggle.svelte";
  import { i18n, LANGUAGE_NAMES } from "../../lib/i18n";
  import { LOCALES, prefs, THEMES } from "../../lib/prefs.svelte";
  import { href } from "../../lib/router.svelte";
  import { canKeepAwake } from "../../lib/secure";

  const t = $derived(i18n.t);
</script>

<Card id="prefs" title={t.boxView.prefs} subtitle={t.boxView.prefsHint}>
  <div class="pair">
    <label class="select">
      <span class="label muted">{t.language.label}</span>
      <select class="select-field" value={prefs.locale} onchange={(event) => {
          const locale = LOCALES.find((l) => l === event.currentTarget.value);
          if (locale) prefs.setLocale(locale);
        }}>
        {#each LOCALES as locale (locale)}<option value={locale}>{LANGUAGE_NAMES[locale]}</option>{/each}
      </select>
    </label>
    <div class="select">
      <span class="label muted">{t.boxView.theme}</span>
      <SegmentedControl
        label={t.boxView.theme}
        options={THEMES.map((value) => ({ value, label: t.boxView.themes[value] }))}
        value={prefs.theme}
        onchange={(value) => prefs.setTheme(value)} />
    </div>
  </div>
  {#if canKeepAwake()}
    <Toggle label={t.prefs.awake} hint={t.prefs.awakeHint} checked={prefs.awake} onchange={(on) => prefs.setAwake(on)} />
  {/if}
  <a class="advanced" href={href({ screen: "dev" })}>
    <span class="text">
      <span class="strong">{t.rig.advanced}</span>
      <span class="caption muted">{t.rig.advancedHint}</span>
    </span>
    <Icon name="chevronRight" />
  </a>
</Card>

<style>
  .pair {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
    gap: var(--space-3);
  }
  .select {
    display: flex;
    flex-direction: column;
    gap: 6px;
    min-width: 0;
  }
  .advanced {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
    color: var(--text);
    text-decoration: none;
  }
  .text {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .strong {
    font-weight: 600;
  }
  .advanced :global(.icon) {
    color: var(--faint);
  }
</style>
