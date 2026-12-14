<script lang="ts">
  // First run (create the owner passphrase, which also pairs this device) and
  // pairing with that passphrase: the same full-screen card. When Tailscale says
  // this is the owner's device, pairing needs no passphrase.
  import Banner from "../components/Banner.svelte";
  import Button from "../components/Button.svelte";
  import Chip from "../components/Chip.svelte";
  import SegmentedControl from "../components/SegmentedControl.svelte";
  import SetupFrame from "../components/SetupFrame.svelte";
  import TextField from "../components/TextField.svelte";
  import ThemeButton from "../components/ThemeButton.svelte";
  import { ApiError } from "../lib/api";
  import { auth } from "../lib/auth.svelte";
  import { suggestDeviceName } from "../lib/device";
  import { errorText } from "../lib/errors";
  import { i18n } from "../lib/i18n";
  import { LOCALES, prefs } from "../lib/prefs.svelte";

  let { mode }: { mode: "setup" | "pair" } = $props();

  const t = $derived(i18n.t);
  const setup = $derived(mode === "setup");

  let name = $state("");
  // Follow the language with the suggested name until the user edits it.
  let suggested = "";
  $effect(() => {
    const suggestion = suggestDeviceName(i18n.t);
    if (name === suggested) name = suggestion;
    suggested = suggestion;
  });
  let passphrase = $state("");
  let busy = $state(false);
  let tailscaleBusy = $state(false);
  const tailscale = $derived(setup ? null : (auth.status?.tailscale ?? null));
  let error = $state("");
  let passphraseError = $state("");
  let lockedUntil = $state(0);
  let now = $state(Date.now());

  const lockedFor = $derived(Math.max(0, Math.ceil((lockedUntil - now) / 1000)));
  $effect(() => {
    if (lockedUntil <= Date.now()) return;
    const timer = setInterval(() => (now = Date.now()), 1000);
    return () => clearInterval(timer);
  });

  async function pairWithTailscale(): Promise<void> {
    error = "";
    tailscaleBusy = true;
    try {
      await auth.pairTailscale(name.trim());
    } catch (e) {
      // Refused (Tailscale changed its mind) or set up meanwhile: ask the server again.
      if (e instanceof ApiError && (e.status === 403 || e.status === 409)) await auth.refresh();
      error = errorText(e, t);
    } finally {
      tailscaleBusy = false;
    }
  }

  async function submit(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    error = "";
    passphraseError = "";
    // The server counts characters after NFC normalization.
    if ([...passphrase.normalize("NFC")].length < 8) {
      passphraseError = t.passphrase.tooShort;
      return;
    }
    busy = true;
    try {
      if (setup) await auth.setUp(passphrase, name.trim());
      else await auth.pair(passphrase, name.trim());
      passphrase = "";
    } catch (e) {
      if (e instanceof ApiError && e.status === 403) {
        passphraseError = t.passphrase.wrong;
      } else if (e instanceof ApiError && e.status === 429) {
        lockedUntil = Date.now() + (e.retryAfter ?? 60) * 1000;
        now = Date.now();
      } else if (e instanceof ApiError && e.status === 409) {
        // Someone else set it up first, or it was reset: ask again.
        await auth.refresh();
      } else {
        error = errorText(e, t);
      }
    } finally {
      busy = false;
    }
  }
</script>

<SetupFrame>
  {#snippet aside()}
    <SegmentedControl
      label={t.language.label}
      options={LOCALES.map((locale) => ({ value: locale, label: locale.toUpperCase() }))}
      value={prefs.locale}
      onchange={(locale) => prefs.setLocale(locale)} />
    <ThemeButton />
  {/snippet}

  <article class="setup-card">
    <header>
      {#if !setup}<span class="eyebrow"><Chip tone="accent">{t.pair.eyebrow}</Chip></span>{/if}
      <h1 class="display">{setup ? t.firstRun.title : t.pair.title}</h1>
      <p class="lead">{setup ? t.firstRun.body : t.pair.body}</p>
    </header>

    {#if auth.revoked && !setup}
      <Banner icon="alert" tone="warning">{t.pair.revoked}</Banner>
    {/if}

    <form class="form" onsubmit={submit} novalidate>
      {#snippet passphraseField()}
        <TextField
          label={t.passphrase.label}
          hint={setup ? t.firstRun.passphraseHint : undefined}
          error={passphraseError || undefined}
          placeholder={setup ? t.passphrase.placeholder : undefined}
          type="password"
          autocomplete={setup ? "new-password" : "current-password"}
          bind:value={passphrase}
          required
          minlength={8} />
      {/snippet}

      {#if setup}{@render passphraseField()}{/if}
      <TextField label={t.device.name} hint={t.device.nameHint} bind:value={name} required maxlength={64} />
      {#if tailscale}
        <div class="tailscale">
          <p>{t.pair.tailscale(tailscale.login)}</p>
          <Button variant="primary" wide busy={tailscaleBusy} disabled={!name.trim() || busy} onclick={pairWithTailscale}>
            {t.pair.tailscaleSubmit}
          </Button>
        </div>
        <p class="or label muted"><span>{t.pair.orPassphrase}</span></p>
      {/if}
      {#if !setup}{@render passphraseField()}{/if}

      {#if error}<Banner icon="alert" tone="error">{error}</Banner>{/if}

      <div class="actions">
        <Button
          variant={tailscale ? "secondary" : "primary"}
          type="submit"
          wide
          {busy}
          disabled={!name.trim() || lockedFor > 0 || tailscaleBusy}>
          {setup ? t.firstRun.submit : t.pair.submit}
        </Button>
        {#if lockedFor}<p class="caption locked" role="status">{t.passphrase.locked(lockedFor)}</p>{/if}
        {#if !setup && auth.status?.observer}
          <Button variant="text" wide onclick={() => (auth.wantsPair = false)}>{t.pair.watch}</Button>
        {/if}
      </div>
    </form>

    {#if !setup}<p class="caption muted forgot">{t.pair.forgot}</p>{/if}
  </article>
</SetupFrame>

<style>
  .eyebrow {
    display: flex;
    margin-bottom: var(--space-2);
  }
  .form {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
  }
  .tailscale {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding: var(--space-4);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--raised);
  }
  .or {
    display: flex;
    align-items: center;
    gap: var(--space-3);
  }
  .or::before,
  .or::after {
    content: "";
    flex: 1;
    height: 1px;
    background: var(--line);
  }
  .actions {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding-top: var(--space-2);
  }
  .locked {
    color: var(--error);
    text-align: center;
  }
  .forgot {
    padding-top: var(--space-4);
    border-top: 1px solid var(--line);
  }
</style>
