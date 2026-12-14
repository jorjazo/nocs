<script lang="ts">
  // System (docs/ux.md §7, "System"): the box, whatever the profile — its status, the
  // saved sites, its network, its storage, updates, who may use it, and this
  // screen's preferences, as cards in two columns from 1000 px. Each change applies
  // at once. #/system/<card> scrolls to a card; a site's editor opens over it.
  import { tick } from "svelte";
  import ScreenHeader from "../../components/ScreenHeader.svelte";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { router } from "../../lib/router.svelte";
  import AccessCard from "./AccessCard.svelte";
  import NetworkCard from "./NetworkCard.svelte";
  import PrefsCard from "./PrefsCard.svelte";
  import SiteEditor from "./SiteEditor.svelte";
  import SitesCard from "./SitesCard.svelte";
  import StatusCard from "./StatusCard.svelte";
  import StorageCard from "./StorageCard.svelte";
  import UpdatesCard from "./UpdatesCard.svelte";

  const t = $derived(i18n.t);

  // Scrolled to the card a link names, once the state is in.
  $effect(() => {
    const route = router.route;
    if (route.screen !== "system" || !route.section || !live.synced) return;
    const section = route.section;
    void tick().then(() => document.getElementById(`system-${section}`)?.scrollIntoView({ block: "start" }));
  });
  const editing = $derived(router.route.screen === "site" ? router.route : null);
</script>

<ScreenHeader title={t.tabs.system} description={t.boxView.description} />

{#if !live.synced}
  <p class="loading muted" role="status">{t.boot.loading}</p>
{:else}
  <div class="grid">
    <StatusCard />
    <SitesCard />
    <NetworkCard />
    <StorageCard />
    <UpdatesCard />
    <AccessCard />
    <PrefsCard />
  </div>
{/if}

{#if editing}
  {#key editing.id}<SiteEditor id={editing.id} />{/key}
{/if}

<style>
  .loading {
    padding: var(--space-8) 0;
  }
  .grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-4);
    align-items: start;
    padding-bottom: var(--space-8);
  }
  @media (min-width: 1000px) {
    .grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: var(--space-6);
    }
  }
</style>
