<script lang="ts">
  import type { Snippet } from "svelte";
  import Chip, { type Tone } from "./Chip.svelte";

  // One of System's cards (docs/ux.md §7, "System"): a title, a line that says what
  // it holds, a chip when something needs a look, actions at its top right.
  let {
    id,
    title,
    subtitle,
    status,
    actions,
    wide = false,
    children,
  }: {
    // Its anchor: #/system/<id> scrolls to it.
    id: string;
    title: string;
    subtitle?: string | null;
    status?: { tone: Tone; text: string } | null;
    actions?: Snippet;
    // Across both columns of the grid.
    wide?: boolean;
    children: Snippet;
  } = $props();
</script>

<section class="card box-card" class:wide id="system-{id}" aria-labelledby="system-{id}-title">
  <header>
    <div class="titles">
      <h2 class="heading" id="system-{id}-title">{title}</h2>
      {#if subtitle}<p class="subtitle">{subtitle}</p>{/if}
    </div>
    {#if status}<Chip tone={status.tone}>{status.text}</Chip>{/if}
    {#if actions}<div class="actions">{@render actions()}</div>{/if}
  </header>
  <div class="body">{@render children()}</div>
</section>

<style>
  .box-card {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    min-width: 0;
    padding-top: var(--space-6);
    padding-bottom: var(--space-6);
    scroll-margin-top: calc(var(--header-height) + var(--space-4));
  }
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    gap: var(--space-2) var(--space-3);
  }
  .titles {
    flex: 1 1 12rem;
    min-width: 0;
  }
  .subtitle {
    color: var(--muted);
    font-size: 13px;
    line-height: 18px;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .body {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    min-width: 0;
  }
  @media (min-width: 1000px) {
    .wide {
      grid-column: 1 / -1;
    }
  }
</style>
