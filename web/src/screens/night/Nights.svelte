<script lang="ts">
  // The nights' lists (#/plan/nights): Plan's by-hand side, for nights in front of people.
  // Each is a night's targets for this telescope, to stack for the visitors' phones or to
  // look at through the eyepiece; a new one is for tonight unless told otherwise.
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Chip from "../../components/Chip.svelte";
  import EmptyState from "../../components/EmptyState.svelte";
  import Icon from "../../components/Icon.svelte";
  import SegmentedControl from "../../components/SegmentedControl.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import TextField from "../../components/TextField.svelte";
  import { saveTour } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { errorText } from "../../lib/errors";
  import { formatNight } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { evening } from "../../lib/night";
  import { newId } from "../../lib/plan";
  import { planSide } from "../../lib/planside.svelte";
  import { href, router } from "../../lib/router.svelte";
  import type { NightList } from "../../lib/types";

  const t = $derived(i18n.t);
  const n = $derived(t.byHand);
  const owner = $derived(auth.owner);
  const lists = $derived(live.app.tour?.lists ?? []);
  const current = $derived(live.app.tour?.current ?? null);
  const zone = $derived.by(() => {
    const sites = live.app.sites;
    return (sites?.active ? sites.saved[sites.active]?.timezone : null) ?? undefined;
  });
  const today = $derived(evening(new Date(), zone));
  const coming = $derived(lists.filter((list) => list.night >= today));
  const past = $derived(lists.filter((list) => list.night < today).reverse());

  $effect(() => planSide.set("hand"));

  type Mode = NonNullable<NightList["mode"]>;
  let adding = $state(false);
  let night = $state("");
  let name = $state("");
  // The last list's: a telescope does the same every night.
  let mode = $state<Mode>("stack");
  let busy = $state(false);
  let error = $state("");

  function open(): void {
    night = today;
    name = "";
    mode = lists.at(-1)?.mode ?? "stack";
    error = "";
    adding = true;
  }

  async function add(): Promise<void> {
    busy = true;
    error = "";
    const id = newId(lists.map((list) => list.id));
    try {
      await saveTour({ id, night, name: name.trim(), mode, targets: [] });
      adding = false;
      router.go({ screen: "night", id });
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = false;
    }
  }
</script>

{#snippet row(list: NightList)}
  <li>
    <a href={href({ screen: "night", id: list.id })}>
      <span class="text">
        <span class="name">{formatNight(list.night, i18n.locale)}{list.name ? ` · ${list.name}` : ""}</span>
        <span class="muted small">{n.modes[list.mode ?? "stack"]} · {n.count(list.targets?.length ?? 0)}</span>
      </span>
      {#if current?.list === list.id}<Chip tone="accent">{n.following}</Chip>{:else if list.night === today}<Chip>{n.tonight}</Chip>{/if}
      <Icon name="chevronRight" />
    </a>
  </li>
{/snippet}

<div class="page">
  <h1>{n.title}</h1>
  <SegmentedControl
    label={n.side}
    options={[
      { value: "auto" as const, label: n.auto },
      { value: "hand" as const, label: n.hand },
    ]}
    value="hand"
    onchange={(side) => {
      planSide.set(side);
      if (side === "auto") router.go({ screen: "plan" });
    }} />
  <p class="muted">{n.hint}</p>

  {#if !owner}
    <p class="muted">{n.ownerOnly}</p>
  {:else if !lists.length}
    <EmptyState icon="visits" title={n.empty} body={n.emptyBody}>
      {#snippet action()}<Button variant="primary" onclick={open}>{n.add}</Button>{/snippet}
    </EmptyState>
  {:else}
    {#if coming.length}<ul>{#each coming as list (list.id)}{@render row(list)}{/each}</ul>{/if}
    <Button variant="primary" onclick={open}><Icon name="plus" size={20} />{n.add}</Button>
    {#if past.length}
      <h2>{n.past}</h2>
      <ul>{#each past as list (list.id)}{@render row(list)}{/each}</ul>
    {/if}
  {/if}
</div>

{#if adding}
  <Sheet title={n.add} onclose={() => (adding = false)}>
    <div class="fields">
      <label class="date">
        <span>{n.night}</span>
        <input type="date" bind:value={night} />
      </label>
      <TextField label={n.name} hint={n.nameHint} maxlength={80} bind:value={name} />
      <SegmentedControl
        label={n.mode}
        options={[
          { value: "stack" as Mode, label: n.modes.stack },
          { value: "eyepiece" as Mode, label: n.modes.eyepiece },
        ]}
        value={mode}
        onchange={(value) => (mode = value)} />
      <p class="muted small">{n.modeHints[mode]}</p>
      {#if error}<Banner icon="alert" tone="error">{error}</Banner>{/if}
    </div>
    {#snippet actions()}
      <Button variant="primary" {busy} disabled={!night} onclick={() => void add()}>{n.create}</Button>
    {/snippet}
  </Sheet>
{/if}

<style>
  .page,
  .fields {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
  }
  .page {
    padding-top: var(--space-4);
  }
  h1,
  h2,
  p {
    margin: 0;
  }
  h1 {
    font-size: 28px;
    line-height: 34px;
  }
  h2 {
    font-size: 17px;
    line-height: 24px;
  }
  .small {
    font-size: 13px;
    line-height: 18px;
  }
  ul {
    list-style: none;
    margin: 0;
    padding: 0;
    border-top: 1px solid var(--line);
  }
  li {
    border-bottom: 1px solid var(--line);
  }
  a {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    min-height: 60px;
    color: var(--text);
    text-decoration: none;
  }
  .text {
    display: flex;
    flex: 1;
    flex-direction: column;
    min-width: 0;
  }
  .name {
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  .date {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  input {
    min-height: var(--touch);
    padding: 0 var(--space-3);
    border: 1px solid var(--line);
    background: var(--surface);
    color: var(--text);
    font: inherit;
  }
</style>
