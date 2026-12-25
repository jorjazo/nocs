<script lang="ts">
  // System → Access, for the owner (ADR 0014): this device, the other paired devices,
  // whether others may watch without pairing, and the owner passphrase. Observers are
  // offered to pair by the app's banner instead.
  import Button from "../../components/Button.svelte";
  import Card from "../../components/Card.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import TextField from "../../components/TextField.svelte";
  import Toggle from "../../components/Toggle.svelte";
  import { changePassphrase, listDevices, revokeDevice, setObserver } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { errorText } from "../../lib/errors";
  import { formatDateTime } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import type { PairedDevice } from "../../lib/types";

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);

  let devices = $state<PairedDevice[] | null>(null);
  let error = $state("");
  let busy = $state<string | null>(null);

  async function load(): Promise<void> {
    try {
      devices = await listDevices();
    } catch (e) {
      error = errorText(e, t);
    }
  }
  $effect(() => {
    if (auth.owner) void load();
  });
  const others = $derived((devices ?? []).filter((device) => !device.current));
  const summary = $derived(
    devices
      ? [t.access.others(others.length), auth.status?.observer ? t.access.watching : null].filter(Boolean).join(" · ")
      : null,
  );

  // -- The passphrase ------------------------------------------------------------------

  let changing = $state(false);
  let current = $state("");
  let next = $state("");
  let again = $state("");
  let passError = $state("");
  let passDone = $state(false);
  const passProblem = $derived(
    next && next.length < 8 ? t.boxView.passphraseShort : again && again !== next ? t.boxView.passphraseMismatch : "",
  );

  async function savePassphrase(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (passProblem || !current || !next || next !== again) return;
    busy = "passphrase";
    passError = "";
    try {
      await changePassphrase(current, next);
      changing = false;
      passDone = true;
      [current, next, again] = ["", "", ""];
    } catch (e) {
      passError = errorText(e, t);
    } finally {
      busy = null;
    }
  }

  async function access(key: string, action: () => Promise<void>): Promise<void> {
    busy = key;
    error = "";
    try {
      await action();
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = null;
    }
  }
</script>

{#if auth.owner && auth.status?.device}
  {@const me = auth.status.device}
  <Card id="access" title={t.access.title} subtitle={summary}>
    {#snippet actions()}
      <Button
        small
        onclick={() => {
          changing = true;
          passDone = false;
        }}>{t.boxView.changePassphrase}</Button>
    {/snippet}
    <ul class="devices">
      <li class="device">
        <span class="text">
          <span class="name-line"><span class="name">{me.name}</span><Chip tone="ok">{t.access.thisDevice}</Chip></span>
          <span class="mono caption muted">{t.access.pairedSince(formatDateTime(me.created, locale))}</span>
        </span>
        <ConfirmButton
          small
          label={t.access.unpair}
          confirmLabel={t.access.confirmUnpair}
          busy={busy === "me"}
          onconfirm={() => access("me", () => auth.unpair())} />
      </li>
      {#each others as device (device.id)}
        <li class="device">
          <span class="text">
            <span class="name">{device.name}</span>
            <span class="mono caption muted">{t.access.lastUsed(formatDateTime(device.last_used, locale))}</span>
          </span>
          <ConfirmButton
            small
            label={t.access.revoke}
            confirmLabel={t.access.confirmRevoke}
            busy={busy === device.id}
            onconfirm={() =>
              access(device.id, async () => {
                await revokeDevice(device.id);
                await load();
              })} />
        </li>
      {/each}
    </ul>
    {#if devices && others.length === 0}<p class="caption muted">{t.access.noDevices}</p>{/if}
    <div class="observers">
      <Toggle
        label={t.access.observers}
        hint={t.access.observersHint}
        checked={auth.status.observer}
        disabled={busy === "observer"}
        onchange={(enabled) =>
          access("observer", async () => {
            await setObserver(enabled);
            await auth.refresh();
          })} />
    </div>
    {#if passDone}<p class="muted" role="status">{t.boxView.passphraseChanged}</p>{/if}
    {#if error}<p class="error">{error}</p>{/if}
  </Card>

  {#if changing}
    <Sheet title={t.boxView.changePassphrase} onclose={() => (changing = false)}>
      <form class="form" onsubmit={savePassphrase}>
        <TextField label={t.boxView.passphraseCurrent} type="password" autocomplete="current-password" bind:value={current} required />
        <TextField
          label={t.boxView.passphraseNew}
          hint={t.boxView.passphraseHint}
          type="password"
          autocomplete="new-password"
          bind:value={next}
          minlength={8}
          required />
        <TextField
          label={t.boxView.passphraseAgain}
          type="password"
          autocomplete="new-password"
          bind:value={again}
          error={passProblem || undefined}
          required />
        {#if passError}<p class="error">{passError}</p>{/if}
        <div>
          <Button variant="primary" type="submit" busy={busy === "passphrase"} disabled={!current || !next || next !== again || !!passProblem}>
            {t.boxView.passphraseSave}
          </Button>
        </div>
      </form>
    </Sheet>
  {/if}
{/if}

<style>
  .devices {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .device {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .text {
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }
  .name-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .name {
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  .observers {
    padding: 0 var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
  }
  .form {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .error {
    color: var(--error);
    overflow-wrap: anywhere;
  }
</style>
