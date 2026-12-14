<script lang="ts">
  import type { Snippet } from "svelte";

  // One primary (accent) button per screen (docs/ux.md §5).
  type Variant = "primary" | "secondary" | "text" | "danger";

  let {
    variant = "secondary",
    type = "button",
    disabled = false,
    busy = false,
    wide = false,
    small = false,
    label,
    describedby,
    onclick,
    children,
  }: {
    variant?: Variant;
    type?: "button" | "submit";
    disabled?: boolean;
    // Waiting for the server: shows a spinner and refuses more presses.
    busy?: boolean;
    wide?: boolean;
    // A compact button among others (a card's header, a row).
    small?: boolean;
    // Accessible name when the visible content is not enough.
    label?: string;
    // The id of the text that explains it (why it is disabled, say).
    describedby?: string;
    onclick?: (event: MouseEvent) => void;
    children: Snippet;
  } = $props();
</script>

<button
  class="button {variant}"
  class:wide
  class:small
  {type}
  disabled={disabled || busy}
  aria-busy={busy}
  aria-label={label}
  aria-describedby={describedby}
  {onclick}>
  {#if busy}<span class="spinner" aria-hidden="true"></span>{/if}
  {@render children()}
</button>

<style>
  .button {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: var(--space-2);
    min-height: var(--touch);
    min-width: var(--touch);
    padding: 0 var(--space-4);
    border: 1px solid transparent;
    border-radius: var(--radius);
    font-size: 14px;
    line-height: 20px;
    font-weight: 600;
    text-align: center;
    white-space: nowrap;
    cursor: pointer;
    transition:
      filter 100ms ease-out,
      background-color 100ms ease-out;
  }
  .button:disabled {
    cursor: default;
    opacity: 0.5;
  }
  .button:active:not(:disabled) {
    filter: brightness(1.12);
  }
  .wide {
    width: 100%;
  }
  .small {
    min-height: 30px;
    min-width: 30px;
    padding: 0 var(--space-3);
    font-size: 13px;
    font-weight: 500;
  }
  .primary {
    min-height: var(--primary-height);
    background: var(--accent);
    color: var(--on-accent);
  }
  .primary.small {
    min-height: 30px;
  }
  .secondary {
    background: transparent;
    border-color: var(--line);
    color: var(--text);
  }
  .secondary:hover:not(:disabled) {
    background: var(--raised);
  }
  .text {
    background: transparent;
    color: var(--accent);
    padding: 0 var(--space-2);
  }
  .danger {
    background: transparent;
    border-color: color-mix(in srgb, var(--error) 60%, transparent);
    color: var(--error);
  }
  .spinner {
    width: 16px;
    height: 16px;
    border-radius: 50%;
    border: 2px solid currentColor;
    border-right-color: transparent;
    animation: spin 0.8s linear infinite;
  }
  @keyframes spin {
    to {
      transform: rotate(1turn);
    }
  }
</style>
