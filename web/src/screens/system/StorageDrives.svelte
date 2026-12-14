<script lang="ts">
  // System → Storage's destinations: the internal storage and each mounted drive,
  // with how full it is, the one frames go to and Use on the others (or Automatic);
  // Eject where nocs-system can eject a drive, and the drives plugged in but not
  // mounted, with the reason (ADR 0027). Format erases a whole drive into exFAT, from a
  // sheet that says what is lost.
  import Button from "../../components/Button.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import TextField from "../../components/TextField.svelte";
  import { ApiError, chooseDestination, ejectDrive, formatDrive } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { errorText } from "../../lib/errors";
  import { formatBytes } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import type { UsbDisk } from "../../lib/types";

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);

  const storage = $derived(live.app.storage ?? null);
  const destinations = $derived(storage?.destinations ?? []);
  const drives = $derived(destinations.filter((d) => d.removable));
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

  async function choose(destination: string): Promise<void> {
    busy = `use:${destination}`;
    error = "";
    try {
      await chooseDestination(destination);
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = null;
    }
  }

  function kind(destination: (typeof destinations)[number]): string {
    const parts = [
      destination.sd ? t.rig.storageSd : destination.internal ? t.rig.storageInternal : null,
      destination.system && !destination.internal ? t.rig.storageSystem : null,
      destination.fs,
      destination.writable ? null : t.rig.storageReadOnly,
    ];
    return parts.filter((part) => part !== null).join(" · ");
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

<ul class="destinations">
  {#each destinations as destination (destination.id)}
    {@const current = destination.id === storage?.destination}
    {@const used = destination.total > 0 ? 1 - destination.free / destination.total : 0}
    <li class="destination" class:current>
      <div class="line">
        <span class="name">{destination.label}</span>
        <span class="mono caption muted">{kind(destination)}</span>
        {#if current}
          <Chip tone="ok">{storage?.choice === "auto" ? t.boxView.activeAuto : t.sites.active}</Chip>
        {/if}
        <span class="buttons">
          {#if !current && auth.owner && destination.writable}
            <Button small busy={busy === `use:${destination.id}`} onclick={() => choose(destination.id)}>{t.sites.use}</Button>
          {/if}
          {#if destination.ejectable && auth.owner}
            {#if refused === destination.id}
              <ConfirmButton
                small
                label={t.drives.ejectAnyway}
                confirmLabel={t.drives.confirmEject}
                busy={busy === destination.id}
                onconfirm={() => eject(destination.id, destination.label, true)} />
            {:else}
              <Button small busy={busy === destination.id} onclick={() => eject(destination.id, destination.label)}>
                {t.drives.eject}
              </Button>
            {/if}
          {/if}
          {#if destination.formattable && destination.disk && auth.owner}
            {@const disk = destination.disk}
            <Button small variant="text" busy={busy === disk} onclick={() => openFormat(disk, destination.label, destination.label !== destination.id)}>
              {t.drives.format}
            </Button>
          {/if}
        </span>
      </div>
      <div
        class="meter"
        role="meter"
        aria-label={destination.label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(used * 100)}>
        <span style:width="{Math.round(used * 100)}%"></span>
      </div>
      <span class="mono caption muted">
        {t.rig.storageFree(formatBytes(destination.free, locale), formatBytes(destination.total, locale))}
      </span>
    </li>
  {/each}
  {#each unmounted as drive (drive.device)}
    <li class="destination">
      <div class="line">
        <span class="name">{drive.label}</span>
        <span class="caption muted">
          {drive.error ? (drive.fs ? "" : t.drives.formatBlank) : automount ? t.drives.unplug : drive.fs}
        </span>
        <span class="buttons">
          <!-- An ejected drive (no error) is powered off: it is not formatted. -->
          {#if drive.formattable && drive.error && auth.owner}
            <Button small variant="text" busy={busy === drive.disk} onclick={() => openFormat(drive.disk, drive.label, false)}>
              {t.drives.format}
            </Button>
          {:else}
            <Chip>{t.drives.notMounted}</Chip>
          {/if}
        </span>
      </div>
      {#if drive.error}<p class="error caption">{drive.error}</p>{/if}
    </li>
  {/each}
</ul>
{#if storage && storage.choice !== "auto" && auth.owner}
  <div>
    <Button small variant="text" busy={busy === "use:auto"} onclick={() => choose("auto")}>{t.boxView.chooseAuto}</Button>
  </div>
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
  .destinations {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .destination {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .destination.current {
    border-color: var(--accent);
  }
  .line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .name {
    font-weight: 600;
  }
  .buttons {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
    margin-left: auto;
  }
  .meter {
    height: 6px;
    border-radius: 3px;
    background: var(--high);
    overflow: hidden;
  }
  .meter span {
    display: block;
    height: 100%;
    border-radius: 3px;
    background: var(--info);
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
