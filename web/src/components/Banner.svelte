<script lang="ts">
  import type { Snippet } from "svelte";
  import Icon from "./Icon.svelte";
  import type { IconName } from "./icons";

  let {
    icon,
    tone = "neutral",
    children,
    action,
  }: { icon: IconName; tone?: "neutral" | "warning" | "error"; children: Snippet; action?: Snippet } = $props();
</script>

<div class="banner {tone}" role="status">
  <Icon name={icon} size={20} />
  <span class="text">{@render children()}</span>
  {#if action}{@render action()}{/if}
</div>

<style>
  .banner {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    min-height: var(--touch);
    padding: var(--space-2) var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
    color: var(--muted);
  }
  .warning {
    border-color: transparent;
    background: var(--warning-container);
    color: var(--on-warning-container);
  }
  .error {
    border-color: transparent;
    background: var(--error-container);
    color: var(--on-error-container);
  }
  .text {
    flex: 1;
    min-width: 0;
    color: inherit;
  }
  .banner:not(.warning, .error) .text {
    color: var(--text);
  }
</style>
