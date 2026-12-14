<script lang="ts">
  // System → Storage: where frames are saved (the internal storage and the USB
  // drives, each with how full it is), and the file share that serves them to
  // computers (ADR 0039).
  import Card from "../../components/Card.svelte";
  import { formatBytes } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { storageAttention } from "../../lib/sections";
  import Share from "./Share.svelte";
  import StorageDrives from "./StorageDrives.svelte";

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);

  const storage = $derived(live.app.storage ?? null);
  const destination = $derived(storage?.destinations.find((d) => d.id === storage.destination) ?? null);
  const attention = $derived(storageAttention(storage, live.app.share));
</script>

{#if storage}
  <Card
    id="storage"
    title={t.rig.storage}
    subtitle={destination
      ? `${destination.label} · ${t.rig.storageFree(formatBytes(destination.free, locale), formatBytes(destination.total, locale))}`
      : t.rig.storageNone}
    status={attention ? { tone: attention === "problem" ? "error" : "warning", text: t.rig.attention[attention] } : null}>
    {#if storage.error}<p class="error">{storage.error}</p>{/if}
    <StorageDrives />
    <Share />
  </Card>
{/if}

<style>
  .error {
    color: var(--error);
    overflow-wrap: anywhere;
  }
</style>
