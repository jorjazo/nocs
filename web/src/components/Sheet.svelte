<script lang="ts">
  import type { Snippet } from "svelte";
  import { i18n } from "../lib/i18n";
  import Icon from "./Icon.svelte";

  // A modal panel: a bottom sheet on phones, a centered card on wide screens, or
  // (`panel`) a full-height panel at the right for a longer form. It opens when
  // mounted; the parent unmounts it from `onclose` (Escape, the close button, a tap
  // outside).
  let {
    title,
    panel = false,
    onclose,
    children,
    actions,
  }: { title: string; panel?: boolean; onclose: () => void; children: Snippet; actions?: Snippet } = $props();

  const id = $props.id();
  let dialog: HTMLDialogElement;

  // Closed because it is going away (its parent redrawn): not the user closing it.
  let leaving = false;
  $effect(() => {
    dialog.showModal();
    return () => {
      leaving = true;
      if (dialog.open) dialog.close();
    };
  });
</script>

<!-- A tap on the backdrop reaches the dialog itself, not its content. -->
<dialog
  class:panel
  bind:this={dialog}
  aria-labelledby="{id}-title"
  onclose={() => {
    if (!leaving) onclose();
  }}
  onclick={(event) => {
    if (event.target === dialog) dialog.close();
  }}>
  <div class="sheet">
    <header>
      <h2 class="heading" id="{id}-title">{title}</h2>
      <button type="button" class="close" aria-label={i18n.t.live.close} onclick={() => dialog.close()}>
        <Icon name="close" />
      </button>
    </header>
    <div class="body">{@render children()}</div>
    {#if actions}<div class="actions">{@render actions()}</div>{/if}
  </div>
</dialog>

<style>
  dialog {
    width: 100%;
    max-width: 100%;
    max-height: 90dvh;
    margin: auto 0 0;
    padding: 0;
    border: 1px solid var(--line);
    border-bottom: 0;
    border-radius: var(--radius-lg) var(--radius-lg) 0 0;
    background: var(--surface);
    color: var(--text);
    box-shadow: var(--shadow);
  }
  dialog::backdrop {
    background: color-mix(in srgb, var(--bg) 70%, transparent);
  }
  .sheet {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    padding: var(--space-2) var(--margin) calc(var(--space-6) + env(safe-area-inset-bottom));
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
  }
  .close {
    display: grid;
    place-items: center;
    width: var(--touch);
    height: var(--touch);
    margin-right: calc(-1 * var(--space-3));
    border: 0;
    background: transparent;
    color: var(--muted);
    cursor: pointer;
  }
  .body {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
  }
  .actions {
    display: flex;
    gap: var(--space-3);
  }
  .actions > :global(*) {
    flex: 1 1 0;
  }
  .panel .actions {
    position: sticky;
    bottom: 0;
    padding-top: var(--space-3);
    border-top: 1px solid var(--line);
    background: var(--surface);
  }
  @media (min-width: 768px) {
    dialog {
      width: 440px;
      margin: auto;
      border-bottom: 1px solid var(--line);
      border-radius: var(--radius-lg);
    }
    .sheet {
      padding: var(--space-4) var(--space-6) var(--space-6);
    }
    dialog.panel {
      width: min(520px, 100vw);
      height: 100dvh;
      max-height: 100dvh;
      margin: 0 0 0 auto;
      border-width: 0 0 0 1px;
      border-radius: 0;
    }
    .panel .sheet {
      min-height: 100%;
    }
    .panel .body {
      flex: 1;
    }
  }
</style>
