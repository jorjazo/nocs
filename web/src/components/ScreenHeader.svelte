<script lang="ts">
  import type { Snippet } from "svelte";

  let {
    title,
    eyebrow,
    description,
    trailing,
  }: {
    title: string;
    // Context above the title, e.g. the active profile.
    eyebrow?: string;
    // A line under the title that says what the screen is for.
    description?: string;
    trailing?: Snippet;
  } = $props();
</script>

<!-- Phones: the title, then the trailing controls on their own line (Spanish titles
     and chips do not fit side by side). Wider screens: one line. -->
<header class="header">
  <div class="titles">
    {#if eyebrow}<p class="eyebrow">{eyebrow}</p>{/if}
    <h1 class="display">{title}</h1>
    {#if description}<p class="description">{description}</p>{/if}
  </div>
  {#if trailing}<div class="trailing">{@render trailing()}</div>{/if}
</header>

<style>
  .header {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-end;
    justify-content: space-between;
    gap: var(--space-3) var(--space-4);
    padding: var(--space-6) 0 var(--space-4);
  }
  .titles {
    flex: 1 1 16rem;
    min-width: 0;
  }
  .eyebrow,
  .description {
    color: var(--muted);
  }
  .description {
    margin-top: var(--space-1);
  }
  h1 {
    overflow-wrap: anywhere;
  }
  .trailing {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: var(--space-2);
    min-width: 0;
  }
  @media (min-width: 768px) {
    .header {
      padding: var(--space-8) 0 var(--space-6);
    }
  }
</style>
