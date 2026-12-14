<script lang="ts">
  // System → Sites (ADR 0038): the box's saved sites and the active one, whatever the
  // profile; the owner chooses which is active, opens one to edit it or adds one, and
  // a GPS with a fix offers the saved site it is at, or to save its position as a new
  // one. While a job holds the mount the active site stays as it is. A phone shows the
  // active site, and the list in a sheet.
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Card from "../../components/Card.svelte";
  import Chip from "../../components/Chip.svelte";
  import Icon from "../../components/Icon.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import { activateSite, useGpsSite } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { errorText } from "../../lib/errors";
  import { formatDecimal, formatPlain } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { router } from "../../lib/router.svelte";
  import { distance } from "../../lib/sites";
  import type { Site } from "../../lib/types";

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);

  const sites = $derived(live.app.sites ?? null);
  const active = $derived(sites?.active ?? null);
  const activeSite = $derived(active !== null ? (sites?.saved[active] ?? null) : null);
  const saved = $derived(
    Object.entries(sites?.saved ?? {}).sort(([, a], [, b]) => (a.name || "").localeCompare(b.name || "")),
  );

  // "33.4372° S · 70.6506° W · 570 m"
  function position(latitude: number, longitude: number, elevation: number | null): string {
    const parts = [
      `${formatDecimal(Math.abs(latitude), locale, 4)}° ${latitude < 0 ? t.boxView.south : t.boxView.north}`,
      `${formatDecimal(Math.abs(longitude), locale, 4)}° ${longitude < 0 ? t.boxView.west : t.boxView.east}`,
    ];
    if (elevation !== null) parts.push(`${formatPlain(elevation, locale)} m`);
    return parts.join(" · ");
  }
  const where = (site: Site) => position(site.latitude, site.longitude, site.elevation ?? 0);

  // A job holding the mount (a go to, a sequence, polar alignment) keeps the site.
  const locked = $derived(
    Object.values(live.app.jobs ?? {}).some(
      (job) => job.state === "running" && !job.suspended && job.resources.includes("mount"),
    ),
  );

  // What a GPS with a 3D fix offers: the saved site it is at, unless that is the
  // active one, or a new site where none is saved.
  const gps = $derived(live.app.gps?.connected && live.app.gps.fix === "3d" ? live.app.gps : null);
  const offer = $derived.by(() => {
    if (!gps || !auth.owner) return null;
    if (gps.site === null) {
      if (gps.latitude === null || gps.longitude === null) return null;
      return { text: t.boxView.gpsAtPosition(position(gps.latitude, gps.longitude, gps.elevation)), label: t.sites.gpsSave };
    }
    if (gps.site === active) return null;
    const site = sites?.saved[gps.site];
    if (!site) return null;
    const metres = gps.latitude !== null && gps.longitude !== null ? distance(site, { latitude: gps.latitude, longitude: gps.longitude }) : null;
    const name = site.name || t.sites.unnamed;
    return {
      text: metres === null ? t.sites.gpsAt(name) : t.boxView.gpsNear(formatPlain(Math.round(metres), locale), name),
      label: t.boxView.useSite(name),
    };
  });

  let busy = $state<string | null>(null);
  let error = $state("");
  let listOpen = $state(false);

  async function run(key: string, action: () => Promise<unknown>): Promise<void> {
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

  function edit(id: string | null): void {
    listOpen = false;
    router.go({ screen: "site", id });
  }
</script>

{#snippet list()}
  <ul class="sites">
    {#each saved as [id, site] (id)}
      <li class="site" class:active={id === active}>
        <button type="button" class="open" disabled={!auth.owner} onclick={() => edit(id)}>
          <span class="name-line">
            <span class="name">{site.name || t.sites.unnamed}</span>
            {#if id === active}<Chip tone="ok">{t.sites.active}</Chip>{/if}
          </span>
          <span class="mono caption muted">{where(site)}</span>
        </button>
        {#if id !== active && auth.owner}
          <Button small busy={busy === id} disabled={locked} onclick={() => void run(id, () => activateSite(id))}>
            {t.sites.use}
          </Button>
        {/if}
        {#if auth.owner}<span class="chevron" aria-hidden="true"><Icon name="chevronRight" size={18} /></span>{/if}
      </li>
    {/each}
  </ul>
  {#if offer}
    <div class="gps">
      <span class="gps-text"><Icon name="gps" size={18} />{offer.text}</span>
      <Button small busy={busy === "gps"} disabled={locked} onclick={() => void run("gps", () => useGpsSite())}>{offer.label}</Button>
    </div>
  {/if}
  {#if locked}
    <p class="locked caption"><Icon name="lock" size={16} />{t.boxView.siteLocked}</p>
  {/if}
  {#if error}<Banner icon="alert" tone="error">{error}</Banner>{/if}
{/snippet}

{#if sites}
  <Card id="site" title={t.boxView.sites} subtitle={t.boxView.sitesHint}>
    {#snippet actions()}
      {#if auth.owner && saved.length > 0}
        <Button small onclick={() => edit(null)}><Icon name="plus" size={16} />{t.boxView.addSite}</Button>
      {/if}
    {/snippet}

    {#if saved.length === 0}
      <Banner icon="alert" tone="warning">{t.boxView.noSite}</Banner>
      {#if auth.owner}
        <div><Button variant="primary" onclick={() => edit(null)}><Icon name="plus" size={18} />{t.boxView.addSite}</Button></div>
      {/if}
      {#if offer}
        <div class="gps">
          <span class="gps-text"><Icon name="gps" size={18} />{offer.text}</span>
          <Button small busy={busy === "gps"} onclick={() => void run("gps", () => useGpsSite())}>{offer.label}</Button>
        </div>
      {/if}
    {:else}
      <!-- Phones: the active site, and the whole list in a sheet. -->
      <div class="compact">
        {#if activeSite}
          <p class="name">{activeSite.name || t.sites.unnamed}</p>
          <p class="mono caption muted">{where(activeSite)}</p>
        {:else}
          <Banner icon="alert" tone="warning">{t.sites.noneActive}</Banner>
        {/if}
        <div><Button small onclick={() => (listOpen = true)}>{t.boxView.change}</Button></div>
      </div>
      <div class="full">{@render list()}</div>
    {/if}
  </Card>

  {#if listOpen}
    <Sheet title={t.boxView.sites} onclose={() => (listOpen = false)}>
      {#if auth.owner}
        <div><Button small onclick={() => edit(null)}><Icon name="plus" size={16} />{t.boxView.addSite}</Button></div>
      {/if}
      {@render list()}
    </Sheet>
  {/if}
{/if}

<style>
  .sites {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .site {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    padding: var(--space-2) var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .site.active {
    border-color: var(--accent);
  }
  .open {
    display: flex;
    flex: 1;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
    padding: var(--space-1) 0;
    border: 0;
    background: transparent;
    color: var(--text);
    text-align: left;
    cursor: pointer;
  }
  .open:disabled {
    cursor: default;
  }
  .name-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .name {
    font-weight: 600;
  }
  .chevron {
    display: inline-flex;
    color: var(--faint);
  }
  .gps {
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: var(--space-2);
    padding: var(--space-3);
    border: 1px solid color-mix(in srgb, var(--info) 50%, transparent);
    border-radius: var(--radius-md);
    background: color-mix(in srgb, var(--info) var(--tint), var(--surface));
  }
  .gps-text {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
  }
  .gps-text :global(.icon) {
    color: var(--info);
  }
  .locked {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
    color: var(--muted);
  }
  .compact {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .full {
    display: none;
    flex-direction: column;
    gap: var(--space-3);
  }
  @media (min-width: 768px) {
    .compact {
      display: none;
    }
    .full {
      display: flex;
    }
  }
</style>
