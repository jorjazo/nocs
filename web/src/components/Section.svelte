<script lang="ts">
  import type { Snippet } from "svelte";
  import Chip, { type Tone } from "./Chip.svelte";
  import Icon from "./Icon.svelte";

  // A card whose header opens and closes it: one of Tonight's. Closed, the header
  // still says how it stands: a summary, and a chip when something needs a look
  // (docs/ux.md §1). Tonight decides which are open and keeps it.
  let {
    id,
    title,
    summary,
    status,
    open,
    ontoggle,
    children,
  }: {
    id: string;
    title: string;
    // A line under the title while closed ("15 GB free").
    summary?: string | null;
    // Shown open or closed: a problem never hides in a closed card.
    status?: { tone: Tone; text: string } | null;
    open: boolean;
    ontoggle: (open: boolean) => void;
    children: Snippet;
  } = $props();

  const key = $derived(`tonight-${id}`);
</script>

<section class="section card" id={key} aria-labelledby="{key}-title">
  <h2 class="head">
    <button type="button" aria-expanded={open} aria-controls="{key}-body" onclick={() => ontoggle(!open)}>
      <span class="text">
        <span class="heading" id="{key}-title">{title}</span>
        {#if summary && !open}<span class="summary">{summary}</span>{/if}
      </span>
      {#if status}<Chip tone={status.tone}>{status.text}</Chip>{/if}
      <span class="chevron" class:open aria-hidden="true"><Icon name="chevronDown" /></span>
    </button>
  </h2>
  <!-- Hidden rather than removed: what is typed or running inside survives closing it. -->
  <div class="body" id="{key}-body" hidden={!open}>
    {@render children()}
  </div>
</section>

<style>
  /* A card's own padding stands in for the row's. */
  .card {
    padding-top: 0;
    padding-bottom: 0;
  }
  .section {
    scroll-margin-top: calc(var(--header-height) + var(--space-4));
  }
  .head {
    margin: 0;
    font: inherit;
  }
  button {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    width: 100%;
    min-height: 60px;
    padding: var(--space-3) 0;
    border: 0;
    background: none;
    color: var(--text);
    text-align: left;
    cursor: pointer;
  }
  .text {
    display: flex;
    flex: 1 1 auto;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }
  .summary {
    color: var(--muted);
    font-size: 15px;
    line-height: 20px;
    overflow-wrap: anywhere;
  }
  .chevron {
    display: inline-flex;
    flex: none;
    color: var(--muted);
    transition: transform 150ms ease;
  }
  .chevron.open {
    transform: rotate(180deg);
  }
  @media (prefers-reduced-motion: reduce) {
    .chevron {
      transition: none;
    }
  }
  .body {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding-bottom: var(--space-4);
  }
  .body[hidden] {
    display: none;
  }
</style>
