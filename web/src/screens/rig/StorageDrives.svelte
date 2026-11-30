<script lang="ts">
  // Rig's USB drives: the mounted ones with Eject where nocs-system can eject
  // them, and the ones plugged in but not mounted, with the reason (ADR 0027).
  // Format erases a whole drive into exFAT, from a sheet that says what is lost.
  import Button from "../../components/Button.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import DeviceRow from "../../components/DeviceRow.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import TextField from "../../components/TextField.svelte";
  import { ApiError, ejectDrive, formatDrive } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { errorText } from "../../lib/errors";
  import { formatBytes } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import type { UsbDisk } from "../../lib/types";

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);

  const storage = $derived(live.app.storage ?? null);
  const drives = $derived((storage?.destinations ?? []).filter((d) => d.removable));
  const unmounted = $derived(storage?.unmounted ?? []);
  // Where NOCS mounts drives itself, one that is not mounted and has no error
  // was ejected and is still plugged in.
  const automount = $derived(live.app.system?.operations.includes("storage.mount") ?? false);

  let busy = $state<string | null>(null);
  let error = $state("");
  // Refused because a job runs: offer to eject anyway.
  let refused = $state<string | null>(null);
  let ejected = $state<{ id: string; label: string } | null>(null);

  async function eject(id: string, label: string, force = false): Promise<void> {
    busy = id;
    error = "";
    refused = null;
    ejected = null;
    try {
      await ejectDrive(id, force);
      ejected = { id, label };
    } catch (e) {
      error = errorText(e, t);
      // A frame being saved refuses a forced eject too: the message says to retry.
      if (e instanceof ApiError && e.status === 409 && !force) refused = id;
    } finally {
      busy = null;
    }
  }

  // exFAT labels hold 11 characters; a drive without a name of its own gets NOCS.
  const LABEL_LENGTH = 11;
  // The disk as it was when the sheet opened: its identity tells nocsd if another
  // drive took its name meanwhile.
  let formatting = $state<{ disk: UsbDisk; title: string } | null>(null);
  let name = $state("");
  let formatError = $state("");
  let formatRefused = $state(false);
  let formatted = $state<string | null>(null);

  function openFormat(diskName: string, label: string, named: boolean): void {
    const disk = (storage?.disks ?? []).find((d) => d.name === diskName);
    if (!disk) return;
    formatting = { disk, title: disk.model || label };
    name = named && label.length <= LABEL_LENGTH ? label : "NOCS";
    formatError = "";
    formatRefused = false;
    error = "";
    ejected = null;
    formatted = null;
  }

  async function format(force = false): Promise<void> {
    if (!formatting) return;
    const { disk } = formatting;
    busy = disk.name;
    formatError = "";
    try {
      await formatDrive(disk, name, force);
      formatted = name.trim() || "NOCS";
      formatting = null;
    } catch (e) {
      // The sheet may have been closed meanwhile: then the section shows it.
      if (formatting) formatError = errorText(e, t);
      else error = errorText(e, t);
      formatRefused = e instanceof ApiError && e.status === 409 && !force;
    } finally {
      busy = null;
    }
  }
</script>

{#if drives.length > 0 || unmounted.length > 0}
  <h4 class="label muted subsection">{t.drives.title}</h4>
  <ul class="rows">
    {#each drives as drive (drive.id)}
      <DeviceRow icon="storage" title={drive.label} subtitle="{drive.fs} · {formatBytes(drive.free, locale)}">
        {#snippet trailing()}
          {#if drive.formattable && drive.disk && auth.owner}
            {@const disk = drive.disk}
            <Button variant="text" busy={busy === disk} onclick={() => openFormat(disk, drive.label, drive.label !== drive.id)}>
              {t.drives.format}
            </Button>
          {/if}
          {#if drive.ejectable && auth.owner}
            {#if refused === drive.id}
              <ConfirmButton
                label={t.drives.ejectAnyway}
                confirmLabel={t.drives.confirmEject}
                busy={busy === drive.id}
                onconfirm={() => eject(drive.id, drive.label, true)} />
            {:else}
              <Button busy={busy === drive.id} onclick={() => eject(drive.id, drive.label)}>{t.drives.eject}</Button>
            {/if}
          {/if}
        {/snippet}
      </DeviceRow>
    {/each}
    {#each unmounted as drive (drive.device)}
      <DeviceRow
        icon="storage"
        title={drive.label}
        subtitle={drive.error ? (drive.fs ? undefined : t.drives.formatBlank) : automount ? t.drives.unplug : drive.fs || undefined}
        error={drive.error}>
        {#snippet trailing()}
          <!-- An ejected drive (no error) is powered off: it is not formatted. -->
          {#if drive.formattable && drive.error && auth.owner}
            <Button variant="text" busy={busy === drive.disk} onclick={() => openFormat(drive.disk, drive.label, false)}>
              {t.drives.format}
            </Button>
          {:else}
            <Chip>{t.drives.notMounted}</Chip>
          {/if}
        {/snippet}
      </DeviceRow>
    {/each}
  </ul>
{/if}
<!-- Outside the list: a drive ejected, or lost while being formatted, may leave it empty. -->
{#if error}<p class="error">{error}</p>{/if}
{#if ejected && !drives.some((d) => d.id === ejected?.id)}
  <p class="muted" role="status">{t.drives.ejected(ejected.label)}</p>
{/if}
{#if formatted}<p class="muted" role="status">{t.drives.formatted(formatted)}</p>{/if}

{#if formatting}
  <Sheet title={t.drives.formatTitle(formatting.title)} onclose={() => (formatting = null)}>
    <div class="form">
      <p>{t.drives.formatBody(formatBytes(formatting.disk.size, locale))}</p>
      {#if formatting.disk.drives.length > 0}
        <p class="muted">{t.drives.formatHolds(formatting.disk.drives.join(", "))}</p>
      {/if}
      <TextField label={t.drives.formatLabel} hint={t.drives.formatLabelHint} bind:value={name} maxlength={LABEL_LENGTH} />
      {#if formatError}<p class="error">{formatError}</p>{/if}
      <div>
        <ConfirmButton
          label={formatRefused ? t.drives.formatAnyway : t.drives.formatButton}
          confirmLabel={t.drives.confirmFormat}
          busy={busy === formatting.disk.name}
          onconfirm={() => format(formatRefused)} />
      </div>
    </div>
  </Sheet>
{/if}

<style>
  .subsection {
    margin: var(--space-4) 0 0;
  }
  .rows {
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .form {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .form p {
    margin: 0;
  }
  .error {
    color: var(--error);
    overflow-wrap: anywhere;
  }
</style>
