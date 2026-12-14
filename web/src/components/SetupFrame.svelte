<script lang="ts">
  import type { Snippet } from "svelte";
  import Icon from "./Icon.svelte";

  // The full-screen frame of the screens before the app (docs/ux.md §7, "First
  // run"): connecting, creating the owner, pairing and setting up the box. The logo,
  // something at the header's right (a status, the language and theme), and the
  // screen's column in the middle.
  let { aside, children }: { aside?: Snippet; children: Snippet } = $props();
</script>

<div class="frame">
  <header class="top">
    <span class="brand">
      <span class="logo"><Icon name="logo" size={20} /></span>
      <span class="name">NOCS</span>
    </span>
    {#if aside}<span class="aside">{@render aside()}</span>{/if}
  </header>
  <main class="middle">
    <div class="column">{@render children()}</div>
  </main>
</div>

<style>
  .frame {
    display: flex;
    flex-direction: column;
    min-height: 100dvh;
    padding: env(safe-area-inset-top) 0 env(safe-area-inset-bottom);
  }
  .top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    padding: var(--space-4) var(--space-6);
  }
  .brand {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
  }
  .logo {
    display: grid;
    place-items: center;
    width: 32px;
    height: 32px;
    border-radius: var(--radius);
    background: var(--accent);
    color: var(--on-accent);
  }
  .name {
    font-family: var(--font-display);
    font-size: 22px;
    line-height: 28px;
    font-weight: 600;
  }
  .aside {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    min-width: 0;
  }
  .middle {
    flex: 1;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: var(--space-6) var(--space-6) var(--space-12);
  }
  .column {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    width: 100%;
    max-width: 512px;
  }
  /* The column's card: what each screen asks for. */
  .column :global(.setup-card) {
    display: flex;
    flex-direction: column;
    gap: var(--space-6);
    padding: var(--space-8);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--surface);
  }
  .column :global(.setup-card > header) {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .column :global(.setup-card > header h1:focus) {
    outline: none;
  }
  .column :global(.setup-card .lead) {
    color: var(--muted);
    font-size: 15px;
    line-height: 22px;
    text-wrap: pretty;
  }
  @media (max-width: 420px) {
    .top {
      padding: var(--space-3) var(--margin);
    }
    .middle {
      align-items: flex-start;
      padding: var(--space-2) var(--margin) var(--space-6);
    }
    .column :global(.setup-card) {
      padding: var(--space-6) var(--space-4);
    }
  }
</style>
