<script lang="ts">
  // A saved site (ADR 0038), in a panel over System: its name and position, typed by
  // hand, pasted, or filled from the mount's own site, a USB GPS's fix or where this
  // device is (ADR 0042), and its time zone (ADR 0052): the one at its position unless
  // one is chosen. A site that is not the active one may become it as it is saved.
  // The horizon is kept as it is: the app does not edit it yet.
  import { untrack } from "svelte";
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import SitePosition from "../../components/SitePosition.svelte";
  import TextField from "../../components/TextField.svelte";
  import Toggle from "../../components/Toggle.svelte";
  import { activateSite, addSite, deleteSite, getSiteZones, putSite } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { errorText } from "../../lib/errors";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { router } from "../../lib/router.svelte";
  import type { SavedSite, Site } from "../../lib/types";

  let { id }: { id: string | null } = $props();

  const t = $derived(i18n.t);
  const sites = $derived(live.app.sites ?? null);
  const isActive = $derived(id !== null && sites?.active === id);

  // The editor is re-created for another site (App keys it by id), and starts
  // from the site as the state has it then.
  const saved: SavedSite | null = untrack(() => (id !== null ? (live.app.sites?.saved[id] ?? null) : null));
  // What the state adds (the zone in effect) is not part of the site.
  const original: Site | null = saved ? withoutZone(saved) : null;
  const missing = untrack(() => id !== null && original === null);
  let name = $state(original?.name ?? "");
  let latitude = $state<number | null>(original?.latitude ?? null);
  let longitude = $state<number | null>(original?.longitude ?? null);
  let elevation = $state<number | null>(original?.elevation ?? null);
  let timezone = $state(original?.timezone ?? "");
  let zones = $state<string[]>([]);
  $effect(() => {
    getSiteZones()
      .then((list) => (zones = list))
      .catch(() => {});
  });
  // The zone in effect while none is chosen (the server works it out on save).
  const automatic = $derived(original && !original.timezone && saved ? t.sites.timeZoneAuto(saved.zone) : t.sites.timeZoneAutoNew);
  // New sites are usually where the rig stands now; a saved one is opened to edit it.
  let activate = $state(untrack(() => id === null));
  let positionValid = $state(true);

  const problem = $derived.by(() => {
    if (!name.trim()) return t.sites.needName;
    if (latitude === null || longitude === null) return t.sites.needPosition;
    if (timezone.trim() && zones.length > 0 && !zones.includes(timezone.trim())) return t.sites.unknownZone;
    return "";
  });
  const valid = $derived(!problem && positionValid);

  let busy = $state<"save" | "delete" | null>(null);
  let error = $state("");

  function site(): Site | null {
    if (latitude === null || longitude === null) return null;
    const zone = timezone.trim() || null;
    return { ...original, name: name.trim(), latitude, longitude, elevation: elevation ?? 0, timezone: zone };
  }

  function withoutZone(site: SavedSite): Site {
    const { zone: _, ...rest } = site;
    return rest;
  }

  async function save(): Promise<void> {
    const edited = site();
    if (!edited) return;
    busy = "save";
    error = "";
    try {
      if (id === null) {
        const created = await addSite(edited);
        if (activate) await activateSite(created);
      } else {
        await putSite(id, edited);
        if (activate && !isActive) await activateSite(id);
      }
      close();
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = null;
    }
  }

  function close(): void {
    router.go({ screen: "system", section: "site" });
  }

  async function remove(): Promise<void> {
    if (id === null) return;
    busy = "delete";
    error = "";
    try {
      await deleteSite(id);
      close();
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = null;
    }
  }
</script>

<Sheet title={id === null ? t.sites.newTitle : t.sites.editTitle} panel onclose={close}>
  {#if missing}
    <Banner icon="alert" tone="error">{t.sites.notFound}</Banner>
  {:else}
    <form
      id="site-form"
      class="sections"
      onsubmit={(event) => {
        event.preventDefault();
        if (valid) void save();
      }}>
      <fieldset class="section" disabled={!auth.owner}>
        <TextField label={t.sites.name} bind:value={name} maxlength={80} placeholder={t.sites.namePlaceholder} />
      </fieldset>

      <fieldset class="section" disabled={!auth.owner}>
        <legend class="label muted">{t.boxView.getPosition}</legend>
        <SitePosition bind:latitude bind:longitude bind:elevation bind:valid={positionValid} editing={id} />
        <TextField label={t.sites.timeZone} hint={t.sites.timeZoneHint} bind:value={timezone} maxlength={64} placeholder={automatic} list="site-zones" />
        <datalist id="site-zones">
          {#each zones as zone (zone)}<option value={zone}></option>{/each}
        </datalist>
      </fieldset>

      {#if isActive}
        <div class="active">
          <Chip tone="ok">{t.sites.active}</Chip>
          <span class="caption muted">{t.sites.isActive}</span>
        </div>
      {:else}
        <div class="activate">
          <Toggle label={t.sites.activate} hint={t.sites.activateHint} checked={activate} onchange={(value) => (activate = value)} />
        </div>
      {/if}

      {#if problem && auth.owner}<p class="caption muted">{problem}</p>{/if}
      {#if error}<Banner icon="alert" tone="error">{error}</Banner>{/if}
    </form>
  {/if}

  {#snippet actions()}
    {#if auth.owner && !missing}
      {#if id !== null}
        <ConfirmButton
          label={t.sites.delete}
          confirmLabel={t.sites.confirmDelete}
          busy={busy === "delete"}
          onconfirm={() => void remove()} />
      {/if}
      <Button onclick={close}>{t.boxView.cancel}</Button>
      <Button variant="primary" busy={busy === "save"} disabled={!valid} onclick={() => void save()}>{t.sites.save}</Button>
    {:else}
      <Button onclick={close}>{t.boxView.cancel}</Button>
    {/if}
  {/snippet}
</Sheet>

<style>
  .sections {
    display: flex;
    flex-direction: column;
    gap: var(--space-6);
  }
  .section {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    min-width: 0;
    margin: 0;
    padding: 0;
    border: 0;
  }
  legend {
    padding: 0;
    margin-bottom: var(--space-2);
  }
  .active {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .activate {
    padding: 0 var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
</style>
