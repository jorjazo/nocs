<script lang="ts">
  // Add targets to a night's list without leaving it: catalog objects by name, and the
  // Moon and the planets for an eyepiece. Each tap adds one; the sheet stays open.
  import Button from "../../components/Button.svelte";
  import Icon from "../../components/Icon.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import TextField from "../../components/TextField.svelte";
  import { searchTargets } from "../../lib/api";
  import { errorText } from "../../lib/errors";
  import { i18n } from "../../lib/i18n";
  import { TOUR_BODIES, type TourBody } from "../../lib/night";
  import { objectName, objectSummary } from "../../lib/targets";
  import type { CatalogMatch, CatalogObject, TourTarget } from "../../lib/types";

  let {
    bodies,
    targets,
    failed = "",
    onadd,
    onclose,
  }: {
    bodies: boolean;
    targets: TourTarget[];
    // Why the last one could not be added: the page that knows is behind the sheet.
    failed?: string;
    onadd: (target: Omit<TourTarget, "id">) => void;
    onclose: () => void;
  } = $props();

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);
  let query = $state("");
  let matches = $state<CatalogMatch[]>([]);
  let searched = $state(false);
  let error = $state("");
  let seq = 0;

  $effect(() => {
    const text = query.trim();
    const id = ++seq;
    if (!text) {
      matches = [];
      searched = false;
      return;
    }
    const timer = setTimeout(() => {
      searchTargets(text, 20)
        .then((found) => {
          if (id !== seq) return;
          matches = found;
          searched = true;
          error = "";
        })
        .catch((e: unknown) => {
          if (id === seq) error = errorText(e, t);
        });
    }, 200);
    return () => clearTimeout(timer);
  });

  const objects = $derived(new Set(targets.map((target) => target.object)));
  const have = $derived(new Set(targets.map((target) => target.body)));

  function addObject(object: CatalogObject): void {
    onadd({ name: object.label, object: object.id, ra: object.ra, dec: object.dec });
  }

  function addBody(body: TourBody): void {
    onadd({ name: t.live.bodies[body], body });
  }
</script>

<Sheet title={t.planView.addTarget} {onclose}>
  <div class="fields">
    {#if bodies}
      <div class="bodies">
        {#each TOUR_BODIES as body (body)}
          <Button disabled={have.has(body)} onclick={() => addBody(body)}>{t.live.bodies[body]}</Button>
        {/each}
      </div>
    {/if}
    <TextField label={t.plan.search} hint={t.plan.searchHint} bind:value={query} />
    {#if failed || error}<p class="error" role="alert">{failed || error}</p>{/if}
    {#if searched && !matches.length}<p class="muted">{t.byHand.nothingFound}</p>{/if}
    <ul>
      {#each matches as { object } (object.id)}
        {@const added = objects.has(object.id)}
        <li>
          <button type="button" disabled={added} onclick={() => addObject(object)}>
            <span class="text">
              <span class="name">{objectName(object, locale)}</span>
              <span class="muted small">{objectSummary(object, t, locale)}</span>
            </span>
            <Icon name={added ? "check" : "plus"} size={20} />
          </button>
        </li>
      {/each}
    </ul>
  </div>
  {#snippet actions()}<Button variant="primary" onclick={onclose}>{t.sequence.row.done}</Button>{/snippet}
</Sheet>

<style>
  .fields {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .bodies {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  p {
    margin: 0;
  }
  ul {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  li button {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    width: 100%;
    min-height: 56px;
    padding: var(--space-1) 0;
    border: 0;
    border-bottom: 1px solid var(--line);
    background: transparent;
    color: var(--text);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  li button:disabled {
    color: var(--muted);
    cursor: default;
  }
  .text {
    display: flex;
    flex: 1;
    flex-direction: column;
    min-width: 0;
  }
  .name {
    font-weight: 600;
  }
  .small {
    font-size: 13px;
    line-height: 18px;
  }
  .error {
    color: var(--error);
  }
</style>
