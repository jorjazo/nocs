<script lang="ts">
  // Rig → Settings → Android app. In a browser: what the app adds, and the box's
  // copy of it to install (when its package has one). In the app: its own settings.
  import Button from "../../components/Button.svelte";
  import Section from "../../components/Section.svelte";
  import { ANDROID_APP_URL, androidApp } from "../../lib/android";
  import { getHealth } from "../../lib/api";
  import { i18n } from "../../lib/i18n";

  const t = $derived(i18n.t);
  const app = androidApp();

  let offered = $state(false);
  $effect(() => {
    if (app) return;
    getHealth()
      .then((health) => (offered = health.android_app))
      .catch(() => (offered = false));
  });
</script>

{#if app}
  <Section id="android" title={t.android.title} summary={t.android.inApp}>
    <p class="muted">{t.android.inAppBody}</p>
    <div class="buttons">
      <Button onclick={() => app.openSettings()}>{t.android.settings}</Button>
    </div>
  </Section>
{:else if offered}
  <Section id="android" title={t.android.title} summary={t.android.summary}>
    <p class="muted">{t.android.body}</p>
    <div class="download">
      <a href={ANDROID_APP_URL} download="nocs.apk">{t.android.download}</a>
      <span class="caption muted">{t.android.downloadHint}</span>
    </div>
  </Section>
{/if}

<style>
  p {
    margin: 0 0 var(--space-3);
  }
  .buttons {
    display: flex;
    gap: var(--space-2);
  }
  .download {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .download a {
    display: inline-flex;
    align-items: center;
    min-height: var(--touch);
    color: var(--accent);
    font-weight: 600;
    text-decoration: none;
  }
</style>
